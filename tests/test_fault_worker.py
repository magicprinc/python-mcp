"""I05: real fault-worker processes drive the actual receiver, not mocks."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest

from conftest import SRC, wait_dead
from python_repl_mcp.config import Config
from python_repl_mcp.errors import KernelStartError
from python_repl_mcp.kernel import Kernel, _KernelProtocol

pytestmark = pytest.mark.anyio

READY: Final = '{"type":"ready"}'

DUPLICATE = f"""
import json, sys, time
sys.stdout.write({READY!r} + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
reply = json.dumps({{"id": request["id"], "ok": True, "result": "first"}})
sys.stdout.write(reply + chr(10) + reply + chr(10)); sys.stdout.flush()
time.sleep(5)
"""

DUPLICATE_READY = """
import sys, time
time.sleep(0.1)
line = '{"type":"ready"}'
sys.stdout.write(line + chr(10) + line + chr(10))
sys.stdout.flush()
time.sleep(5)
"""

INVALID_UTF8 = """
import json, sys, time
sys.stdout.write('{"type":"ready"}' + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
prefix = b'{"id": 0, "ok": true, "result": "'
sys.stdout.buffer.write(prefix + bytes([255]) + b'"}' + bytes([10]))
sys.stdout.buffer.flush()
time.sleep(5)
"""

WRONG_ID = """
import json, sys, time
sys.stdout.write('{"type":"ready"}' + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
reply = json.dumps({"id": request["id"] + 1, "ok": True, "result": "x"})
sys.stdout.write(reply + chr(10)); sys.stdout.flush()
time.sleep(5)
"""

BAD_SHAPE = """
import json, sys, time
sys.stdout.write('{"type":"ready"}' + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
reply = json.dumps({"id": request["id"], "ok": "yes", "result": None})
sys.stdout.write(reply + chr(10)); sys.stdout.flush()
time.sleep(5)
"""

NON_FINITE = """
import json, sys, time
sys.stdout.write('{"type":"ready"}' + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
sys.stdout.write('{"id": NaN, "ok": true, "result": "x"}' + chr(10)); sys.stdout.flush()
time.sleep(5)
"""

SURROGATE = """
import json, sys, time
sys.stdout.write('{"type":"ready"}' + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
reply = json.dumps({"id": request["id"], "ok": True, "result": chr(0xD800)})
sys.stdout.write(reply + chr(10)); sys.stdout.flush()
time.sleep(5)
"""

OVERSIZE = """
import sys, time
sys.stdout.write('{"type":"ready"}' + chr(10)); sys.stdout.flush()
sys.stdin.readline()
sys.stdout.write("x" * (2 * 1024 * 1024)); sys.stdout.flush()
time.sleep(5)
"""

TRUNCATED = f"""
import json, sys
sys.stdout.write({READY!r} + chr(10)); sys.stdout.flush()
request = json.loads(sys.stdin.readline())
sys.stdout.write('{{"id": ' + str(request["id"]) + ', "ok": ')
sys.stdout.flush()
sys.exit(0)
"""


async def start_fault_worker(tmp_path: Path, source: str) -> tuple[Kernel, subprocess.Popen[bytes]]:
    os.makedirs(tmp_path, exist_ok=True)
    script = tmp_path / "fault_worker.py"
    script.write_text(source, encoding="utf-8")
    kernel = Kernel(session_id="fault", workdir=tmp_path, config=Config())
    kernel._tempdir = tmp_path / "spool"
    kernel._tempdir.mkdir()
    loop = asyncio.get_running_loop()
    kernel._ready_future = loop.create_future()
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(SRC)
    transport, _ = await loop.subprocess_exec(
        lambda: _KernelProtocol(kernel),
        sys.executable,
        str(script),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=environment,
    )
    kernel._transport = transport
    process = transport.get_extra_info("subprocess")
    assert isinstance(process, subprocess.Popen)
    kernel._popen = process
    await asyncio.wait_for(kernel._ready_future, 10)
    return kernel, process


async def test_duplicate_reply_fault_worker_is_closed_and_reaped(tmp_path: Path) -> None:
    kernel, process = await start_fault_worker(tmp_path, DUPLICATE)
    try:
        outcome = await kernel.execute("1", 5, fresh=True)
        # The already-settled first reply wins; the duplicate still closes the worker.
        assert outcome.ok is True and outcome.result == "first"
        assert kernel.is_closing
        await wait_dead(process.pid)
    finally:
        await kernel.close()


async def test_truncated_eof_fault_worker_is_a_protocol_failure(tmp_path: Path) -> None:
    kernel, process = await start_fault_worker(tmp_path, TRUNCATED)
    try:
        outcome = await kernel.execute("1", 5, fresh=True)
        assert outcome.error_code == "ProtocolError"
        await wait_dead(process.pid)
    finally:
        await kernel.close()


async def test_duplicate_ready_fails_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "duplicate_ready.py"
    script.write_text(DUPLICATE_READY, encoding="utf-8")
    kernel = Kernel(session_id="fault", workdir=tmp_path, config=Config())
    kernel._tempdir = tmp_path / "spool"
    kernel._tempdir.mkdir()
    loop = asyncio.get_running_loop()

    async def attach(_kernel: Kernel) -> None:
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(SRC)
        transport, _ = await loop.subprocess_exec(
            lambda: _KernelProtocol(kernel),
            sys.executable,
            str(script),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=environment,
        )
        kernel._transport = transport
        process = transport.get_extra_info("subprocess")
        assert isinstance(process, subprocess.Popen)
        kernel._popen = process

    monkeypatch.setattr(Kernel, "_spawn", attach)
    with pytest.raises(KernelStartError):
        await kernel.ensure_started()
    assert kernel.is_closing or kernel.is_closed
    await kernel.close()


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("invalid_utf8", INVALID_UTF8),
        ("wrong_id", WRONG_ID),
        ("bad_shape", BAD_SHAPE),
        ("non_finite", NON_FINITE),
        ("surrogate", SURROGATE),
        ("oversize", OVERSIZE),
    ],
)
async def test_invalid_frames_are_protocol_failures(tmp_path: Path, name: str, source: str) -> None:
    kernel, process = await start_fault_worker(tmp_path / name, source)
    try:
        outcome = await kernel.execute("1", 5, fresh=True)
        assert outcome.error_code == "ProtocolError"
        await wait_dead(process.pid)
        assert kernel.is_closing or kernel.is_closed
    finally:
        await kernel.close()
