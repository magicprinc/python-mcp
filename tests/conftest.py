"""Shared harness: real stdio transport, real processes, no mocks."""

from __future__ import annotations

import asyncio
import gc
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psutil
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
SESSION_KEY = "ai.opencode/sessionID"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _collect_after_test():
    yield
    gc.collect()


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    directory = tmp_path / "work"
    directory.mkdir()
    return directory


@pytest.fixture
def chat_id() -> str:
    return f"chat-{uuid.uuid4().hex}"


def server_parameters(
    workdir: Path,
    extra_paths: list[Path] | None = None,
    extra_env: dict[str, str] | None = None,
) -> StdioServerParameters:
    paths = [str(SRC), *(str(path) for path in extra_paths or [])]
    env = {
        "PYTHONPATH": os.pathsep.join(paths),
        "PYTHON_REPL_MCP_WORKDIR": str(workdir),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(extra_env or {})
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "python_repl_mcp.server"],
        env=env,
        cwd=str(workdir),
    )


@asynccontextmanager
async def connect(
    workdir: Path,
    extra_paths: list[Path] | None = None,
    extra_env: dict[str, str] | None = None,
) -> AsyncIterator[ClientSession]:
    async with (
        stdio_client(server_parameters(workdir, extra_paths, extra_env)) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


async def call(
    session: ClientSession,
    tool: str,
    chat: str | None,
    **arguments: Any,
) -> CallToolResult:
    if chat is None:
        result = await session.call_tool(tool, arguments)
    else:
        result = await session.call_tool(tool, arguments, meta={SESSION_KEY: chat})
    assert isinstance(result, CallToolResult), f"unexpected result type {type(result)!r}"
    return result


async def execute(
    session: ClientSession,
    chat: str | None,
    code: str,
    timeout_seconds: float | None = None,
) -> CallToolResult:
    arguments: dict[str, Any] = {"code": code}
    if timeout_seconds is not None:
        arguments["timeout_seconds"] = timeout_seconds
    return await call(session, "repl_execute", chat, **arguments)


def structured(result: CallToolResult) -> dict[str, Any]:
    assert result.structured_content is not None, "tool returned no structured content"
    assert isinstance(result.structured_content, dict)
    return result.structured_content


def text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def error_code(result: CallToolResult) -> str:
    payload = structured(result)
    error = payload.get("error")
    assert isinstance(error, dict), f"no structured error in {payload!r}"
    return str(error["code"])


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float = 20.0,
    interval: float = 0.02,
    message: str = "condition",
) -> None:
    """Bounded wait used only for coordination; the assertion owns the verdict."""
    deadline = time.monotonic() + timeout_seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {message}")
        await asyncio.sleep(interval)


def process_alive(pid: int, create_time: float | None = None) -> bool:
    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return False
    if create_time is not None and abs(process.create_time() - create_time) > 0.01:
        return False  # the pid was reused
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def process_create_time(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None


async def wait_dead(pid: int, create_time: float | None = None, *, timeout_seconds: float = 20.0) -> None:
    await wait_until(
        lambda: not process_alive(pid, create_time),
        timeout_seconds=timeout_seconds,
        message=f"process {pid} to exit",
    )


def server_process() -> psutil.Process:
    """The real MCP server child launched by stdio_client in this test process."""
    for child in psutil.Process().children(recursive=True):
        try:
            command = " ".join(child.cmdline())
        except psutil.Error:
            continue
        if "python_repl_mcp.server" in command:
            return child
    raise AssertionError("the MCP server process was not found")


def launcher_processes(server_pid: int) -> list[psutil.Process]:
    """One launcher per live worker tree; the worker itself is its child."""
    result: list[psutil.Process] = []
    for child in psutil.Process(server_pid).children(recursive=True):
        try:
            command = " ".join(child.cmdline())
            parent_command = " ".join(child.parent().cmdline())
        except psutil.Error:
            continue
        # A venv can put a redirector and the real interpreter in one logical
        # process tree; count only the top-level launcher per worker.
        if "launcher.py" in command and "launcher.py" not in parent_command:
            result.append(child)
    return result
