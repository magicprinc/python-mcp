"""E-series: real MCP stdio, real Windows processes, no mocks.

Every call addresses a session by the UID returned from ``repl_open_session``;
there is no chat key, metadata or default session to fall back to.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path

import psutil
import pytest
from mcp.types import CallToolResult

from conftest import (
    call,
    connect,
    error_code,
    execute,
    launcher_processes,
    open_session,
    process_alive,
    process_create_time,
    run_file,
    server_process,
    structured,
    text,
    wait_dead,
    wait_until,
)

pytestmark = pytest.mark.anyio


def decode(result: CallToolResult) -> object:
    payload = structured(result)
    assert payload["ok"] is True, payload
    return ast.literal_eval(str(payload["result"]))


def failed(result: CallToolResult, code: str) -> dict[str, object]:
    payload = structured(result)
    assert payload["ok"] is False
    assert result.is_error is False, "execution reports must not be tool errors"
    actual = error_code(result)
    assert actual == code, f"expected {code}, got {actual}: {payload.get('error')!r}"
    return payload


def invalid_session(result: CallToolResult) -> None:
    """A retired UID is a tool error with the generic hint and no execution report."""
    assert isinstance(result, CallToolResult)
    assert result.is_error is True
    assert error_code(result) == "InvalidSession"
    assert "Open a session with repl_open_session first." in text(result)


def child_reporting_pid(path: Path) -> str:
    return (
        "import os, time\nfrom pathlib import Path\n"
        f"pid_file = Path({str(path)!r})\n"
        "pending = pid_file.with_suffix('.pending')\n"
        "pending.write_text(str(os.getpid()), encoding='ascii')\n"
        "pending.replace(pid_file)\n"
        "time.sleep(60)\n"
    )


def live_process_identity(pid: int) -> tuple[int, float]:
    created = process_create_time(pid)
    assert created is not None and process_alive(pid, created), f"expected a live process: {pid}"
    return pid, created


async def test_e03_reset_and_stop_interrupt_and_replace(workdir: Path) -> None:
    ready = workdir / "holding.ready"
    async with connect(workdir) as session:
        server = server_process()
        assert launcher_processes(server.pid) == [], "connecting must not start a worker"

        def current_launchers() -> set[tuple[int, float]]:
            return {(process.pid, process.create_time()) for process in launcher_processes(server.pid)}

        uid_a = await open_session(session, workdir)
        uid_b = await open_session(session, workdir)
        assert len(current_launchers()) == 2, "each open must start its own ready worker"

        assert structured(await execute(session, uid_a, "import os, time\nmarker = 'keep'"))["ok"] is True
        old_pid = int(decode(await execute(session, uid_a, "os.getpid()")))
        old_identity = live_process_identity(old_pid)
        assert structured(await execute(session, uid_b, "marker = 'b-keep'"))["ok"] is True
        b_pid = int(decode(await execute(session, uid_b, "import os\nos.getpid()")))

        holding = asyncio.create_task(
            execute(
                session,
                uid_a,
                f'open({str(ready)!r}, "w").write("1")\nprint("holding", flush=True)\ntime.sleep(60)',
            )
        )
        await wait_until(ready.exists, message="cell A1 to start")
        before_launchers = current_launchers()
        reset = await call(session, "repl_reset", uid_a)
        assert structured(reset)["ok"] is True
        assert not process_alive(*old_identity), "reset acknowledged while the old worker still lived"
        after_launchers = current_launchers()
        assert len(after_launchers) == 2
        assert len(before_launchers & after_launchers) == 1, (
            "reset must acknowledge a ready replacement, not the old tree"
        )

        held = await holding
        failed(held, "Stopped")
        assert "stdout" in structured(held)

        after = await execute(session, uid_a, "import os\n('marker' in dir(), os.getpid())")
        assert structured(after)["fresh_kernel"] is True
        assert decode(after)[0] is False and decode(after)[1] != old_pid

        assert decode(await execute(session, uid_b, "(marker, os.getpid())")) == ("b-keep", b_pid)

        a_pid_after_reset = int(decode(await execute(session, uid_a, "import os" + chr(10) + "os.getpid()")))
        worker_identity = live_process_identity(a_pid_after_reset)
        # Stop interrupts a held cell, terminates the descendant, and replaces nothing.
        ready.unlink()
        child_pid_file = workdir / "child.pid"
        child_code = child_reporting_pid(child_pid_file)
        stop_cell = f"""\
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", {child_code!r}])
time.sleep(60)
"""
        holding = asyncio.create_task(execute(session, uid_a, stop_cell))
        await wait_until(child_pid_file.exists, message="the real child to report its PID")
        child = live_process_identity(int(child_pid_file.read_text(encoding="ascii")))
        worker_pid = int(decode(await execute(session, uid_b, "os.getpid()")))
        assert worker_pid == b_pid

        # The stop call itself must be issued while the cell is held.
        stop_result = await call(session, "repl_stop", uid_a)
        assert structured(stop_result)["ok"] is True
        assert not process_alive(*child), "stop acknowledged while the child still lived"
        assert not process_alive(*worker_identity), "stop acknowledged while the worker still lived"
        failed(await holding, "Stopped")
        await wait_until(lambda: len(current_launchers()) == 1, message="stop to leave only session B")
        assert len(current_launchers()) == 1

        # The stopped UID is retired: a second stop or execute is the generic error.
        invalid_session(await call(session, "repl_stop", uid_a))
        invalid_session(await execute(session, uid_a, "1"))

        reopened = await open_session(session, workdir)
        fresh = await execute(session, reopened, "import os\n('marker' in dir(), os.getpid())")
        assert structured(fresh)["fresh_kernel"] is True
        assert decode(fresh)[0] is False
        assert decode(fresh)[1] != old_pid
        await wait_until(lambda: len(current_launchers()) == 2, message="the explicit reopen tree")

        assert decode(await execute(session, uid_b, "(marker, os.getpid())")) == ("b-keep", b_pid)


async def test_e04_timeout_terminates_tree_and_reports_partial_output(workdir: Path) -> None:
    async with connect(workdir) as session:
        uid_a = await open_session(session, workdir)
        uid_b = await open_session(session, workdir)
        assert structured(await execute(session, uid_b, "value = 'b'"))["ok"] is True
        a_pid = int(decode(await execute(session, uid_a, "import os\nos.getpid()")))
        worker = live_process_identity(a_pid)

        child_ready = workdir / "child.pid"
        child_code = child_reporting_pid(child_ready)
        code = (
            "import subprocess, sys, time\n"
            'print("out-marker", flush=True)\n'
            'sys.stderr.write("err-marker\\n"); sys.stderr.flush()\n'
            f'subprocess.Popen([sys.executable, "-c", {child_code!r}])\n'
            "time.sleep(60)\n"
        )
        task = asyncio.create_task(execute(session, uid_a, code, timeout_seconds=2.0))
        await wait_until(child_ready.exists, message="child to acknowledge readiness")
        child = live_process_identity(int(child_ready.read_text(encoding="ascii")))
        payload = failed(await task, "Timeout")
        assert not process_alive(*child), "timeout returned before the child exited"
        assert not process_alive(*worker), "timeout returned before the worker exited"
        assert "out-marker" in str(payload["stdout"])
        assert "err-marker" in str(payload["stderr"])
        assert payload["capture_complete"] is True

        assert decode(await execute(session, uid_b, "value")) == "b"
        # A timed-out worker is retired; the UID needs an explicit new open.
        invalid_session(await execute(session, uid_a, "1"))
        reopened = await open_session(session, workdir)
        fresh = await execute(session, reopened, "1")
        assert structured(fresh)["ok"] is True and structured(fresh)["fresh_kernel"] is True


@pytest.mark.parametrize("tail", ["42", "raise ValueError('expected Python error')"], ids=["success", "error"])
async def test_unreadable_stdout_is_incomplete_in_mcp_result(workdir: Path, tail: str) -> None:
    code = """
import builtins, io, os, sys
print("written stdout", flush=True)
assert os.fstat(1).st_size > 0
print("surviving stderr", flush=True, file=sys.stderr)
original_open = builtins.open
def deny_capture_read(file, mode="r", *args, **kwargs):
    if mode == "rb" and str(file).endswith("-stdout.txt"):
        raise PermissionError("probe: capture read refused")
    return original_open(file, mode, *args, **kwargs)
builtins.open = io.open = deny_capture_read
"""
    async with connect(workdir) as session:
        uid = await open_session(session, workdir)
        result = await execute(session, uid, code + tail)
        if tail == "42":
            outcome = structured(result)
            assert decode(result) == 42
        else:
            outcome = failed(result, "ExecutionError")
            error = outcome["error"]
            assert isinstance(error, dict)
            assert (error["type"], error["message"]) == ("ValueError", "expected Python error")
        assert outcome["stdout"] == "" and str(outcome["stderr"]).strip() == "surviving stderr"
        assert outcome["truncated"] is False
        assert outcome["capture_complete"] is False, "MCP reply misreported unreadable stdout as complete"


async def test_e05_worker_death_is_isolated_and_recovered(workdir: Path) -> None:
    async with connect(workdir) as session:
        uid_a = await open_session(session, workdir)
        uid_b = await open_session(session, workdir)
        assert structured(await execute(session, uid_b, "kept = 'b'"))["ok"] is True

        death = await execute(
            session,
            uid_a,
            "import os\nprint('before-death', flush=True)\nos._exit(7)",
        )
        payload = failed(death, "WorkerDied")
        assert "before-death" in str(payload["stdout"])
        assert decode(await execute(session, uid_b, "kept")) == "b"

        # A confirmed fatal loss retires the UID; recovery is an explicit open.
        invalid_session(await execute(session, uid_a, "1"))
        invalid_session(await call(session, "repl_stop", uid_a))
        uid_a = await open_session(session, workdir)
        recovered = await execute(session, uid_a, "40 + 2")
        assert structured(recovered)["fresh_kernel"] is True
        assert structured(recovered)["result"] == "42"

        idle = await execute(session, uid_a, "import threading, os, time")
        assert structured(idle)["ok"] is True
        idle_pid = int(decode(await execute(session, uid_a, "os.getpid()")))
        idle_created = process_create_time(idle_pid)
        assert (
            structured(
                await execute(
                    session,
                    uid_a,
                    "threading.Thread(target=lambda: (time.sleep(0.3), os._exit(3))).start()",
                )
            )["ok"]
            is True
        )
        await wait_dead(idle_pid, idle_created)
        await asyncio.sleep(0.1)

        invalid_session(await execute(session, uid_a, "1"))
        uid_a = await open_session(session, workdir)
        after_idle = await execute(session, uid_a, "import os\nos.getpid()")
        assert structured(after_idle)["fresh_kernel"] is True
        assert int(decode(after_idle)) != idle_pid
        assert decode(await execute(session, uid_b, "kept")) == "b"


async def test_e06_streams_capture_limits_and_late_writers(workdir: Path) -> None:
    async with connect(workdir) as session:
        uid = await open_session(session, workdir)
        code = (
            "import os, sys\n"
            'print("py-out", flush=True)\n'
            'sys.stderr.write("py-err\\n"); sys.stderr.flush()\n'
            'os.write(1, b"native-out\\n")\n'
            'os.write(2, b"native-err\\n")\n'
            'sys.stdout.buffer.write(b"bad:\\xff\\n"); sys.stdout.flush()\n'
            'print(\'{"type":"ready"}\', flush=True)\n'
        )
        payload = structured(await execute(session, uid, code))
        assert payload["ok"] is True
        stdout, stderr = str(payload["stdout"]), str(payload["stderr"])
        assert "py-out" in stdout and "native-out" in stdout
        assert "\ufffd" in stdout, "invalid UTF-8 must be replaced, not fatal"
        assert '{"type":"ready"}' in stdout, "protocol-looking text stays capture data"
        assert "py-err" in stderr and "native-err" in stderr
        assert payload["truncated"] is False

        native_child = structured(
            await execute(
                session,
                uid,
                'import subprocess, sys\nsubprocess.run([sys.executable, "-c", "print(\'child-out\')"], check=True)',
            )
        )
        assert native_child["ok"] is True
        assert "child-out" in str(native_child["stdout"]), "native child stdout must be captured"

        exact = structured(await execute(session, uid, 'import sys; sys.stdout.write("a" * 16384); sys.stdout.flush()'))
        assert exact["truncated"] is False
        assert len(str(exact["stdout"])) == 16384

        over = structured(await execute(session, uid, 'import sys; sys.stdout.write("a" * 16385); sys.stdout.flush()'))
        assert over["truncated"] is True
        assert len(str(over["stdout"])) == 16384

        huge = structured(
            await execute(session, uid, 'import sys; sys.stdout.write("b" * (256 * 1024)); sys.stdout.flush()')
        )
        assert huge["truncated"] is True
        assert len(str(huge["stdout"])) == 16384

        unicode_text = structured(
            await execute(
                session,
                uid,
                "import subprocess, sys\n"
                "print(chr(0x416), flush=True)\n"
                "print(chr(0x416), file=sys.stderr, flush=True)\n"
                'subprocess.run([sys.executable, "-c", "print(chr(0x416))"], check=True)',
            )
        )
        assert unicode_text["ok"] is True, unicode_text.get("error")
        assert str(unicode_text["stdout"]).count("\u0416") == 2, unicode_text["stdout"]
        assert "\u0416" in str(unicode_text["stderr"])

        # A late child write must not bleed into the next cell or its snapshot.
        release = workdir / "late.release"
        ack = workdir / "late.ack"
        cell2_ready = workdir / "cell2.ready"
        child_code = (
            "import os, time, pathlib\n"
            f"release = {str(release)!r}\n"
            "deadline = time.time() + 10\n"
            "while not os.path.exists(release):\n"
            "    if time.time() > deadline:\n"
            "        raise SystemExit('no release')\n"
            "    time.sleep(0.01)\n"
            "print('late-child', flush=True)\n"
            f"pathlib.Path({str(ack)!r}).write_text('ok', encoding='utf-8')\n"
        )
        first = structured(
            await execute(
                session,
                uid,
                "import subprocess, sys\n"
                f'subprocess.Popen([sys.executable, "-c", {child_code!r}])\n'
                'print("cell1", flush=True)',
            )
        )
        assert first["ok"] is True and "cell1" in str(first["stdout"])
        cell2_code = (
            f"open({str(cell2_ready)!r}, 'w').write('ok')\n"
            "import os, time\n"
            "deadline = time.time() + 10\n"
            f"while not os.path.exists({str(ack)!r}):\n"
            "    if time.time() > deadline:\n"
            "        raise RuntimeError('no late ack')\n"
            "    time.sleep(0.01)\n"
            'print("cell2", flush=True)'
        )
        second_task = asyncio.create_task(execute(session, uid, cell2_code))
        await wait_until(cell2_ready.exists, message="cell2 capture redirection")
        release.write_text("1", encoding="utf-8")
        second = structured(await asyncio.wait_for(second_task, 20))
        assert second["ok"] is True and "cell2" in str(second["stdout"])
        assert "late-child" not in str(first["stdout"])
        assert "late-child" not in str(second["stdout"])

        prompted = failed(
            await execute(session, uid, "kept = 1" + chr(10) + 'input("Name: ")'),
            "InputRequired",
        )
        assert prompted["error"]["type"] == "InputRequired"  # type: ignore[index]
        prompted_message = str(prompted["error"]["message"])  # type: ignore[index]
        assert "Name:" in prompted_message
        assert "Ask the user in chat" in prompted_message
        assert decode(await execute(session, uid, "kept")) == 1
        secure = failed(
            await execute(session, uid, "import getpass" + chr(10) + 'getpass.getpass("Token: ")'),
            "InputRequired",
        )
        echo = failed(
            await execute(
                session,
                uid,
                "import getpass" + chr(10) + 'getpass.getpass("Pin: ", echo_char="*")',
            ),
            "InputRequired",
        )
        for message, prompt in (
            (str(secure["error"]["message"]), "Token:"),  # type: ignore[index]
            (str(echo["error"]["message"]), "Pin:"),  # type: ignore[index]
        ):
            assert prompt in message
            assert "approved local mechanism" in message
            assert "environment variable" in message.lower()
            assert "Ask the user in chat" not in message
            assert "as an argument or literal" not in message
        assert "only for non-secret input" in prompted_message
        assert structured(await execute(session, uid, "6 * 7"))["result"] == "42"


async def test_e07_bounds_workdir_imports_and_schema(workdir: Path) -> None:
    fixtures = workdir / "fixtures"
    fixtures.mkdir()
    (fixtures / "quiet_fixture.py").write_text("MARKER = 'fixture-marker'" + chr(10), encoding="utf-8")
    (workdir / "fixture_mod.py").write_text('MARKER = "cwd-marker"\n', encoding="utf-8")
    async with connect(workdir, extra_paths=[fixtures], extra_env={"PYTHONNOUSERSITE": "1"}) as session:
        tool = next(tool for tool in (await session.list_tools()).tools if tool.name == "repl_execute")
        schema = tool.output_schema or {}
        assert "ok" in (schema.get("properties") or {})

        uid = await open_session(session, workdir)
        cwd = await execute(session, uid, "import os" + chr(10) + "os.path.normcase(os.getcwd())")
        assert str(decode(cwd)) == os.path.normcase(str(workdir))

        # A relative import of a file in the bound directory works without PYTHONPATH.
        local = await execute(
            session,
            uid,
            "import os, sys\nsys.path.insert(0, os.getcwd())\nimport fixture_mod\nfixture_mod.MARKER",
        )
        assert decode(local) == "cwd-marker"

        empty = await execute(session, uid, "")
        assert isinstance(empty, CallToolResult) and empty.is_error is True
        for bad_timeout in (0, -1, 601):
            refused = await execute(session, uid, "value = 1", timeout_seconds=bad_timeout)
            assert isinstance(refused, CallToolResult) and refused.is_error is True
        assert decode(await execute(session, uid, "'value' in dir()")) is False

        syntax = failed(await execute(session, uid, "if True print(1)"), "ExecutionError")
        assert syntax["error"]["type"] == "SyntaxError"  # type: ignore[index]
        assert "<cell>" in str(syntax["error"]["traceback"])  # type: ignore[index]
        assert syntax["error"]["line"] == 1  # type: ignore[index]
        assert syntax["error"]["context"] == "if True print(1)"  # type: ignore[index]

        runtime = failed(
            await execute(session, uid, "def f():" + chr(10) + "    return 1 / 0" + chr(10) + "f()"),
            "ExecutionError",
        )
        assert runtime["error"]["type"] == "ZeroDivisionError"  # type: ignore[index]
        assert "<cell>" in str(runtime["error"]["traceback"])  # type: ignore[index]
        assert "worker.py" not in str(runtime["error"]["traceback"])  # type: ignore[index]

        ok = structured(await execute(session, uid, "1 + 1"))
        assert ok["ok"] is True and ok["result"] == "2"

        # External import path, without writing the real user site.
        imported = await execute(session, uid, "import quiet_fixture" + chr(10) + "quiet_fixture.MARKER")
        assert structured(imported)["ok"] is True
        assert decode(imported) == "fixture-marker"
        # The server interpreter, its site-packages and PYTHONNOUSERSITE reach the worker.
        site_state = await execute(
            session,
            uid,
            "import os, site, sys"
            + chr(10)
            + "(os.environ.get('PYTHONNOUSERSITE'), site.ENABLE_USER_SITE, sys.executable)",
        )
        assert decode(site_state) == ("1", False, sys.executable)
        external_import = await execute(
            session,
            uid,
            "import pytest, sys"
            + chr(10)
            + "(pytest.__file__, any(str(pytest.__file__).startswith(p)"
            + " for p in sys.path if 'site-packages' in p))",
        )
        assert decode(external_import)[1] is True, "a real installed module must import"


async def test_e07_noisy_worker_startup_fails_closed(workdir: Path, tmp_path: Path) -> None:
    noise = tmp_path / "noise"
    noise.mkdir()
    (noise / "sitecustomize.py").write_text(
        'import sys\nif "python_repl_mcp.worker" in sys.orig_argv:\n    print("noise-before-ready", flush=True)\n',
        encoding="utf-8",
    )
    async with connect(workdir, extra_paths=[noise]) as session:
        result = await call(session, "repl_open_session", workdir=str(workdir))
        assert result.is_error is True
        assert error_code(result) == "StartupFailed"
        # A fresh attempt must fail closed again rather than hang or leak a worker.
        again = await call(session, "repl_open_session", workdir=str(workdir))
        assert again.is_error is True
        assert error_code(again) == "StartupFailed"
        assert launcher_processes(server_process().pid) == []


async def test_e02_held_cell_ordering_and_independent_session(workdir: Path) -> None:
    ready, release = workdir / "queue.ready", workdir / "queue.release"
    async with connect(workdir) as session:
        uid_a = await open_session(session, workdir)
        uid_b = await open_session(session, workdir)
        assert structured(await execute(session, uid_a, "import os, time\nshared = []"))["ok"] is True
        assert structured(await execute(session, uid_b, "import os\nkept = 'b'"))["ok"] is True

        held = asyncio.create_task(
            execute(
                session,
                uid_a,
                f'open({str(ready)!r}, "w").write("1")\n'
                "shared.append('a1-first')\n"
                f"while not os.path.exists({str(release)!r}):\n"
                "    time.sleep(0.01)\n"
                "shared.append('a1-second')",
            )
        )
        await wait_until(ready.exists, message="A1 to reach the held cell")
        queued = asyncio.create_task(execute(session, uid_a, "shared.append('a2')"))

        assert decode(await execute(session, uid_b, "(kept, os.getpid())"))[0] == "b"
        release.write_text("1", encoding="utf-8")
        assert structured(await asyncio.wait_for(held, 20))["ok"] is True
        assert structured(await asyncio.wait_for(queued, 20))["ok"] is True

        order = await execute(session, uid_a, "shared")
        assert decode(order) == ["a1-first", "a1-second", "a2"]


async def test_e08_exception_keeps_worker_and_state(workdir: Path) -> None:
    async with connect(workdir) as session:
        uid_a = await open_session(session, workdir)
        uid_b = await open_session(session, workdir)
        assert structured(await execute(session, uid_a, "import os\nsaved = 123"))["ok"] is True
        pid = int(decode(await execute(session, uid_a, "os.getpid()")))
        assert structured(await execute(session, uid_b, "import os\nsaved = 'b'"))["ok"] is True

        payload = failed(await execute(session, uid_a, "1 / 0"), "ExecutionError")
        assert payload["error"]["type"] == "ZeroDivisionError"  # type: ignore[index]
        assert "<cell>" in str(payload["error"]["traceback"])  # type: ignore[index]
        assert "worker.py" not in str(payload["error"]["traceback"])  # type: ignore[index]

        survivor = await execute(session, uid_a, "(saved, os.getpid())")
        assert decode(survivor) == (123, pid)
        assert structured(survivor)["fresh_kernel"] is False

        binding = await execute(
            session,
            uid_a,
            'globals().update({"_repl_result_0": 7})' + chr(10) + "42",
        )
        assert structured(binding)["ok"] is True and structured(binding)["result"] == "42"
        assert decode(await execute(session, uid_a, "_repl_result_0")) == 7
        assert decode(await execute(session, uid_b, "saved")) == "b"


async def test_i04_idle_death_with_inherited_protocol_writer(workdir: Path, tmp_path: Path) -> None:
    holder_file = workdir / "holder.pid"
    claim_file = workdir / "holder-claimed"
    holder_code = "import os, stat\nassert stat.S_ISFIFO(os.fstat(1).st_mode)\n" + child_reporting_pid(holder_file)
    exit_signal = workdir / "exit-worker"
    noise = tmp_path / "holder"
    noise.mkdir()
    (noise / "sitecustomize.py").write_text(
        f"""\
import subprocess, sys
from pathlib import Path
if "python_repl_mcp.worker" in sys.orig_argv:
    try:
        Path({str(claim_file)!r}).touch(exist_ok=False)
    except FileExistsError:
        pass
    else:
        subprocess.Popen([sys.executable, "-c", {holder_code!r}], stdout=1)
""",
        encoding="utf-8",
    )
    holder: tuple[int, float] | None = None
    try:
        async with connect(workdir, extra_paths=[noise]) as session:
            uid_a = await open_session(session, workdir)
            uid_b = await open_session(session, workdir)
            assert structured(await execute(session, uid_a, "import os, threading, time"))["ok"] is True
            worker_pid = int(decode(await execute(session, uid_a, "os.getpid()")))
            await wait_until(holder_file.exists, message="holder to inherit the protocol pipe")
            holder = live_process_identity(int(holder_file.read_text(encoding="ascii")))
            assert holder[0] != worker_pid
            assert structured(await execute(session, uid_b, "kept = 'b'"))["ok"] is True

            trigger = (
                "def exit_on_signal():\n"
                f"    while not os.path.exists({str(exit_signal)!r}):\n"
                "        time.sleep(0.01)\n"
                "    os._exit(3)\n"
                "threading.Thread(target=exit_on_signal, daemon=True).start()"
            )
            assert structured(await execute(session, uid_a, trigger))["ok"] is True
            exit_signal.touch()
            await wait_dead(worker_pid)
            # An EOF-only server would never notice: this writer holds the
            # protocol pipe. The direct-exit signal must reap the whole tree.
            await wait_dead(*holder, timeout_seconds=10)

            invalid_session(await execute(session, uid_a, "1"))
            started = asyncio.get_running_loop().time()
            uid_a = await open_session(session, workdir)
            fresh = await execute(session, uid_a, "import os" + chr(10) + "os.getpid()")
            elapsed = asyncio.get_running_loop().time() - started
            assert structured(fresh)["fresh_kernel"] is True
            assert elapsed < 5.0, "direct exit must be detected despite an inherited writer"
            assert int(decode(fresh)) != worker_pid
            assert decode(await execute(session, uid_b, "kept")) == "b"
    finally:
        if holder is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                holder_process = psutil.Process(holder[0])
                if holder_process.create_time() == holder[1]:
                    holder_process.kill()
                    holder_process.wait(timeout=5)


async def test_e09_run_file_atlawire_offline_workflow(workdir: Path) -> None:
    script = workdir / "atlawire_workflow.py"
    script.write_text(
        "import json"
        + chr(10)
        + "import atlawire"
        + chr(10)
        + "issues = ["
        + chr(10)
        + '    {"key": "TEST-1", "fields": {"summary": "First issue", '
        + '"status": {"name": "Open"}, "labels": ["a"]}},'
        + chr(10)
        + '    {"key": "TEST-2", "fields": {"summary": "Second issue", '
        + '"status": {"name": "Done"}, "labels": ["b"]}},'
        + chr(10)
        + "]"
        + chr(10)
        + "compact = [atlawire.compact(issue) for issue in issues]"
        + chr(10)
        + 'open_issues = [issue for issue in compact if issue["fields"]["status"]["name"] == "Open"]'
        + chr(10)
        + "markdown = atlawire.jira_issue_to_md(open_issues[0])"
        + chr(10)
        + 'summary = {"open": [issue["key"] for issue in open_issues], '
        + '"markdown": "# TEST-1: First issue" in markdown}'
        + chr(10)
        + "print(json.dumps(summary, sort_keys=True))"
        + chr(10),
        encoding="utf-8",
    )
    async with connect(workdir) as session:
        uid = await open_session(session, workdir)
        result = await run_file(session, uid, "atlawire_workflow.py")
        payload = structured(result)
        assert payload["ok"] is True, payload
        assert str(payload["file"]).endswith("atlawire_workflow.py")
        assert json.loads(str(payload["stdout"])) == {"markdown": True, "open": ["TEST-1"]}
        state = await execute(session, uid, "compact[1]['key']")
        assert decode(state) == "TEST-2"
        assert structured(state)["fresh_kernel"] is False


async def test_e10_run_file_writes_plot_to_disk(workdir: Path) -> None:
    script = workdir / "plot.py"
    script.write_text(
        "import matplotlib"
        + chr(10)
        + "matplotlib.use('Agg')"
        + chr(10)
        + "import matplotlib.pyplot as plt"
        + chr(10)
        + "from pathlib import Path"
        + chr(10)
        + "out = Path(__file__).with_name('plot.png')"
        + chr(10)
        + "fig, ax = plt.subplots()"
        + chr(10)
        + "ax.plot([0, 1, 2], plot_points)"
        + chr(10)
        + "fig.savefig(out, dpi=80)"
        + chr(10)
        + "print(out)"
        + chr(10),
        encoding="utf-8",
    )
    async with connect(workdir) as session:
        uid = await open_session(session, workdir)
        pid = decode(await execute(session, uid, "import os\nplot_points = [0, 1, 4]\nos.getpid()"))
        result = await run_file(session, uid, "plot.py")
        payload = structured(result)
        assert payload["ok"] is True, payload
        output = workdir / "plot.png"
        assert output.exists()
        assert output.read_bytes()[:8] == bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10])

        state = await execute(session, uid, "(os.getpid(), plot_points, out.name)")
        assert decode(state) == (pid, [0, 1, 4], "plot.png")
        assert structured(state)["fresh_kernel"] is False


async def test_run_file_errors_args_and_traceback(workdir: Path) -> None:
    (workdir / "hello.py").write_text(
        "import json, sys"
        + chr(10)
        + "x = 42"
        + chr(10)
        + "print(json.dumps(sys.argv))"
        + chr(10)
        + "print(__file__)"
        + chr(10),
        encoding="utf-8",
    )
    (workdir / "bad.py").write_bytes(bytes([0xFF, 0xFE]))
    (workdir / "broken.py").write_text("raise RuntimeError('file boom')" + chr(10), encoding="utf-8")
    (workdir / "slow.py").write_text("import time" + chr(10) + "time.sleep(60)" + chr(10), encoding="utf-8")
    (workdir / "bom.py").write_bytes(bytes([0xEF, 0xBB, 0xBF]) + b"print('bom-ok')" + bytes([10]))
    (workdir / "huge.py").write_text("a" * (2 * 1024 * 1024 + 100), encoding="utf-8")
    async with connect(workdir) as session:
        server = server_process()
        uid = await open_session(session, workdir)
        ok = await run_file(session, uid, "hello.py", args=["a", "b"])
        payload = structured(ok)
        assert payload["ok"] is True
        assert json.loads(str(payload["stdout"]).splitlines()[0]) == [
            str(workdir / "hello.py"),
            "a",
            "b",
        ]
        assert decode(await execute(session, uid, "x")) == 42

        many = await run_file(session, uid, "hello.py", args=[str(index) for index in range(64)])
        many_args = json.loads(str(structured(many)["stdout"]).splitlines()[0])
        assert structured(many)["ok"] is True and len(many_args) == 65

        bom = await run_file(session, uid, "bom.py")
        assert structured(bom)["ok"] is True
        assert "bom-ok" in str(structured(bom)["stdout"])

        missing = await run_file(session, uid, "missing.py")
        assert missing.is_error is True and error_code(missing) == "FileError"
        invalid = await run_file(session, uid, "bad.py")
        assert invalid.is_error is True and error_code(invalid) == "FileError"

        # A rejected file must not disturb the already-ready worker.
        before_huge = len(launcher_processes(server.pid))
        oversized = await run_file(session, uid, "huge.py")
        assert oversized.is_error is True and error_code(oversized) == "FileError"
        assert len(launcher_processes(server.pid)) == before_huge, "a rejected file must start no worker"
        assert decode(await execute(session, uid, "1 + 1")) == 2

        broken = await run_file(session, uid, "broken.py")
        broken_payload = failed(broken, "ExecutionError")
        assert broken_payload["error"]["type"] == "RuntimeError"  # type: ignore[index]
        assert "broken.py" in str(broken_payload["error"]["traceback"])  # type: ignore[index]

        timed = await run_file(session, uid, "slow.py", timeout_seconds=0.5)
        assert failed(timed, "Timeout")["capture_complete"] is True
        # The timeout retired the worker; recovery is an explicit open.
        invalid_session(await execute(session, uid, "1 + 1"))
        uid = await open_session(session, workdir)
        assert decode(await execute(session, uid, "1 + 1")) == 2


async def test_run_file_accepts_a_script_above_the_preflight_output_cap(workdir: Path) -> None:
    (workdir / "big.py").write_text(
        "#" + "x" * (300 * 1024) + "\n" + "big_ok = True\n" + "print('big-ok')\n",
        encoding="utf-8",
    )
    async with connect(workdir) as session:
        uid = await open_session(session, workdir)
        result = await run_file(session, uid, "big.py")
        payload = structured(result)
        assert payload["ok"] is True, payload
        assert "big-ok" in str(payload["stdout"])
        assert decode(await execute(session, uid, "big_ok")) is True


async def test_run_file_frame_budget_band_is_a_structured_file_error(workdir: Path) -> None:
    from python_repl_mcp.protocol import MAX_FRAME_BYTES

    async with connect(workdir) as session:
        server = server_process()
        uid = await open_session(session, workdir)
        before = len(launcher_processes(server.pid))
        for extra in (1, 2, 3):
            name = f"frame{extra}.py"
            (workdir / name).write_bytes(b"#" * (MAX_FRAME_BYTES + extra))
            result = await run_file(session, uid, name)
            assert result.is_error is True
            assert error_code(result) == "FileError", "the whole band must be a structured FileError"
        assert len(launcher_processes(server.pid)) == before, "a rejected file must start no worker"
        assert decode(await execute(session, uid, "1")) == 1


async def test_e11_locked_capture_directory_is_retried_later(workdir: Path) -> None:
    """A file open at stop must not cost the worker or its retry: release, then stop again."""
    spool_root = workdir / "spool"
    spool_root.mkdir()
    async with connect(
        workdir,
        extra_env={"TEMP": str(spool_root), "TMP": str(spool_root)},
    ) as session:
        uid_a = await open_session(session, workdir)
        a_pid = int(str(decode(await execute(session, uid_a, "import os" + chr(10) + "os.getpid()"))))
        (spool,) = spool_root.glob("python-repl-mcp-*")
        uid_b = await open_session(session, workdir)
        b_pid = int(str(decode(await execute(session, uid_b, "import os" + chr(10) + "os.getpid()"))))
        uid_retry = await open_session(session, workdir)
        blocked = spool / "locked-output.txt"
        blocked.write_text("synthetic output", encoding="utf-8")
        created = process_create_time(a_pid)
        assert created is not None
        held = blocked.open("rb")
        try:
            stopped = await call(session, "repl_stop", uid_a)
            assert stopped.is_error is False
            assert not process_alive(a_pid, created), "stop must acknowledge only after the worker exits"
            assert held.readable() and blocked.is_file(), "the open handle must block deletion"
        finally:
            held.close()
        assert spool.is_dir(), "the path must survive the locked stop"
        # The stopped UID is retired; the retained path is retried by the next
        # acknowledged stop of a live session.
        invalid_session(await call(session, "repl_stop", uid_a))
        retried = await call(session, "repl_stop", uid_retry)
        assert retried.is_error is False
        assert not spool.exists(), "the later stop must retry the retained directory"
        assert decode(await execute(session, uid_b, "7 * 6")) == 42
        assert int(str(decode(await execute(session, uid_b, "os.getpid()")))) == b_pid
    assert not spool.exists()


async def test_result_metadata_kernel_workdir_and_truncation(workdir: Path) -> None:
    async with connect(workdir) as session:
        uid = await open_session(session, workdir)
        first = structured(await execute(session, uid, '{"a": 1}'))
        assert first["result_json"] == {"a": 1}
        assert first["result_type"] == "dict" and first["result_truncated"] is False
        assert isinstance(first["kernel_id"], str) and len(first["kernel_id"]) == 8
        assert Path(str(first["workdir"])).resolve() == workdir.resolve()  # noqa: ASYNC240 - test path check

        second = structured(await execute(session, uid, "1"))
        assert second["kernel_id"] == first["kernel_id"]

        # Reset preserves the UID and bound directory, and replaces the kernel.
        assert structured(await call(session, "repl_reset", uid))["ok"] is True
        fresh = structured(await execute(session, uid, "1"))
        assert fresh["kernel_id"] != first["kernel_id"] and fresh["fresh_kernel"] is True
        assert Path(str(fresh["workdir"])).resolve() == workdir.resolve()  # noqa: ASYNC240 - test path check

        none = structured(await execute(session, uid, "None"))
        assert none["result_type"] == "NoneType" and "result" not in none
        assert "result_json" in none and none["result_json"] is None
        statement = structured(await execute(session, uid, "x = 1"))
        assert "result_json" not in statement

        long = structured(await execute(session, uid, "'x' * 20_000"))
        assert long["result_truncated"] is True and len(str(long["result"])) == 8_192


async def test_worker_environment_excludes_host_credentials(workdir: Path) -> None:
    synthetic = {"OPENCODE_PASSWORD": "synthetic-password", "OPENCODE_USERNAME": "synthetic-user"}
    async with connect(workdir, extra_env=synthetic) as session:
        uid = await open_session(session, workdir)
        result = await execute(
            session,
            uid,
            "import os" + chr(10) + "(os.environ.get('OPENCODE_PASSWORD'), os.environ.get('OPENCODE_USERNAME'))",
        )
        assert structured(result)["ok"] is True, structured(result).get("error")
        assert decode(result) == (None, None), "the worker must never inherit host credentials"
