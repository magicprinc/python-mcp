"""Validated runtime settings.

Only the working directory is configurable through the environment; the limits
are the architecture's initial defaults and are not a measured capacity claim.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:  # pragma: no cover - type-only import avoids a runtime cycle
    from python_repl_mcp.kernel import Kernel

WORKDIR_ENV: Final = "PYTHON_REPL_MCP_WORKDIR"

AfterSpawnHook = Callable[["Kernel"], Awaitable[None]]
BeforeConfirmExitHook = Callable[["Kernel"], Awaitable[None]]
BeforeTransportPublishHook = Callable[["Kernel", asyncio.SubprocessTransport], Awaitable[None]]
ExecutionWaitingHook = Callable[[str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Hooks:
    """Narrow test seams; production configuration never sets them."""

    after_spawn: AfterSpawnHook | None = None
    before_transport_publish: BeforeTransportPublishHook | None = None
    before_confirm_exit: BeforeConfirmExitHook | None = None
    execution_waiting: ExecutionWaitingHook | None = None


@dataclass(frozen=True, slots=True)
class Config:
    workdir: Path
    max_sessions: int = 16
    handshake_timeout: float = 15.0
    default_timeout: float = 30.0
    max_timeout: float = 600.0
    cleanup_timeout: float = 5.0
    hooks: Hooks | None = field(default=None)


def load_config() -> Config:
    raw = os.environ.get(WORKDIR_ENV)
    workdir = Path(raw) if raw else Path.cwd()
    if not workdir.is_dir():
        raise ValueError(f"{WORKDIR_ENV} is not a directory: {workdir}")
    return Config(workdir=workdir.resolve())
