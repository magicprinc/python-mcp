"""Per-chat worker slots, admission and lifecycle ownership.

All state lives on one asyncio event loop.  A slot is reserved *before* any
native resource exists, stays reserved through cleanup, and is removed only by
object identity.  Callers borrow slots; the service owns every reset/stop it has
accepted, so cancelling a caller cannot orphan a process.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from python_repl_mcp.config import Config
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    FileError,
    KernelStartError,
    ReplError,
    SessionBusy,
    ShuttingDown,
    StaleWorker,
    StartupFailed,
)
from python_repl_mcp.kernel import ExecuteOutcome, Kernel
from python_repl_mcp.protocol import (
    MAX_ARG_CHARS,
    MAX_ARGV,
    MAX_FRAME_BYTES,
    ProtocolError,
    Request,
    encode_frame,
)

_LOGGER = logging.getLogger(__name__)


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
        # A directory can stay locked after its stop returns.  Keep only its
        # path, bounded like the slots, so a later lifecycle call can retry.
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
    ) -> ExecuteOutcome:
        self._check_open()
        slot = self._slots.get(session_id)
        created = slot is None
        if slot is None:
            slot = self._reserve(session_id)
        generation = slot.generation
        admitted_lifecycle = slot.lifecycle
        admitted_kernel = slot.kernel
        self._check_not_busy(slot)
        prepare: Callable[[Kernel], None] | None = None
        if file_mode:

            def prepare_request(kernel: Kernel) -> None:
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
            try:
                await self._ensure_ready(slot, prepare)
            except KernelStartError as exc:
                self._discard_unstarted(slot, generation)
                raise StartupFailed(str(exc)) from exc
            except ProtocolError as exc:
                self._discard_unstarted(slot, generation)
                raise FileError("file and arguments exceed the private frame limit") from exc
            except asyncio.CancelledError:
                # Only a confirmed-closed admitted kernel may be reaped.  A
                # starting kernel is shared with later callers and must keep
                # starting after this waiter is cancelled.
                if admitted_kernel.is_closed:
                    self._reap(slot, admitted_kernel)
                raise
            except ReplError:
                if (
                    created
                    and slot.kernel is admitted_kernel
                    and slot.generation == generation
                    and not self._lifecycle_active(slot)
                    and slot.kernel.is_closed
                ):
                    self._queue_retired_spool(admitted_kernel)
                    self._retry_retained_spools()
                    self._remove(slot)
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
            return outcome

    async def run_file(
        self,
        session_id: str,
        file_path: str,
        arguments: list[str],
        timeout_seconds: float,
    ) -> ExecuteOutcome:
        """Read one script before any worker is started, then run it in the chat namespace."""
        self._check_open()
        admitted = self._slots.get(session_id)
        preflight = self._register_preflight(session_id)
        try:
            path = await asyncio.to_thread(self._resolve_script, file_path)
            source = await asyncio.to_thread(self._read_script, path)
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
            except ProtocolError as exc:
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
        )
        return replace(outcome, file=str(path))

    def _read_script(self, path: Path) -> str:
        try:
            with path.open("rb") as handle:
                data = handle.read(MAX_FRAME_BYTES + 4)
        except OSError as exc:
            raise FileError(f"could not read file: {path}") from exc
        if len(data) > MAX_FRAME_BYTES + 3:
            raise FileError(f"file exceeds the private frame budget: {path}")
        try:
            source = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise FileError(f"file is not valid UTF-8: {path}") from exc
        return source

    def _resolve_script(self, file_path: str) -> Path:
        path = Path(file_path).expanduser()
        if not path.is_absolute():
            path = self._config.workdir / path
        path = path.resolve()
        if not path.is_file():
            raise FileError(f"file not found: {path}")
        return path

    # -- lifecycle ---------------------------------------------------------

    async def reset(self, session_id: str) -> None:
        self._check_open()
        slot = self._slots.get(session_id) or self._reserve(session_id)
        self._check_not_busy(slot)
        self._invalidate_preflights(session_id)
        await asyncio.shield(self._start_lifecycle(slot, self._do_reset(slot)))

    async def stop(self, session_id: str) -> None:
        self._check_open()
        slot = self._slots.get(session_id)
        if slot is None:
            # Accepted even without a worker: a read that started earlier still
            # belongs to a chat that has now been asked to stop, and a directory
            # left by an earlier worker gets its one retry here.
            self._invalidate_preflights(session_id)
            self._retry_retained_spools()
            return
        self._check_not_busy(slot)
        self._invalidate_preflights(session_id)
        await asyncio.shield(self._start_lifecycle(slot, self._do_stop(slot)))

    async def _do_reset(self, slot: _Slot) -> None:
        try:
            slot.state = SlotState.CLOSING
            slot.generation += 1
            await self._retire(slot)
            if self._closed:
                raise ShuttingDown("the server is shutting down")
            slot.kernel = self._new_kernel(slot.session_id)
            await self._start_kernel(slot, slot.kernel)
        finally:
            slot.lifecycle = None

    async def _do_stop(self, slot: _Slot) -> None:
        # Only paths pending before this call are eligible; a path this stop
        # leaves behind waits for the next explicit stop.
        pending = set(self._retained_spools)
        try:
            slot.state = SlotState.CLOSING
            slot.generation += 1
            kernel = slot.kernel
            await self._retire(slot)
            if slot.kernel is not kernel:
                # Defensive: a replacement must never survive a stop.
                await self._retire(slot)
            self._remove(slot)
            self._retry_retained_spools(pending)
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
        if self._closed:
            return
        self._closed = True
        slots = list(self._slots.values())
        # Capture the paths pending at admission; a failure during shutdown is
        # not retried here and could otherwise be lost with the kernel objects.
        known = set(self._retained_spools)
        # Every owned tree starts terminating before the lifespan's first await.
        for slot in slots:
            slot.kernel.request_close()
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
            self._retry_retained_spools(known, keep_failures=False)
            await asyncio.sleep(0)

    # -- internals ---------------------------------------------------------

    def _retain_spool(self, path: Path) -> None:
        """Keep only a failed path, bounded like slots; never retain a worker."""
        self._retained_spools.add(path)
        while len(self._retained_spools) > self._config.max_sessions:
            dropped = self._retained_spools.pop()
            _LOGGER.warning("too many pending REPL capture directories; forgetting %s", dropped.name)

    def _retry_retained_spools(self, paths: set[Path] | None = None, *, keep_failures: bool = True) -> None:
        """Retry each claimed path once; a failure stays pending unless this is the last chance."""
        pending = set(self._retained_spools) if paths is None else paths
        self._retained_spools -= pending
        for path in sorted(pending):
            try:
                shutil.rmtree(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                _LOGGER.warning("could not remove REPL capture directory %s (%s)", path.name, type(exc).__name__)
                if keep_failures:
                    self._retain_spool(path)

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

    async def _ensure_ready(self, slot: _Slot, prepare: Callable[[Kernel], None] | None = None) -> None:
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

    def _replace(self, slot: _Slot) -> Kernel:
        self._check_open()
        kernel = self._new_kernel(slot.session_id)
        slot.kernel = kernel
        return kernel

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
            self._retry_retained_spools()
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
            self._retry_retained_spools()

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

    def _remove(self, slot: _Slot) -> None:
        if self._slots.get(slot.session_id) is slot:
            del self._slots[slot.session_id]
