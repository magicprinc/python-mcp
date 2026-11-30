"""Pooled routing through the real MCP stdio entry point."""

from pathlib import Path

import pytest

from conftest import call, connect, error_code, execute

pytestmark = pytest.mark.anyio


async def test_pooled_server_never_uses_the_standalone_session_fallback(workdir: Path) -> None:
    # Stop needs chat identity, but no directory lookup or running host.
    env = {
        "PYTHON_REPL_MCP_OPENCODE_SERVER": "http://127.0.0.1:1",
        "PYTHON_REPL_MCP_SESSION": "standalone-fallback",
    }
    async with connect(workdir, extra_env=env) as client:
        for chat in (None, "../not-a-chat"):
            stopped = await call(client, "repl_stop", chat)
            assert stopped.is_error
            assert error_code(stopped) == "MissingSession"
        assert not (await call(client, "repl_stop", "ses_cold")).is_error


async def test_pooled_unavailable_lookup_never_executes_in_dispatcher_directory(workdir: Path) -> None:
    script = workdir / "probe.py"
    script.write_text("from pathlib import Path\nPath('wrong-directory').touch()\n", encoding="utf-8")
    env = {"PYTHON_REPL_MCP_OPENCODE_SERVER": "http://127.0.0.1:1", "PYTHON_REPL_MCP_OPENCODE_CLI": ""}
    async with connect(workdir, extra_env=env) as client:
        assert error_code(await call(client, "repl_run_file", "ses_cold", file_path=script.name)) == (
            "SessionDirectoryUnavailable"
        )
        assert error_code(await call(client, "repl_reset", "ses_cold")) == "SessionDirectoryUnavailable"
        for index in range(17):  # Lookup failure must not exhaust the 16 worker slots.
            reply = await execute(client, f"ses_{index}", "from pathlib import Path\nPath('wrong-directory').touch()")
            assert error_code(reply) == "SessionDirectoryUnavailable"
    assert not (workdir / "wrong-directory").exists()
