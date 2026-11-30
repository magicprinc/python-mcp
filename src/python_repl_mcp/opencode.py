"""Resolve a chat directory through the configured local OpenCode owner."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from python_repl_mcp._helper import (
    BeforePublish,
    ExitUnconfirmed,
    HelperFailed,
    HelperOutput,
    HelperTimeout,
    base_environment,
    run_helper,
)
from python_repl_mcp.errors import SessionDirectoryUnavailable

SERVER_ENV: Final = "PYTHON_REPL_MCP_OPENCODE_SERVER"
CLI_ENV: Final = "PYTHON_REPL_MCP_OPENCODE_CLI"
AUTH_ENV: Final = ("OPENCODE_PASSWORD", "OPENCODE_USERNAME")
_PROXY_ENV: Final = ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY")
_LOOKUP_SECONDS: Final = 5.0
_EXIT_SECONDS: Final = 5.0
_MAX_REPLY_BYTES: Final = 256 * 1024
_SESSION_ID: Final = re.compile(r"[A-Za-z0-9_-]+")
_CHECK_CODE: Final = "import os, sys\nraise SystemExit(0 if os.path.isdir(sys.argv[1]) else 3)\n"


class LookupFailed(Exception):
    """Internal: this attempt cannot produce a usable chat directory."""


def valid_session_id(value: str) -> bool:
    """Keep chat metadata a single CLI value and HTTP path segment."""
    return _SESSION_ID.fullmatch(value) is not None


def _cli_environment() -> dict[str, str]:
    """The selected loopback owner is the only destination for the host credential."""
    return {name: value for name, value in os.environ.items() if name.upper() not in _PROXY_ENV}


def _checker_environment() -> dict[str, str]:
    return base_environment()


def _checker_python() -> str:
    # A venv ``python.exe`` is only a redirector; the check needs no venv.
    return getattr(sys, "_base_executable", sys.executable)


@dataclass(frozen=True, slots=True)
class OpenCode:
    server: str | None
    cli: Path | None

    @classmethod
    def from_environment(cls) -> OpenCode | None:
        server = os.environ.get(SERVER_ENV)
        if server is None:
            return None
        if server.strip().lower() == "auto":
            server = None
        else:
            address = re.fullmatch(r"http://(?:127\.0\.0\.1|\[::1\]):([0-9]{1,5})", server)
            if address is None or not 0 < int(address[1]) <= 65535:
                raise ValueError(f"{SERVER_ENV} must be 'auto' or a literal loopback HTTP endpoint with a port")
        executable = os.environ.get(CLI_ENV)
        cli = Path(executable) if executable else None
        if cli is not None and (not cli.is_absolute() or cli.suffix.lower() != ".exe"):
            raise ValueError(f"{CLI_ENV} must be the absolute path to the native OpenCode .exe")
        return cls(server, cli)

    async def workdir(
        self,
        session_id: str,
        dispatcher_workdir: Path,
        *,
        deadline: float | None = None,
        abandoned: asyncio.Event | None = None,
        before_publish: BeforePublish | None = None,
    ) -> Path:
        if self.cli is None or (self.server is not None and not os.environ.get(AUTH_ENV[0])):
            raise SessionDirectoryUnavailable(
                "pooled OpenCode requires a native CLI; an explicit endpoint also requires host authentication"
            )
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + _LOOKUP_SECONDS
        try:
            if abandoned is not None and abandoned.is_set():
                raise LookupFailed("the caller left before the lookup started")
            reply = await self._session_reply(session_id, dispatcher_workdir, deadline, before_publish=before_publish)
            if abandoned is not None and abandoned.is_set():
                raise LookupFailed("the caller left before the directory check")
            path = _directory(reply, session_id)
            if path is not None and await self._is_directory(path, dispatcher_workdir, deadline, before_publish):
                return path
        except ExitUnconfirmed:
            raise
        except LookupFailed, OSError, RecursionError, TimeoutError, ValueError:
            # Never expose the CLI's output, argv, or authentication in a tool reply.
            pass
        raise SessionDirectoryUnavailable("could not resolve this chat's directory from the configured OpenCode host")

    async def _session_reply(
        self,
        session_id: str,
        dispatcher_workdir: Path,
        deadline: float,
        before_publish: BeforePublish | None = None,
    ) -> bytes:
        argv = [str(self.cli), "api"]
        if self.server is not None:
            argv.extend(["--server", self.server])
        argv.extend(["session.get", "--param", f"sessionID={session_id}"])
        status, output = await self._run(
            argv,
            cwd=dispatcher_workdir,
            env=_cli_environment(),
            deadline=deadline,
            before_publish=before_publish,
        )
        if status != 0:
            raise LookupFailed("OpenCode session lookup failed")
        return output

    async def _is_directory(
        self,
        path: Path,
        dispatcher_workdir: Path,
        deadline: float,
        before_publish: BeforePublish | None = None,
    ) -> bool:
        # The check runs in its own process so a stalled filesystem cannot hold
        # the dispatcher open; its cwd never depends on the directory it checks.
        status, _ = await self._run(
            [str(_checker_python()), "-I", "-S", "-B", "-c", _CHECK_CODE, str(path)],
            cwd=dispatcher_workdir,
            env=_checker_environment(),
            deadline=deadline,
            before_publish=before_publish,
        )
        return status == 0

    async def _run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        deadline: float,
        before_publish: BeforePublish | None = None,
    ) -> tuple[int, bytes]:
        try:
            return await run_helper(
                argv,
                cwd=cwd,
                env=dict(env),
                deadline=deadline,
                max_output=_MAX_REPLY_BYTES,
                exit_seconds=_EXIT_SECONDS,
                before_publish=before_publish,
            )
        except HelperTimeout as exc:
            raise LookupFailed("the OpenCode helper deadline expired") from exc
        except HelperOutput as exc:
            raise LookupFailed("OpenCode helper output exceeded its limit") from exc
        except HelperFailed as exc:
            raise LookupFailed("the OpenCode helper could not report a usable exit") from exc


def _directory(reply: bytes, session_id: str) -> Path | None:
    payload: object = json.loads(reply)
    if not isinstance(payload, dict):
        return None
    data = cast("dict[str, object]", payload).get("data")
    if not isinstance(data, dict):
        return None
    session = cast("dict[str, object]", data)
    location = session.get("location")
    if session.get("id") != session_id or not isinstance(location, dict):
        return None
    directory = cast("dict[str, object]", location).get("directory")
    if not isinstance(directory, str) or "\0" in directory:
        return None
    path = Path(directory)
    return path if path.is_absolute() else None
