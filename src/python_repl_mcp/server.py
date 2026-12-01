"""MCP surface: explicit sessions, execution and result shaping.

``repl_open_session`` is the only way to obtain a worker: it returns an opaque
session UID that every other tool must present.  There is no directory, chat or
``_meta`` routing, so two callers in one directory keep separate interpreters.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Final, cast

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field

from python_repl_mcp import __version__
from python_repl_mcp.config import Config, load_config
from python_repl_mcp.errors import ReplError
from python_repl_mcp.kernel import ExecuteOutcome
from python_repl_mcp.protocol import MAX_CODE_CHARS
from python_repl_mcp.service import ReplService

DEFAULT_TIMEOUT_SECONDS: Final = 30.0
MAX_TIMEOUT_SECONDS: Final = 600.0
# Required string, deliberately unconstrained: every rejected value must come back
# as the service's generic InvalidSession rather than a schema error that echoes it.
type SessionUid = Annotated[str, Field(description="Session UID returned by repl_open_session.")]


class ErrorInfo(BaseModel):
    """Compact failure details; never contains code or raw protocol frames."""

    code: str
    message: str
    type: str | None = None
    traceback: str | None = None
    line: int | None = None
    offset: int | None = None
    context: str | None = None


class ResultModel(BaseModel):
    """Structured tool result shared by opening, execution and lifecycle calls."""

    ok: bool
    session_uid: str | None = None
    file: str | None = None
    stdout: str = ""
    stderr: str = ""
    result: str | None = None
    result_type: str | None = None
    result_truncated: bool = False
    result_json: Any | None = None
    truncated: bool = False
    capture_complete: bool = True
    fresh_kernel: bool = False
    kernel_id: str | None = None
    workdir: str | None = None
    error: ErrorInfo | None = None


def _service(ctx: Context) -> ReplService:
    return cast(ReplService, ctx.request_context.lifespan_context)


def _render(model: ResultModel) -> str:
    parts: list[str] = []
    if model.error is not None:
        location = ""
        if model.error.line is not None:
            location = f" (line {model.error.line}"
            if model.error.offset is not None:
                location += f", offset {model.error.offset}"
            location += ")"
        parts.append(f"{model.error.code}: {model.error.message}{location}")
        if model.error.traceback:
            parts.append(model.error.traceback)
    else:
        parts.append("ok" if model.ok else "failed")
    if model.session_uid is not None:
        parts.append(f"session_uid: {model.session_uid}")
        if model.workdir is not None:
            parts.append(f"workdir: {model.workdir}")
    if model.stdout:
        parts.append(f"stdout:\n{model.stdout}")
    if model.stderr:
        parts.append(f"stderr:\n{model.stderr}")
    if model.result is not None:
        parts.append(f"result: {model.result}")
    if model.result_type is not None:
        parts.append(f"result_type: {model.result_type}")
    if model.result_truncated:
        parts.append("[result truncated]")
    if model.file is not None:
        parts.append(f"file: {model.file}")
        if model.workdir is not None:
            parts.append(f"workdir: {model.workdir}")
    if model.kernel_id is not None:
        parts.append(f"kernel: {model.kernel_id}")
    if model.truncated:
        parts.append("[output truncated]")
    if not model.capture_complete:
        parts.append("[capture incomplete]")
    return "\n".join(parts)


def _result(model: ResultModel, *, is_error: bool, include_result_json: bool = False) -> CallToolResult:
    structured = model.model_dump(mode="json", exclude_none=True)
    if include_result_json and "result_json" not in structured:
        # A displayed None carries JSON null; exclude_none must not drop it.
        structured["result_json"] = None
    return CallToolResult(
        content=[TextContent(type="text", text=_render(model))],
        structured_content=structured,
        is_error=is_error,
    )


def _tool_error(exc: ReplError) -> CallToolResult:
    return _result(
        ResultModel(ok=False, error=ErrorInfo(code=exc.code, message=exc.message)),
        is_error=True,
    )


def _execution_result(outcome: ExecuteOutcome) -> CallToolResult:
    error = None
    if outcome.error_code is not None:
        error = ErrorInfo(
            code=outcome.error_code,
            message=outcome.error_message or outcome.error_code,
            type=outcome.error_type,
            traceback=outcome.error_traceback,
            line=outcome.error_line,
            offset=outcome.error_offset,
            context=outcome.error_context,
        )
    result_json = None
    if outcome.result_json is not None:
        try:
            result_json = json.loads(outcome.result_json)
        except ValueError:
            result_json = None
    return _result(
        ResultModel(
            ok=outcome.ok,
            file=outcome.file,
            stdout=outcome.stdout,
            stderr=outcome.stderr,
            result=outcome.result,
            result_type=outcome.result_type,
            result_truncated=outcome.result_truncated,
            result_json=result_json,
            truncated=outcome.truncated,
            capture_complete=outcome.capture_complete,
            fresh_kernel=outcome.fresh_kernel,
            kernel_id=outcome.kernel_id,
            workdir=outcome.workdir,
            error=error,
        ),
        is_error=False,
        include_result_json=outcome.result_json is not None,
    )


def create_server(config: Config | None = None) -> MCPServer:
    """Build the MCP server; ``config`` is a test seam, production loads it lazily."""

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncGenerator[ReplService]:
        service = ReplService(config if config is not None else load_config())
        try:
            yield service
        finally:
            await service.close()

    server: MCPServer = MCPServer(
        name="python-repl-mcp",
        version=__version__,
        lifespan=lifespan,
        instructions=(
            "Runs complete Python cells in one persistent interpreter per session. "
            "Call repl_open_session with an existing absolute directory first; it "
            "returns the session_uid every other call must pass. State survives "
            "between calls; use repl_reset for a clean interpreter in the same "
            "directory and repl_stop to release the session."
        ),
    )

    @server.tool()
    async def repl_open_session(
        workdir: Annotated[
            str,
            Field(
                min_length=1,
                max_length=4_096,
                description=(
                    "Absolute path to an existing directory. The new interpreter starts there and "
                    "relative paths in later calls resolve against it."
                ),
            ),
        ],
        ctx: Context,
    ) -> Annotated[CallToolResult, ResultModel]:
        """Start a ready interpreter in ``workdir`` and return its new session UID."""
        try:
            opened = await _service(ctx).open_session(workdir)
        except ReplError as exc:
            return _tool_error(exc)
        return _result(
            ResultModel(
                ok=True,
                session_uid=opened.session_uid,
                workdir=str(opened.workdir),
                kernel_id=opened.kernel_id,
            ),
            is_error=False,
        )

    @server.tool()
    async def repl_execute(
        session_uid: SessionUid,
        code: Annotated[
            str,
            Field(
                min_length=1,
                max_length=MAX_CODE_CHARS,
                description=(
                    "Complete Python source for one cell. The final expression value is returned; "
                    "a lone string literal is a docstring and has no result."
                ),
            ),
        ],
        ctx: Context,
        timeout_seconds: Annotated[
            float,
            Field(
                default=DEFAULT_TIMEOUT_SECONDS,
                gt=0,
                le=MAX_TIMEOUT_SECONDS,
                allow_inf_nan=False,
                description="Wall-clock limit for this cell, in seconds.",
            ),
        ] = DEFAULT_TIMEOUT_SECONDS,
    ) -> Annotated[CallToolResult, ResultModel]:
        """Run one Python cell; returns the final expression value when present."""
        try:
            outcome = await _service(ctx).execute(session_uid, code, timeout_seconds)
        except ReplError as exc:
            return _tool_error(exc)
        return _execution_result(outcome)

    @server.tool()
    async def repl_run_file(
        session_uid: SessionUid,
        file_path: Annotated[
            str,
            Field(
                min_length=1,
                max_length=4_096,
                description=(
                    "Python file to run; a relative path resolves against the directory the session was opened with."
                ),
            ),
        ],
        ctx: Context,
        args: Annotated[
            list[str],
            Field(
                max_length=64,
                description="Arguments exposed to the script as sys.argv[1:].",
            ),
        ] = [],  # noqa: B006 - the SDK only reads this default
        timeout_seconds: Annotated[
            float,
            Field(
                default=DEFAULT_TIMEOUT_SECONDS,
                gt=0,
                le=MAX_TIMEOUT_SECONDS,
                allow_inf_nan=False,
                description="Wall-clock limit for this script, in seconds.",
            ),
        ] = DEFAULT_TIMEOUT_SECONDS,
    ) -> Annotated[CallToolResult, ResultModel]:
        """Run a Python file in the session's persistent namespace; no trailing expression value is reported."""
        try:
            outcome = await _service(ctx).run_file(session_uid, file_path, args, timeout_seconds)
        except ReplError as exc:
            return _tool_error(exc)
        return _execution_result(outcome)

    @server.tool()
    async def repl_reset(
        session_uid: SessionUid,
        ctx: Context,
    ) -> Annotated[CallToolResult, ResultModel]:
        """Replace the session's interpreter with a clean one in the same directory."""
        try:
            await _service(ctx).reset(session_uid)
        except ReplError as exc:
            return _tool_error(exc)
        return _result(ResultModel(ok=True), is_error=False)

    @server.tool()
    async def repl_stop(
        session_uid: SessionUid,
        ctx: Context,
    ) -> Annotated[CallToolResult, ResultModel]:
        """End the session's interpreter without starting a replacement."""
        try:
            await _service(ctx).stop(session_uid)
        except ReplError as exc:
            return _tool_error(exc)
        return _result(ResultModel(ok=True), is_error=False)

    return server


server = create_server()


def main() -> None:
    asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
