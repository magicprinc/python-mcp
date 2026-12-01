"""Validated runtime settings.

The limits are initial defaults and are not a measured capacity claim.  Sessions
are selected only by the UID returned from ``repl_open_session``, so no setting
here names a default or per-chat directory.
"""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:  # pragma: no cover - type-only import avoids a runtime cycle
    from python_repl_mcp.kernel import Kernel

IDLE_ENV: Final = "PYTHON_REPL_MCP_IDLE_TIMEOUT"
DEFAULT_IDLE_SECONDS: Final = 30.0 * 60.0
# Host credentials a worker never needs; the names are host-provided, so they
# stay a fixed tuple rather than a configurable option.
AUTH_ENV: Final = ("OPENCODE_PASSWORD", "OPENCODE_USERNAME")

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
    max_sessions: int = 16
    handshake_timeout: float = 15.0
    default_timeout: float = 30.0
    max_timeout: float = 600.0
    cleanup_timeout: float = 5.0
    idle_timeout: float = DEFAULT_IDLE_SECONDS
    hooks: Hooks | None = field(default=None)


def load_config() -> Config:
    idle_raw = os.environ.get(IDLE_ENV)
    idle_timeout = DEFAULT_IDLE_SECONDS
    if idle_raw is not None:
        try:
            idle_timeout = float(idle_raw)
        except ValueError as exc:
            raise ValueError(f"{IDLE_ENV} must be a number of seconds (0 disables idle eviction)") from exc
        if not math.isfinite(idle_timeout) or idle_timeout < 0:
            raise ValueError(f"{IDLE_ENV} must be a finite nonnegative number of seconds")
    return Config(idle_timeout=idle_timeout)
