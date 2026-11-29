"""I-series and E02: deterministic lifecycle, admission and cleanup evidence."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import sys
import threading
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from conftest import process_alive, wait_dead, wait_until
from python_repl_mcp._winjob import Job, JobError
from python_repl_mcp.config import Config, Hooks
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    SessionBusy,
    ShuttingDown,
    StaleWorker,
    StartupFailed,
)
from python_repl_mcp.kernel import Kernel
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
    reading, resume = threading.Event(), threading.Event()
    service = await start_service(workdir)
    original = service._read_script

    def slow_read(path: Path) -> str:
        reading.set()
        assert resume.wait(10), "the test could not release the preflight read"
        return original(path)

    monkeypatch.setattr(service, "_read_script", slow_read)
    pending = None
    try:
        assert (await service.execute("a", "1", 10)).ok
        pending = asyncio.create_task(service.run_file("a", "script.py", [], 10))
        assert await asyncio.to_thread(reading.wait, 10)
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


async def test_i01_replacement_failure_leaves_slot_reserved_and_retryable(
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
        assert service.session_count == 2, "a failed replacement must keep its reserved slot"
        assert not service._slots["a"].kernel.is_ready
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
        result = await service.execute("a", "import time\ntime.sleep(60)", 0.3)
        assert result.ok is False
        assert result.error_code == "Timeout"
        assert result.capture_complete is False
        assert service.session_count == 1
        assert service._slots["a"].state is SlotState.CLOSING

        gate.set()
        await service.stop("a")
        assert service.session_count == 0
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
        with pytest.raises(asyncio.CancelledError):
            await close_task

        gate.set()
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


def test_read_script_accepts_a_bom_at_the_character_limit(tmp_path: Path) -> None:
    service = ReplService(Config(workdir=tmp_path))
    script = tmp_path / "bom_limit.py"
    script.write_bytes(bytes([0xEF, 0xBB, 0xBF]) + ("\U00010400" * 200_000).encode("utf-8"))
    source = service._read_script(script)
    assert len(source) == 200_000
