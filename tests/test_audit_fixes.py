"""Regressions for the completion audit: lifecycle, capture, diagnostics and file preflight."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import wait_dead, wait_until
from python_repl_mcp._helper import base_environment
from python_repl_mcp.config import Config, Hooks
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    FileError,
    SessionDirectoryUnavailable,
    StartupFailed,
)
from python_repl_mcp.opencode import OpenCode
from python_repl_mcp.protocol import MAX_FRAME_BYTES
from python_repl_mcp.service import ReplService

pytestmark = pytest.mark.anyio
REPO_ROOT = Path(__file__).resolve().parents[1]


def start_service(workdir: Path, **kwargs: object) -> ReplService:
    return ReplService(Config(workdir=workdir, **kwargs))  # type: ignore[arg-type]


async def test_failed_reset_releases_only_confirmed_capacity(workdir: Path) -> None:
    state = {"fail": False}

    async def after_spawn(_kernel: object) -> None:
        if state["fail"]:
            raise OSError("injected launch failure")

    service = start_service(workdir, max_sessions=1, hooks=Hooks(after_spawn=after_spawn))
    try:
        state["fail"] = True
        with pytest.raises(StartupFailed):
            await service.reset("cold")
        assert service.session_count == 0, "a failed cold reset must release its reserved slot"
        state["fail"] = False
        assert (await service.execute("other", "1", 10)).result == "1"
        await service.stop("other")

        assert (await service.execute("a", "kept = 'a'", 10)).ok
        state["fail"] = True
        with pytest.raises(StartupFailed):
            await service.reset("a")
        assert service.session_count == 0, "a confirmed rollback no longer owns capacity"
        state["fail"] = False
        assert (await service.execute("b", "42", 10)).result == "42"
    finally:
        await service.close()


async def test_unconfirmed_reset_cleanup_keeps_its_capacity(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def before_confirm(_kernel: object) -> None:
        entered.set()
        await release.wait()

    service = start_service(
        workdir,
        max_sessions=1,
        cleanup_timeout=0.3,
        hooks=Hooks(before_confirm_exit=before_confirm),
    )
    try:
        assert (await service.execute("a", "1", 10)).ok
        reset = asyncio.create_task(service.reset("a"))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            with pytest.raises(CapacityExceeded):
                await service.execute("b", "1", 10)
            with pytest.raises(CleanupIncomplete):
                await asyncio.wait_for(reset, 10)
        finally:
            release.set()
        assert service.session_count == 1, "an unconfirmed tree must keep its slot"
    finally:
        release.set()
        await service.close()


async def test_spool_is_attempted_once_per_operating_operation(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = start_service(workdir, max_sessions=1)
    attempts: list[set[Path]] = []
    real_drop = service._drop_spools

    def counting(paths: set[Path]) -> None:
        if paths:
            attempts.append(set(paths))
        real_drop(paths)

    monkeypatch.setattr(service, "_drop_spools", counting)
    spool: Path | None = None
    try:
        assert (await service.execute("a", "42", 10)).ok
        spool = service._slots["a"].kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic", encoding="utf-8")
        with capture.open("rb"):
            await service.stop("a")  # the path is retained during this operation
            assert attempts == []
            await service.stop("a")  # one attempt, still locked, logged and dropped
            assert attempts == [{spool}]
            assert not service._retained_spools
            await service.stop("absent")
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
    armed = False

    async def before_confirm(kernel: object) -> None:
        if armed and getattr(kernel, "session_id", None) == "b":
            entered.set()
            await release.wait()

    service = start_service(workdir, hooks=Hooks(before_confirm_exit=before_confirm))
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
        assert (await service.execute("a", "42", 10)).ok
        spool = service._slots["a"].kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic", encoding="utf-8")
        with capture.open("rb"):
            await service.stop("a")
        assert spool.is_dir() and not attempts
        assert (await service.execute("b", "1", 10)).ok
        armed = True
        stopping = asyncio.create_task(service.stop("b"))
        await asyncio.wait_for(entered.wait(), 10)
        await service.stop("absent")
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
    service = start_service(workdir)
    try:
        pid = (await service.execute("a", "import os\nmarker = 42\nos.getpid()", 10)).result
        code = (
            'print("before exception")\n'
            'error = RuntimeError("original")\n'
            "error.lineno = True\n"
            "error.offset = True\n"
            "error.text = 123\n"
            "raise error\n"
        )
        outcome = await service.execute("a", code, 10)
        assert outcome.error_code == "ExecutionError"
        assert outcome.error_type == "RuntimeError"
        assert "before exception" in outcome.stdout
        assert outcome.capture_complete is True
        assert outcome.error_line is None and outcome.error_offset is None
        state = await service.execute("a", "(marker, os.getpid())", 10)
        assert state.result == f"(42, {pid})"
    finally:
        await service.close()


async def test_unrepresentable_repr_with_hostile_class_metadata(workdir: Path) -> None:
    service = start_service(workdir)
    try:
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
        outcome = await service.execute("a", unreadable, 10)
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
        long_outcome = await service.execute("a", long_name, 10)
        assert long_outcome.ok is True
        assert long_outcome.result is not None
        assert long_outcome.result.startswith("<unrepresentable ") and len(long_outcome.result) <= 8192
        assert long_outcome.capture_complete is True
    finally:
        await service.close()


async def test_python_flush_failure_keeps_state_and_restores_both_tables(workdir: Path) -> None:
    service = start_service(workdir)
    try:
        code = (
            "import sys\n"
            "class Wrapper:\n"
            "    def flush(self):\n"
            "        raise RuntimeError('flush boom')\n"
            "sys.stdout = Wrapper()\n"
            "state = 'kept'\n"
        )
        outcome = await service.execute("a", code, 10)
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
        restored = await service.execute("a", check, 10)
        assert restored.ok is True
        assert "native-after" in restored.stdout and restored.capture_complete is True
        assert ast.literal_eval(str(restored.result)) == (True, "kept")
    finally:
        await service.close()


async def test_compile_recursion_is_a_structured_python_error(workdir: Path) -> None:
    service = start_service(workdir)
    try:
        pid = (await service.execute("a", "import os\nmarker = 'kept'\nos.getpid()", 10)).result
        outcome = await service.execute("a", "+".join(["1"] * 1000), 10)
        assert outcome.error_code == "ExecutionError"
        assert outcome.error_type == "RecursionError"
        state = await service.execute("a", "(marker, os.getpid())", 10)
        assert state.result == f"('kept', {pid})"
    finally:
        await service.close()


@pytest.mark.parametrize("extra", [1, 2, 3], ids=["plus-1", "plus-2", "plus-3"])
async def test_ascii_file_just_over_the_frame_budget_is_a_file_error(workdir: Path, extra: int) -> None:
    script = workdir / f"over{extra}.py"
    script.write_bytes(b"#" * (MAX_FRAME_BYTES + extra))
    service = start_service(workdir)
    try:
        with pytest.raises(FileError):
            await service.run_file("a", script.name, [], 10)
        assert service.session_count == 0
    finally:
        await service.close()


async def test_nul_in_a_file_path_is_a_file_error(workdir: Path) -> None:
    service = start_service(workdir)
    try:
        with pytest.raises(FileError):
            await service.run_file("a", "broken\x00.py", [], 10)
        assert service.session_count == 0
    finally:
        await service.close()


async def test_file_preflight_deadline_excludes_a_late_helper(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []

    async def before_publish(pid: int) -> None:
        pids.append(pid)
        entered.set()
        await release.wait()

    script = workdir / "probe.py"
    script.write_text("value = 'probe'\n", encoding="utf-8")
    service = start_service(workdir, handshake_timeout=0.5, hooks=Hooks(before_helper_publish=before_publish))
    pending = None
    try:
        pending = asyncio.create_task(service.run_file("a", "probe.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        with pytest.raises(FileError):
            await asyncio.wait_for(pending, 10)
        assert service.session_count == 0
        assert pids, "the helper was spawned before its deadline"
        release.set()
        await wait_until(lambda: not service._file_readers, message="the late file helper to be reaped")
        await wait_dead(pids[0])
        assert service.session_count == 0
        service._config = replace(service._config, handshake_timeout=15.0)
        assert (await service.run_file("a", "probe.py", [], 10)).ok
    finally:
        release.set()
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending
        await service.close()


async def test_cancelled_queued_file_read_starts_no_helper(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []

    async def before_publish(pid: int) -> None:
        pids.append(pid)
        entered.set()
        await release.wait()

    for name in ("one.py", "two.py"):
        (workdir / name).write_text(f"value = {name!r}\n", encoding="utf-8")
    service = start_service(workdir, max_sessions=1, hooks=Hooks(before_helper_publish=before_publish))
    first = second = None
    try:
        first = asyncio.create_task(service.run_file("a", "one.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        second = asyncio.create_task(service.run_file("b", "two.py", [], 10))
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


async def test_cancelled_queued_lookup_starts_no_helper(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def reply(_host: OpenCode, chat: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        calls.append(chat)
        entered.set()
        await release.wait()
        return json.dumps({"data": {"id": chat, "location": {"directory": str(workdir)}}}).encode()

    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic")
    monkeypatch.setattr(OpenCode, "_session_reply", reply)
    for name in ("one.py", "two.py"):
        (workdir / name).write_text(f"value = {name!r}\n", encoding="utf-8")
    service = start_service(
        workdir,
        max_sessions=1,
        opencode=OpenCode("http://127.0.0.1:1", Path("C:/synthetic/opencode.exe")),
        handshake_timeout=10,
    )
    first = second = None
    try:
        first = asyncio.create_task(service.run_file("a", "one.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        second = asyncio.create_task(service.run_file("b", "two.py", [], 10))
        await asyncio.sleep(0.05)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        assert (await asyncio.wait_for(first, 20)).ok
        assert calls == ["a"], "a cancelled queued lookup must not resolve another directory"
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

    async def before_publish(pid: int) -> None:
        pids.append(pid)
        entered.set()
        await release.wait()

    (workdir / "probe.py").write_text("value = 1\n", encoding="utf-8")
    service = start_service(workdir, handshake_timeout=30, hooks=Hooks(before_helper_publish=before_publish))
    pending = None
    try:
        pending = asyncio.create_task(service.run_file("a", "probe.py", [], 10))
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


@pytest.mark.skipif(os.name != "nt", reason="drive-relative paths are a Windows form")
async def test_standalone_drive_relative_path_keeps_the_server_drive_context() -> None:
    repo_target = REPO_ROOT / "target"
    if os.path.splitdrive(str(repo_target))[0].lower() == "c:":
        pytest.skip("the repository is on the same drive as the scratch context")
    scratch = Path("C:/TMP/opencode")
    if not os.path.isdir(scratch):  # noqa: ASYNC240 - fixture check
        pytest.skip("the C: scratch directory is unavailable")
    repo_target.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="audit-drive-work-", dir=repo_target))
    c_directory = Path(tempfile.mkdtemp(prefix="audit-c-drive-", dir=scratch))
    (c_directory / "probe.py").write_text("where = 'c-drive'\n", encoding="utf-8")
    original = os.getcwd()
    service = start_service(work)
    try:
        os.chdir(c_directory)  # set this process's C: current directory
        os.chdir(work)  # the process cwd is now on the repository drive
        outcome = await service.run_file("a", "C:probe.py", [], 10)
        assert outcome.ok is True
        assert outcome.file == str((c_directory / "probe.py").resolve())
        assert (await service.execute("a", "where", 10)).result == "'c-drive'"
    finally:
        os.chdir(original)
        await service.close()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(c_directory, ignore_errors=True)


async def test_home_expansion_uses_the_server_environment(
    workdir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "homeprobe.py").write_text("home_ran = True\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    service = start_service(workdir)
    try:
        outcome = await service.run_file("a", "~/homeprobe.py", [], 10)
        assert outcome.ok is True
        assert outcome.file == str((home / "homeprobe.py").resolve())
        assert (await service.execute("a", "home_ran", 10)).result == "True"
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


async def test_lookup_caller_deadline_bounds_a_stalled_checker(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []

    async def reply(_host: OpenCode, chat: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        return json.dumps({"data": {"id": chat, "location": {"directory": str(workdir)}}}).encode()

    async def before_publish(pid: int) -> None:
        pids.append(pid)
        entered.set()
        await release.wait()

    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic")
    monkeypatch.setattr(OpenCode, "_session_reply", reply)
    service = start_service(
        workdir,
        max_sessions=1,
        opencode=OpenCode("http://127.0.0.1:1", Path("C:/synthetic/opencode.exe")),
        handshake_timeout=0.5,
        hooks=Hooks(before_helper_publish=before_publish),
    )
    try:
        started = time.monotonic()
        with pytest.raises(SessionDirectoryUnavailable):
            await asyncio.wait_for(service.execute("a", "1", 10), 3)
        assert time.monotonic() - started < 3, "the tool waiter must not outlive its deadline"
        assert entered.is_set(), "the checker was published"
        assert not release.is_set(), "the error must arrive while publication is still gated"
        assert service.session_count == 0
        release.set()
        await wait_until(lambda: not service._tasks, message="the late checker owner to finish")
        await wait_dead(pids[0])
    finally:
        release.set()
        await service.close()


async def test_cancelled_lookup_caller_skips_the_directory_check(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    checks: list[Path] = []

    async def reply(_host: OpenCode, chat: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        entered.set()
        await release.wait()
        return json.dumps({"data": {"id": chat, "location": {"directory": str(workdir)}}}).encode()

    async def is_directory(_host: OpenCode, path: Path, _dispatcher: Path, _deadline: float) -> bool:
        checks.append(path)
        return True

    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic")
    monkeypatch.setattr(OpenCode, "_session_reply", reply)
    monkeypatch.setattr(OpenCode, "_is_directory", is_directory)
    service = start_service(
        workdir,
        max_sessions=1,
        opencode=OpenCode("http://127.0.0.1:1", Path("C:/synthetic/opencode.exe")),
        handshake_timeout=10,
    )
    caller = None
    try:
        caller = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 10)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        release.set()
        await wait_until(lambda: not service._tasks, message="the abandoned lookup owner to finish")
        assert checks == [], "an abandoned caller must not start the next helper stage"
    finally:
        release.set()
        if caller is not None and not caller.done():
            caller.cancel()
            with contextlib.suppress(BaseException):
                await caller
        await service.close()


async def test_cancelled_shutdown_waiter_keeps_helper_confirmation(workdir: Path) -> None:
    published, allow_publish = asyncio.Event(), asyncio.Event()
    exiting, allow_exit = asyncio.Event(), asyncio.Event()

    async def before_publish(_pid: int) -> None:
        published.set()
        await allow_publish.wait()

    async def before_exit() -> None:
        exiting.set()
        await allow_exit.wait()

    (workdir / "probe.py").write_text("value = 1\n", encoding="utf-8")
    service = start_service(
        workdir,
        handshake_timeout=30,
        hooks=Hooks(before_helper_publish=before_publish, before_helper_exit=before_exit),
    )
    pending = None
    closing = concurrent = None
    try:
        pending = asyncio.create_task(service.run_file("a", "probe.py", [], 10))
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
        assert service._file_readers, "the helper owner must still confirm its exit"
        allow_exit.set()
        allow_publish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, 10)
        await asyncio.wait_for(concurrent, 10)
        await wait_until(lambda: not service._file_readers, message="the helper to confirm exit")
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
    service = start_service(workdir)
    try:
        path, source = await service._read_script(str(outside), missing)
        assert path == outside.resolve()
        assert source == "where = 'outside'\n"
    finally:
        await service.close()


async def test_second_file_caller_expires_without_a_second_helper(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    pids: list[int] = []

    async def before_publish(pid: int) -> None:
        pids.append(pid)
        entered.set()
        await release.wait()

    for name in ("one.py", "two.py"):
        (workdir / name).write_text(f"value = {name!r}\n", encoding="utf-8")
    service = start_service(
        workdir, max_sessions=1, handshake_timeout=0.5, hooks=Hooks(before_helper_publish=before_publish)
    )
    first = None
    try:
        first = asyncio.create_task(service.run_file("a", "one.py", [], 10))
        await asyncio.wait_for(entered.wait(), 10)
        second = asyncio.create_task(service.run_file("b", "two.py", [], 10))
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
    armed = False

    async def before_confirm(kernel: object) -> None:
        if armed and getattr(kernel, "session_id", None) == "b":
            entered.set()
            await release.wait()

    service = start_service(
        workdir, max_sessions=2, cleanup_timeout=0.3, hooks=Hooks(before_confirm_exit=before_confirm)
    )
    attempts: list[set[Path]] = []
    real_drop = service._drop_spools

    def counting(paths: set[Path]) -> None:
        if paths:
            attempts.append(set(paths))
        real_drop(paths)

    monkeypatch.setattr(service, "_drop_spools", counting)
    spool: Path | None = None
    try:
        assert (await service.execute("a", "42", 10)).ok
        spool = service._slots["a"].kernel._tempdir
        assert spool is not None
        capture = spool / "locked-output.txt"
        capture.write_text("synthetic", encoding="utf-8")
        with capture.open("rb"):
            await service.stop("a")
        assert spool.is_dir() and not attempts
        assert (await service.execute("b", "1", 10)).ok
        armed = True
        with pytest.raises(CleanupIncomplete):
            await service.stop("b")
        assert attempts == [{spool}] and not spool.exists(), "a failed drain still consumes one retry"
        assert "b" in service._slots, "an unconfirmed worker keeps its slot"
    finally:
        release.set()
        if spool is not None:
            shutil.rmtree(spool, ignore_errors=True)
        await service.close()


async def test_shutdown_prevents_a_reset_lookup_from_starting_the_checker(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    checks: list[Path] = []

    async def reply(_host: OpenCode, chat: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        entered.set()
        await release.wait()
        return json.dumps({"data": {"id": chat, "location": {"directory": str(workdir)}}}).encode()

    async def is_directory(_host: OpenCode, path: Path, _dispatcher: Path, _deadline: float) -> bool:
        checks.append(path)
        return True

    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic")
    monkeypatch.setattr(OpenCode, "_session_reply", reply)
    monkeypatch.setattr(OpenCode, "_is_directory", is_directory)
    service = start_service(
        workdir,
        max_sessions=1,
        opencode=OpenCode("http://127.0.0.1:1", Path("C:/synthetic/opencode.exe")),
        handshake_timeout=10,
    )
    reset = closing = None
    try:
        reset = asyncio.create_task(service.reset("a"))
        await asyncio.wait_for(entered.wait(), 10)
        closing = asyncio.create_task(service.close())
        await wait_until(lambda: service.closed, message="shutdown admission")
        release.set()
        with pytest.raises(SessionDirectoryUnavailable):
            await asyncio.wait_for(reset, 10)
        await asyncio.wait_for(closing, 10)
        assert checks == [], "shutdown must not start the directory checker"
        assert service.session_count == 0
    finally:
        release.set()
        for task in (reset, closing):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task


async def test_close_starts_worker_termination_before_its_first_await(workdir: Path) -> None:
    service = start_service(workdir)
    try:
        assert (await service.execute("a", "1", 10)).ok
        kernel = service._slots["a"].kernel
        coroutine = service.close()
        coroutine.send(None)  # run the synchronous shutdown part up to its first await
        try:
            assert kernel.is_closing, "shutdown must begin termination before yielding"
        finally:
            coroutine.close()
    finally:
        await service.close()


async def test_execution_reports_kernel_workdir_type_and_json(workdir: Path) -> None:
    service = start_service(workdir)
    try:
        outcome = await service.execute("a", '{"a": 1}', 10)
        assert outcome.result == "{'a': 1}"
        assert outcome.result_type == "dict" and outcome.result_json == '{"a": 1}'
        assert outcome.kernel_id and len(outcome.kernel_id) == 8
        assert outcome.workdir == str(workdir)
        same = await service.execute("a", "1", 10)
        assert same.kernel_id == outcome.kernel_id
        await service.reset("a")
        fresh = await service.execute("a", "1", 10)
        assert fresh.kernel_id != outcome.kernel_id and fresh.fresh_kernel is True
    finally:
        await service.close()


async def test_idle_worker_is_stopped_after_the_ttl(workdir: Path) -> None:
    service = start_service(workdir, idle_timeout=0.3)
    try:
        first = await service.execute("a", "import os\nmarker = 1\nos.getpid()", 10)
        pid = int(first.result or 0)
        await wait_until(lambda: service.session_count == 0, timeout_seconds=5, message="the idle worker to expire")
        await wait_dead(pid)
        fresh = await service.execute("a", "'marker' in globals()", 10)
        assert fresh.fresh_kernel is True and fresh.result == "False"
    finally:
        await service.close()


async def test_ttl_does_not_kill_an_active_cell(workdir: Path) -> None:
    ready, release = workdir / "ready", workdir / "release"
    service = start_service(workdir, idle_timeout=0.3)
    running = None
    try:
        assert (await service.execute("a", "import os\nos.getpid()", 10)).ok
        code = (
            "import time\n"
            f"open({str(ready)!r}, 'w').write('1')\n"
            f"while not __import__('os').path.exists({str(release)!r}):\n"
            "    time.sleep(0.01)\n"
        )
        running = asyncio.create_task(service.execute("a", code, 10))
        await wait_until(ready.exists, message="the held cell")
        await asyncio.sleep(0.6)
        assert service.session_count == 1, "TTL must not kill an executing cell"
        release.write_text("1", encoding="utf-8")
        await asyncio.wait_for(running, 10)
        await wait_until(
            lambda: service.session_count == 0, timeout_seconds=5, message="the worker to expire after completion"
        )
    finally:
        release.write_text("1", encoding="utf-8")
        if running is not None and not running.done():
            running.cancel()
            with contextlib.suppress(BaseException):
                await running
        await service.close()


async def test_ttl_arms_after_a_cancelled_startup_waiter(workdir: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def before_publish(_kernel: object, _transport: object) -> None:
        entered.set()
        await release.wait()

    service = start_service(workdir, idle_timeout=0.3, hooks=Hooks(before_transport_publish=before_publish))
    waiter = None
    try:
        waiter = asyncio.create_task(service.execute("a", "1", 10))
        await asyncio.wait_for(entered.wait(), 10)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await wait_until(
            lambda: bool(service._slots.get("a") and service._slots["a"].kernel.is_ready),
            timeout_seconds=10,
            message="the cancelled startup to become ready",
        )
        await wait_until(lambda: service.session_count == 0, timeout_seconds=5, message="the started worker to expire")
    finally:
        release.set()
        if waiter is not None and not waiter.done():
            waiter.cancel()
            with contextlib.suppress(BaseException):
                await waiter
        await service.close()


async def test_stale_idle_claim_does_not_stop_a_rearmed_worker(workdir: Path) -> None:
    service = start_service(workdir, idle_timeout=10)
    try:
        first = await service.execute("a", "marker = 1\nimport os\nos.getpid()", 10)
        pid = int(first.result or 0)
        slot = service._slots["a"]
        kernel, generation = slot.kernel, slot.generation
        service._idle_expired(slot, generation)  # schedules the deferred claim
        service._arm_idle(slot)  # a completing cell installs a fresh window
        await asyncio.sleep(0.05)  # drain the stale claim
        assert service.session_count == 1 and slot.kernel is kernel
        assert (await service.execute("a", "marker", 10)).result == "1"
        assert int((await service.execute("a", "os.getpid()", 10)).result or 0) == pid
    finally:
        await service.close()
