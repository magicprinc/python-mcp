"""I05: strict wire validation and the real receiver's failure behaviour."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from conftest import wait_dead
from python_repl_mcp.config import Config
from python_repl_mcp.errors import CleanupIncomplete
from python_repl_mcp.kernel import Kernel
from python_repl_mcp.protocol import (
    MAX_FRAME_BYTES,
    FrameReader,
    ProtocolError,
    Ready,
    Reply,
    Request,
    encode_frame,
    parse_ready,
    parse_reply,
    parse_request,
)


def request_at(size: int) -> Request:
    base = Request(id=0, code="1", stdout="", stderr="")
    padding = size - len(encode_frame(base))
    assert padding > 0
    return Request(id=0, code="1", stdout="x" * padding, stderr="")


def test_frame_exactly_at_the_inclusive_limit_is_accepted() -> None:
    frame = request_at(MAX_FRAME_BYTES)
    encoded = encode_frame(frame)
    assert len(encoded) == MAX_FRAME_BYTES
    reader = FrameReader()
    parsed = parse_request(reader.feed(encoded)[0])
    assert parsed.stdout == frame.stdout


def test_frame_one_byte_over_the_limit_is_rejected() -> None:
    with pytest.raises(ProtocolError):
        encode_frame(request_at(MAX_FRAME_BYTES + 1))


def test_unterminated_frame_cannot_grow_past_the_limit() -> None:
    reader = FrameReader()
    with pytest.raises(ProtocolError):
        reader.feed(b"x" * MAX_FRAME_BYTES)


def test_partial_frame_is_not_a_frame() -> None:
    reader = FrameReader()
    assert reader.feed(b'{"id":0,') == []
    frames = reader.feed(b'"code":"1","stdout":"","stderr":""}\n')
    assert parse_request(frames[0]).id == 0


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id": true, "code": "1", "stdout": "", "stderr": ""}\n',
        b'{"id": 1.0, "code": "1", "stdout": "", "stderr": ""}\n',
        b'{"id": "1", "code": "1", "stdout": "", "stderr": ""}\n',
    ],
)
def test_request_ids_are_exact_non_negative_integers(raw: bytes) -> None:
    frame = FrameReader().feed(raw)[0]
    with pytest.raises(ProtocolError):
        parse_request(frame)


def test_escaped_lone_surrogate_is_rejected() -> None:
    raw = b'{"id": 0, "code": "1", "stdout": "\\ud800", "stderr": ""}\n'
    frame = FrameReader().feed(raw)[0]
    with pytest.raises(ProtocolError):
        parse_request(frame)


def test_invalid_utf8_is_rejected() -> None:
    with pytest.raises(ProtocolError):
        FrameReader().feed(b'{"id": 0}\xff\n')


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_tokens_are_rejected_even_when_overwritten(token: str) -> None:
    raw = ('{"id": ' + token + ', "id": 0, "ok": true, "result": "ok", "error": null}\n').encode()
    with pytest.raises(ProtocolError):
        FrameReader().feed(raw)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"id": 0, "code": "1", "stdout": "", "stderr": "", "extra": 1}\n',
        b'{"id": 0, "code": "1", "stdout": ""}\n',
        b'{"id": 0, "code": "", "stdout": "", "stderr": ""}\n',
        b"[]\n",
        b"\n",
    ],
)
def test_malformed_request_shapes_are_rejected(raw: bytes) -> None:
    with pytest.raises(ProtocolError):
        frames = FrameReader().feed(raw)
        parse_request(frames[0])


def test_ready_must_be_the_first_shape() -> None:
    with pytest.raises(ProtocolError):
        parse_ready({"type": "ready", "extra": True})
    with pytest.raises(ProtocolError):
        parse_ready({"type": "repl"})
    assert parse_ready({"type": "ready"}) == Ready(type="ready")


def test_reply_ok_and_error_are_consistent() -> None:
    with pytest.raises(ProtocolError):
        parse_reply({"id": 0, "ok": True, "result": None, "error": {"type": "E", "message": "m"}})
    with pytest.raises(ProtocolError):
        parse_reply({"id": 0, "ok": False, "result": None, "error": None})
    parsed = parse_reply({"id": 0, "ok": False, "result": None, "error": {"type": "E", "message": "m"}})
    assert parsed.error is not None and parsed.error.type == "E"


@pytest.mark.anyio
async def test_unsolicited_reply_is_a_protocol_failure(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    kernel._ready_done = True
    loop = asyncio.get_running_loop()
    future: asyncio.Future[object] = loop.create_future()
    kernel._pending[0] = future

    kernel.handle_pipe_data(1, encode_frame(Reply(id=1, ok=True, result="x")))

    failure = future.result()
    assert failure.kind == "protocol"
    assert kernel.is_closing


@pytest.mark.anyio
async def test_pre_ready_garbage_fails_closed(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    kernel.handle_pipe_data(1, b"noise-before-ready\n")
    assert kernel.is_closing


@pytest.mark.anyio
async def test_reply_before_ready_fails_closed(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    kernel.handle_pipe_data(1, encode_frame(Reply(id=0, ok=True, result=None)))
    assert kernel.is_closing


@pytest.mark.anyio
async def test_wrong_id_settles_once_and_closes(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    kernel._ready_done = True
    loop = asyncio.get_running_loop()
    future: asyncio.Future[object] = loop.create_future()
    kernel._pending[0] = future

    kernel.handle_pipe_data(1, encode_frame(Reply(id=99, ok=True, result=None)))
    first = future.result()
    assert first.kind == "protocol"
    assert kernel.is_closing
    # A second frame must not resurrect the settled request or crash the receiver.
    kernel.handle_pipe_data(1, json.dumps({"id": 0, "ok": True, "result": "late", "error": None}).encode() + b"\n")
    assert future.done() and future.result() is first


@pytest.mark.anyio
async def test_duplicate_reply_closes_the_worker(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    kernel._ready_done = True
    loop = asyncio.get_running_loop()
    future: asyncio.Future[object] = loop.create_future()
    kernel._pending[0] = future
    reply = encode_frame(Reply(id=0, ok=True, result="first"))

    kernel.handle_pipe_data(1, reply + reply)

    first = future.result()
    assert isinstance(first, Reply) and first.result == "first"
    assert kernel.is_closing, "a duplicate reply must not leave the worker usable"


@pytest.mark.anyio
async def test_truncated_eof_is_a_protocol_failure(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    kernel._ready_done = True
    loop = asyncio.get_running_loop()
    future: asyncio.Future[object] = loop.create_future()
    kernel._pending[0] = future

    kernel.handle_pipe_data(1, b'{"id":0,"code":"1"')
    assert kernel._reader.has_partial
    kernel.handle_pipe_lost(1, None)

    failure = future.result()
    assert failure.kind == "protocol"
    assert kernel.is_closing


@pytest.mark.anyio
async def test_completed_cell_reclaims_its_spool_and_keeps_the_worker(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    await kernel.ensure_started()
    try:
        first = await kernel.execute("import sys; print('hello')", 10, fresh=True)
        assert first.ok and "hello" in first.stdout
        tempdir = kernel._tempdir
        assert tempdir is not None
        assert not list(tempdir.glob("cell-*")), "completed spools must not accumulate"
        again = await kernel.execute("1 + 1", 10, fresh=False)
        assert again.ok and again.result == "2"
        assert kernel.is_ready
    finally:
        await kernel.close()


@pytest.mark.anyio
async def test_force_release_is_a_final_synchronous_sweep(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())
    await kernel.ensure_started()
    pid = kernel.pid
    tempdir = kernel._tempdir
    assert pid is not None and tempdir is not None

    kernel.force_release()

    assert kernel.is_closed
    assert not tempdir.exists()
    await wait_dead(pid)


@pytest.mark.anyio
async def test_close_ignores_a_completed_startup_failure(tmp_path: Path) -> None:
    kernel = Kernel(session_id="s", workdir=tmp_path, config=Config())

    async def failed_startup() -> None:
        raise CleanupIncomplete("rollback could not be confirmed")

    task = asyncio.create_task(failed_startup())
    with contextlib.suppress(CleanupIncomplete):
        await task
    kernel._spawn_task = task

    await kernel.close()
    assert kernel.is_closed
