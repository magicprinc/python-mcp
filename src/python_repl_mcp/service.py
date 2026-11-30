"""Per-chat worker slots, admission and lifecycle ownership.

All state lives on one asyncio event loop.  A slot is reserved *before* any
native resource exists, stays reserved through cleanup, and is removed only by
object identity.  Callers borrow slots; the service owns every reset/stop it has
accepted, so cancelling a caller cannot orphan a process.
"""

from __future__ import annotations

import asyncio
import logging
import os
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
    KernelStartError,
    ReplError,
    SessionBusy,
    SessionDirectoryUnavailable,
    ShuttingDown,
    StaleWorker,
    StartupFailed,
)
from python_repl_mcp.kernel import ExecuteOutcome, Kernel
from python_repl_mcp.opencode import OpenCode
from python_repl_mcp.protocol import (
    MAX_ARG_CHARS,
    MAX_ARGV,
    ProtocolError,
    Request,
    encode_frame,
)

_LOGGER = logging.getLogger(__name__)


def _reject_drive_relative(file_path: str) -> None:
    """A drive-relative path would resolve against the dispatcher, not the chat."""
    path = Path(file_path).expanduser()
    if os.name == "nt" and path.drive and not path.is_absolute():
        raise FileError(f"a file path must be absolute or relative to the chat directory: {file_path}")


class SlotState(StrEnum):
    STARTING = "starting"
    READY = "ready"
    CLOSING = "closing"


@dataclass(slots=True)
class _Slot:
    session_id: str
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
        # File-read owners are cancelled at shutdown; lookups and lifecycle
        # owners are joined through their own bounded deadlines.
        self._file_readers: set[asyncio.Task[object]] = set()
        self._lookup_abandons: set[asyncio.Event] = set()
        self._shutdown_task: asyncio.Task[None] | None = None
        self._directory_lookups = asyncio.Semaphore(config.max_sessions)
        self._file_reads = asyncio.Semaphore(config.max_sessions)
        # A helper that may still be running must not be followed by another one.
        self._lookup_blocked = False
        self._file_reads_blocked = False
        # A directory can stay locked after its stop returns.  Keep only its
        # path, bounded like the slots, so one later operation can retry it.
        self._retained_spools: set[Path] = set()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def session_count(self) -> int:
        return len(self._slots)

    @property
    def session_id(self) -> str | None:
        return self._config.session_id

    @property
    def pooled(self) -> bool:
        return self._config.opencode is not None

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
        resolved_workdir: Path | None = None,
    ) -> ExecuteOutcome:
        self._check_open()
        slot = self._slots.get(session_id)
        if slot is None:
            slot = self._reserve(session_id)
        generation = slot.generation
        admitted_lifecycle = slot.lifecycle
        admitted_kernel = slot.kernel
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
            if file_workdir is not None and slot.kernel.workdir not in (None, file_workdir):
                raise StaleWorker("the worker directory changed while this file was read")
            try:
                await self._ensure_ready(slot, prepare, resolved_workdir=resolved_workdir)
            except KernelStartError as exc:
                self._discard_unstarted(slot, generation)
                raise StartupFailed(str(exc)) from exc
            except ProtocolError as exc:
                self._discard_unstarted(slot, generation)
                raise FileError("file and arguments exceed the private frame limit") from exc
            except SessionDirectoryUnavailable, StaleWorker:
                self._discard_unstarted(slot, generation)
                raise
            except asyncio.CancelledError:
                # Only a confirmed-closed admitted kernel may be reaped.  A
                # starting kernel is shared with later callers and must keep
                # starting after this waiter is cancelled.
                if admitted_kernel.is_closed:
                    self._reap(slot, admitted_kernel)
                if self.pooled:
                    self._discard_unstarted(slot, generation)
                raise
            except ReplError:
                self._release_closed_slot(slot, generation)
                raise
            if slot.generation != generation or self._lifecycle_active(slot):
                raise StaleWorker("the worker was replaced while this call waited")
            kernel = slot.kernel
            if slot.kernel is not kernel or slot.state is not SlotState.READY or not kernel.is_ready:
                raise StaleWorker("the worker was replaced while this call waited")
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
                workdir=str(kernel.workdir) if kernel.workdir is not None else None,
            )

    async def run_file(
        self,
        session_id: str,
        file_path: str,
        arguments: list[str],
        timeout_seconds: float,
    ) -> ExecuteOutcome:
        """Read one script before any worker is started, then run it in the chat namespace."""
        self._check_open()
        if "\0" in file_path:
            raise FileError("the file path contains a NUL character")
        admitted = self._slots.get(session_id)
        preflight = self._register_preflight(session_id)
        try:
            resolved = None
            workdir = self._config.workdir
            if self.pooled:
                _reject_drive_relative(file_path)
                bound = admitted.kernel.workdir if admitted is not None and not admitted.kernel.is_closing else None
                if bound is None:
                    resolved = await self._resolve_chat_workdir(session_id)
                    workdir = resolved
                else:
                    workdir = bound
            path, source = await self._read_script(str(self._absolute_script_path(file_path, workdir)), workdir)
            if admitted is not None and self._slots.get(session_id) is not admitted:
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
            file_workdir=workdir if self.pooled else None,
            resolved_workdir=resolved,
        )
        return replace(outcome, file=str(path))

    @staticmethod
    def _absolute_script_path(file_path: str, workdir: Path) -> Path:
        """Resolve the caller's path context in the server process, cheaply.

        ``Path.absolute`` uses this process's per-drive current directory, which
        is what standalone mode always did; it performs no filesystem I/O.  The
        helper then resolves symlinks where it can be terminated.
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
        self._track_file_read(owner)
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
        if self._lookup_blocked:
            # A replacement needs a lookup; refuse before the warm worker is retired.
            raise SessionDirectoryUnavailable(
                "an earlier chat-directory helper did not confirm exit; restart the MCP server"
            )
        slot = self._slots.get(session_id) or self._reserve(session_id)
        self._check_not_busy(slot)
        self._invalidate_preflights(session_id)
        await asyncio.shield(self._start_lifecycle(slot, self._do_reset(slot)))

    async def stop(self, session_id: str) -> None:
        self._check_open()
        slot = self._slots.get(session_id)
        if slot is not None:
            self._check_not_busy(slot)
        # Claim before the first await: overlapping stops cannot both attempt
        # the same path, and paths retained by this operation wait for the next.
        claimed = self._claim_retained_spools()
        self._invalidate_preflights(session_id)
        try:
            if slot is None:
                # Accepted without a worker: a read that started earlier still
                # belongs to a chat that has now been asked to stop.
                return
            await asyncio.shield(self._start_lifecycle(slot, self._do_stop(slot)))
        finally:
            self._drop_spools(claimed)

    async def _do_reset(self, slot: _Slot) -> None:
        try:
            slot.state = SlotState.CLOSING
            slot.generation += 1
            await self._retire(slot)
            if self._closed:
                raise ShuttingDown("the server is shutting down")
            kernel = self._new_kernel(slot.session_id)
            slot.kernel = kernel
            try:
                await self._bind_workdir(slot, slot.kernel)
            except SessionDirectoryUnavailable:
                self._remove(slot)
                raise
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
            slot.state = SlotState.CLOSING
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
            # No lookup may start another helper stage after shutdown began.
            for abandoned in self._lookup_abandons:
                abandoned.set()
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
        for helper in [task for task in self._file_readers if not task.done()]:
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

    def _new_kernel(self, session_id: str) -> Kernel:
        return Kernel(session_id=session_id, config=self._config, on_dead=self._kernel_lost)

    def _kernel_lost(self, kernel: Kernel) -> None:
        """An idle worker died: release its slot and spool without waiting for a call."""
        for slot in self._slots.values():
            if slot.kernel is kernel:
                if not kernel.is_closing and not slot.lock.locked() and not self._lifecycle_active(slot):
                    self._retire_in_background(slot, kernel)
                return

    def _reserve(self, session_id: str) -> _Slot:
        if len(self._slots) >= self._config.max_sessions:
            raise CapacityExceeded(f"the server already owns {self._config.max_sessions} workers")
        slot = _Slot(session_id=session_id, kernel=self._new_kernel(session_id))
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

    async def _ensure_ready(
        self,
        slot: _Slot,
        prepare: Callable[[Kernel], None] | None = None,
        *,
        resolved_workdir: Path | None = None,
    ) -> None:
        kernel = slot.kernel
        start = kernel.start_task
        if kernel.is_closed or (
            start is not None
            and start.done()
            and (start.cancelled() or start.exception() is not None or not kernel.is_ready)
        ):
            # One selection point: retire the old worker and install a clean,
            # not-yet-started kernel; the caller prepares it exactly once.
            await self._retire(slot)
            self._check_open()
            self._ensure_current(slot)
            kernel = self._replace(slot)
            # The retired worker's directory is no longer a valid binding.
            resolved_workdir = None

        await self._bind_workdir(slot, kernel, resolved_workdir)
        self._ensure_current(slot)
        if prepare is not None:
            prepare(kernel)
        if not kernel.is_ready:
            start = kernel.start_task
            if start is None:
                await self._start_kernel(slot, kernel)
            elif not start.done():
                await self._await_start(slot, kernel, start)

        if slot.kernel is not kernel or not kernel.is_ready:
            raise StaleWorker("the worker was replaced while this call waited")
        slot.state = SlotState.READY

    async def _resolve_chat_workdir(self, session_id: str) -> Path:
        opencode = self._config.opencode
        if opencode is None:
            return self._config.workdir
        self._check_open()
        if self._lookup_blocked:
            raise SessionDirectoryUnavailable(
                "an earlier chat-directory helper did not confirm exit; restart the MCP server"
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._config.handshake_timeout
        abandoned = asyncio.Event()
        # The permit wait is the caller's: a cancelled or expired call never
        # leaves a helper queued to start later.
        try:
            await asyncio.wait_for(self._directory_lookups.acquire(), max(0.0, deadline - loop.time()))
        except TimeoutError as exc:
            raise SessionDirectoryUnavailable("the chat-directory lookup did not start in time") from exc
        lookup = loop.create_task(self._lookup(opencode, session_id, deadline, abandoned))
        self._lookup_abandons.add(abandoned)
        lookup.add_done_callback(lambda _: self._lookup_abandons.discard(abandoned))
        self._track(lookup)
        # Ownership transferred: a leaving caller stops waiting, not the cleanup.
        try:
            return await asyncio.wait_for(asyncio.shield(lookup), max(0.0, deadline - loop.time()))
        except TimeoutError as exc:
            abandoned.set()
            raise SessionDirectoryUnavailable("the chat-directory lookup did not finish in time") from exc
        except asyncio.CancelledError:
            abandoned.set()
            raise

    async def _lookup(
        self,
        opencode: OpenCode,
        session_id: str,
        deadline: float,
        abandoned: asyncio.Event,
    ) -> Path:
        try:
            self._check_open()
            if self._lookup_blocked:
                raise SessionDirectoryUnavailable(
                    "an earlier chat-directory helper did not confirm exit; restart the MCP server"
                )
            hooks = self._config.hooks
            before = hooks.before_helper_publish if hooks is not None else None
            try:
                return await opencode.workdir(
                    session_id,
                    self._config.workdir,
                    deadline=deadline,
                    abandoned=abandoned,
                    before_publish=before,
                )
            except ExitUnconfirmed:
                # Fail closed: never launch another helper beside one that may
                # still be alive. Warm chats keep working; new ones need a restart.
                self._lookup_blocked = True
                raise SessionDirectoryUnavailable(
                    "an earlier chat-directory helper did not confirm exit; restart the MCP server"
                ) from None
        finally:
            self._directory_lookups.release()

    async def _bind_workdir(self, slot: _Slot, kernel: Kernel, resolved: Path | None = None) -> None:
        if kernel.workdir is not None:
            return
        workdir = resolved or await self._resolve_chat_workdir(slot.session_id)
        self._check_open()
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel or kernel.is_closing:
            raise StaleWorker("the worker was replaced while its chat directory was resolved")
        kernel.workdir = workdir

    def _replace(self, slot: _Slot) -> Kernel:
        self._check_open()
        self._cancel_idle(slot)
        if self.pooled and slot.kernel.workdir is not None:
            self._invalidate_preflights(slot.session_id)
        kernel = self._new_kernel(slot.session_id)
        slot.kernel = kernel
        return kernel

    async def _start_kernel(self, slot: _Slot, kernel: Kernel) -> None:
        if self._slots.get(slot.session_id) is not slot:
            raise StaleWorker("the worker was replaced while this call waited")
        slot.state = SlotState.STARTING
        task = kernel.ensure_started()
        self._track(task)
        task.add_done_callback(lambda _: self._arm_started(slot, kernel))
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

    def _release_closed_slot(self, slot: _Slot, generation: int) -> None:
        """Release capacity after a failed start whose rollback confirmed exit."""
        if self._slots.get(slot.session_id) is not slot or slot.generation != generation:
            return
        if self._lifecycle_active(slot):
            return
        kernel = slot.kernel
        if not kernel.is_closed:
            # An unconfirmed tree still owns its slot and capture directory.
            return
        self._queue_retired_spool(kernel)
        self._remove(slot)

    def _retire_in_background(self, slot: _Slot, kernel: Kernel) -> None:
        slot.state = SlotState.CLOSING
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        task = kernel.close()
        self._track(task)
        task.add_done_callback(lambda _: self._reap(slot, kernel, background=True))

    def _retire_failed_start(self, slot: _Slot, kernel: Kernel) -> None:
        """Release a lazily-created slot once its failed start has rolled back."""
        if self._slots.get(slot.session_id) is not slot or slot.kernel is not kernel:
            return
        task = kernel.close()
        self._track(task)
        task.add_done_callback(lambda _: self._remove_failed_start(slot, kernel))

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

    def _start_lifecycle(self, slot: _Slot, operation: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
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

    def _track_file_read(self, task: asyncio.Task[object]) -> None:
        """Track a terminable file-read owner; shutdown cancels it."""
        self._file_readers.add(task)
        task.add_done_callback(self._file_readers.discard)
        self._track(task)

    def _check_open(self) -> None:
        if self._closed:
            raise ShuttingDown("the server is shutting down")

    def _ensure_current(self, slot: _Slot) -> None:
        if self._slots.get(slot.session_id) is not slot:
            raise StaleWorker("the worker was replaced while this call waited")
        if self._lifecycle_active(slot):
            raise StaleWorker("a lifecycle operation replaced the worker")

    def _check_not_busy(self, slot: _Slot) -> None:
        if self._lifecycle_active(slot):
            raise SessionBusy("a lifecycle operation is in progress for this chat")

    @staticmethod
    def _lifecycle_active(slot: _Slot) -> bool:
        return slot.lifecycle is not None and not slot.lifecycle.done()

    def _discard_unstarted(self, slot: _Slot, generation: int) -> None:
        """Drop a current unstarted slot after preparation rejected the request."""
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

        self._start_lifecycle(slot, operation())

    def _arm_started(self, slot: _Slot, kernel: Kernel) -> None:
        """Arm TTL after a service-owned start even if its waiter was cancelled."""
        if self._slots.get(slot.session_id) is slot and slot.kernel is kernel and kernel.is_ready:
            self._arm_idle(slot)

    def _remove(self, slot: _Slot) -> None:
        self._cancel_idle(slot)
        if self._slots.get(slot.session_id) is slot:
            del self._slots[slot.session_id]
            if self.pooled and slot.kernel.workdir is not None:
                self._invalidate_preflights(slot.session_id)
