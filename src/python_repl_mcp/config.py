"""Validated runtime settings.

The limits are initial defaults and are not a measured capacity claim.
"""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

from python_repl_mcp.opencode import OpenCode

if TYPE_CHECKING:  # pragma: no cover - type-only import avoids a runtime cycle
    from python_repl_mcp.kernel import Kernel

WORKDIR_ENV: Final = "PYTHON_REPL_MCP_WORKDIR"
SESSION_ENV: Final = "PYTHON_REPL_MCP_SESSION"
IDLE_ENV: Final = "PYTHON_REPL_MCP_IDLE_TIMEOUT"
DEFAULT_SESSION: Final = "default"
MAX_SESSION_ID_CHARS: Final = 512
DEFAULT_IDLE_SECONDS: Final = 30.0 * 60.0

AfterSpawnHook = Callable[["Kernel"], Awaitable[None]]
BeforeConfirmExitHook = Callable[["Kernel"], Awaitable[None]]
BeforeTransportPublishHook = Callable[["Kernel", asyncio.SubprocessTransport], Awaitable[None]]
BeforeHelperPublishHook = Callable[[int], Awaitable[None]]
BeforeHelperExitHook = Callable[[], Awaitable[None]]
ExecutionWaitingHook = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Hooks:
    """Narrow test seams; production configuration never sets them."""

    after_spawn: AfterSpawnHook | None = None
    before_transport_publish: BeforeTransportPublishHook | None = None
    before_confirm_exit: BeforeConfirmExitHook | None = None
    before_helper_publish: BeforeHelperPublishHook | None = None
    before_helper_exit: BeforeHelperExitHook | None = None
    execution_waiting: ExecutionWaitingHook | None = None


@dataclass(frozen=True, slots=True)
class Config:
    workdir: Path
    session_id: str | None = None
    max_sessions: int = 16
    handshake_timeout: float = 15.0
    default_timeout: float = 30.0
    max_timeout: float = 600.0
    cleanup_timeout: float = 5.0
    idle_timeout: float = DEFAULT_IDLE_SECONDS
    hooks: Hooks | None = field(default=None)
    opencode: OpenCode | None = None


def load_config() -> Config:
    raw = os.environ.get(WORKDIR_ENV)
    workdir = Path(raw) if raw else Path.cwd()
    if not workdir.is_dir():
        raise ValueError(f"{WORKDIR_ENV} is not a directory: {workdir}")
    session_id = os.environ.get(SESSION_ENV)
    if session_id is not None and (not session_id or len(session_id) > MAX_SESSION_ID_CHARS):
        raise ValueError(f"{SESSION_ENV} must be a nonempty string of at most {MAX_SESSION_ID_CHARS} characters")
    idle_raw = os.environ.get(IDLE_ENV)
    idle_timeout = DEFAULT_IDLE_SECONDS
    if idle_raw is not None:
        try:
            idle_timeout = float(idle_raw)
        except ValueError as exc:
            raise ValueError(f"{IDLE_ENV} must be a number of seconds (0 disables idle eviction)") from exc
        if not math.isfinite(idle_timeout) or idle_timeout < 0:
            raise ValueError(f"{IDLE_ENV} must be a finite nonnegative number of seconds")
    return Config(
        workdir=workdir.resolve(),
        session_id=session_id or None,
        idle_timeout=idle_timeout,
        opencode=OpenCode.from_environment(),
    )
