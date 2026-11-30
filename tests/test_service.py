"""I-series and E02: deterministic lifecycle, admission and cleanup evidence."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import psutil
import pytest

from conftest import process_alive, wait_dead, wait_until
from python_repl_mcp._winjob import Job, JobError
from python_repl_mcp.config import Config, Hooks
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    FileError,
    SessionBusy,
    SessionDirectoryUnavailable,
    ShuttingDown,
    StaleWorker,
    StartupFailed,
)
from python_repl_mcp.kernel import Kernel
from python_repl_mcp.opencode import ExitUnconfirmed, OpenCode
from python_repl_mcp.protocol import MAX_FRAME_BYTES
from python_repl_mcp.service import ReplService, SlotState

pytestmark = pytest.mark.anyio


def hold_cell(ready: Path, release: Path, first: str, second: str) -> str:
    return (
        "import os, time\n"
        f"open({str(ready)!r}, 'w').write('1')\n"
        f"shared.append({first!r})\n"
        f"while not os.path.exists({str(release)!r}):\n"
        "    time.sleep(0.01)\n"
        f"shared.append({second!r})\n"
    )


async def start_service(workdir: Path, **kwargs: object) -> ReplService:
    return ReplService(Config(workdir=workdir, **kwargs))  # type: ignore[arg-type]


def process_in_job(pid: int, job: Job) -> bool:
    """What the OS reports, not what the server believes about its tree."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x0400, False, pid)
    assert handle, f"OpenProcess failed: {ctypes.get_last_error()}"
    try:
        member = wintypes.BOOL()
        assert kernel32.IsProcessInJob(handle, job._handle, ctypes.byref(member)), ctypes.get_last_error()
        return bool(member.value)
    finally:
        kernel32.CloseHandle(handle)


async def test_the_executing_worker_is_a_job_member(workdir: Path) -> None:
    async def after_spawn(kernel: Kernel) -> None:
        """Give a venv redirector time to fork, so the race is actually exercised."""
        launcher = psutil.Process(kernel.pid)
        if Path(launcher.exe()) != Path(sys._base_executable):
            await wait_until(lambda: bool(launcher.children()), timeout_seconds=5, message="the redirector to fork")

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    try:
        result = await service.execute("a", "import os" + chr(10) + "os.getpid()", 10)
        assert result.ok and result.result is not None
        job = service._slots["a"].kernel._job
        assert job is not None
        assert process_in_job(int(result.result), job), "stop cannot kill a worker outside its job"
    finally:
        await service.close()


async def test_stop_during_file_read_cannot_start_a_worker(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = workdir / "script.py"
    script.write_text("from pathlib import Path" + chr(10) + "Path('ran').touch()" + chr(10), encoding="utf-8")
    ran = workdir / "ran"
    reading, resume = asyncio.Event(), asyncio.Event()
    service = await start_service(workdir)
    original = service._read_script

    async def slow_read(file_path: str, directory: Path) -> tuple[Path, str]:
        reading.set()
        await resume.wait()
        return await original(file_path, directory)

    monkeypatch.setattr(service, "_read_script", slow_read)
    pending = None
    try:
        assert (await service.execute("a", "1", 10)).ok
        pending = asyncio.create_task(service.run_file("a", "script.py", [], 10))
        await asyncio.wait_for(reading.wait(), 10)
        await service.stop("a")
        resume.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(pending, 10)
        assert not ran.exists(), "a stopped chat must not run a file it read before the stop"
        assert service.session_count == 0
    finally:
        resume.set()
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending
        await service.close()


def script_with_marker(workdir: Path, name: str, marker: str, sentinel: str) -> Path:
    """A real script whose observable effects are one marker file and one namespace name."""
    path = workdir / name
    path.write_text(
        "from pathlib import Path\n"
        f"Path({str(workdir / marker)!r}).write_text('ran', encoding='utf-8')\n"
        f"{sentinel} = 'ran'\n",
        encoding="utf-8",
    )
    return path


class ReadGate:
    """Hold named preflight reads and own the test's async tasks."""

    def __init__(self, service: ReplService, monkeypatch: pytest.MonkeyPatch) -> None:
        self._original = service._read_script
        self._holds: dict[str, tuple[asyncio.Event, asyncio.Event]] = {}
        self.tasks: list[asyncio.Task[Any]] = []
        monkeypatch.setattr(service, "_read_script", self._read)

    async def _read(self, file_path: str, workdir: Path) -> tuple[Path, str]:
        hold = self._holds.get(Path(file_path).name)
        if hold is not None:
            started, release = hold
            started.set()
            await asyncio.wait_for(release.wait(), 30)
        return await self._original(file_path, workdir)

    def hold(self, *names: str) -> None:
        for name in names:
            self._holds[name] = (asyncio.Event(), asyncio.Event())

    async def wait(self, name: str) -> None:
        await asyncio.wait_for(self._holds[name][0].wait(), 10)

    def release(self, name: str) -> None:
        self._holds[name][1].set()

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async def finish(self, service: ReplService) -> None:
        for _, release in self._holds.values():
            release.set()
        for task in self.tasks:
            if task.done():
                if not task.cancelled():
                    task.exception()
                continue
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        await service.close()


@pytest.mark.parametrize("replacement", ["stop", "reset", "execute"])
async def test_pooled_cold_file_lookup_cannot_dispatch_to_a_different_worker(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    directory_a, directory_b = workdir / "a", workdir / "b"
    for directory in (directory_a, directory_b):
        directory.mkdir()
    script_with_marker(directory_a, "script.py", "old-ran", "old_value")
    entered, release = asyncio.Event(), asyncio.Event()
    first = True

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        nonlocal first
        if first:
            first = False
            entered.set()
            await release.wait()
            return directory_a
        return directory_b

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(workdir, opencode=OpenCode("http://127.0.0.1:1", None))
    gate = ReadGate(service, monkeypatch)
    try:
        pending = gate.spawn(service.run_file("a", "script.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        if replacement == "stop":
            await asyncio.wait_for(service.stop("a"), 10)
        elif replacement == "reset":
            await asyncio.wait_for(service.reset("a"), 20)
        else:
            assert (await service.execute("a", "new_value = 42", 10)).ok
        release.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(pending, 10)
        assert not (directory_a / "old-ran").exists()
        if replacement == "stop":
            assert service.session_count == 0
        else:
            reply = await service.execute("a", "import os\n(os.getcwd(), 'old_value' in globals())", 10)
            assert reply.ok and reply.result is not None
            assert ast.literal_eval(reply.result) == (str(directory_b), False)
            if replacement == "execute":
                assert (await service.execute("a", "new_value", 10)).result == "42"
    finally:
        release.set()
        await gate.finish(service)


async def test_pooled_stop_during_first_cell_lookup_never_starts_its_worker(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        entered.set()
        await release.wait()
        return workdir

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(workdir, opencode=OpenCode("http://127.0.0.1:1", None))
    gate = ReadGate(service, monkeypatch)
    try:
        call = gate.spawn(service.execute("a", "from pathlib import Path\nPath('late').touch()", 10))
        await asyncio.wait_for(entered.wait(), 10)
        await asyncio.wait_for(service.stop("a"), 10)
        release.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(call, 10)
        assert service.session_count == 0 and not (workdir / "late").exists()
    finally:
        release.set()
        await gate.finish(service)


@pytest.mark.parametrize("fully_retired", [False, True], ids=["closing", "removed"])
async def test_pooled_old_file_does_not_rebind_after_worker_in_new_directory_dies(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, fully_retired: bool
) -> None:
    a, b = workdir / "a", workdir / "b"
    a.mkdir()
    b.mkdir()
    script_with_marker(a, "held.py", "old-ran", "old_value")
    current = a
    closing, allow_close, joining = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        return current

    async def hold_close(_kernel: Kernel) -> None:
        closing.set()
        await allow_close.wait()

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(
        workdir,
        opencode=OpenCode("http://127.0.0.1:1", None),
        hooks=Hooks(before_confirm_exit=hold_close),
    )
    retire = service._retire

    async def observe_retirement(slot: Any) -> None:
        joining.set()
        await retire(slot)

    monkeypatch.setattr(service, "_retire", observe_retirement)
    gate = ReadGate(service, monkeypatch)
    try:
        gate.hold("held.py")
        old = gate.spawn(service.run_file("chat", "held.py", [], 10))
        await gate.wait("held.py")
        current = b
        result = await service.execute("chat", "import os\nos.getpid()", 10)
        assert result.ok and result.result is not None
        psutil.Process(int(result.result)).kill()
        await asyncio.wait_for(closing.wait(), 10)
        if fully_retired:
            allow_close.set()
            await wait_until(lambda: service.session_count == 0, message="worker slot removed")
        gate.release("held.py")
        joined = gate.spawn(joining.wait())
        done, _ = await asyncio.wait({joined, old}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        assert done, "the old request did not advance"
        allow_close.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(old, 10)
        assert not (a / "old-ran").exists()
        new = await service.execute("chat", "import os\nos.getcwd()", 10)
        assert new.ok and new.result is not None and ast.literal_eval(new.result) == str(b)
    finally:
        allow_close.set()
        await gate.finish(service)


@pytest.mark.parametrize("operation", ["execute", "reset"])
async def test_pooled_invalid_cli_reply_rejects_without_retaining_capacity(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    async def reply(_host: OpenCode, chat: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        if chat == "bad":
            return b"[" * 30_000 + b"]" * 30_000
        return json.dumps({"data": {"id": chat, "location": {"directory": str(workdir)}}}).encode()

    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic-test-credential")
    monkeypatch.setattr(OpenCode, "_session_reply", reply)
    service = await start_service(
        workdir, opencode=OpenCode("http://127.0.0.1:1", workdir / "opencode.exe"), max_sessions=1
    )
    try:
        with pytest.raises(SessionDirectoryUnavailable):
            if operation == "reset":
                await service.reset("bad")
            else:
                await service.execute("bad", "1", 10)
        assert service.session_count == 0
        assert (await service.execute("right", "42", 10)).result == "42"
    finally:
        await service.close()


@pytest.mark.skipif(os.name != "nt", reason="drive-relative paths are a Windows form")
async def test_pooled_drive_relative_file_is_rejected_before_any_execution(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatcher, chat = workdir / "dispatcher", workdir / "chat"
    for directory in (dispatcher, chat):
        directory.mkdir()
    script_with_marker(dispatcher, "probe.py", "dispatcher-ran", "where")
    script_with_marker(chat, "probe.py", "chat-ran", "where")

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        return chat

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(dispatcher, opencode=OpenCode("http://127.0.0.1:1", None))
    try:
        with pytest.raises(FileError):
            await service.run_file("a", "C:probe.py", [], 10)
        assert service.session_count == 0
        assert not (dispatcher / "dispatcher-ran").exists() and not (chat / "chat-ran").exists()
        assert (await service.run_file("a", "probe.py", [], 10)).ok
        assert (chat / "chat-ran").exists() and not (dispatcher / "dispatcher-ran").exists()
        assert (await service.run_file("a", str(chat / "probe.py"), [], 10)).ok
        assert not (dispatcher / "dispatcher-ran").exists()
    finally:
        await service.close()


async def test_pooled_cancelled_caller_leaves_the_lookup_owned(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = workdir / "chat"
    directory.mkdir()
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        entered.set()
        await release.wait()
        finished.set()
        return directory

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(workdir, opencode=OpenCode("http://127.0.0.1:1", None))
    try:
        caller = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 10)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert not finished.is_set(), "the owned lookup was cancelled with its caller"
        assert service.session_count == 0
        release.set()
        await asyncio.wait_for(finished.wait(), 10)
        assert (await service.execute("a", "42", 10)).result == "42"
    finally:
        release.set()
        await service.close()


async def test_pooled_unconfirmed_helper_exit_blocks_later_lookups(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        nonlocal calls
        calls += 1
        raise ExitUnconfirmed("synthetic unconfirmed exit")

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(workdir, opencode=OpenCode("http://127.0.0.1:1", None))
    try:
        with pytest.raises(SessionDirectoryUnavailable):
            await service.execute("a", "1", 10)
        assert calls == 1 and service.session_count == 0
        with pytest.raises(SessionDirectoryUnavailable):
            await service.execute("b", "1", 10)
        assert calls == 1, "another lookup started after an unconfirmed helper exit"
        with pytest.raises(SessionDirectoryUnavailable):
            await service.reset("a")
        assert service.session_count == 0
        await service.stop("a")
    finally:
        await service.close()


async def test_pooled_blocked_lookups_still_keep_a_warm_chat_alive(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def resolve(_host: OpenCode, chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        if chat == "cold":
            raise ExitUnconfirmed("synthetic unconfirmed exit")
        return workdir

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(workdir, opencode=OpenCode("http://127.0.0.1:1", None))
    try:
        warm = await service.execute("warm", "import os\nvalue = 41\nos.getpid()", 10)
        assert warm.ok and warm.result is not None
        pid = int(warm.result)
        with pytest.raises(SessionDirectoryUnavailable):
            await service.execute("cold", "1", 10)
        with pytest.raises(SessionDirectoryUnavailable):
            await service.reset("warm")
        assert service.session_count == 1
        kept = await service.execute("warm", "(os.getpid(), value + 1)", 10)
        assert kept.ok and kept.result == f"({pid}, 42)"
        await service.stop("warm")
        assert service.session_count == 0
    finally:
        await service.close()


async def test_pooled_shutdown_joins_an_owned_lookup(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def resolve(_host: OpenCode, _chat: str, _dispatcher: Path, **_kwargs: object) -> Path:
        entered.set()
        await release.wait()
        return workdir

    monkeypatch.setattr(OpenCode, "workdir", resolve)
    service = await start_service(workdir, opencode=OpenCode("http://127.0.0.1:1", None))
    caller = asyncio.create_task(service.execute("a", "1", 10))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        closing = asyncio.create_task(service.close())
        await asyncio.sleep(0.05)
        assert not closing.done(), "shutdown ignored the owned lookup"
        release.set()
        await asyncio.wait_for(closing, 10)
    finally:
        release.set()
        if not caller.done():
            caller.cancel()
        with contextlib.suppress(BaseException):
            await caller


def pause_lifecycle_body(
    service: ReplService,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    order: list[str] | None = None,
) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause the real ``_do_reset``/``_do_stop`` body so acceptance is visible without transitions."""
    entered, gate = asyncio.Event(), asyncio.Event()
    original = getattr(service, name)

    async def wrapper(slot: Any) -> None:
        if order is not None:
            order.append("body")
        entered.set()
        await gate.wait()
        await original(slot)

    monkeypatch.setattr(service, name, wrapper)
    return entered, gate


def park_file_read(
    monkeypatch: pytest.MonkeyPatch, service: ReplService, order: list[str]
) -> tuple[asyncio.Event, asyncio.Event]:
    """Park the first file read on an asyncio gate; later reads stay real."""
    real = service._read_script
    parked, release = asyncio.Event(), asyncio.Event()
    armed = True

    async def read(file_path: str, workdir: Path) -> tuple[Path, str]:
        nonlocal armed
        if not armed:
            return await real(file_path, workdir)
        armed = False
        parked.set()
        await release.wait()
        order.append("read")
        return await real(file_path, workdir)

    monkeypatch.setattr(service, "_read_script", read)
    return parked, release


@dataclass(frozen=True)
class CutoffCase:
    label: str
    operation: str = "reset"
    warm: bool = False
    warm_while_reading: bool = False
    partner: bool = False


CUTOFF_CASES = [
    CutoffCase("warm reset with a concurrent B read", operation="reset", warm=True, partner=True),
    CutoffCase("cold reset"),
    CutoffCase("cold stop", operation="stop"),
    CutoffCase("independently warmed stop", operation="stop", warm_while_reading=True),
    CutoffCase("independently warmed reset", warm_while_reading=True),
]


@pytest.mark.parametrize("case", CUTOFF_CASES, ids=lambda case: case.label)
async def test_accepted_lifecycle_cuts_off_a_held_file_read(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, case: CutoffCase
) -> None:
    script_with_marker(workdir, "held.py", "held.marker", "held_ran")
    later = script_with_marker(workdir, "later.py", "later.marker", "later_ran")
    script_with_marker(workdir, "partner.py", "partner.marker", "partner_ran")
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    gate = ReadGate(service, monkeypatch)
    gate.hold("held.py")
    if case.partner:
        gate.hold("partner.py")
    try:
        if case.warm or case.partner:
            await service.execute("a", "import os" + chr(10) + "shared = []", 10)
        if case.partner:
            await service.execute("b", "import os" + chr(10) + "kept = 'b'", 10)
            b_pid = int((await service.execute("b", "os.getpid()", 10)).result or 0)
        initial = len(spawned)

        held = gate.spawn(service.run_file("a", "held.py", [], 10))
        await gate.wait("held.py")
        if case.partner:
            partner = gate.spawn(service.run_file("b", "partner.py", [], 10))
            await gate.wait("partner.py")

        worker_pid = None
        if case.warm:
            worker_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        if case.warm_while_reading:
            assert (await service.execute("a", "import os" + chr(10) + "independent = 'warm'", 10)).ok
            worker_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)

        operation = service.reset("a") if case.operation == "reset" else service.stop("a")
        await asyncio.wait_for(operation, 20)
        assert not held.done(), "the lifecycle must not wait for a blocked preflight read"
        expected = initial + int(case.warm_while_reading) + int(case.operation == "reset")
        assert len(spawned) == expected, "only the accepted lifecycle may change the worker set"
        if case.operation == "reset":
            assert service._slots["a"].state is SlotState.READY
            assert service._slots["a"].kernel.is_ready
        else:
            assert "a" not in service._slots
        if worker_pid is not None:
            await wait_dead(worker_pid)

        if case.partner:
            gate.release("partner.py")
            kept = await asyncio.wait_for(partner, 20)
            assert kept.ok and str(kept.file).endswith("partner.py")
            assert (workdir / "partner.marker").exists()
            assert int((await service.execute("b", "os.getpid()", 10)).result or 0) == b_pid
            assert (await service.execute("b", "kept", 10)).result == "'b'"

        gate.release("held.py")
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(held, 20)
        assert not (workdir / "held.marker").exists(), "a cut-off read must not run its script"
        assert len(spawned) == expected, "a rejected read must not create a worker"
        assert service.session_count == int(case.operation == "reset") + int(case.partner)

        outcome = await service.run_file("a", later.name, [], 10)
        assert outcome.ok and (workdir / "later.marker").exists()
        if case.operation == "stop":
            assert len(spawned) == expected + 1
        check = await service.execute("a", "('held_ran' in dir(), 'later_ran' in dir())", 10)
        assert ast.literal_eval(str(check.result)) == (False, True)
        assert not service._preflights, "a completed read must not leave a preflight marker"
    finally:
        await gate.finish(service)


@pytest.mark.parametrize("body_name", ["_do_reset", "_do_stop"])
async def test_acceptance_is_visible_before_the_lifecycle_task_starts(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, body_name: str
) -> None:
    script_with_marker(workdir, "held.py", "held.marker", "held_ran")
    later = script_with_marker(workdir, "later.py", "later.marker", "later_ran")
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    gate = ReadGate(service, monkeypatch)
    order: list[str] = []
    entered, body = pause_lifecycle_body(service, monkeypatch, body_name, order=order)
    parked, release = park_file_read(monkeypatch, service, order)
    try:
        await service.execute("a", "import os" + chr(10) + "shared = []", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        held = gate.spawn(service.run_file("a", "held.py", [], 10))
        await asyncio.wait_for(parked.wait(), 10)

        slot = service._slots["a"]
        generation, kernel = slot.generation, slot.kernel
        # The caller task is scheduled first; the already-parked read is released
        # second, so the caller's synchronous admission runs before it resumes.
        lifecycle = gate.spawn(service.reset("a") if body_name == "_do_reset" else service.stop("a"))
        release.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(held, 20)
        assert order == ["read", "body"], "the read must resume before the scheduled lifecycle task starts"
        assert entered.is_set()
        assert slot.generation == generation and slot.kernel is kernel, "the lifecycle task must not have run its work"
        assert not lifecycle.done()
        assert not (workdir / "held.marker").exists()
        assert len(spawned) == 1, "the rejected read must not add a worker"

        body.set()
        await asyncio.wait_for(lifecycle, 20)
        await wait_dead(old_pid)
        if body_name == "_do_reset":
            assert slot.state is SlotState.READY and slot.kernel is not kernel
            assert len(spawned) == 2
        else:
            assert service.session_count == 0
            assert len(spawned) == 1
        assert not service._preflights, "acceptance cleanup must not leave a preflight marker"

        outcome = await service.run_file("a", later.name, [], 10)
        assert outcome.ok and (workdir / "later.marker").exists()
        check = await service.execute("a", "('held_ran' in dir(), 'later_ran' in dir())", 10)
        assert ast.literal_eval(str(check.result)) == (False, True)
    finally:
        body.set()
        release.set()
        await gate.finish(service)


@pytest.mark.parametrize("mode", ["capacity", "busy"])
async def test_rejected_lifecycle_call_does_not_invalidate_a_pending_read(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    script_with_marker(workdir, "survivor.py", "survivor.marker", "survivor_ran")
    service = await start_service(workdir, max_sessions=1 if mode == "capacity" else 16)
    gate = ReadGate(service, monkeypatch)
    gate.hold("survivor.py")
    entered: asyncio.Event | None = None
    body: asyncio.Event | None = None
    if mode == "busy":
        entered, body = pause_lifecycle_body(service, monkeypatch, "_do_reset")
    try:
        if mode == "capacity":
            await service.execute("b", "kept = 'b'", 10)
            reading = gate.spawn(service.run_file("a", "survivor.py", [], 10))
            await gate.wait("survivor.py")
            with pytest.raises(CapacityExceeded):
                await service.reset("a")
            await service.stop("b")
        else:
            assert entered is not None and body is not None
            await service.execute("a", "import os", 10)
            accepted = gate.spawn(service.reset("a"))
            await asyncio.wait_for(entered.wait(), 10)
            reading = gate.spawn(service.run_file("a", "survivor.py", [], 10))
            await gate.wait("survivor.py")
            with pytest.raises(SessionBusy):
                await service.reset("a")
            body.set()
            await asyncio.wait_for(accepted, 20)

        gate.release("survivor.py")
        outcome = await asyncio.wait_for(reading, 20)
        assert outcome.ok, "a rejected lifecycle call must leave the pending read valid"
        assert (workdir / "survivor.marker").exists()
        assert service.session_count == 1
    finally:
        if body is not None:
            body.set()
        await gate.finish(service)


async def test_read_admitted_during_a_busy_stop_stays_stale(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script_with_marker(workdir, "held.py", "held.marker", "held_ran")
    later = script_with_marker(workdir, "later.py", "later.marker", "later_ran")
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    gate = ReadGate(service, monkeypatch)
    gate.hold("held.py")
    entered, body = pause_lifecycle_body(service, monkeypatch, "_do_stop")
    try:
        await service.execute("a", "import os", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        stop_task = gate.spawn(service.stop("a"))
        await asyncio.wait_for(entered.wait(), 10)

        held = gate.spawn(service.run_file("a", "held.py", [], 10))
        await gate.wait("held.py")
        with pytest.raises(SessionBusy):
            await service.stop("a")

        body.set()
        await asyncio.wait_for(stop_task, 20)
        await wait_dead(old_pid)
        gate.release("held.py")
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(held, 20)
        assert not (workdir / "held.marker").exists()
        assert service.session_count == 0
        assert len(spawned) == 1, "a read from a stopped generation must not start a worker"

        outcome = await service.run_file("a", later.name, [], 10)
        assert outcome.ok and (workdir / "later.marker").exists()
        assert len(spawned) == 2
    finally:
        body.set()
        await gate.finish(service)


async def test_missing_file_while_busy_reports_file_error(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = await start_service(workdir)
    gate = ReadGate(service, monkeypatch)
    entered, body = pause_lifecycle_body(service, monkeypatch, "_do_reset")
    try:
        await service.execute("a", "1", 10)
        accepted = gate.spawn(service.reset("a"))
        await asyncio.wait_for(entered.wait(), 10)

        with pytest.raises(FileError):
            await service.run_file("a", "missing.py", [], 10)
        assert not service._preflights, "a file error must not leave a preflight marker"
        assert service.session_count == 1
        assert not accepted.done()

        body.set()
        await asyncio.wait_for(accepted, 20)
        assert service._slots["a"].state is SlotState.READY
        assert (await service.execute("a", "1 + 1", 10)).result == "2"
        later = script_with_marker(workdir, "later.py", "later.marker", "later_ran")
        outcome = await service.run_file("a", later.name, [], 10)
        assert outcome.ok and (workdir / "later.marker").exists()
    finally:
        body.set()
        await gate.finish(service)


async def test_cancelled_sibling_and_stale_waiter_do_not_invalidate_a_new_reader(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_with_marker(workdir, "old.py", "old.marker", "old_ran")
    script_with_marker(workdir, "cancel.py", "cancel.marker", "cancel_ran")
    script_with_marker(workdir, "new.py", "new.marker", "new_ran")
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    gate = ReadGate(service, monkeypatch)
    gate.hold("old.py", "cancel.py", "new.py")
    try:
        await service.execute("a", "import os" + chr(10) + "shared = []", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        old = gate.spawn(service.run_file("a", "old.py", [], 10))
        await gate.wait("old.py")

        await asyncio.wait_for(service.reset("a"), 20)
        await wait_dead(old_pid)
        cancelled = gate.spawn(service.run_file("a", "cancel.py", [], 10))
        survivor = gate.spawn(service.run_file("a", "new.py", [], 10))
        await gate.wait("cancel.py")
        await gate.wait("new.py")

        cancelled.cancel()
        gate.release("cancel.py")
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not (workdir / "cancel.marker").exists()

        gate.release("old.py")
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(old, 20)
        assert not (workdir / "old.marker").exists()

        gate.release("new.py")
        kept = await asyncio.wait_for(survivor, 20)
        assert kept.ok, "a sibling's cancellation and an old failure must not invalidate a new reader"
        assert (workdir / "new.marker").exists()
        assert service.session_count == 1
        assert len(spawned) == 2
    finally:
        await gate.finish(service)


async def test_invalid_utf8_cold_read_across_cold_stop_reports_file_error(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (workdir / "bad.py").write_bytes(b"\xff\xfe\x00")
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    gate = ReadGate(service, monkeypatch)
    gate.hold("bad.py")
    try:
        reading = gate.spawn(service.run_file("a", "bad.py", [], 10))
        await gate.wait("bad.py")
        assert service.session_count == 0

        await service.stop("a")
        gate.release("bad.py")
        with pytest.raises(FileError):
            await asyncio.wait_for(reading, 20)
        assert service.session_count == 0, "an invalid cold file must not start a worker"
        assert not spawned
        assert not service._preflights, "a file error must not leave a preflight marker"
    finally:
        await gate.finish(service)


async def test_cancelled_last_reader_removes_its_preflight_record(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_with_marker(workdir, "held.py", "held.marker", "held_ran")
    service = await start_service(workdir)
    gate = ReadGate(service, monkeypatch)
    gate.hold("held.py")
    try:
        reading = gate.spawn(service.run_file("a", "held.py", [], 10))
        await gate.wait("held.py")
        assert service._preflights, "the pending read must be registered"

        reading.cancel()
        gate.release("held.py")
        with pytest.raises(asyncio.CancelledError):
            await reading
        assert not service._preflights, "a cancelled last reader must not leave a marker"
        assert service.session_count == 0, "cancelling a cold read must not start a worker"
        assert not (workdir / "held.marker").exists()
    finally:
        await gate.finish(service)


async def test_idle_death_releases_the_slot_and_its_spool(workdir: Path) -> None:
    flag = workdir / "die"
    code = (
        "import os, threading, time"
        + chr(10)
        + "from pathlib import Path"
        + chr(10)
        + f"flag = Path({str(flag)!r})"
        + chr(10)
        + "def die():"
        + chr(10)
        + "    while not flag.exists():"
        + chr(10)
        + "        time.sleep(0.02)"
        + chr(10)
        + "    os._exit(0)"
        + chr(10)
        + "threading.Thread(target=die, daemon=True).start()"
        + chr(10)
        + "1"
    )
    service = await start_service(workdir, max_sessions=1)
    try:
        assert (await service.execute("a", code, 10)).ok
        spool = service._slots["a"].kernel._tempdir
        assert spool is not None
        flag.touch()
        await wait_until(lambda: service.session_count == 0, message="an idle death to release its slot")
        assert not spool.exists(), "the abandoned spool must be removed"
        assert (await service.execute("b", "42", 10)).result == "42"
    finally:
        await service.close()


async def test_i01_reset_is_service_owned_and_waits_for_ready(workdir: Path) -> None:
    ready, release = workdir / "hold.ready", workdir / "hold.release"
    queued, proceed = asyncio.Event(), asyncio.Event()
    gate, gate_reached = asyncio.Event(), asyncio.Event()
    block = {"on": False}

    async def execution_waiting(_session_id: str) -> None:
        queued.set()
        await proceed.wait()

    async def after_spawn(_kernel: object) -> None:
        if block["on"]:
            gate_reached.set()
            await gate.wait()

    service = await start_service(
        workdir,
        hooks=Hooks(execution_waiting=execution_waiting, after_spawn=after_spawn),
    )
    a1 = a2 = reset = None
    try:
        await service.execute("a", "import os\nshared = []", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        a1 = asyncio.create_task(service.execute("a", hold_cell(ready, release, "a1-first", "a1-second"), 30))
        await wait_until(ready.exists, message="A1 to reach the held cell")
        a2 = asyncio.create_task(service.execute("a", "shared.append('a2')", 10))
        await asyncio.wait_for(queued.wait(), 10)
        assert not a2.done(), "A2 must be waiting on the real slot handle"

        assert (await service.execute("b", "1 + 1", 10)).result == "2"

        block["on"] = True
        reset = asyncio.create_task(service.reset("a"))
        await asyncio.wait_for(gate_reached.wait(), 10)
        assert not reset.done(), "reset must not acknowledge before the replacement is ready"
        with pytest.raises(SessionBusy):
            await service.execute("a", "1", 10)

        release.write_text("1", encoding="utf-8")
        proceed.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(a2, 20)
        settled = await asyncio.wait_for(a1, 20)
        assert settled.error_code == "Stopped"
        assert not reset.done()

        gate.set()
        await asyncio.wait_for(reset, 20)
        slot = service._slots["a"]
        assert slot.state is SlotState.READY
        assert slot.kernel.is_ready
        await wait_dead(old_pid)
        fresh = await service.execute("a", "import os\nos.getpid()", 10)
        assert fresh.fresh_kernel is True
        assert int(fresh.result or 0) != old_pid
        assert service.session_count == 2
    finally:
        proceed.set()
        gate.set()
        for task in (a1, a2, reset):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await service.close()


async def test_i01_cancelled_reset_caller_does_not_cancel_the_operation(workdir: Path) -> None:
    ready, release = workdir / "hold.ready", workdir / "hold.release"
    gate, gate_reached = asyncio.Event(), asyncio.Event()
    block = {"on": False}

    async def after_spawn(_kernel: object) -> None:
        if block["on"]:
            gate_reached.set()
            await gate.wait()

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    try:
        await service.execute("a", "import os\nshared = []", 10)
        held = asyncio.create_task(service.execute("a", hold_cell(ready, release, "first", "second"), 30))
        await wait_until(ready.exists, message="held cell")
        block["on"] = True
        reset = asyncio.create_task(service.reset("a"))
        await asyncio.wait_for(gate_reached.wait(), 10)
        reset.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reset
        release.write_text("1", encoding="utf-8")
        with contextlib.suppress(BaseException):
            await held
        gate.set()
        await wait_until(lambda: service._slots["a"].state is SlotState.READY, message="reset to finish")
        assert (await service.execute("a", "1", 10)).fresh_kernel is True
    finally:
        gate.set()
        await service.close()


async def test_i01_replacement_failure_releases_confirmed_slot_and_is_retryable(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await start_service(workdir)
    original = Job.assign
    calls = {"count": 0}
    refused_pids: list[int] = []

    def refuse_once(job: Job, pid: int) -> None:
        if calls["count"] == 0:
            calls["count"] += 1
            refused_pids.append(pid)
            raise JobError(5, "assignment refused")
        original(job, pid)

    try:
        await service.execute("a", "import os\nkept = 'a'", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        await service.execute("b", "kept = 'b'", 10)
        monkeypatch.setattr(Job, "assign", refuse_once)
        with pytest.raises(StartupFailed):
            await service.reset("a")
        # The refused replacement rolled back and confirmed its exit, so it no
        # longer owns capacity; another chat keeps its slot and a retry works.
        assert service.session_count == 1
        assert "a" not in service._slots
        await wait_dead(old_pid)
        await wait_dead(refused_pids[0])

        await service.reset("a")
        assert service._slots["a"].state is SlotState.READY
        assert (await service.execute("b", "kept", 10)).result == "'b'"
    finally:
        monkeypatch.setattr(Job, "assign", original)
        await service.close()


async def test_i02_shutdown_joins_unpublished_spawn(workdir: Path) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    launcher_pids: list[int | None] = []

    async def before_publish(_kernel: object, transport: asyncio.SubprocessTransport) -> None:
        process = transport.get_extra_info("subprocess")
        launcher_pids.append(process.pid if process is not None else None)
        entered.set()
        await gate.wait()

    service = await start_service(workdir, hooks=Hooks(before_transport_publish=before_publish))
    execute_task = None
    close_task = None
    try:
        execute_task = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 20)
        slot = next(iter(service._slots.values()))
        launcher_pid = launcher_pids[0]
        assert launcher_pid is not None
        assert slot.kernel._transport is None, "the transport must still be unpublished"
        assert slot.kernel._popen is None

        observed: dict[str, bool] = {}

        def _at_return(_task: asyncio.Task[None]) -> None:
            observed["closed"] = slot.kernel.is_closed
            observed["transport"] = slot.kernel._transport is None
            observed["launcher_dead"] = not process_alive(launcher_pid)

        close_task = asyncio.create_task(service.close())
        close_task.add_done_callback(_at_return)
        await asyncio.sleep(0.05)
        assert service.closed
        assert not close_task.done(), "lifespan returned before the unpublished spawn joined"
        assert not slot.kernel.is_ready, "no start-gate byte may be written after cutoff"

        gate.set()
        await asyncio.wait_for(close_task, 20)
        await asyncio.sleep(0)
        assert observed == {"closed": True, "transport": True, "launcher_dead": True}
        assert slot.kernel.is_closed
        await wait_dead(launcher_pid)
        with pytest.raises(ShuttingDown):
            await service.execute("a", "1", 10)
        with pytest.raises(StartupFailed):
            await execute_task
    finally:
        gate.set()
        if close_task is None:
            await service.close()
        if execute_task is not None and not execute_task.done():
            execute_task.cancel()
            with contextlib.suppress(BaseException):
                await execute_task


async def test_i02_assignment_refusal_fails_closed_and_retries(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = await start_service(workdir)
    original = Job.assign
    refused_pids: list[int] = []

    def refuse(job: Job, pid: int) -> None:
        refused_pids.append(pid)
        raise JobError(5, "assignment refused")

    try:
        await service.execute("b", "kept = 'b'", 10)
        monkeypatch.setattr(Job, "assign", refuse)
        with pytest.raises(StartupFailed):
            await service.execute("a", "1", 10)
        assert refused_pids, "the product must attempt the real job assignment"
        await wait_dead(refused_pids[0])
        assert service.session_count == 1, "a failed lazy start releases its slot"

        monkeypatch.setattr(Job, "assign", original)
        started = await service.execute("a", "1", 10)
        assert started.ok and started.fresh_kernel is True
        assert (await service.execute("b", "kept", 10)).result == "'b'"
    finally:
        monkeypatch.setattr(Job, "assign", original)
        await service.close()


async def test_i03_incomplete_cleanup_retains_ownership_and_retries(workdir: Path) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()

    async def before_confirm_exit(_kernel: object) -> None:
        entered.set()
        await gate.wait()

    service = await start_service(
        workdir,
        max_sessions=2,
        cleanup_timeout=0.2,
        hooks=Hooks(before_confirm_exit=before_confirm_exit),
    )
    try:
        await service.execute("a", "1", 10)
        kernel_a = service._slots["a"].kernel
        await service.execute("b", "2", 10)

        with pytest.raises(CleanupIncomplete):
            await service.stop("a")
        assert entered.is_set()
        assert service.session_count == 2
        assert service._slots["a"].kernel is kernel_a, "no replacement while the tree is unconfirmed"
        assert service._slots["a"].state is SlotState.CLOSING
        assert (await service.execute("b", "3", 10)).result == "3"

        gate.set()
        await service.stop("a")
        assert service.session_count == 1
    finally:
        gate.set()
        await service.close()


async def test_e02_queued_call_ordering_and_cancellation(workdir: Path) -> None:
    ready, release = workdir / "hold.ready", workdir / "hold.release"
    queued, proceed = asyncio.Event(), asyncio.Event()

    async def execution_waiting(_session_id: str) -> None:
        queued.set()
        await proceed.wait()

    service = await start_service(workdir, hooks=Hooks(execution_waiting=execution_waiting))
    held = None
    queued_call = None
    try:
        await service.execute("a", "shared = []", 10)
        held = asyncio.create_task(service.execute("a", hold_cell(ready, release, "a1-first", "a1-second"), 30))
        await wait_until(ready.exists, message="A1 to start")
        queued_call = asyncio.create_task(service.execute("a", "shared.append('a2')", 10))
        await asyncio.wait_for(queued.wait(), 10)
        assert (await service.execute("b", "1", 10)).ok

        queued_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued_call
        release.write_text("1", encoding="utf-8")
        first = await asyncio.wait_for(held, 20)
        assert first.ok, "cancelling a queued caller must not kill the active cell"

        order = await service.execute("a", "shared", 10)
        assert ast.literal_eval(str(order.result)) == ["a1-first", "a1-second"]

        # Ordering without cancellation, using the same admission barrier.
        ready.unlink()
        release.unlink()
        proceed.clear()
        queued.clear()
        held = asyncio.create_task(service.execute("a", hold_cell(ready, release, "b1", "b2"), 30))
        await wait_until(ready.exists, message="second held cell")
        queued_call = asyncio.create_task(service.execute("a", "shared.append('later')", 10))
        await asyncio.wait_for(queued.wait(), 10)
        proceed.set()
        release.write_text("1", encoding="utf-8")
        assert (await asyncio.wait_for(held, 20)).ok
        assert (await asyncio.wait_for(queued_call, 20)).ok
        final = await service.execute("a", "shared", 10)
        assert ast.literal_eval(str(final.result)) == ["a1-first", "a1-second", "b1", "b2", "later"]
    finally:
        proceed.set()
        for task in (held, queued_call):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await service.close()


async def test_capacity_rejects_new_chats_but_allows_in_place_reset(workdir: Path) -> None:
    service = await start_service(workdir, max_sessions=1)
    try:
        await service.execute("a", "1", 10)
        with pytest.raises(CapacityExceeded):
            await service.execute("b", "1", 10)
        await service.reset("a")
        assert service.session_count == 1
        with pytest.raises(CapacityExceeded):
            await service.execute("b", "1", 10)
        await service.stop("a")
        assert (await service.execute("b", "1", 10)).ok
    finally:
        await service.close()


async def test_reset_on_absent_chat_starts_a_worker_and_stop_absent_is_noop(workdir: Path) -> None:
    service = await start_service(workdir)
    try:
        await service.stop("absent")
        assert service.session_count == 0
        await service.reset("fresh")
        assert service.session_count == 1
        result = await service.execute("fresh", "1", 10)
        assert result.ok and result.fresh_kernel is True
        await service.reset("fresh")
        assert service.session_count == 1
    finally:
        await service.close()


async def test_lifespan_close_terminates_ready_workers(workdir: Path) -> None:
    service = await start_service(workdir)
    await service.execute("a", "import os\nos.getpid()", 10)
    await service.execute("b", "import os\nos.getpid()", 10)
    pids = [
        int((await service.execute("a", "os.getpid()", 10)).result or 0),
        int((await service.execute("b", "os.getpid()", 10)).result or 0),
    ]
    await service.close()
    assert service.session_count == 0
    for pid in pids:
        await wait_dead(pid)


async def test_cancel_after_submission_kills_only_that_worker(workdir: Path) -> None:
    ready = workdir / "cancel.ready"
    service = await start_service(workdir)
    task = None
    try:
        await service.execute("a", "import os, time\nos.getpid()", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        await service.execute("b", "kept = 'b'", 10)
        b_pid = int((await service.execute("b", "import os\nos.getpid()", 10)).result or 0)

        task = asyncio.create_task(service.execute("a", f"open({str(ready)!r}, 'w').write('1')\ntime.sleep(60)", 60))
        await wait_until(ready.exists, message="cell submission")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_dead(old_pid)

        fresh = await service.execute("a", "import os\nos.getpid()", 10)
        assert fresh.fresh_kernel is True
        assert int(fresh.result or 0) != old_pid
        assert (await service.execute("b", "kept", 10)).result == "'b'"
        assert int((await service.execute("b", "os.getpid()", 10)).result or 0) == b_pid
    finally:
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        await service.close()


async def test_timeout_with_incomplete_capture_keeps_slot_and_reports(workdir: Path) -> None:
    gate = asyncio.Event()

    async def before_confirm_exit(_kernel: object) -> None:
        await gate.wait()

    service = await start_service(
        workdir,
        cleanup_timeout=0.15,
        hooks=Hooks(before_confirm_exit=before_confirm_exit),
    )
    try:
        await service.execute("a", "1", 10)
        kernel = service._slots["a"].kernel
        result = await service.execute("a", "import time\ntime.sleep(60)", 0.3)
        assert result.ok is False
        assert result.error_code == "Timeout"
        assert result.capture_complete is False
        assert kernel._last_capture is not None and kernel._last_capture.complete is False
        assert service.session_count == 1
        assert service._slots["a"].state is SlotState.CLOSING

        gate.set()
        await service.stop("a")
        assert service.session_count == 0
        assert kernel._last_capture.complete is False
        retried = await kernel._close_and_capture()
        assert retried.complete is False
    finally:
        gate.set()
        await service.close()


async def test_stop_keeps_readable_partial_output_when_accounting_fails(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = workdir / "partial.ready"
    code = (
        "import sys, time\n"
        "print('OUT-MARK', flush=True)\n"
        "print('ERR-MARK', file=sys.stderr, flush=True)\n"
        f"open({str(ready)!r}, 'w').write('1')\n"
        "time.sleep(60)\n"
    )
    service = await start_service(workdir, cleanup_timeout=1.0)
    holding = None
    kernel = None
    original = Job.active_processes

    def fail_accounting(_job: Job) -> int:
        raise OSError("injected job accounting failure")

    try:
        await service.execute("a", "1", 10)
        kernel = service._slots["a"].kernel
        holding = asyncio.create_task(service.execute("a", code, 30))
        await wait_until(ready.exists, message="held cell markers")

        monkeypatch.setattr(Job, "active_processes", fail_accounting)
        with pytest.raises(CleanupIncomplete):
            await service.stop("a")

        assert kernel._last_capture is not None
        assert "OUT-MARK" in kernel._last_capture.stdout
        assert "ERR-MARK" in kernel._last_capture.stderr
        result = await asyncio.wait_for(holding, 20)
        assert result.error_code == "Stopped"
        assert "OUT-MARK" in result.stdout
        assert "ERR-MARK" in result.stderr
        assert result.capture_complete is False
    finally:
        monkeypatch.setattr(Job, "active_processes", original)
        if holding is not None and not holding.done():
            holding.cancel()
            with contextlib.suppress(BaseException):
                await holding
        await service.close()


async def test_pre_reset_waiter_is_stale_and_cannot_touch_the_replacement(workdir: Path) -> None:
    ready = workdir / "stale.ready"
    queued, proceed = asyncio.Event(), asyncio.Event()

    async def execution_waiting(_session_id: str) -> None:
        queued.set()
        await proceed.wait()

    service = await start_service(workdir, hooks=Hooks(execution_waiting=execution_waiting))
    held = queued_call = reset = None
    try:
        await service.execute("a", "import os, time" + chr(10) + "shared = []", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        held = asyncio.create_task(
            service.execute(
                "a",
                f"open({str(ready)!r}, 'w').write('1')"
                + chr(10)
                + "shared.append('a1')"
                + chr(10)
                + "while True: time.sleep(0.05)",
                30,
            )
        )
        await wait_until(ready.exists, message="A1 admission")
        queued_call = asyncio.create_task(service.execute("a", "shared.append('a2')", 10))
        await asyncio.wait_for(queued.wait(), 10)

        reset = asyncio.create_task(service.reset("a"))
        with contextlib.suppress(BaseException):
            await held
        await asyncio.wait_for(reset, 20)
        proceed.set()
        with pytest.raises(StaleWorker):
            await asyncio.wait_for(queued_call, 20)

        after = await service.execute(
            "a", "import os" + chr(10) + "('a2' in dir(), 'shared' in dir(), os.getpid())", 10
        )
        values = ast.literal_eval(str(after.result))
        assert values[0] is False
        assert values[1] is False
        assert values[2] != old_pid
    finally:
        proceed.set()
        for task in (held, queued_call, reset):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await service.close()


async def test_stop_cannot_orphan_a_replacement_after_idle_death(workdir: Path) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    async def before_confirm_exit(_kernel: object) -> None:
        entered.set()
        await gate.wait()

    service = await start_service(
        workdir,
        cleanup_timeout=5.0,
        hooks=Hooks(after_spawn=after_spawn, before_confirm_exit=before_confirm_exit),
    )
    execute_task = stop_task = None
    try:
        await service.execute("a", "import os, threading, time", 10)
        old_pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
        assert len(spawned) == 1
        await service.execute(
            "a",
            "threading.Thread(target=lambda: (time.sleep(0.3), os._exit(3))).start()",
            10,
        )
        await wait_until(lambda: not service._slots["a"].kernel.is_ready, message="idle death detection")

        execute_task = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 20)
        stop_task = asyncio.create_task(service.stop("a"))
        await asyncio.sleep(0.05)
        assert not stop_task.done()
        gate.set()
        with pytest.raises((StaleWorker, SessionBusy)):
            await asyncio.wait_for(execute_task, 20)
        await asyncio.wait_for(stop_task, 20)

        assert service.session_count == 0
        assert len(spawned) == 1, "stop must not leave a detached replacement worker"
        assert spawned[0] is not None
        await wait_dead(spawned[0])
        await wait_dead(old_pid)
    finally:
        gate.set()
        for task in (execute_task, stop_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await service.close()


async def test_start_waiter_is_bounded_while_spawn_owner_continues(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from python_repl_mcp.errors import KernelStartError
    from python_repl_mcp.kernel import Kernel

    async def stalled_spawn(self: Kernel) -> None:
        await asyncio.sleep(1.0)
        raise KernelStartError("stalled before transport publication")

    monkeypatch.setattr(Kernel, "_spawn", stalled_spawn)
    service = await start_service(workdir, handshake_timeout=0.1, cleanup_timeout=2.0)
    started = asyncio.get_running_loop().time()
    try:
        with pytest.raises(StartupFailed):
            await service.execute("a", "1", 10)
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 0.8, f"tool waiter was not bounded: {elapsed:.2f}s"
        assert service.session_count == 1
    finally:
        await service.close()


async def test_startup_timeout_does_not_leak_capacity(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from python_repl_mcp.errors import KernelStartError
    from python_repl_mcp.kernel import Kernel

    async def stalled_spawn(self: Kernel) -> None:
        await asyncio.sleep(0.2)
        raise KernelStartError("stalled before transport publication")

    original_spawn = Kernel._spawn
    monkeypatch.setattr(Kernel, "_spawn", stalled_spawn)
    service = await start_service(workdir, max_sessions=1, handshake_timeout=0.05, cleanup_timeout=2.0)
    try:
        with pytest.raises(StartupFailed):
            await service.execute("a", "1", 10)

        await wait_until(
            lambda: service.session_count == 0,
            timeout_seconds=5,
            message="a timed-out lazy start must release its slot after rollback",
        )
        monkeypatch.setattr(Kernel, "_spawn", original_spawn)
        service._config = replace(service._config, handshake_timeout=15.0)
        started = await service.execute("b", "40 + 2", 10)
        assert started.ok and started.result == "42"
    finally:
        await service.close()


async def test_cancelled_shutdown_releases_a_ready_worker(workdir: Path) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    block = {"on": False}

    async def before_publish(_kernel: object, transport: asyncio.SubprocessTransport) -> None:
        if block["on"]:
            entered.set()
            await gate.wait()

    service = await start_service(workdir, hooks=Hooks(before_transport_publish=before_publish))
    execute_a = close_task = None
    a_kernel = b_kernel = None
    try:
        ready_b = await service.execute("b", "import os" + chr(10) + "os.getpid()", 10)
        b_pid = int(ready_b.result or 0)
        b_kernel = service._slots["b"].kernel

        block["on"] = True
        execute_a = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 20)
        a_kernel = service._slots["a"].kernel

        close_task = asyncio.create_task(service.close())
        await asyncio.sleep(0.05)
        assert not close_task.done(), "shutdown must still be joining the unpublished spawn"
        close_task.cancel()
        await asyncio.sleep(0.05)
        assert not close_task.done(), "a cancelled waiter must keep joining the gated spawn"
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(close_task, 10)
        with contextlib.suppress(BaseException):
            await execute_a

        await wait_until(
            lambda: b_kernel.is_closed,
            timeout_seconds=5,
            message="a cancelled shutdown must still release the ready worker",
        )
        assert b_kernel._job is None
        assert b_kernel._transport is None
        await wait_dead(b_pid)
    finally:
        gate.set()
        if execute_a is not None and not execute_a.done():
            execute_a.cancel()
            with contextlib.suppress(BaseException):
                await execute_a
        if close_task is not None and not close_task.done():
            close_task.cancel()
            with contextlib.suppress(BaseException):
                await close_task
        if not service.closed:
            await service.close()
        else:
            for kernel in (a_kernel, b_kernel):
                if kernel is not None:
                    kernel.force_release()


async def test_large_file_uses_the_frame_budget_not_the_cell_limit(workdir: Path) -> None:
    script = workdir / "large_script.py"
    script.write_text("value = 1\n" * 25_000 + "marker = 'ok'\n", encoding="utf-8")
    assert script.stat().st_size > 200_000
    service = await start_service(workdir)
    try:
        result = await service.run_file("a", str(script), [], 30)
        assert result.ok, result
        marker = await service.execute("a", "marker", 10)
        assert marker.result == "'ok'"
    finally:
        await service.close()


async def test_first_execute_does_not_delete_a_reset_owned_reservation(workdir: Path) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    block = {"first": True}

    async def after_spawn(_kernel: object) -> None:
        if block["first"]:
            block["first"] = False
            entered.set()
            await gate.wait()

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    execute_task = reset_task = None
    try:
        execute_task = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 20)
        reset_task = asyncio.create_task(service.reset("a"))
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.wait_for(reset_task, 20)
        assert service.session_count == 1
        assert service._slots["a"].state is SlotState.READY
        assert service._slots["a"].kernel.is_ready
        with pytest.raises((StartupFailed, StaleWorker)):
            await asyncio.wait_for(execute_task, 20)
        assert (await service.execute("a", "1", 10)).ok
    finally:
        gate.set()
        for task in (execute_task, reset_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await service.close()


async def test_lifespan_final_sweep_without_a_cleanup_task(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from python_repl_mcp.kernel import Kernel

    service = await start_service(workdir)
    await service.execute("a", "import os" + chr(10) + "os.getpid()", 10)
    pid = int((await service.execute("a", "os.getpid()", 10)).result or 0)
    kernel = service._slots["a"].kernel

    async def never_ran(_kernel: Kernel) -> None:
        raise RuntimeError("cleanup task never ran")

    monkeypatch.setattr(Kernel, "_do_close", never_ran)
    await service.close()
    assert service.session_count == 0
    assert kernel.is_closed
    assert kernel._job is None
    assert kernel._transport is None
    assert kernel._tempdir is None
    await wait_dead(pid)


async def test_publish_hook_failure_rolls_back_the_launcher(workdir: Path) -> None:
    launcher_pids: list[int] = []

    async def refuse(_kernel: object, transport: asyncio.SubprocessTransport) -> None:
        process = transport.get_extra_info("subprocess")
        if process is not None:
            launcher_pids.append(process.pid)
        raise RuntimeError("publish hook failed")

    service = await start_service(workdir, hooks=Hooks(before_transport_publish=refuse))
    try:
        with pytest.raises(StartupFailed):
            await service.execute("a", "1", 10)
        assert launcher_pids
        await wait_dead(launcher_pids[0])
        assert service.session_count == 0
    finally:
        await service.close()


async def test_read_script_accepts_a_bom_at_the_character_limit(tmp_path: Path) -> None:
    service = ReplService(Config(workdir=tmp_path))
    script = tmp_path / "bom_limit.py"
    script.write_bytes(bytes([0xEF, 0xBB, 0xBF]) + ("\U00010400" * 200_000).encode("utf-8"))
    try:
        path, source = await service._read_script(script.name, tmp_path)
    finally:
        await service.close()
    assert path == script.resolve()
    assert len(source) == 200_000


FAULT_FRAME = b'{"id": 900001, "ok": true, "result": "x"}\n'


async def fault_idle_chat(service: ReplService) -> tuple[Kernel, int, Path]:
    """Warm chat A, return its real worker PID and spool, then inject a fatal receiver fault."""
    await service.execute("a", "import os" + chr(10) + "worker_pid = os.getpid()", 10)
    kernel = service._slots["a"].kernel
    spool = kernel._tempdir
    assert spool is not None
    pid = int((await service.execute("a", "worker_pid", 10)).result or 0)
    kernel.handle_pipe_data(1, FAULT_FRAME)
    return kernel, pid, spool


async def test_idle_protocol_fault_releases_capacity_after_confirmed_cleanup(workdir: Path) -> None:
    service = await start_service(workdir, max_sessions=1)
    try:
        kernel, pid, spool = await fault_idle_chat(service)
        await wait_dead(pid)
        retirement = kernel._close_task
        assert retirement is not None, "an idle fatal fault must schedule the shared retirement"
        await asyncio.wait_for(retirement, 20)
        await wait_until(lambda: service.session_count == 0, message="confirmed cleanup to release the slot")
        assert not spool.exists(), "confirmed cleanup must remove the spool"
        result = await service.execute("b", "40 + 2", 10)
        assert result.ok and result.result == "42"
    finally:
        await service.close()


async def test_cancelled_retry_reaps_the_confirmed_retired_slot(workdir: Path) -> None:
    entered, confirm = asyncio.Event(), asyncio.Event()

    async def before_confirm_exit(_kernel: object) -> None:
        entered.set()
        await confirm.wait()

    service = await start_service(
        workdir,
        max_sessions=1,
        cleanup_timeout=5.0,
        hooks=Hooks(before_confirm_exit=before_confirm_exit),
    )
    retry = None
    try:
        kernel, pid, spool = await fault_idle_chat(service)
        retry = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 10)
        assert service._slots["a"].lock.locked(), "the retry must hold the slot lock while retirement confirms"
        assert not kernel.is_closed
        assert service.session_count == 1
        with pytest.raises(CapacityExceeded):
            await service.execute("b", "1", 10)

        retirement = kernel._close_task
        assert retirement is not None
        retirement.add_done_callback(lambda _: retry.cancel())
        confirm.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(retry, 20)
        assert service.session_count == 0, "a cancelled retry must not retain the confirmed retired slot"
        assert not spool.exists()
        result = await service.execute("b", "40 + 2", 10)
        assert result.ok and result.result == "42"
        await wait_dead(pid)
    finally:
        confirm.set()
        if retry is not None and not retry.done():
            retry.cancel()
            with contextlib.suppress(BaseException):
                await retry
        await service.close()


async def test_cancelled_start_waiter_preserves_the_shared_starting_kernel(workdir: Path) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))
        entered.set()
        await gate.wait()

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    first = None
    try:
        first = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 20)
        kernel = service._slots["a"].kernel

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        retirement = kernel._close_task
        gate.set()
        if retirement is not None:
            await asyncio.wait_for(retirement, 20)

        result = await service.execute("a", "1 + 1", 10)
        assert result.ok and result.result == "2"
        assert len(spawned) == 1, "a cancelled tool waiter must not kill the shared starting worker"
        assert service._slots["a"].kernel is kernel
        assert service._slots["a"].state is SlotState.READY
        assert service.session_count == 1
    finally:
        gate.set()
        if first is not None and not first.done():
            first.cancel()
            with contextlib.suppress(BaseException):
                await first
        await service.close()


async def test_cancelled_replacement_waiter_keeps_the_already_starting_replacement(workdir: Path) -> None:
    close_entered, close_gate = asyncio.Event(), asyncio.Event()
    spawn_entered, spawn_gate = asyncio.Event(), asyncio.Event()
    spawned: list[int | None] = []

    async def before_confirm_exit(_kernel: object) -> None:
        close_entered.set()
        await close_gate.wait()

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))
        if len(spawned) == 1:
            return
        spawn_entered.set()
        await spawn_gate.wait()

    service = await start_service(
        workdir,
        max_sessions=1,
        cleanup_timeout=10.0,
        hooks=Hooks(after_spawn=after_spawn, before_confirm_exit=before_confirm_exit),
    )
    retry = None
    replacement = None
    try:
        old_kernel, old_pid, _ = await fault_idle_chat(service)
        await asyncio.wait_for(close_entered.wait(), 20)

        retry = asyncio.create_task(service.execute("a", "1", 10))
        await wait_until(lambda: service._slots["a"].lock.locked(), message="the retry to join the shared close")
        close_gate.set()
        await asyncio.wait_for(spawn_entered.wait(), 20)
        slot = service._slots["a"]
        replacement = slot.kernel
        assert replacement is not old_kernel and old_kernel.is_closed
        assert len(spawned) == 2

        retry.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(retry, 20)
        assert service._slots.get("a") is slot and slot.kernel is replacement, (
            "a cancelled retry must not reap the replacement"
        )
        assert slot.state is SlotState.STARTING
        with pytest.raises(CapacityExceeded):
            await service.execute("b", "1", 10)
        assert service.session_count == 1

        spawn_gate.set()
        result = await service.execute("a", "2 + 2", 10)
        assert result.ok and result.result == "4"
        assert service._slots["a"].kernel is replacement
        assert replacement.is_ready
        assert len(spawned) == 2, "the next caller must reuse the already-starting replacement"
        await wait_dead(old_pid)
    finally:
        close_gate.set()
        spawn_gate.set()
        if retry is not None and not retry.done():
            retry.cancel()
            with contextlib.suppress(BaseException):
                await retry
        try:
            await service.close()
        finally:
            # Keep ownership of the test worker even if a faulty service loses its slot.
            if replacement is not None and not replacement.is_closed:
                await asyncio.wait_for(asyncio.shield(replacement.close()), 20)


def unreadable_stdout_patch() -> str:
    """Worker-side builtins patch: fail the first snapshot read of the stdout capture."""
    return (
        "import builtins\n"
        "real_open = builtins.open\n"
        "state = {'armed': True}\n"
        "def guarded(path, *args, **kwargs):\n"
        "    if state['armed'] and str(path).endswith('-stdout.txt'):\n"
        "        state['armed'] = False\n"
        "        raise PermissionError('injected capture read failure')\n"
        "    return real_open(path, *args, **kwargs)\n"
        "builtins.open = guarded\n"
    )


async def test_readable_empty_and_truncated_capture_status(workdir: Path) -> None:
    truncated_code = (
        "import sys\nsys.stderr.write('ERR-LONG' + 'X' * 70000)\nsys.stderr.flush()\n"
        + unreadable_stdout_patch()
        + "42"
    )
    service = await start_service(workdir)
    try:
        empty = await service.execute("a", "0", 10)
        assert empty.ok and empty.result == "0"
        assert empty.stdout == "" and empty.stderr == ""
        assert empty.truncated is False
        assert empty.capture_complete is True

        truncated = await service.execute("a", truncated_code, 10)
        assert truncated.ok and truncated.result == "42"
        assert truncated.stdout == ""
        assert truncated.stderr.startswith("ERR-LONG")
        assert truncated.truncated is True
        assert truncated.capture_complete is False
    finally:
        await service.close()


async def test_interrupted_capture_keeps_readable_stream_and_reports_unreadable_peer(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = workdir / "interrupted.ready"
    code = (
        "import sys, time\n"
        "print('OUT-MARK', flush=True)\n"
        "print('ERR-MARK', file=sys.stderr, flush=True)\n"
        f"open({str(ready)!r}, 'w').write('1')\n"
        "time.sleep(60)\n"
    )
    service = await start_service(workdir)
    holding = None
    try:
        await service.execute("a", "1", 10)
        kernel = service._slots["a"].kernel
        holding = asyncio.create_task(service.execute("a", code, 30))
        await wait_until(ready.exists, message="interrupted cell markers")
        cell_paths = kernel._cell_paths
        assert cell_paths is not None
        stdout_path = cell_paths[0]
        original_open = Path.open

        def refuse(self: Path, *args: object, **kwargs: object) -> object:
            if self == stdout_path:
                raise PermissionError("injected spool read failure")
            return original_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", refuse)
        await service.stop("a")
        result = await asyncio.wait_for(holding, 20)
        assert result.error_code == "Stopped"
        assert result.stdout == ""
        assert "ERR-MARK" in result.stderr
        assert result.capture_complete is False
        assert kernel._last_capture is not None and kernel._last_capture.complete is False
        assert service.session_count == 0
    finally:
        if holding is not None and not holding.done():
            holding.cancel()
            with contextlib.suppress(BaseException):
                await holding
        await service.close()


async def test_open_capture_error_reply_reports_incomplete_capture(workdir: Path) -> None:
    service = await start_service(workdir)
    try:
        await service.execute("a", "1", 10)
        kernel = service._slots["a"].kernel
        assert kernel._tempdir is not None
        blocked = kernel._tempdir / f"cell-{kernel._cell + 1}-stdout.txt"
        blocked.mkdir()

        outcome = await service.execute("a", "1 + 1", 10)
        assert outcome.ok is False
        assert outcome.error_code == "ExecutionError"
        assert outcome.error_type == "CaptureError"
        assert outcome.stdout == "" and outcome.stderr == ""
        assert outcome.capture_complete is False

        recovered = await service.execute("a", "2 + 2", 10)
        assert recovered.ok and recovered.result == "4"
        assert recovered.capture_complete is True
    finally:
        await service.close()


@pytest.mark.parametrize("fails", [True, False], ids=["confirmation-failure", "apparent-confirmation"])
async def test_forced_release_during_capture_never_confirms_the_snapshot(workdir: Path, fails: bool) -> None:
    entered, gate = asyncio.Event(), asyncio.Event()
    ready = workdir / "sweep.ready"

    async def before_confirm_exit(_kernel: object) -> None:
        entered.set()
        await gate.wait()
        if fails:
            raise CleanupIncomplete("forced confirmation failure")

    service = await start_service(workdir, hooks=Hooks(before_confirm_exit=before_confirm_exit))
    holding = None
    kernel: Kernel | None = None
    spool: Path | None = None
    try:
        await service.execute("a", "1", 10)
        kernel = service._slots["a"].kernel
        spool = kernel._tempdir
        assert spool is not None
        code = (
            "import sys, time\n"
            "print('OUT-MARK', flush=True)\n"
            "print('ERR-MARK', file=sys.stderr, flush=True)\n"
            f"open({str(ready)!r}, 'w').write('1')\n"
            "time.sleep(60)\n"
        )
        holding = asyncio.create_task(service.execute("a", code, 30))
        await wait_until(ready.exists, message="held cell markers")
        cell_paths = kernel._cell_paths
        assert cell_paths is not None
        with contextlib.ExitStack() as stack:
            for path in cell_paths:
                stack.enter_context(path.open("rb"))

            kernel.request_close()
            await asyncio.wait_for(entered.wait(), 20)
            close_task = kernel._close_task
            assert close_task is not None
            await service.close()
            assert kernel.is_closed
            gate.set()

            result = await asyncio.wait_for(holding, 20)
            if fails:
                with pytest.raises(CleanupIncomplete, match=r"^forced confirmation failure$"):
                    close_task.result()
            else:
                close_task.result()
            assert result.error_code == "Stopped"
            assert "OUT-MARK" in result.stdout
            assert "ERR-MARK" in result.stderr
            assert result.capture_complete is False
            assert kernel._last_capture is not None and kernel._last_capture.complete is False
    finally:
        gate.set()
        if holding is not None and not holding.done():
            holding.cancel()
            with contextlib.suppress(BaseException):
                await holding
        await service.close()
        if kernel is not None and (close_task := kernel._close_task) is not None:
            with contextlib.suppress(CleanupIncomplete):
                await asyncio.wait_for(asyncio.shield(close_task), 20)
        if spool is not None:
            shutil.rmtree(spool, ignore_errors=True)


def file_request_bytes(code: str, *, request_id: int, cell: int, spool: Path, path: Path, arguments: list[str]) -> int:
    payload = {
        "id": request_id,
        "code": code,
        "stdout": str(spool / f"cell-{cell}-stdout.txt"),
        "stderr": str(spool / f"cell-{cell}-stderr.txt"),
        "mode": "file",
        "filename": str(path),
        "argv": [str(path), *arguments],
    }
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
@pytest.mark.parametrize("over", [False, True], ids=["exact", "over"])
async def test_file_request_frame_limit_is_exact(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, warm: bool, over: bool
) -> None:
    spool = workdir / "spool"
    reserved = {"called": False}

    def known_mkdtemp(*args: object, **kwargs: object) -> str:
        reserved["called"] = True
        spool.mkdir(exist_ok=True)
        return str(spool)

    monkeypatch.setattr(tempfile, "mkdtemp", known_mkdtemp)
    spawned: list[int | None] = []

    async def after_spawn(kernel: object) -> None:
        spawned.append(getattr(kernel, "pid", None))

    service = await start_service(workdir, hooks=Hooks(after_spawn=after_spawn))
    try:
        if warm:
            for _ in range(10):
                assert (await service.execute("a", "kept = 'a'", 10)).ok
            kernel = service._slots["a"].kernel
            request_id, cell = 10, 11
            assert (kernel._next_id, kernel.cell_count) == (request_id, cell - 1)
            spool_path = kernel._tempdir
            assert spool_path is not None
        else:
            kernel = None
            request_id = 0
            cell = 1
            spool_path = spool

        script = workdir / "limit_file.py"
        path = script.resolve()
        weird = 'quote" slash\\ tab\t newline\n sep\u2028 emoji😀'
        head = "#"
        tail = "\nimport sys\nvalue = 42\nreceived = sys.argv[1]\n"
        base = head + tail
        n = MAX_FRAME_BYTES - file_request_bytes(
            base, request_id=request_id, cell=cell, spool=spool_path, path=path, arguments=[weird]
        )
        assert n > 0
        exact = head + "a" * n + tail
        assert (
            file_request_bytes(exact, request_id=request_id, cell=cell, spool=spool_path, path=path, arguments=[weird])
            == MAX_FRAME_BYTES
        )
        code = head + "a" * (n + 1) + tail
        assert (
            file_request_bytes(code, request_id=request_id, cell=cell, spool=spool_path, path=path, arguments=[weird])
            == MAX_FRAME_BYTES + 1
        )
        script.write_text(code if over else exact, encoding="utf-8", newline="")

        if over:
            with pytest.raises(FileError):
                await service.run_file("a", script.name, [weird], 30)
            if warm:
                assert len(spawned) == 1
                assert service._slots["a"].kernel is kernel and kernel.is_ready
                assert (kernel._next_id, kernel.cell_count) == (request_id, cell - 1)
                assert (await service.execute("a", "kept", 10)).result == "'a'"
            else:
                assert service.session_count == 0
                assert not spawned
                if reserved["called"]:
                    assert not spool_path.exists()
        else:
            outcome = await service.run_file("a", script.name, [weird], 30)
            assert outcome.ok
            assert (await service.execute("a", "value", 10)).result == "42"
            assert ast.literal_eval(str((await service.execute("a", "received", 10)).result)) == weird
            if warm:
                assert (await service.execute("a", "kept", 10)).result == "'a'"
                assert service._slots["a"].kernel is kernel
            else:
                assert len(spawned) == 1
                assert service.session_count == 1
    finally:
        await service.close()


async def test_file_prepare_spool_failure_reports_startup_and_releases_capacity(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = workdir / "valid.py"
    script.write_text("value = 1\n", encoding="utf-8")
    original = tempfile.mkdtemp
    state = {"fail": True}

    def fail_once(*args: object, **kwargs: object) -> str:
        if state["fail"]:
            state["fail"] = False
            raise PermissionError("injected spool creation failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", fail_once)
    service = await start_service(workdir, max_sessions=1)
    try:
        with pytest.raises(StartupFailed):
            await service.run_file("a", script.name, [], 10)
        assert service.session_count == 0
        assert (await service.execute("b", "1 + 1", 10)).result == "2"
    finally:
        await service.close()


async def test_closed_file_replacement_over_limit_releases_capacity(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    known = workdir / "known-spool"

    def known_mkdtemp(*args: object, **kwargs: object) -> str:
        known.mkdir(exist_ok=True)
        return str(known)

    monkeypatch.setattr(tempfile, "mkdtemp", known_mkdtemp)
    service = await start_service(workdir, max_sessions=1)
    try:
        assert (await service.execute("a", "kept = 'a'", 10)).ok
        kernel = service._slots["a"].kernel
        await asyncio.wait_for(kernel.close(), 20)
        assert kernel.is_closed
        assert service.session_count == 1

        script = workdir / "over.py"
        path = script.resolve()
        arguments = ["arg"]
        head = "#"
        tail = "\nimport sys\nvalue = 42\nreceived = sys.argv[1]\n"
        n = MAX_FRAME_BYTES - file_request_bytes(
            head + tail, request_id=0, cell=1, spool=known, path=path, arguments=arguments
        )
        code = head + "a" * (n + 1) + tail
        assert (
            file_request_bytes(code, request_id=0, cell=1, spool=known, path=path, arguments=arguments)
            == MAX_FRAME_BYTES + 1
        )
        script.write_text(code, encoding="utf-8", newline="")

        with pytest.raises(FileError):
            await service.run_file("a", script.name, arguments, 30)
        assert service.session_count == 0, "a rejected closed-chat replacement must release the slot"
        assert (await service.execute("b", "1 + 1", 10)).result == "2"
    finally:
        await service.close()


async def test_locked_capture_directory_is_reported_and_can_be_retried(workdir: Path) -> None:
    service = await start_service(workdir, max_sessions=1)
    try:
        assert (await service.execute("a", "42", 10)).ok
        kernel = service._slots["a"].kernel
        spool = kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic output", encoding="utf-8")
        try:
            held = capture.open("rb")
            try:
                await service.stop("a")
                assert kernel.is_closed
                assert capture.is_file(), "the open Windows handle must block deletion"
                assert (await service.execute("b", "42", 10)).ok, "file cleanup must not retain worker capacity"
            finally:
                held.close()
            await service.stop("a")
            assert not spool.exists(), "the next stop must retry the service-owned path"
        finally:
            shutil.rmtree(spool, ignore_errors=True)
    finally:
        await service.close()


async def test_shutdown_retries_a_directory_pending_at_admission(workdir: Path) -> None:
    service = await start_service(workdir)
    spool: Path | None = None
    try:
        assert (await service.execute("a", "42", 10)).ok
        spool = service._slots["a"].kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic output", encoding="utf-8")
        held = capture.open("rb")
        try:
            await service.stop("a")
            assert spool.is_dir(), "a locked stop must leave the path for shutdown"
        finally:
            held.close()
    finally:
        await service.close()
    assert spool is not None and not spool.exists(), "normal shutdown must retry a path left by an earlier stop"
