"""Regressions for the completion audit: lifecycle, capture, diagnostics and file preflight.

Sessions are explicit: each test opens the UID it uses, and retired contracts
(host lookup, lazy creation on execute) are gone with their tests.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import shutil
import time
from pathlib import Path

import pytest

from conftest import wait_dead, wait_until
from python_repl_mcp._helper import base_environment
from python_repl_mcp.config import Config, Hooks
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    FileError,
    InvalidSession,
    SessionDirectoryUnavailable,
    StartupFailed,
)
from python_repl_mcp.protocol import MAX_FRAME_BYTES
from python_repl_mcp.service import ReplService

pytestmark = pytest.mark.anyio


def start_service(**kwargs: object) -> ReplService:
    return ReplService(Config(**kwargs))  # type: ignore[arg-type]


async def opened(service: ReplService, workdir: Path) -> str:
    return (await service.open_session(str(workdir))).session_uid


async def test_failed_reset_releases_only_confirmed_capacity(workdir: Path) -> None:
    state = {"fail": False}

    async def after_spawn(_kernel: object) -> None:
        if state["fail"]:
            raise OSError("injected launch failure")

    service = start_service(max_sessions=1, hooks=Hooks(after_spawn=after_spawn))
    try:
        state["fail"] = True
        with pytest.raises(StartupFailed):
            await service.open_session(str(workdir))
        assert service.session_count == 0, "a failed open must release its reserved slot"
        state["fail"] = False
        uid_other = await opened(service, workdir)
        assert (await service.execute(uid_other, "1", 10)).result == "1"
        await service.stop(uid_other)

        uid = await opened(service, workdir)
        assert (await service.execute(uid, "kept = 'a'", 10)).ok
        state["fail"] = True
        with pytest.raises(StartupFailed):
            await service.reset(uid)
        assert service.session_count == 0, "a confirmed rollback no longer owns capacity"
        with pytest.raises(InvalidSession):
            await service.execute(uid, "1", 10)
        state["fail"] = False
        uid_b = await opened(service, workdir)
        assert (await service.execute(uid_b, "42", 10)).result == "42"
    finally:
        await service.close()


async def test_unconfirmed_reset_cleanup_keeps_its_capacity(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def before_confirm(_kernel: object) -> None:
        entered.set()
        await release.wait()

    service = start_service(
        max_sessions=1,
        cleanup_timeout=0.3,
        hooks=Hooks(before_confirm_exit=before_confirm),
    )
    try:
        uid = await opened(service, workdir)
        assert (await service.execute(uid, "1", 10)).ok
        reset = asyncio.create_task(service.reset(uid))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            with pytest.raises(CapacityExceeded):
                await service.open_session(str(workdir))
            with pytest.raises(CleanupIncomplete):
                await asyncio.wait_for(reset, 10)
        finally:
            release.set()
        assert service.session_count == 1, "an unconfirmed tree must keep its slot"
    finally:
        release.set()
        await service.close()


async def test_spool_is_attempted_once_per_operating_operation(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = start_service(max_sessions=2)
    attempts: list[set[Path]] = []
    real_drop = service._drop_spools

    def counting(paths: set[Path]) -> None:
        if paths:
            attempts.append(set(paths))
        real_drop(paths)

    monkeypatch.setattr(service, "_drop_spools", counting)
    spool: Path | None = None
    try:
        uid_a = await opened(service, workdir)
        assert (await service.execute(uid_a, "42", 10)).ok
        spool = service._slots[uid_a].kernel._tempdir
        assert spool is not None
        uid_b = await opened(service, workdir)
        assert (await service.execute(uid_b, "1", 10)).ok
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic", encoding="utf-8")
        with capture.open("rb"):
            await service.stop(uid_a)  # the path is retained during this operation
            assert attempts == []
            await service.stop(uid_b)  # one attempt, still locked, logged and dropped
            assert attempts == [{spool}]
            assert not service._retained_spools
            uid_c = await opened(service, workdir)
            await service.stop(uid_c)
            assert len(attempts) == 1, "a dropped path must not be attempted again"
        assert spool.is_dir()
        await service.close()
        assert spool.is_dir(), "normal shutdown must not retry a dropped path"
    finally:
        if spool is not None:
            shutil.rmtree(spool, ignore_errors=True)
        await service.close()


async def test_overlapping_stops_claim_a_pending_path_once(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    armed: dict[str, str | None] = {"uid": None}

    async def before_confirm(kernel: object) -> None:
        if armed["uid"] is not None and getattr(kernel, "session_id", None) == armed["uid"]:
            entered.set()
            await release.wait()

    service = start_service(max_sessions=3, hooks=Hooks(before_confirm_exit=before_confirm))
    attempts: list[set[Path]] = []
    real_drop = service._drop_spools

    def counting(paths: set[Path]) -> None:
        if paths:
            attempts.append(set(paths))
        real_drop(paths)

    monkeypatch.setattr(service, "_drop_spools", counting)
    spool: Path | None = None
    stopping = None
    try:
        uid_a = await opened(service, workdir)
        assert (await service.execute(uid_a, "42", 10)).ok
        spool = service._slots[uid_a].kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic", encoding="utf-8")
        with capture.open("rb"):
            await service.stop(uid_a)
            assert spool.is_dir() and not attempts
        uid_b = await opened(service, workdir)
        uid_c = await opened(service, workdir)
        assert (await service.execute(uid_b, "1", 10)).ok
        armed["uid"] = uid_b
        stopping = asyncio.create_task(service.stop(uid_b))
        await asyncio.wait_for(entered.wait(), 10)
        await service.stop(uid_c)
        assert attempts == [], "the first stop already owns the claim"
        release.set()
        await asyncio.wait_for(stopping, 10)
        assert attempts == [{spool}] and not spool.exists(), "exactly one attempt while two stops overlap"
    finally:
        release.set()
        if stopping is not None:
            await asyncio.gather(stopping, return_exceptions=True)
        if spool is not None:
            shutil.rmtree(spool, ignore_errors=True)
        await service.close()


async def test_exception_location_metadata_keeps_output_and_state(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        pid = (await service.execute(uid, "import os\nmarker = 42\nos.getpid()", 10)).result
        code = (
            'print("before exception")\n'
            'error = RuntimeError("original")\n'
            "error.lineno = True\n"
            "error.offset = True\n"
            "error.text = 123\n"
            "raise error\n"
        )
        outcome = await service.execute(uid, code, 10)
        assert outcome.error_code == "ExecutionError"
        assert outcome.error_type == "RuntimeError"
        assert "before exception" in outcome.stdout
        assert outcome.capture_complete is True
        assert outcome.error_line is None and outcome.error_offset is None
        state = await service.execute(uid, "(marker, os.getpid())", 10)
        assert state.result == f"(42, {pid})"
    finally:
        await service.close()


async def test_unrepresentable_repr_with_hostile_class_metadata(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        unreadable = (
            "class Meta(type):\n"
            "    def __getattribute__(self, key):\n"
            "        if key == '__name__':\n"
            "            raise RuntimeError('name unavailable')\n"
            "        return super().__getattribute__(key)\n"
            "class Thing(metaclass=Meta):\n"
            "    def __repr__(self):\n"
            "        raise RuntimeError('repr unavailable')\n"
            "print('before repr')\n"
            "Thing()\n"
        )
        outcome = await service.execute(uid, unreadable, 10)
        assert outcome.ok is True
        assert outcome.result is not None and outcome.result.startswith("<unrepresentable ")
        assert "before repr" in outcome.stdout and outcome.capture_complete is True

        long_name = (
            "class LongRepr:\n"
            "    def __repr__(self):\n"
            "        raise RuntimeError('repr unavailable')\n"
            "LongRepr.__name__ = 'L' * 9000\n"
            "LongRepr()\n"
        )
        long_outcome = await service.execute(uid, long_name, 10)
        assert long_outcome.ok is True
        assert long_outcome.result is not None
        assert long_outcome.result.startswith("<unrepresentable ") and len(long_outcome.result) <= 8192
        assert long_outcome.capture_complete is True
    finally:
        await service.close()


async def test_python_flush_failure_keeps_state_and_restores_both_tables(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        code = (
            "import sys\n"
            "class Wrapper:\n"
            "    def flush(self):\n"
            "        raise RuntimeError('flush boom')\n"
            "sys.stdout = Wrapper()\n"
            "state = 'kept'\n"
        )
        outcome = await service.execute(uid, code, 10)
        assert outcome.ok is True
        assert outcome.capture_complete is False, "a failed Python flush must mark capture incomplete"

        check = (
            "import sys, os, ctypes, msvcrt\n"
            "from ctypes import wintypes\n"
            "sys.stdout = sys.__stdout__\n"
            "kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
            "kernel32.GetStdHandle.argtypes = [wintypes.DWORD]\n"
            "kernel32.GetStdHandle.restype = wintypes.HANDLE\n"
            "os.write(1, b'native-after\\n')\n"
            "(msvcrt.get_osfhandle(1) == int(kernel32.GetStdHandle(-11 & 0xFFFFFFFF)), state)\n"
        )
        restored = await service.execute(uid, check, 10)
        assert restored.ok is True
        assert "native-after" in restored.stdout and restored.capture_complete is True
        assert ast.literal_eval(str(restored.result)) == (True, "kept")
    finally:
        await service.close()


async def test_compile_recursion_is_a_structured_python_error(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        pid = (await service.execute(uid, "import os\nmarker = 'kept'\nos.getpid()", 10)).result
        outcome = await service.execute(uid, "+".join(["1"] * 1000), 10)
        assert outcome.error_code == "ExecutionError"
        assert outcome.error_type == "RecursionError"
        state = await service.execute(uid, "(marker, os.getpid())", 10)
        assert state.result == f"('kept', {pid})"
    finally:
        await service.close()


@pytest.mark.parametrize("extra", [1, 2, 3], ids=["plus-1", "plus-2", "plus-3"])
async def test_ascii_file_just_over_the_frame_budget_is_a_file_error(workdir: Path, extra: int) -> None:
    script = workdir / f"over{extra}.py"
    script.write_bytes(b"#" * (MAX_FRAME_BYTES + extra))
    service = start_service()
    try:
        uid = await opened(service, workdir)
        with pytest.raises(FileError):
            await service.run_file(uid, script.name, [], 10)
        assert service.session_count == 1, "a rejected file must not disturb the ready session"
        assert (await service.execute(uid, "1", 10)).ok
    finally:
        await service.close()


async def test_nul_in_a_file_path_is_a_file_error(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        with pytest.raises(FileError):
            await service.run_file(uid, "broken\x00.py", [], 10)
        assert service.session_count == 1
    finally:
        await service.close()


async def test_open_deadline_bounds_a_stalled_directory_check(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []

    async def before_publish(pid: int) -> None:
        pids.append(pid)
        entered.set()
        await release.wait()

    service = start_service(max_sessions=1, handshake_timeout=0.5, hooks=Hooks(before_helper_publish=before_publish))
    try:
        started = time.monotonic()
        with pytest.raises(SessionDirectoryUnavailable):
            await asyncio.wait_for(service.open_session(str(workdir)), 3)
        assert time.monotonic() - started < 3, "the tool waiter must not outlive its deadline"
        assert entered.is_set(), "the checker was published"
        assert not release.is_set(), "the error must arrive while publication is still gated"
        # The unseen reservation stays charged until the helper's own cleanup.
        assert service.session_count == 1
        release.set()
        await wait_until(lambda: service.session_count == 0, message="the late checker to settle and release")
        assert not service._helper_owners
        await wait_dead(pids[0])
    finally:
        release.set()
        await service.close()


async def test_cancelled_queued_file_read_starts_no_helper(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []
    armed = {"on": False}

    async def before_publish(pid: int) -> None:
        if not armed["on"]:
            return
        pids.append(pid)
        entered.set()
        await release.wait()

    for name in ("one.py", "two.py"):
        (workdir / name).write_text(f"value = {name!r}\n", encoding="utf-8")
    service = start_service(max_sessions=1, hooks=Hooks(before_helper_publish=before_publish))
    first = second = None
    try:
        uid = await opened(service, workdir)
        armed["on"] = True
        first = asyncio.create_task(service.run_file(uid, "one.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        second = asyncio.create_task(service.run_file(uid, "two.py", [], 10))
        await asyncio.sleep(0.05)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        assert (await asyncio.wait_for(first, 20)).ok
        assert len(pids) == 1, "a cancelled queued read must not start another helper"
    finally:
        release.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        await service.close()


async def test_shutdown_cancels_a_blocked_file_read_and_reaps_the_helper(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []
    armed = {"on": False}

    async def before_publish(pid: int) -> None:
        if not armed["on"]:
            return
        pids.append(pid)
        entered.set()
        await release.wait()

    (workdir / "probe.py").write_text("value = 1\n", encoding="utf-8")
    service = start_service(handshake_timeout=30, hooks=Hooks(before_helper_publish=before_publish))
    pending = None
    try:
        uid = await opened(service, workdir)
        armed["on"] = True
        pending = asyncio.create_task(service.run_file(uid, "probe.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        started = time.monotonic()
        await asyncio.wait_for(service.close(), 5)
        assert time.monotonic() - started < 4, "shutdown must not wait for the file deadline"
        assert pids
        await wait_dead(pids[0])
        assert service.session_count == 0
    finally:
        release.set()
        if pending is not None and not pending.done():
            pending.cancel()
        if pending is not None:
            with contextlib.suppress(BaseException):
                await pending


async def test_home_expansion_uses_the_server_environment(
    workdir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "homeprobe.py").write_text("home_ran = True\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    service = start_service()
    try:
        uid = await opened(service, workdir)
        outcome = await service.run_file(uid, "~/homeprobe.py", [], 10)
        assert outcome.ok is True
        assert outcome.file == str((home / "homeprobe.py").resolve())
        assert (await service.execute(uid, "home_ran", 10)).result == "True"
    finally:
        await service.close()


def test_helper_environment_excludes_host_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic")
    monkeypatch.setenv("OPENCODE_USERNAME", "synthetic")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    environment = base_environment()
    assert "OPENCODE_PASSWORD" not in environment
    assert "OPENCODE_USERNAME" not in environment
    assert "HTTP_PROXY" not in environment
    assert "SYSTEMROOT" in environment


async def test_cancelled_shutdown_waiter_keeps_helper_confirmation(workdir: Path) -> None:
    published, allow_publish = asyncio.Event(), asyncio.Event()
    exiting, allow_exit = asyncio.Event(), asyncio.Event()
    armed = {"on": False}

    async def before_publish(_pid: int) -> None:
        if not armed["on"]:
            return
        published.set()
        await allow_publish.wait()

    async def before_exit() -> None:
        if not armed["on"]:
            return
        exiting.set()
        await allow_exit.wait()

    (workdir / "probe.py").write_text("value = 1\n", encoding="utf-8")
    service = start_service(
        handshake_timeout=30,
        hooks=Hooks(before_helper_publish=before_publish, before_helper_exit=before_exit),
    )
    pending = None
    closing = concurrent = None
    try:
        uid = await opened(service, workdir)
        armed["on"] = True
        pending = asyncio.create_task(service.run_file(uid, "probe.py", [], 10))
        await asyncio.wait_for(published.wait(), 10)
        closing = asyncio.create_task(service.close())
        await asyncio.wait_for(exiting.wait(), 10)
        closing.cancel()
        await asyncio.sleep(0.05)
        assert not closing.done(), "a cancelled lifespan must wait for bounded exit confirmation"
        closing.cancel()
        await asyncio.sleep(0.05)
        assert not closing.done(), "a second cancellation must not skip confirmation"
        concurrent = asyncio.create_task(service.close())
        await asyncio.sleep(0.05)
        assert not concurrent.done(), "a concurrent close must join the same shutdown owner"
        assert service._helper_owners, "the helper owner must still confirm its exit"
        allow_exit.set()
        allow_publish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 10)
        await asyncio.wait_for(concurrent, 10)
        await wait_until(lambda: not service._helper_owners, message="the helper to confirm exit")
    finally:
        allow_exit.set()
        allow_publish.set()
        for task in (pending, closing, concurrent):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task


async def test_file_helper_does_not_depend_on_the_chat_directory(workdir: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"where = 'outside'\n")
    missing = workdir / "missing"
    missing.mkdir()
    missing.rmdir()
    service = start_service()
    try:
        path, source = await service._read_script(str(outside), missing)
        assert path == outside.resolve()
        assert source == "where = 'outside'\n"
    finally:
        await service.close()


async def test_second_file_caller_expires_without_a_second_helper(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []
    armed = {"on": False}

    async def before_publish(pid: int) -> None:
        if not armed["on"]:
            return
        pids.append(pid)
        entered.set()
        await release.wait()

    for name in ("one.py", "two.py"):
        (workdir / name).write_text(f"value = {name!r}\n", encoding="utf-8")
    service = start_service(max_sessions=1, handshake_timeout=0.5, hooks=Hooks(before_helper_publish=before_publish))
    first = None
    try:
        uid = await opened(service, workdir)
        armed["on"] = True
        first = asyncio.create_task(service.run_file(uid, "one.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        second = asyncio.create_task(service.run_file(uid, "two.py", [], 10))
        with pytest.raises(FileError):
            await asyncio.wait_for(second, 5)
        assert len(pids) == 1, "a queued caller that expires must not start a helper"
    finally:
        release.set()
        if first is not None:
            with contextlib.suppress(FileError, asyncio.TimeoutError):
                await asyncio.wait_for(first, 5)
            if not first.done():
                first.cancel()
                with contextlib.suppress(BaseException):
                    await first
        await service.close()


async def test_failed_stop_drain_still_consumes_the_pending_spool_once(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    armed: dict[str, str | None] = {"uid": None}

    async def before_confirm(kernel: object) -> None:
        if armed["uid"] is not None and getattr(kernel, "session_id", None) == armed["uid"]:
            entered.set()
            await release.wait()

    service = start_service(max_sessions=2, cleanup_timeout=0.3, hooks=Hooks(before_confirm_exit=before_confirm))
    attempts: list[set[Path]] = []
    real_drop = service._drop_spools

    def counting(paths: set[Path]) -> None:
        if paths:
            attempts.append(set(paths))
        real_drop(paths)

    monkeypatch.setattr(service, "_drop_spools", counting)
    spool: Path | None = None
    try:
        uid_a = await opened(service, workdir)
        assert (await service.execute(uid_a, "42", 10)).ok
        spool = service._slots[uid_a].kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic", encoding="utf-8")
        with capture.open("rb"):
            await service.stop(uid_a)
        assert spool.is_dir() and not attempts
        uid_b = await opened(service, workdir)
        assert (await service.execute(uid_b, "1", 10)).ok
        armed["uid"] = uid_b
        with pytest.raises(CleanupIncomplete):
            await service.stop(uid_b)
        assert attempts == [{spool}] and not spool.exists(), "a failed drain still consumes one retry"
        assert uid_b in service._slots, "an unconfirmed worker keeps its slot"
    finally:
        release.set()
        if spool is not None:
            shutil.rmtree(spool, ignore_errors=True)
        await service.close()


async def test_close_starts_worker_termination_before_its_first_await(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        assert (await service.execute(uid, "1", 10)).ok
        kernel = service._slots[uid].kernel
        coroutine = service.close()
        coroutine.send(None)  # run the synchronous shutdown part up to its first await
        try:
            assert kernel.is_closing, "shutdown must begin termination before yielding"
        finally:
            coroutine.close()
    finally:
        await service.close()


async def test_execution_reports_kernel_workdir_type_and_json(workdir: Path) -> None:
    service = start_service()
    try:
        uid = await opened(service, workdir)
        outcome = await service.execute(uid, '{"a": 1}', 10)
        assert outcome.result == "{'a': 1}"
        assert outcome.result_type == "dict" and outcome.result_json == '{"a": 1}'
        assert outcome.kernel_id and len(outcome.kernel_id) == 8
        assert outcome.workdir == str(workdir)
        same = await service.execute(uid, "1", 10)
        assert same.kernel_id == outcome.kernel_id
        await service.reset(uid)
        fresh = await service.execute(uid, "1", 10)
        assert fresh.kernel_id != outcome.kernel_id and fresh.fresh_kernel is True
        assert fresh.workdir == str(workdir)
    finally:
        await service.close()


async def test_idle_worker_is_stopped_after_the_ttl(workdir: Path) -> None:
    service = start_service(idle_timeout=0.3)
    try:
        uid = await opened(service, workdir)
        first = await service.execute(uid, "import os\nmarker = 1\nos.getpid()", 10)
        pid = int(first.result or 0)
        await wait_until(lambda: service.session_count == 0, timeout_seconds=5, message="the idle worker to expire")
        await wait_dead(pid)
        with pytest.raises(InvalidSession):
            await service.execute(uid, "1", 10)
        reopened = await opened(service, workdir)
        fresh = await service.execute(reopened, "'marker' in globals()", 10)
        assert fresh.fresh_kernel is True and fresh.result == "False"
    finally:
        await service.close()


async def test_ttl_does_not_kill_an_active_cell(workdir: Path) -> None:
    ready, release = workdir / "ready", workdir / "release"
    service = start_service(idle_timeout=0.3)
    running = None
    try:
        uid = await opened(service, workdir)
        first = await service.execute(uid, "import os\nos.getpid()", 10)
        assert first.ok and first.result is not None
        kernel_pid = int(first.result)
        kernel = service._slots[uid].kernel
        code = (
            "import time\n"
            f"open({str(ready)!r}, 'w').write('1')\n"
            f"while not __import__('os').path.exists({str(release)!r}):\n"
            "    time.sleep(0.01)\n"
            "sentinel = 'alive'\n"
            "sentinel\n"
        )
        running = asyncio.create_task(service.execute(uid, code, 10))
        await wait_until(ready.exists, message="the held cell")
        await asyncio.sleep(0.6)
        assert service.session_count == 1, "TTL must not kill an executing cell"
        release.write_text("1", encoding="utf-8")
        held = await asyncio.wait_for(running, 10)
        assert held.ok and held.result == "'alive'", "the held cell must return its value"

        # Immediately after completion the same UID and kernel still hold the
        # namespace; only the later idle expiry retires them.
        immediate = await service.execute(uid, "(sentinel, os.getpid())", 10)
        assert immediate.ok and immediate.fresh_kernel is False
        assert ast.literal_eval(str(immediate.result)) == ("alive", kernel_pid)
        assert service._slots[uid].kernel is kernel
        await wait_until(
            lambda: service.session_count == 0, timeout_seconds=5, message="the worker to expire after completion"
        )
        with pytest.raises(InvalidSession):
            await service.execute(uid, "1", 10)
    finally:
        release.write_text("1", encoding="utf-8")
        if running is not None and not running.done():
            running.cancel()
            with contextlib.suppress(BaseException):
                await running
        await service.close()


async def test_stale_idle_claim_does_not_stop_a_rearmed_worker(workdir: Path) -> None:
    service = start_service(idle_timeout=10)
    try:
        uid = await opened(service, workdir)
        first = await service.execute(uid, "marker = 1\nimport os\nos.getpid()", 10)
        pid = int(first.result or 0)
        slot = service._slots[uid]
        kernel, generation = slot.kernel, slot.generation
        service._idle_expired(slot, generation)  # schedules the deferred claim
        service._arm_idle(slot)  # a completing cell installs a fresh window
        await asyncio.sleep(0.05)  # drain the stale claim
        assert service.session_count == 1 and slot.kernel is kernel
        assert (await service.execute(uid, "marker", 10)).result == "1"
        assert int((await service.execute(uid, "os.getpid()", 10)).result or 0) == pid
    finally:
        await service.close()
