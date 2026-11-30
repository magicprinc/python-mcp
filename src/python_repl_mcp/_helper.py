"""Bounded one-shot helper processes.

Both the OpenCode directory lookup and the ``repl_run_file`` preflight need the
same Windows-safe pattern: launch a fixed executable without a shell, cap its
output, keep an absolute deadline, and prove that the child exited before the
caller releases its admission permit.  Only the argv and the error mapping
differ, so the mechanism lives here once.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess  # nosec B404
from collections.abc import Awaitable, Callable
from typing import Final

BASE_ENV: Final = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "NUMBER_OF_PROCESSORS",
)
_DEFAULT_MAX_OUTPUT: Final = 256 * 1024
_DEFAULT_EXIT_SECONDS: Final = 5.0

type BeforePublish = Callable[[int], Awaitable[None]]
type BeforeExit = Callable[[], Awaitable[None]]


class HelperTimeout(Exception):
    """The operation deadline expired; the child has been terminated."""


class HelperOutput(Exception):
    """The helper wrote more than its bounded output."""


class HelperFailed(Exception):
    """The helper could not be started or did not report a usable exit."""


class ExitUnconfirmed(Exception):
    """The transport closed, but the helper's process exit was not observed."""


def base_environment() -> dict[str, str]:
    """The Windows runtime the helpers need; never host credentials or proxies."""
    wanted = {name.upper() for name in BASE_ENV}
    return {name: value for name, value in os.environ.items() if name.upper() in wanted}


def _remaining(deadline: float) -> float:
    return deadline - asyncio.get_running_loop().time()


async def run_helper(
    argv: list[str],
    *,
    cwd: object,
    env: dict[str, str],
    deadline: float,
    max_output: int = _DEFAULT_MAX_OUTPUT,
    exit_seconds: float = _DEFAULT_EXIT_SECONDS,
    before_publish: BeforePublish | None = None,
    before_exit: BeforeExit | None = None,
) -> tuple[int, bytes]:
    """Run one bounded child and return its exit status and captured stdout.

    The caller owns admission; this function owns the child from spawn through
    confirmed exit.  On cancellation it still terminates and confirms the child
    before re-raising, so a permit is never released beside a live helper.
    """
    if _remaining(deadline) <= 0:
        raise HelperTimeout("the helper deadline expired before it started")
    loop = asyncio.get_running_loop()
    reply = _Reply(loop, max_output)
    transport: asyncio.SubprocessTransport | None = None
    try:
        try:
            transport, _ = await loop.subprocess_exec(
                lambda: reply,
                *argv,
                cwd=str(cwd),
                env=dict(env),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except (OSError, ValueError) as exc:
            raise HelperFailed("the helper could not be started") from exc
        process = transport.get_extra_info("subprocess")
        if before_publish is not None and isinstance(process, subprocess.Popen):
            # Test seam only: a publication barrier can outlive the deadline.
            await before_publish(process.pid)
        if _remaining(deadline) <= 0:
            raise HelperTimeout("the helper deadline expired during startup")
        try:
            async with asyncio.timeout(max(0.0, _remaining(deadline))):
                await asyncio.shield(reply.ready)
        except TimeoutError as exc:
            raise HelperTimeout("the helper did not finish before its deadline") from exc
        if reply.overflow:
            raise HelperOutput("the helper output exceeded its limit")
        if _remaining(deadline) <= 0:
            raise HelperTimeout("the helper deadline expired before its result was accepted")
        status = transport.get_returncode()
        if status is None:
            raise HelperFailed("the helper exit was not observed")
        return status, bytes(reply.output)
    finally:
        await _settle(transport, reply, exit_seconds, before_exit)


async def _settle(
    transport: asyncio.SubprocessTransport | None,
    reply: _Reply,
    exit_seconds: float,
    before_exit: BeforeExit | None,
) -> None:
    if transport is None:
        return
    process = transport.get_extra_info("subprocess")
    if isinstance(process, subprocess.Popen) and process.poll() is None:
        with contextlib.suppress(OSError):
            process.kill()
    if not transport.is_closing():
        transport.close()
    if before_exit is not None:
        # Test seam: observe cancellation while the native exit is pending.
        await before_exit()
    if reply.closed.done():
        return
    waiter = asyncio.ensure_future(_wait_closed(reply, exit_seconds))
    try:
        await asyncio.shield(waiter)
    except asyncio.CancelledError:
        # A cancelled owner must still confirm (or report) the native exit.
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(waiter)
        raise


async def _wait_closed(reply: _Reply, exit_seconds: float) -> None:
    try:
        await asyncio.wait_for(asyncio.shield(reply.closed), exit_seconds)
    except TimeoutError as exc:
        raise ExitUnconfirmed("helper exit was not confirmed") from exc


class _Reply(asyncio.SubprocessProtocol):
    """Bound the helper's output and close its pipes on every exit path."""

    def __init__(self, loop: asyncio.AbstractEventLoop, limit: int = _DEFAULT_MAX_OUTPUT) -> None:
        self.output = bytearray()
        self.overflow = False
        self.ready: asyncio.Future[None] = loop.create_future()
        self.closed: asyncio.Future[None] = loop.create_future()
        self._limit = limit
        self._lost = False
        self._exited = False

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if self.overflow:
            return
        if len(self.output) + len(data) > self._limit:
            self.overflow = True
            self.ready.set_result(None)
        else:
            self.output.extend(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if exc is not None:
            self.overflow = True
        self._lost = True
        self._check_ready()

    def process_exited(self) -> None:
        self._exited = True
        self._check_ready()

    def connection_lost(self, exc: Exception | None) -> None:
        if exc is not None:
            self.overflow = True
        self._lost = True
        self._check_ready()
        self.closed.set_result(None)

    def _check_ready(self) -> None:
        # The exit code is trustworthy only after both the pipe EOF and the
        # process exit notification, whatever their order.
        if self._lost and self._exited and not self.ready.done():
            self.ready.set_result(None)
