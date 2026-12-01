"""Explicit worker sessions: one slot per caller-supplied session UID.

All state lives on one asyncio event loop.  A slot is reserved *before* any
native resource exists, stays reserved through cleanup, and is removed only by
object identity.  Callers borrow slots; the service owns every reset/stop it has
accepted, so cancelling a caller cannot orphan a process.

The registry is the only session selector: ``repl_open_session`` mints the UID and
binds the requested directory, every other call must present a live UID.  There is
no lookup by directory, chat, environment or ``_meta``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from python_repl_mcp import fileio
from python_repl_mcp._helper import ExitUnconfirmed
from python_repl_mcp.config import Config
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    FileError,
    InvalidSession,
    KernelStartError,
    SessionBusy,
    SessionDirectoryUnavailable,
    ShuttingDown,
    StaleWorker,
    StartupFailed,
)
from python_repl_mcp.kernel import ExecuteOutcome, Kernel
from python_repl_mcp.protocol import (
    MAX_ARG_CHARS,
    MAX_ARGV,
    ProtocolError,
    Request,
    encode_frame,
)

_LOGGER = logging.getLogger(__name__)
_MAX_UID_ATTEMPTS = 4
# The UID only ever indexes the slot map; a bound keeps an absurd string from
# reaching the lookup while every rejected value gets the same generic error.
_MAX_UID_CHARS = 512
_CHECK_UNCONFIRMED_MESSAGE = "an earlier session directory check did not confirm exit; restart the MCP server"


def _checked_workdir(value: str) -> Path:
    """Accept only an absolute directory the caller already named.

    Shape only: this does no I/O, never expands ``~``, never makes a path
    absolute against the dispatcher and never creates anything.  Windows
    drive-relative (``C:work``) and root-relative (``\\work``) forms are refused
    because they would silently resolve against the dispatcher's own drive state.
    """
    if not value:
        raise SessionDirectoryUnavailable("the session directory must be a nonempty absolute path")
    if "\0" in value:
        raise SessionDirectoryUnavailable("the session directory contains a NUL character")
    try:
        path = Path(value)
    except (OSError, ValueError) as exc:  # pragma: no cover - NUL is the only realistic case
        raise SessionDirectoryUnavailable("the session directory is not a usable path") from exc
    if os.name == "nt":
        if path.drive and not path.is_absolute():
            raise SessionDirectoryUnavailable(f"a session directory must be absolute, not drive-relative: {value}")
        if path.root and not path.drive:
            raise SessionDirectoryUnavailable(f"a session directory must be absolute, not root-relative: {value}")
    if not path.is_absolute():
        raise SessionDirectoryUnavailable(f"a session directory must be an absolute path: {value}")
    return path


def _reject_ambiguous_script_path(file_path: str) -> None:
    """Refuse forms whose base directory is the dispatcher, not the session."""
    if os.name != "nt":
        return
    try:
        path = Path(file_path).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise FileError(f"could not resolve file: {file_path}") from exc
    if path.drive and not path.is_absolute():
        raise FileError(f"a file path must be absolute or relative to the session directory: {file_path}")
    if path.root and not path.drive:
        raise FileError(f"a file path must be absolute or relative to the session directory: {file_path}")


class SlotState(StrEnum):
    STARTING = "starting"
    READY = "ready"
    # Only a coordinated in-place reset keeps its UID while the old worker is
    # confirmed gone; every other closing path retires the UID.
    RESETTING = "resetting"
    CLOSING = "closing"


@dataclass(frozen=True, slots=True)
class OpenedSession:
    """What a ready open publishes; the UID is never derived from the directory."""

    session_uid: str
    workdir: Path
    kernel_id: str


@dataclass(slots=True)
class _Slot:
    session_id: str
    workdir: Path
    kernel: Kernel
    state: SlotState = SlotState.STARTING
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    lifecycle: asyncio.Task[None] | None = None
    generation: int = 0
    idle_timer: asyncio.TimerHandle | None = None


@dataclass(slots=True)
class _Preflight:
    """Identity marker shared by the file reads waiting on one session."""

    waiters: int = 0


class ReplService:
    """Owns the session map and every worker process behind it."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._slots: dict[str, _Slot] = {}
        self._preflights: dict[str, _Preflight] = {}
        self._closed = False
        self._tasks: set[asyncio.Task[object]] = set()
        # Terminable helper owners (file reads, the directory check) are
        # cancelled at shutdown; lifecycle owners are joined through their own
        # bounded deadlines.
        self._helper_owners: set[asyncio.Task[object]] = set()
        self._shutdown_task: asyncio.Task[None] | None = None
        self._file_reads = asyncio.Semaphore(config.max_sessions)
        self._file_reads_blocked = False
        # One directory check whose native exit was never confirmed keeps its
        # slot and refuses later checks until the process is restarted.
        self._directory_check_blocked = False
        # A directory can stay locked after its stop returns.  Keep only its
        # path, bounded like the slots, so one later operation can retry it.
        self._retained_spools: set[Path] = set()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def session_count(self) -> int:
        return len(self._slots)

    # -- opening -----------------------------------------------------------

    async def open_session(self, workdir: str) -> OpenedSession:
        """Mint one UID and start a ready worker in the caller's own directory."""
        self._check_open()
        if self._directory_check_blocked:
            # Fail closed: the unconfirmed check keeps its reservation and no
            # later check may launch beside a process that may still be alive.
            raise SessionDirectoryUnavailable(_CHECK_UNCONFIRMED_MESSAGE)
        path = _checked_workdir(workdir)
        session_uid = self._new_session_uid()
        # Capacity is charged before the bounded check: the helper and the
        # startup that follows it are both covered by this reservation.
        slot = self._reserve(session_uid, path)
        kernel = slot.kernel
        check = asyncio.get_running_loop().create_task(self._check_directory(path))
        self._track_helper_owner(check)
        try:
            # The helper enforces its own kill deadline; this bound keeps the tool
            # waiter from outliving the same budget if the helper cannot settle.
            await asyncio.wait_for(asyncio.shield(check), self._config.handshake_timeout)
        except TimeoutError as exc:
            # The UID was never published: keep the reservation until the check's
            # own cleanup settles, and never start a worker afterwards.
            self._release_after_abandoned_check(slot, kernel, check)
            raise SessionDirectoryUnavailable("the session directory check did not finish in time") from exc
        except asyncio.CancelledError:
            # The caller left while the helper still ran. The reservation stays
            # charged until that helper's own cleanup settles, and no worker may
            # start afterwards.
            self._release_after_abandoned_check(slot, kernel, check)
            raise
        except ExitUnconfirmed as exc:
            # Never guess an exit: keep the reservation charged and fail closed
            # instead of launching another check beside a possible process.
            self._directory_check_blocked = True
            raise SessionDirectoryUnavailable(_CHECK_UNCONFIRMED_MESSAGE) from exc
        except BaseException:
            self._abandon_open(slot, kernel)
            raise
        try:
            self._check_open()
            await self._start_kernel(slot, kernel)
        except BaseException:
            self._abandon_open(slot, kernel)
            raise
        self._arm_idle(slot)
        return OpenedSession(session_uid=session_uid, workdir=path, kernel_id=kernel.kernel_id)

    def _release_after_abandoned_check(self, slot: _Slot, kernel: Kernel, check: asyncio.Task[None]) -> None:
        """Keep an abandoned open's reservation until its helper has settled."""
        if check.done():
            self._settle_abandoned_check(slot, kernel, check)
            return
        check.add_done_callback(lambda _: self._settle_abandoned_check(slot, kernel, check))

    def _settle_abandoned_check(self, slot: _Slot, kernel: Kernel, check: asyncio.Task[None]) -> None:
        """The single release decision once an abandoned directory check ends."""
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        if kernel.start_task is not None or kernel.is_ready or kernel.is_closed:
            # A worker or its startup cleanup owns this slot now.
            return
        if not check.cancelled() and isinstance(check.exception(), ExitUnconfirmed):
            # The native exit was never confirmed: keep the slot charged and
            # refuse later checks instead of launching beside a possible process.
            self._directory_check_blocked = True
            return
        # A cancelled check has already confirmed its exit; any other result
        # leaves no helper behind. Only then does the reservation become free.
        self._discard_unstarted(slot, slot.generation)

    async def _check_directory(self, path: Path) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.handshake_timeout
        hooks = self._config.hooks
        await fileio.require_directory(
            path,
            deadline,
            before_publish=hooks.before_helper_publish if hooks is not None else None,
            before_exit=hooks.before_helper_exit if hooks is not None else None,
        )

    def _new_session_uid(self) -> str:
        for _ in range(_MAX_UID_ATTEMPTS):
            candidate = secrets.token_urlsafe(16)
            if candidate not in self._slots:
                return candidate
        raise StartupFailed("a unique session UID could not be minted")

    def _require_session(self, session_id: str) -> _Slot:
        # Shape and length are checked here, inside the service: the tool schema
        # accepts any string, so an oversized value gets the same generic answer
        # as an unknown one instead of a validation error that echoes it.
        if not session_id or len(session_id) > _MAX_UID_CHARS:
            raise InvalidSession()
        slot = self._slots.get(session_id)
        if slot is None:
            raise InvalidSession()
        # A kernel whose exit is already confirmed but whose slot removal is still
        # pending must not be addressable. The one exception is an *active*
        # coordinated reset, which keeps its UID while the old worker is
        # replaced; a `RESETTING` slot left behind by a reset whose owner already
        # returned is still a confirmed terminal loss. An unconfirmed cleanup
        # keeps the kernel not-closed, so its bounded stop retry still reaches it.
        in_place_reset = slot.state is SlotState.RESETTING and self._lifecycle_active(slot)
        if slot.kernel.is_closed and not in_place_reset:
            raise InvalidSession()
        return slot

    # -- execution ---------------------------------------------------------

    async def execute(
        self,
        session_id: str,
        code: str,
        timeout_seconds: float,
        *,
        filename: str = "<cell>",
        argv: list[str] | None = None,
        file_mode: bool = False,
        file_workdir: Path | None = None,
    ) -> ExecuteOutcome:
        self._check_open()
        slot = self._require_session(session_id)
        generation = slot.generation
        admitted_lifecycle = slot.lifecycle
        self._check_not_busy(slot)
        prepare: Callable[[Kernel], None] | None = None
        if file_mode:

            def prepare_request(kernel: Kernel) -> None:
                if file_workdir is not None and kernel.workdir != file_workdir:
                    raise StaleWorker("the worker directory changed while this file was read")
                kernel.prepare_file_request(code, filename=filename, argv=argv)

            prepare = prepare_request
        hooks = self._config.hooks
        if hooks is not None and hooks.execution_waiting is not None and slot.lock.locked():
            await hooks.execution_waiting(session_id)
        async with slot.lock:
            self._check_open()
            if self._slots.get(session_id) is not slot:
                raise StaleWorker("the worker was replaced while this call waited")
            if slot.generation != generation:
                raise StaleWorker("the worker was replaced while this call waited")
            if admitted_lifecycle is None and slot.lifecycle is not None:
                # A lifecycle operation was accepted after this call was admitted.
                raise StaleWorker("a lifecycle operation replaced the worker")
            self._check_not_busy(slot)
            kernel = slot.kernel
            if slot.state is not SlotState.READY or not kernel.is_ready:
                # Death, timeout, expiry and uncertain cleanup retire the UID;
                # only an explicit open may start another worker.
                raise InvalidSession()
            if file_workdir is not None and kernel.workdir != file_workdir:
                raise StaleWorker("the worker directory changed while this file was read")
            if prepare is not None:
                try:
                    prepare(kernel)
                except ProtocolError as exc:
                    raise FileError("file and arguments exceed the private frame limit") from exc
            fresh = kernel.cell_count == 0
            try:
                outcome = await kernel.execute(
                    code,
                    timeout_seconds,
                    fresh=fresh,
                    filename=filename,
                    argv=argv,
                    file_mode=file_mode,
                )
            except asyncio.CancelledError:
                kernel.request_close()
                self._retire_in_background(slot, kernel)
                raise
            self._reap(slot, kernel)
            self._arm_idle(slot)
            return replace(
                outcome,
                kernel_id=kernel.kernel_id,
                workdir=str(kernel.workdir),
            )

    async def run_file(
        self,
        session_id: str,
        file_path: str,
        arguments: list[str],
        timeout_seconds: float,
    ) -> ExecuteOutcome:
        """Read one script, then run it in the session's bound namespace."""
        self._check_open()
        slot = self._require_session(session_id)
        if "\0" in file_path:
            raise FileError("the file path contains a NUL character")
        _reject_ambiguous_script_path(file_path)
        workdir = slot.workdir
        preflight = self._register_preflight(session_id)
        try:
            path, source = await self._read_script(str(self._absolute_script_path(file_path, workdir)), workdir)
            if self._slots.get(session_id) is not slot:
                raise StaleWorker("the worker was stopped or replaced while the file was read")
            if len(arguments) > MAX_ARGV - 1:
                raise FileError(f"more than {MAX_ARGV - 1} script arguments were supplied")
            for argument in arguments:
                if len(argument) > MAX_ARG_CHARS:
                    raise FileError("a script argument exceeds the size limit")
            try:
                encode_frame(
                    Request(
                        id=0,
                        code=source or "\n",
                        stdout="",
                        stderr="",
                        mode="file",
                        filename=str(path),
                        argv=[str(path), *arguments],
                    )
                )
            except (ProtocolError, ValidationError) as exc:
                raise FileError("file and arguments exceed the private frame limit") from exc
            if self._preflights.get(session_id) is not preflight:
                raise StaleWorker("a stop or reset replaced the file read")
        finally:
            self._release_preflight(session_id, preflight)
        outcome = await self.execute(
            session_id,
            source or "\n",
            timeout_seconds,
            filename=str(path),
            argv=[str(path), *arguments],
            file_mode=True,
            file_workdir=workdir,
        )
        return replace(outcome, file=str(path))

    @staticmethod
    def _absolute_script_path(file_path: str, workdir: Path) -> Path:
        """Resolve the caller's path context against the bound session directory.

        Ordinary relative paths join that directory; the helper then resolves
        symlinks where it can be terminated.  Windows drive-relative and
        root-relative forms were already refused.
        """
        try:
            path = Path(file_path).expanduser()
            if not path.is_absolute():
                path = workdir / path
            return path.absolute()
        except (OSError, ValueError) as exc:
            raise FileError(f"could not resolve file: {file_path}") from exc

    async def _read_script(self, file_path: str, workdir: Path) -> tuple[Path, str]:
        """Admit one bounded, terminable read; the caller can leave at the deadline."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.handshake_timeout
        if self._file_reads_blocked:
            raise FileError("an earlier file-read helper did not confirm exit; restart the MCP server")
        try:
            await asyncio.wait_for(self._file_reads.acquire(), max(0.0, deadline - loop.time()))
        except TimeoutError as exc:
            raise FileError("reading the script exceeded the file-preflight budget") from exc
        owner = loop.create_task(self._file_read(file_path, workdir, deadline))
        self._track_helper_owner(owner)
        try:
            return await asyncio.wait_for(asyncio.shield(owner), max(0.0, deadline - loop.time()))
        except TimeoutError as exc:
            raise FileError("reading the script exceeded the file-preflight budget") from exc

    async def _file_read(self, file_path: str, workdir: Path, deadline: float) -> tuple[Path, str]:
        try:
            self._check_open()
            if self._file_reads_blocked:
                raise FileError("an earlier file-read helper did not confirm exit; restart the MCP server")
            hooks = self._config.hooks
            before_publish = hooks.before_helper_publish if hooks is not None else None
            before_exit = hooks.before_helper_exit if hooks is not None else None
            return await fileio.read_script(
                file_path,
                workdir,
                deadline,
                before_publish=before_publish,
                before_exit=before_exit,
            )
        except ExitUnconfirmed as exc:
            self._file_reads_blocked = True
            raise FileError("an earlier file-read helper did not confirm exit; restart the MCP server") from exc
        finally:
            self._file_reads.release()

    # -- lifecycle ---------------------------------------------------------

    async def reset(self, session_id: str) -> None:
        self._check_open()
        slot = self._require_session(session_id)
        self._check_not_busy(slot)
        self._invalidate_preflights(session_id)
        await asyncio.shield(self._start_lifecycle(slot, SlotState.RESETTING, self._do_reset(slot)))

    async def stop(self, session_id: str) -> None:
        self._check_open()
        slot = self._require_session(session_id)
        self._check_not_busy(slot)
        # Claim before the first await: overlapping stops cannot both attempt
        # the same path, and paths retained by this operation wait for the next.
        claimed = self._claim_retained_spools()
        self._invalidate_preflights(session_id)
        try:
            await asyncio.shield(self._start_lifecycle(slot, SlotState.CLOSING, self._do_stop(slot)))
        finally:
            self._drop_spools(claimed)

    async def _do_reset(self, slot: _Slot) -> None:
        try:
            slot.generation += 1
            await self._retire(slot)
            if self._closed:
                raise ShuttingDown("the server is shutting down")
            # The UID and its bound directory survive; only the worker is new.
            kernel = self._new_kernel(slot.session_id, slot.workdir)
            slot.kernel = kernel
            await self._start_kernel(slot, kernel)
            self._arm_idle(slot)
        except BaseException:
            current = slot.kernel
            if self._slots.get(slot.session_id) is slot and current.is_closed:
                # The failed replacement rolled back and confirmed its exit, so
                # it no longer owns capacity. An unconfirmed tree keeps the slot.
                self._queue_retired_spool(current)
                self._remove(slot)
            raise
        finally:
            slot.lifecycle = None

    async def _do_stop(self, slot: _Slot) -> None:
        try:
            slot.generation += 1
            kernel = slot.kernel
            await self._retire(slot)
            if slot.kernel is not kernel:
                # Defensive: a replacement must never survive a stop.
                await self._retire(slot)
            self._remove(slot)
        finally:
            slot.lifecycle = None

    async def _retire(self, slot: _Slot) -> None:
        kernel = slot.kernel
        kernel.request_close()
        confirmed = False
        try:
            await asyncio.shield(kernel.close())
            confirmed = True
        except CleanupIncomplete:
            raise
        except Exception as exc:
            raise CleanupIncomplete(f"worker cleanup failed: {exc}") from exc
        finally:
            kernel.dispose()
            # An unconfirmed tree still owns its files; only a clean close hands
            # the failed path to the service for a later retry.
            if confirmed:
                retired = kernel.take_retired_spool()
                if retired is not None:
                    self._retain_spool(retired)

    # -- shutdown ----------------------------------------------------------

    async def close(self) -> None:
        task = self._shutdown_task
        if task is None:
            self._closed = True
            # Termination starts synchronously, before this coroutine awaits:
            # a startup waiter that becomes runnable afterwards cannot submit.
            slots = list(self._slots.values())
            for slot in slots:
                self._cancel_idle(slot)
                slot.kernel.request_close()
            task = asyncio.get_running_loop().create_task(self._do_close(slots))
            self._shutdown_task = task
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # A leaving waiter never cancels the single shutdown owner; it
                # still confirms bounded native exits before the loop unwinds.
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        await task

    async def _do_close(self, slots: list[_Slot]) -> None:
        """The single shutdown owner: join and sweep the snapshotted resources."""
        # Capture the paths pending at admission; one attempt each, then drop.
        known = self._claim_retained_spools()
        # Helpers are owned but terminable; cancel them so shutdown does not
        # wait for a filesystem deadline. Their cleanup confirms or reports exit.
        for helper in [task for task in self._helper_owners if not task.done()]:
            helper.cancel()
        try:
            pending = [task for task in self._tasks if not task.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            # Cancellation of the lifespan must not leave a ready worker's
            # Job Object or transport open.
            for slot in slots:
                slot.kernel.force_release()
            self._slots.clear()
            self._drop_spools(known)
            await asyncio.sleep(0)

    # -- internals ---------------------------------------------------------

    def _retain_spool(self, path: Path) -> None:
        """Keep only a failed path, bounded like slots; never retain a worker."""
        self._retained_spools.add(path)
        while len(self._retained_spools) > self._config.max_sessions:
            dropped = self._retained_spools.pop()
            _LOGGER.warning("too many pending REPL capture directories; forgetting %s", dropped.name)

    def _claim_retained_spools(self) -> set[Path]:
        """Synchronously take the paths pending at this operation's acceptance."""
        claimed = set(self._retained_spools)
        self._retained_spools -= claimed
        return claimed

    def _drop_spools(self, paths: set[Path]) -> None:
        """One attempt per claimed path; a still-locked path is logged and dropped."""
        for path in sorted(paths):
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                _LOGGER.warning("could not remove REPL capture directory %s (%s)", path.name, type(exc).__name__)

    def _new_kernel(self, session_id: str, workdir: Path) -> Kernel:
        return Kernel(session_id=session_id, workdir=workdir, config=self._config, on_dead=self._kernel_lost)

    def _kernel_lost(self, kernel: Kernel) -> None:
        """An idle worker died: release its slot and spool without waiting for a call."""
        for slot in self._slots.values():
            if slot.kernel is kernel:
                if not kernel.is_closing and not slot.lock.locked() and not self._lifecycle_active(slot):
                    self._retire_in_background(slot, kernel)
                return

    def _reserve(self, session_id: str, workdir: Path) -> _Slot:
        if len(self._slots) >= self._config.max_sessions:
            raise CapacityExceeded(f"the server already owns {self._config.max_sessions} workers")
        slot = _Slot(session_id=session_id, workdir=workdir, kernel=self._new_kernel(session_id, workdir))
        self._slots[session_id] = slot
        return slot

    def _register_preflight(self, session_id: str) -> _Preflight:
        """Join the session's current file-read batch; the caller releases it in ``finally``."""
        marker = self._preflights.get(session_id)
        if marker is None:
            marker = _Preflight()
            self._preflights[session_id] = marker
        marker.waiters += 1
        return marker

    def _release_preflight(self, session_id: str, marker: _Preflight) -> None:
        marker.waiters -= 1
        if marker.waiters == 0 and self._preflights.get(session_id) is marker:
            del self._preflights[session_id]

    def _invalidate_preflights(self, session_id: str) -> None:
        """Cut off the reads accepted before this lifecycle call.

        The marker is removed, not mutated, so a read that starts later owns a
        fresh marker while older waiters can only release their own object.
        """
        self._preflights.pop(session_id, None)

    async def _start_kernel(self, slot: _Slot, kernel: Kernel) -> None:
        if self._slots.get(slot.session_id) is not slot:
            raise StaleWorker("the worker was replaced while this call waited")
        slot.state = SlotState.STARTING
        task = kernel.ensure_started()
        self._track(task)
        await self._await_start(slot, kernel, task)
        if not kernel.is_ready:
            slot.state = SlotState.CLOSING
            raise StartupFailed("the worker stopped during startup")
        slot.state = SlotState.READY

    async def _await_start(self, slot: _Slot, kernel: Kernel, task: asyncio.Task[None]) -> None:
        try:
            # The spawn owner keeps running; only the tool waiter is bounded.
            await asyncio.wait_for(asyncio.shield(task), self._config.handshake_timeout)
        except TimeoutError as exc:
            slot.state = SlotState.CLOSING
            kernel.request_close()
            self._retire_failed_start(slot, kernel)
            raise StartupFailed("the worker did not start within the handshake window") from exc
        except CleanupIncomplete:
            slot.state = SlotState.CLOSING
            raise
        except Exception as exc:
            slot.state = SlotState.CLOSING
            if isinstance(exc, KernelStartError):
                raise StartupFailed(str(exc)) from exc
            raise StartupFailed(f"the worker did not start: {exc}") from exc

    def _reap(self, slot: _Slot, kernel: Kernel, *, background: bool = False) -> None:
        if background and slot.lock.locked():
            # A caller is currently retiring/replacing this slot; it owns the
            # decision and the background close must not delete it underneath.
            return
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        if self._lifecycle_active(slot):
            return
        if kernel.is_closed:
            self._remove(slot)
            self._queue_retired_spool(kernel)
        elif not kernel.is_ready:
            slot.state = SlotState.CLOSING
            if not background and not kernel.is_closed:
                self._retire_in_background(slot, kernel)

    def _retire_in_background(self, slot: _Slot, kernel: Kernel) -> None:
        slot.state = SlotState.CLOSING
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        task = kernel.close()
        self._track(task)
        task.add_done_callback(lambda _: self._reap(slot, kernel, background=True))
        self._release_on_late_rollback(slot, kernel)

    def _retire_failed_start(self, slot: _Slot, kernel: Kernel) -> None:
        """Release an unpublished slot once its failed start has rolled back."""
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        task = kernel.close()
        self._track(task)
        task.add_done_callback(lambda _: self._remove_failed_start(slot, kernel))
        self._release_on_late_rollback(slot, kernel)

    def _release_on_late_rollback(self, slot: _Slot, kernel: Kernel) -> None:
        """Release capacity if the spawn owner settles after cleanup timed out.

        ``Kernel.close`` raises ``CleanupIncomplete`` when a spawn is still in
        flight, which keeps the slot as uncertain; the spawn's own rollback is
        the later confirmed exit, so its completion must re-evaluate the slot
        instead of leaking it for the process lifetime.
        """
        spawn = kernel.start_task
        if spawn is None or spawn.done():
            return
        spawn.add_done_callback(lambda _: self._remove_failed_start(slot, kernel))

    def _abandon_open(self, slot: _Slot, kernel: Kernel) -> None:
        """Retire an unpublished worker without ever returning its UID."""
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        if kernel.start_task is None:
            self._discard_unstarted(slot, slot.generation)
        elif kernel.is_closed:
            self._queue_retired_spool(kernel)
            self._remove(slot)
        else:
            self._retire_in_background(slot, kernel)

    def _remove_failed_start(self, slot: _Slot, kernel: Kernel) -> None:
        if (
            self._slots.get(slot.session_id) is slot
            and slot.kernel is kernel
            and not self._lifecycle_active(slot)
            and kernel.is_closed
        ):
            self._remove(slot)
            self._queue_retired_spool(kernel)

    def _queue_retired_spool(self, kernel: Kernel) -> None:
        retired = kernel.take_retired_spool()
        if retired is not None:
            self._retain_spool(retired)

    def _start_lifecycle(
        self,
        slot: _Slot,
        state: SlotState,
        operation: Coroutine[Any, Any, None],
    ) -> asyncio.Task[None]:
        """Publish the lifecycle owner and its state together, with no await between."""
        slot.state = state
        task = asyncio.get_running_loop().create_task(operation)
        slot.lifecycle = task
        self._track(task)
        return task

    def _track(self, task: asyncio.Task[object]) -> None:
        self._tasks.add(task)

        def _done(finished: asyncio.Task[object]) -> None:
            self._tasks.discard(finished)
            if not finished.cancelled():
                finished.exception()

        task.add_done_callback(_done)

    def _track_helper_owner(self, task: asyncio.Task[object]) -> None:
        """Track a terminable helper owner; shutdown cancels it."""
        self._helper_owners.add(task)
        task.add_done_callback(self._helper_owners.discard)
        self._track(task)

    def _check_open(self) -> None:
        if self._closed:
            raise ShuttingDown("the server is shutting down")

    def _check_not_busy(self, slot: _Slot) -> None:
        if self._lifecycle_active(slot):
            raise SessionBusy("a lifecycle operation is in progress for this session")

    @staticmethod
    def _lifecycle_active(slot: _Slot) -> bool:
        return slot.lifecycle is not None and not slot.lifecycle.done()

    def _discard_unstarted(self, slot: _Slot, generation: int) -> None:
        """Drop a current slot that never obtained a native worker tree."""
        kernel = slot.kernel
        if self._slots.get(slot.session_id) is not slot or slot.generation != generation:
            return
        if self._lifecycle_active(slot):
            return
        if kernel.start_task is not None or kernel.is_ready or kernel.is_closed:
            return
        kernel.dispose()
        self._queue_retired_spool(kernel)
        self._remove(slot)

    def _cancel_idle(self, slot: _Slot) -> None:
        if slot.idle_timer is not None:
            slot.idle_timer.cancel()
            slot.idle_timer = None

    def _arm_idle(self, slot: _Slot) -> None:
        """Start the idle window for a ready, current worker."""
        self._cancel_idle(slot)
        if self._config.idle_timeout <= 0 or self._closed:
            return
        if self._slots.get(slot.session_id) is not slot:
            return
        if not slot.kernel.is_ready or slot.kernel.is_closing:
            return
        slot.idle_timer = asyncio.get_running_loop().call_later(
            self._config.idle_timeout, self._idle_expired, slot, slot.generation
        )

    def _idle_expired(self, slot: _Slot, generation: int) -> None:
        slot.idle_timer = None
        # Give a cell already queued for this worker one loop turn to acquire
        # the slot; only then claim the stop lifecycle synchronously.
        asyncio.get_running_loop().call_soon(self._idle_claim, slot, generation)

    def _idle_claim(self, slot: _Slot, generation: int) -> None:
        if slot.idle_timer is not None:
            # The worker completed and armed a fresh window after this claim
            # was queued; the old expiry is stale.
            return
        if self._closed or self._slots.get(slot.session_id) is not slot or slot.generation != generation:
            return
        if slot.kernel.is_closing or not slot.kernel.is_ready:
            return
        if slot.lock.locked() or self._lifecycle_active(slot):
            # A call or reset owns the slot; its completion re-arms the timer.
            if not self._lifecycle_active(slot):
                self._arm_idle(slot)
            return
        # Same-turn lifecycle claim: a later execute sees SessionBusy, never a
        # killed cell. Idle eviction uses the explicit stop path.
        claimed = self._claim_retained_spools()

        async def operation() -> None:
            try:
                await self._do_stop(slot)
            finally:
                self._drop_spools(claimed)

        self._start_lifecycle(slot, SlotState.CLOSING, operation())

    def _remove(self, slot: _Slot) -> None:
        self._cancel_idle(slot)
        if self._slots.get(slot.session_id) is slot:
            del self._slots[slot.session_id]
            self._invalidate_preflights(slot.session_id)
