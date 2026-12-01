"""Child process ownership, private protocol and bounded cleanup.

One ``Kernel`` owns exactly one launcher/worker pair, its Job Object, its
temporary capture directory and its request futures.  Every mutation happens on
the single asyncio event loop that owns the service.  The child argv is fixed by
this module and never goes through a shell.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from pydantic import ValidationError

from python_repl_mcp._winjob import Job
from python_repl_mcp.config import AUTH_ENV, Config
from python_repl_mcp.errors import CleanupIncomplete, KernelNotReady, KernelStartError
from python_repl_mcp.protocol import (
    CAPTURE_BYTES,
    MAX_CAPTURE_CHARS,
    FrameReader,
    ProtocolError,
    Reply,
    Request,
    encode_frame,
    parse_ready,
    parse_reply,
)

type FailureKind = Literal["timeout", "stopped", "died", "protocol", "shutdown"]


@dataclass(frozen=True, slots=True)
class Failure:
    """Internal settlement of a request without a worker reply."""

    kind: FailureKind
    message: str


_EXIT_GRACE_SECONDS: Final = 0.25
_POLL_SECONDS: Final = 0.02
_PACKAGE_ROOT: Final = Path(__file__).resolve().parent.parent
_LAUNCHER: Final = Path(__file__).resolve().with_name("launcher.py")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Capture:
    stdout: str
    stderr: str
    truncated: bool
    complete: bool = True


@dataclass(frozen=True, slots=True)
class ExecuteOutcome:
    ok: bool
    file: str | None = None
    stdout: str = ""
    stderr: str = ""
    result: str | None = None
    result_type: str | None = None
    result_truncated: bool = False
    result_json: str | None = None
    truncated: bool = False
    capture_complete: bool = True
    fresh_kernel: bool = False
    kernel_id: str | None = None
    workdir: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    error_type: str | None = None
    error_traceback: str | None = None
    error_line: int | None = None
    error_offset: int | None = None
    error_context: str | None = None


class _KernelProtocol(asyncio.SubprocessProtocol):
    def __init__(self, kernel: Kernel) -> None:
        self._kernel = kernel

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        self._kernel.handle_pipe_data(fd, data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        self._kernel.handle_pipe_lost(fd, exc)

    def process_exited(self) -> None:
        self._kernel.handle_process_exited()


class Kernel:
    """Owns one worker process and its private pipes."""

    def __init__(
        self,
        *,
        session_id: str,
        workdir: Path,
        config: Config,
        on_dead: Callable[[Kernel], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self._config = config
        self.workdir = workdir
        self.kernel_id: str = uuid.uuid4().hex[:8]
        self._on_dead = on_dead
        self._dead_reported = False
        self._loop = asyncio.get_running_loop()
        self._transport: asyncio.SubprocessTransport | None = None
        self._popen: subprocess.Popen[bytes] | None = None
        self._job: Job | None = None
        self._tempdir: Path | None = None
        self._reader = FrameReader()
        self._pending: dict[int, asyncio.Future[Reply | Failure]] = {}
        self._next_id = 0
        self._cell = 0
        self._cell_paths: tuple[Path, Path] | None = None
        self._last_capture: Capture | None = None
        self._ready_future: asyncio.Future[Failure | None] | None = None
        self._ready_done = False
        self._exited = False
        self._closing = False
        self._closed = False
        self._dead = False
        self._assigned = False
        self._spawn_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._exit_grace: asyncio.TimerHandle | None = None
        self._retired_spool: Path | None = None

    @property
    def cell_count(self) -> int:
        return self._cell

    @property
    def pid(self) -> int | None:
        return None if self._popen is None else self._popen.pid

    @property
    def start_task(self) -> asyncio.Task[None] | None:
        return self._spawn_task

    @property
    def is_ready(self) -> bool:
        return self._ready_done and not self._dead and not self._closing and not self._closed

    @property
    def is_closing(self) -> bool:
        return self._closing

    @property
    def is_closed(self) -> bool:
        return self._closed

    # -- startup -----------------------------------------------------------

    def ensure_started(self) -> asyncio.Task[None]:
        """Idempotently start the pair; the returned task is service-owned."""
        if self._spawn_task is None:
            self._spawn_task = self._loop.create_task(self._spawn_and_ready())
        return self._spawn_task

    async def _spawn_and_ready(self) -> None:
        try:
            await self._spawn()
            await self._wait_ready()
        except BaseException as exc:
            try:
                await self._rollback()
            except CleanupIncomplete as cleanup:
                raise CleanupIncomplete("worker startup cleanup was not confirmed") from cleanup
            raise exc

    async def _spawn(self) -> None:
        # The caller's directory was checked before this point; a directory
        # that vanished in between fails the spawn, never a silent fallback.
        # Credentials are stripped unconditionally: the worker never needs them.
        environment = {name: value for name, value in os.environ.items() if name.upper() not in AUTH_ENV}
        if self._tempdir is None:
            self._tempdir = Path(tempfile.mkdtemp(prefix="python-repl-mcp-"))
        self._job = Job()
        # A venv ``python.exe`` is a redirector that forks the real interpreter
        # before the job assignment, so the tree would start outside the job.
        # The bootstrap runs the base interpreter; the worker gets ``sys.executable``.
        bootstrap = getattr(sys, "_base_executable", sys.executable)
        transport, _ = await self._loop.subprocess_exec(
            lambda: _KernelProtocol(self),
            bootstrap,
            "-I",
            "-S",
            "-u",
            str(_LAUNCHER),
            str(_PACKAGE_ROOT),
            sys.executable,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=str(self.workdir),
            env=environment,
        )
        hooks = self._config.hooks
        if hooks is not None and hooks.before_transport_publish is not None:
            try:
                await hooks.before_transport_publish(self, transport)
            except BaseException:
                self._attach_unpublished(transport)
                raise
        if self._closing:
            self._attach_unpublished(transport)
            raise KernelStartError("worker startup was cancelled before transport publication")
        self._transport = transport
        process = transport.get_extra_info("subprocess")
        if not isinstance(process, subprocess.Popen):
            raise KernelStartError("launcher process is unavailable")
        self._popen = process
        if hooks is not None and hooks.after_spawn is not None:
            await hooks.after_spawn(self)
        if self._closing:
            raise KernelStartError("worker startup was cancelled")
        self._job.assign(process.pid)
        self._assigned = True
        gate = transport.get_pipe_transport(0)
        if gate is None:
            raise KernelStartError("worker gate pipe is unavailable")
        cast(asyncio.WriteTransport, gate).write(b"\x01")

    def _attach_unpublished(self, transport: asyncio.SubprocessTransport) -> None:
        """Take rollback ownership of a launcher and kill it; exit is confirmed later."""
        process = transport.get_extra_info("subprocess")
        self._transport = transport
        self._popen = process if isinstance(process, subprocess.Popen) else None
        transport.close()
        if self._popen is None:
            return
        if self._job is not None:
            try:
                self._job.assign(self._popen.pid)
                self._assigned = True
            except OSError:
                pass
        with contextlib.suppress(OSError):
            self._popen.kill()

    async def _wait_ready(self) -> None:
        self._ready_future = self._loop.create_future()
        try:
            failure = await asyncio.wait_for(
                asyncio.shield(self._ready_future),
                self._config.handshake_timeout,
            )
        except TimeoutError as exc:
            raise KernelStartError("worker did not become ready in time") from exc
        if failure is not None:
            raise KernelStartError(failure.message)
        if not self.is_ready:
            raise KernelStartError("worker stopped during startup")

    async def _rollback(self) -> None:
        self.request_close()
        await self._confirm_exit()
        self._release()
        self.dispose()

    # -- protocol ----------------------------------------------------------

    def handle_pipe_data(self, fd: int, data: bytes) -> None:
        if fd != 1:
            return
        try:
            frames = self._reader.feed(data)
        except ProtocolError as exc:
            self._protocol_failure(str(exc))
            return
        for frame in frames:
            self._handle_frame(frame)

    def _handle_frame(self, frame: object) -> None:
        if not self._ready_done:
            try:
                parse_ready(frame)
            except ProtocolError as exc:
                self._protocol_failure(str(exc))
                return
            self._ready_done = True
            if self._ready_future is not None and not self._ready_future.done():
                self._ready_future.set_result(None)
            return
        if self._closing:
            return
        try:
            reply = parse_reply(frame)
        except ProtocolError as exc:
            self._protocol_failure(str(exc))
            return
        future = self._pending.get(reply.id)
        if future is None:
            self._protocol_failure(f"unsolicited reply id {reply.id}")
            return
        if future.done():
            self._protocol_failure(f"duplicate reply id {reply.id}")
            return
        future.set_result(reply)

    def handle_pipe_lost(self, fd: int, exc: Exception | None) -> None:
        if fd != 1 or self._closing:
            return
        self._dead = True
        if self._reader.has_partial:
            self._protocol_failure("truncated frame at end of stream")
            return
        message = f"worker reply pipe failed: {exc}" if exc is not None else "worker reply pipe closed"
        self._settle_ready(Failure("died", message))
        self._fail_pending(Failure("died", message))
        self._notify_dead()
        self.request_close()

    def handle_process_exited(self) -> None:
        self._dead = True
        self._exited = True
        if self._reader.has_partial and self._pending:
            self._protocol_failure("truncated frame at end of stream")
            return
        self._settle_ready(Failure("died", "worker exited before becoming ready"))
        if self._pending and self._exit_grace is None:
            # Give already-delivered frames a chance to settle their futures
            # before declaring the worker lost; a descendant can keep the pipe
            # open, so EOF alone is not a reliable death signal.
            self._exit_grace = self._loop.call_later(
                _EXIT_GRACE_SECONDS,
                self._fail_pending,
                Failure("died", "worker process exited"),
            )
        self._notify_dead()

    def _notify_dead(self) -> None:
        """Tell the owner once; an idle death must not keep its slot or spool."""
        if self._dead_reported:
            return
        self._dead_reported = True
        if self._on_dead is not None:
            self._on_dead(self)

    def _settle_ready(self, failure: Failure) -> None:
        if self._ready_future is not None and not self._ready_future.done():
            self._ready_future.set_result(failure)

    def _fail_pending(self, failure: Failure) -> None:
        if self._exit_grace is not None:
            self._exit_grace.cancel()
            self._exit_grace = None
        for future in self._pending.values():
            if not future.done():
                future.set_result(failure)

    def _protocol_failure(self, message: str) -> None:
        self._dead = True
        self._settle_ready(Failure("protocol", message))
        self._fail_pending(Failure("protocol", message))
        # Report before request_close marks the kernel closing: an idle owner
        # must still see the fault and start the shared retirement.
        self._notify_dead()
        self.request_close()

    # -- execution ---------------------------------------------------------

    def prepare_file_request(self, code: str, *, filename: str, argv: list[str] | None) -> None:
        """Reserve the spool and prove the exact file request fits before any start."""
        if self._tempdir is None:
            try:
                self._tempdir = Path(tempfile.mkdtemp(prefix="python-repl-mcp-"))
            except OSError as exc:
                raise KernelStartError("the worker capture spool could not be created") from exc
        cell = self._cell + 1
        out_path = self._tempdir / f"cell-{cell}-stdout.txt"
        err_path = self._tempdir / f"cell-{cell}-stderr.txt"
        encode_frame(
            self._build_request(
                self._next_id,
                out_path,
                err_path,
                code,
                filename=filename,
                argv=argv,
                file_mode=True,
            )
        )

    @staticmethod
    def _build_request(
        request_id: int,
        out_path: Path,
        err_path: Path,
        code: str,
        *,
        filename: str,
        argv: list[str] | None,
        file_mode: bool,
    ) -> Request:
        try:
            return Request(
                id=request_id,
                code=code,
                stdout=str(out_path),
                stderr=str(err_path),
                mode="file" if file_mode else "cell",
                filename=filename,
                argv=argv or [],
            )
        except ValidationError as exc:
            # File preflight translates this to ``FileError`` before dispatch.
            raise ProtocolError("the request does not fit the private frame contract") from exc

    async def execute(
        self,
        code: str,
        timeout_seconds: float,
        *,
        fresh: bool,
        filename: str = "<cell>",
        argv: list[str] | None = None,
        file_mode: bool = False,
    ) -> ExecuteOutcome:
        if not self.is_ready or self._tempdir is None or self._transport is None:
            raise KernelNotReady("worker is not ready")
        self._cell += 1
        request_id = self._next_id
        self._next_id += 1
        out_path = self._tempdir / f"cell-{self._cell}-stdout.txt"
        err_path = self._tempdir / f"cell-{self._cell}-stderr.txt"
        self._cell_paths = (out_path, err_path)
        self._last_capture = None
        future: asyncio.Future[Reply | Failure] = self._loop.create_future()
        self._pending[request_id] = future
        gate = self._transport.get_pipe_transport(0)
        if gate is None:
            self._pending.pop(request_id, None)
            raise KernelNotReady("worker request pipe is closed")
        writer = cast(asyncio.WriteTransport, gate)
        try:
            request = self._build_request(
                request_id,
                out_path,
                err_path,
                code,
                filename=filename,
                argv=argv,
                file_mode=file_mode,
            )
            writer.write(encode_frame(request))
            outcome = await asyncio.wait_for(asyncio.shield(future), timeout_seconds)
        except TimeoutError:
            self._fail_pending(Failure("timeout", f"cell exceeded {timeout_seconds:g} s"))
            capture = await self._close_and_capture()
            return ExecuteOutcome(
                ok=False,
                stdout=capture.stdout,
                stderr=capture.stderr,
                truncated=capture.truncated,
                capture_complete=capture.complete,
                fresh_kernel=fresh,
                error_code="Timeout",
                error_message=f"cell exceeded {timeout_seconds:g} s",
            )
        except asyncio.CancelledError:
            self.request_close()
            raise
        finally:
            self._pending.pop(request_id, None)

        if isinstance(outcome, Reply):
            self._cell_paths = None
            _remove_quietly(out_path)
            _remove_quietly(err_path)
            if outcome.ok:
                return ExecuteOutcome(
                    ok=True,
                    stdout=outcome.stdout,
                    stderr=outcome.stderr,
                    result=outcome.result,
                    result_type=outcome.result_type,
                    result_truncated=outcome.result_truncated,
                    result_json=outcome.result_json,
                    truncated=outcome.truncated,
                    capture_complete=outcome.capture_complete,
                    fresh_kernel=fresh,
                )
            error = outcome.error
            return ExecuteOutcome(
                ok=False,
                stdout=outcome.stdout,
                stderr=outcome.stderr,
                result_type=outcome.result_type,
                result_truncated=outcome.result_truncated,
                result_json=outcome.result_json,
                truncated=outcome.truncated,
                capture_complete=outcome.capture_complete,
                fresh_kernel=fresh,
                error_code="InputRequired" if error is not None and error.type == "InputRequired" else "ExecutionError",
                error_message=error.message if error is not None else "execution failed",
                error_type=error.type if error is not None else None,
                error_traceback=error.traceback if error is not None else None,
                error_line=error.line if error is not None else None,
                error_offset=error.offset if error is not None else None,
                error_context=error.context if error is not None else None,
            )

        capture = await self._close_and_capture()
        code, message = _failure_report(outcome)
        return ExecuteOutcome(
            ok=False,
            stdout=capture.stdout,
            stderr=capture.stderr,
            truncated=capture.truncated,
            capture_complete=capture.complete,
            fresh_kernel=fresh,
            error_code=code,
            error_message=message,
        )

    async def _close_and_capture(self) -> Capture:
        with contextlib.suppress(CleanupIncomplete):
            await asyncio.shield(self.close())
        capture = self._last_capture
        if capture is None and self._cell_paths is not None:
            capture = self._read_capture(*self._cell_paths, confirmed=False)
        if capture is None:
            capture = Capture(stdout="", stderr="", truncated=False, complete=False)
        self.dispose()
        return capture

    def _read_capture(self, out_path: Path, err_path: Path, *, confirmed: bool) -> Capture:
        stdout, stdout_cut, stdout_ok = _read_stream(out_path)
        stderr, stderr_cut, stderr_ok = _read_stream(err_path)
        return Capture(
            stdout=stdout,
            stderr=stderr,
            truncated=stdout_cut or stderr_cut,
            complete=confirmed and stdout_ok and stderr_ok,
        )

    # -- shutdown ----------------------------------------------------------

    def request_close(self) -> None:
        """Synchronous, idempotent transition: no further work is accepted."""
        self._closing = True
        self._fail_pending(Failure("stopped", "the active cell was stopped"))
        if self._job is not None and self._assigned:
            self._job.terminate()
        elif self._popen is not None:
            with contextlib.suppress(OSError):
                self._popen.kill()
        transport = self._transport
        if transport is not None and not transport.is_closing():
            transport.close()

    def close(self) -> asyncio.Task[None]:
        if self._close_task is None or self._close_task.done():
            self._close_task = self._loop.create_task(self._do_close())
        return self._close_task

    async def _do_close(self) -> None:
        self.request_close()
        spawn = self._spawn_task
        if spawn is not None and spawn is not asyncio.current_task() and not spawn.done():
            try:
                await asyncio.wait_for(asyncio.shield(spawn), self._config.cleanup_timeout)
            except TimeoutError as exc:
                raise CleanupIncomplete("worker startup did not settle in time") from exc
            # A completed rollback is rechecked against the native tree below.
            except Exception:  # nosec B110
                pass
        exit_confirmed = False
        try:
            await self._confirm_exit()
            # A lifespan sweep may have released this kernel while confirmation
            # was suspended; only a synchronous not-closed check proves drain.
            exit_confirmed = not self._closed
            self._release()
        finally:
            # The snapshot is tagged where it is taken: readable streams and
            # confirmed cleanup are both required for a complete capture.
            if self._cell_paths is not None and self._last_capture is None:
                self._last_capture = self._read_capture(*self._cell_paths, confirmed=exit_confirmed)
            self.dispose()
        # Let the transport deliver connection_lost before the loop may end.
        await asyncio.sleep(0)

    async def _confirm_exit(self) -> None:
        if self._popen is None and not self._assigned and not self._exited:
            return
        deadline = self._loop.time() + self._config.cleanup_timeout
        hooks = self._config.hooks
        if hooks is not None and hooks.before_confirm_exit is not None:
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                raise CleanupIncomplete("worker exit was not confirmed in time")
            try:
                await asyncio.wait_for(hooks.before_confirm_exit(self), remaining)
            except TimeoutError as exc:
                raise CleanupIncomplete("worker exit was not confirmed in time") from exc
        if not self._exited:
            process = self._popen
            if process is None:
                self._exited = True
            else:
                while self._loop.time() < deadline:
                    if process.poll() is not None:
                        self._exited = True
                        break
                    await asyncio.sleep(_POLL_SECONDS)
                if not self._exited:
                    raise CleanupIncomplete("worker process did not exit within the cleanup window")
                # Do not keep a local Popen reference alive into job accounting.
                process = None
                del process
        # Job accounting decrements only after process references are released.
        self._detach_process()
        job = self._job
        if job is None or not self._assigned:
            return
        while self._loop.time() < deadline:
            try:
                active = job.active_processes()
            except OSError as exc:
                raise CleanupIncomplete("worker job accounting is unavailable") from exc
            if active == 0:
                return
            await asyncio.sleep(_POLL_SECONDS)
        raise CleanupIncomplete("worker process tree did not drain within the cleanup window")

    def _detach_process(self) -> None:
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()
        self._popen = None

    def _release(self) -> None:
        self._detach_process()
        job, self._job = self._job, None
        if job is not None:
            job.close()
        self._closed = True

    def force_release(self) -> None:
        """Final synchronous sweep used when the lifespan must not wait."""
        self.request_close()
        process = self._popen
        if process is not None and process.poll() is None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=self._config.cleanup_timeout)
        self._release()
        self.dispose()

    def dispose(self) -> None:
        """Delete the capture directory now; a locked path is retained for the service."""
        path = self._tempdir
        if path is None:
            return
        if self._retired_spool == path:
            return
        self._retired_spool = None
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            # A late inherited writer may still hold it; the service retries once.
            _LOGGER.info("deferring REPL capture directory %s (%s)", path.name, type(exc).__name__)
            self._retired_spool = path
            return
        self._tempdir = None

    def take_retired_spool(self) -> Path | None:
        """Release a directory left by a retired worker to its service owner."""
        path, self._retired_spool = self._retired_spool, None
        if path is not None:
            self._tempdir = None
        return path


def _failure_report(failure: Failure) -> tuple[str, str]:
    match failure.kind:
        case "stopped":
            return "Stopped", "the active cell was stopped"
        case "died":
            return "WorkerDied", failure.message
        case "protocol":
            return "ProtocolError", failure.message
        case "timeout":
            return "Timeout", failure.message
        case "shutdown":
            return "Stopped", "the server is shutting down"


def _remove_quietly(path: Path) -> None:
    # A late inherited writer may still hold it; worker disposal will retry.
    with contextlib.suppress(OSError):
        path.unlink()


def _read_stream(path: Path) -> tuple[str, bool, bool]:
    """Bounded text, truncation, and whether the capture file was readable."""
    try:
        with path.open("rb") as handle:
            data = handle.read(CAPTURE_BYTES + 1)
    except OSError:
        return "", False, False
    truncated = len(data) > CAPTURE_BYTES
    if truncated:
        data = data[:CAPTURE_BYTES]
    text = data.decode("utf-8", "replace")
    if len(text) > MAX_CAPTURE_CHARS:
        return text[:MAX_CAPTURE_CHARS], True, True
    return text, truncated, True
