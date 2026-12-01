"""Open-session startup ownership: held helpers, cancellation, cleanup and rollback.

These are service-level regressions for the reservation rules: a UID is only
published for a ready worker, and a reservation stays charged until the helper or
startup cleanup it covers has actually confirmed its exit.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from conftest import wait_until
from python_repl_mcp._helper import ExitUnconfirmed
from python_repl_mcp.config import Config, Hooks
from python_repl_mcp.errors import (
    CapacityExceeded,
    CleanupIncomplete,
    InvalidSession,
    SessionDirectoryUnavailable,
    ShuttingDown,
    StartupFailed,
)
from python_repl_mcp.kernel import Kernel
from python_repl_mcp.service import ReplService, SlotState

pytestmark = pytest.mark.anyio


def service_for(**kwargs: object) -> ReplService:
    return ReplService(Config(**kwargs))  # type: ignore[arg-type]


def launchers() -> list[int]:
    """Worker launchers are direct children of this test process."""
    return [
        process.pid
        for process in psutil.Process().children(recursive=True)
        if "launcher.py" in " ".join(process.cmdline() or [])
    ]


async def test_cancelled_open_keeps_its_reservation_until_the_helper_confirms(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    helper_pids: list[int] = []

    async def hold(_pid: int) -> None:
        helper_pids.append(_pid)
        entered.set()
        await release.wait()

    service = service_for(
        max_sessions=1,
        handshake_timeout=30,
        idle_timeout=0,
        hooks=Hooks(before_helper_publish=hold),
    )
    caller = asyncio.create_task(service.open_session(str(tmp_path)))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        # The abandoned helper still owns the only slot: neither a second helper
        # nor a second reservation may enter while its exit is unconfirmed.
        assert service.session_count == 1
        assert len(service._helper_owners) == 1
        with pytest.raises(CapacityExceeded):
            await service.open_session(str(tmp_path))
        assert len(helper_pids) == 1, "a second directory check must not start"

        release.set()
        await wait_until(lambda: service.session_count == 0, message="the abandoned helper to confirm exit")
        assert not service._helper_owners
        assert launchers() == [], "a cancelled open must never leave a worker behind"

        # Capacity is usable again only after that confirmed release.
        opened = await service.open_session(str(tmp_path))
        assert service.session_count == 1
        outcome = await service.execute(opened.session_uid, "value = 6 * 7\nvalue", 20)
        assert outcome.ok and outcome.result == "42"
        await service.stop(opened.session_uid)
        await wait_until(lambda: launchers() == [], message="the replacement worker to exit")
    finally:
        release.set()
        if not caller.done():
            caller.cancel()
        with contextlib.suppress(BaseException):
            await caller
        await asyncio.wait_for(service.close(), 30)


async def test_unconfirmed_directory_check_keeps_capacity_and_blocks_later_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unconfirmed(_path: Path) -> None:
        raise ExitUnconfirmed("helper exit was not confirmed")

    service = service_for(max_sessions=1, idle_timeout=0)
    monkeypatch.setattr(service, "_check_directory", unconfirmed)
    try:
        with pytest.raises(SessionDirectoryUnavailable):
            await service.open_session(str(tmp_path))
        assert service.session_count == 1, "an unconfirmed helper must keep its reservation"
        # Fail closed rather than guess: no further check may launch past it.
        for _ in range(2):
            with pytest.raises(SessionDirectoryUnavailable):
                await service.open_session(str(tmp_path))
        assert service.session_count == 1
        assert launchers() == []
    finally:
        await asyncio.wait_for(service.close(), 30)


async def test_shutdown_during_a_held_directory_helper_starts_no_worker(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(_pid: int) -> None:
        entered.set()
        await release.wait()

    service = service_for(handshake_timeout=30, idle_timeout=0, hooks=Hooks(before_helper_publish=hold))
    caller = asyncio.create_task(service.open_session(str(tmp_path)))
    await asyncio.wait_for(entered.wait(), 10)
    try:
        await asyncio.wait_for(service.close(), 30)
    finally:
        release.set()
    with pytest.raises((asyncio.CancelledError, ShuttingDown)):
        await caller
    assert service.session_count == 0
    assert not service._helper_owners
    assert launchers() == []


async def test_late_startup_rollback_releases_capacity_after_uncertainty(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(_kernel: object, _transport: object) -> None:
        entered.set()
        await release.wait()

    service = service_for(
        handshake_timeout=0.1,
        cleanup_timeout=0.5,
        idle_timeout=0,
        hooks=Hooks(before_transport_publish=hold),
    )
    caller = asyncio.create_task(service.open_session(str(tmp_path)))
    await asyncio.wait_for(entered.wait(), 10)
    try:
        with pytest.raises(StartupFailed):
            await asyncio.wait_for(caller, 10)
        # The spawn owner is still unresolved, so the slot stays charged.
        assert service.session_count == 1
        slot = service._slots[next(iter(service._slots))]
        assert slot.kernel.start_task is not None
        assert not slot.kernel.is_ready

        # Witness the initial cleanup actually failing while the spawn is held:
        # this is the uncertain state whose later rollback must release the slot.
        close_task = slot.kernel._close_task
        assert close_task is not None
        with pytest.raises(CleanupIncomplete):
            await asyncio.wait_for(asyncio.shield(close_task), 10)
        assert not slot.kernel.is_closed
        assert service.session_count == 1

        release.set()
        await wait_until(lambda: service.session_count == 0, message="late startup rollback to release the slot")
        assert slot.kernel.is_closed
        assert launchers() == [], "the rolled-back launcher must not survive"
    finally:
        release.set()
        await asyncio.wait_for(service.close(), 30)


async def test_directory_that_disappears_between_check_and_spawn_fails_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "vanishing"
    target.mkdir()
    service = service_for()
    real_check = service._check_directory

    async def check_then_remove(path: Path) -> None:
        await real_check(path)
        path.rmdir()  # noqa: ASYNC240 - the check boundary is synchronous by design

    monkeypatch.setattr(service, "_check_directory", check_then_remove)
    try:
        with pytest.raises(StartupFailed):
            await service.open_session(str(target))
        assert not target.exists()
        assert service.session_count == 0
        assert launchers() == [], "a vanished directory must fail without a fallback worker"
    finally:
        await service.close()


@pytest.mark.parametrize(
    ("trigger", "operation"),
    [("crash", "reset"), ("crash", "run_file"), ("ttl", "run_file")],
    ids=["crash-reset", "crash-run_file", "ttl-run_file"],
)
async def test_confirmed_retirement_rejects_a_late_call(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, trigger: str, operation: str
) -> None:
    # The TTL path runs the same probe through a real idle-eviction stop, not a
    # separate harness: the eviction lifecycle must not exempt its dying kernel.
    service = service_for(idle_timeout=0.25 if trigger == "ttl" else 0)
    (workdir / "probe.py").write_text("late_ran = True\n", encoding="utf-8")
    reads: list[str] = []
    real_read = service._read_script

    async def counting_read(file_path: str, directory: Path) -> tuple[Path, str]:
        reads.append(file_path)
        return await real_read(file_path, directory)

    monkeypatch.setattr(service, "_read_script", counting_read)

    probes: list[asyncio.Task[object]] = []
    armed = {"on": False}
    uids: list[str] = []
    original_release = Kernel._release

    def release_then_probe(kernel: Kernel) -> None:
        original_release(kernel)
        if not armed["on"]:
            return
        # Same turn, immediately after the real exit was confirmed: the slot is
        # still present until its done callback runs.
        armed["on"] = False
        loop = asyncio.get_running_loop()
        if operation == "reset":
            probes.append(loop.create_task(service.reset(uids[0])))
        else:
            probes.append(loop.create_task(service.run_file(uids[0], "probe.py", [], 10)))

    monkeypatch.setattr(Kernel, "_release", release_then_probe)
    try:
        uid = (await service.open_session(str(workdir))).session_uid
        uids.append(uid)
        kernel = service._slots[uid].kernel
        armed["on"] = True
        if trigger == "crash":
            death = await service.execute(uid, "import os\nos._exit(17)", 10)
            assert death.error_code == "WorkerDied"
        await wait_until(lambda: bool(probes), timeout_seconds=10, message="the confirmed-retirement probe")
        assert kernel.is_closed, "the probe must run after real confirmation"
        with pytest.raises(InvalidSession):
            await asyncio.wait_for(probes[0], 10)
        assert reads == [], "a retired UID must not read or execute a script"
        await wait_until(lambda: service.session_count == 0, message="the retired slot to be removed")
        assert launchers() == []
    finally:
        for probe in probes:
            if not probe.done():
                probe.cancel()
                with contextlib.suppress(BaseException):
                    await probe
        await service.close()


@pytest.mark.parametrize("queue_stop", [False, True], ids=["file-only", "queued-stop"])
async def test_unconfirmed_reset_retirement_rejects_a_late_file_call(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, queue_stop: bool
) -> None:
    """A reset that never confirmed its replacement still retires the UID once the
    old spawn finally exits, even though no lifecycle owner remains. The queued-stop
    variant admits a real stop just before that confirmation and holds its body, so
    the file call must already see the stop's state, not the stale RESETTING."""
    gate, entered = asyncio.Event(), asyncio.Event()
    armed = {"on": False}
    target: dict[str, Kernel | None] = {"kernel": None}

    async def hold(_kernel: object, _transport: object) -> None:
        if not armed["on"]:
            return
        entered.set()
        await gate.wait()

    service = service_for(
        cleanup_timeout=0.5,
        hooks=Hooks(before_transport_publish=hold),
    )
    (workdir / "probe.py").write_text("late_ran = True\n", encoding="utf-8")
    reads: list[str] = []
    real_read = service._read_script

    async def counting_read(file_path: str, directory: Path) -> tuple[Path, str]:
        reads.append(file_path)
        return await real_read(file_path, directory)

    monkeypatch.setattr(service, "_read_script", counting_read)

    body_entered, hold_body = asyncio.Event(), asyncio.Event()
    stop_task: asyncio.Task[None] | None = None
    if queue_stop:
        real_do_stop = service._do_stop

        async def paused_do_stop(slot: object) -> None:
            body_entered.set()
            await hold_body.wait()
            await real_do_stop(slot)  # type: ignore[arg-type]

        monkeypatch.setattr(service, "_do_stop", paused_do_stop)

    probes: list[asyncio.Task[object]] = []
    uids: list[str] = []
    original_release = Kernel._release

    def release_then_probe(kernel: Kernel) -> None:
        original_release(kernel)
        if not armed["on"] or target["kernel"] is not kernel:
            return
        # Same turn as the real confirmation, while the slot removal callback has
        # not run and no lifecycle owner is active.
        armed["on"] = False
        probes.append(asyncio.get_running_loop().create_task(service.run_file(uids[0], "probe.py", [], 10)))

    monkeypatch.setattr(Kernel, "_release", release_then_probe)
    try:
        uid = (await service.open_session(str(workdir))).session_uid
        uids.append(uid)
        # Only the replacement startup races the short handshake window.
        service._config = replace(service._config, handshake_timeout=0.1)
        armed["on"] = True

        # The replacement spawn is held past the handshake window, so the first
        # reset fails while its cleanup is still unconfirmed.
        with pytest.raises(StartupFailed):
            await service.reset(uid)
        replacement = service._slots[uid].kernel
        assert service._slots[uid].state is SlotState.CLOSING
        assert not replacement.is_closed
        first_cleanup = replacement._close_task
        assert first_cleanup is not None
        with pytest.raises(CleanupIncomplete):
            await asyncio.wait_for(asyncio.shield(first_cleanup), 10)
        target["kernel"] = replacement

        # A second attempt also cannot confirm while the spawn is held; its owner
        # returns with the slot still RESETTING and no lifecycle active.
        with pytest.raises(CleanupIncomplete):
            await service.reset(uid)
        assert service._slots[uid].lifecycle is None
        assert service._slots[uid].state is SlotState.RESETTING

        if queue_stop:
            # Publish a real stop lifecycle before the native continuation, and
            # hold its body so the file call can be admitted in that window.
            stop_task = asyncio.create_task(service.stop(uid))
            await asyncio.wait_for(body_entered.wait(), 10)
            assert service._slots[uid].lifecycle is not None

        await asyncio.wait_for(entered.wait(), 10)
        gate.set()
        await wait_until(lambda: bool(probes), timeout_seconds=10, message="the late file probe")
        assert replacement.is_closed, "the probe must run after real confirmation"
        error: Exception | None = None
        try:
            await asyncio.wait_for(probes[0], 10)
        except Exception as exc:
            error = exc
        assert isinstance(error, InvalidSession), (
            "a confirmed terminal loss must answer InvalidSession before any preflight; "
            f"got {type(error).__name__} with {len(reads)} preflight read(s)"
        )
        assert reads == [], "a confirmed terminal loss must not run a file preflight"

        if stop_task is not None:
            hold_body.set()
            await asyncio.wait_for(stop_task, 10)
        await wait_until(lambda: service.session_count == 0, message="the late rollback to release the slot")
        assert launchers() == []
    finally:
        gate.set()
        hold_body.set()
        for probe in probes:
            if not probe.done():
                probe.cancel()
                with contextlib.suppress(BaseException):
                    await probe
        if stop_task is not None and not stop_task.done():
            stop_task.cancel()
            with contextlib.suppress(BaseException):
                await stop_task
        await service.close()
