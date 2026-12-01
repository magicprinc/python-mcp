"""Explicit session contract over the real MCP stdio entry point.

Every call here is a real ``call_tool`` on a real server process: open a session,
address it only by its returned UID, and prove that nothing routes by directory,
chat metadata or environment.  Broad suite migration is a separate item.
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.types import CallToolResult

from conftest import call, connect, error_code, launcher_processes, server_process, structured, text

pytestmark = pytest.mark.anyio

LEGACY_META_KEY = "ai.opencode/sessionID"
RECOVERY_MESSAGE = "Open a session with repl_open_session first."
SESSION_TOOLS = ("repl_execute", "repl_run_file", "repl_reset", "repl_stop")
REJECTABLE_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("repl_execute", {"code": "value = 1"}),
    ("repl_run_file", {"file_path": "absent.py"}),
    ("repl_reset", {}),
    ("repl_stop", {}),
)


async def open_session(client: ClientSession, workdir: Path) -> dict[str, Any]:
    result = await client.call_tool("repl_open_session", {"workdir": str(workdir)})
    assert isinstance(result, CallToolResult)
    payload = structured(result)
    assert result.is_error is False and payload["ok"] is True, payload
    return payload


async def execute(client: ClientSession, uid: str, code: str) -> CallToolResult:
    return await client.call_tool("repl_execute", {"session_uid": uid, "code": code})


def value(result: CallToolResult) -> object:
    payload = structured(result)
    assert payload["ok"] is True, payload
    return ast.literal_eval(str(payload["result"]))


def same_path(left: object, right: Path) -> bool:
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


async def test_open_starts_a_ready_worker_in_the_requested_directory(tmp_path: Path, workdir: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    async with connect(workdir) as client:
        server = server_process()
        assert launcher_processes(server.pid) == [], "connecting must not start a worker"

        opened = await open_session(client, other)
        uid = opened["session_uid"]
        assert isinstance(uid, str) and len(uid) >= 20, "the UID must be an unguessable token, not a directory"
        assert isinstance(opened["kernel_id"], str) and opened["kernel_id"]
        assert same_path(opened["workdir"], other)
        # A ready worker exists before any cell was submitted.
        assert len(launcher_processes(server.pid)) == 1

        cwd = await execute(client, uid, "import os\nos.getcwd()")
        assert same_path(value(cwd), other), "the interpreter must start in the requested directory"

        # Each open mints a new UID even for the same directory.
        second = await open_session(client, other)
        assert second["session_uid"] != uid
        assert len(launcher_processes(server.pid)) == 2


async def test_two_sessions_in_one_directory_keep_separate_state(tmp_path: Path, workdir: Path) -> None:
    async with connect(workdir) as client:
        a = await open_session(client, workdir)
        b = await open_session(client, workdir)
        uid_a, uid_b = a["session_uid"], b["session_uid"]
        assert uid_a != uid_b

        assert structured(await execute(client, uid_a, "import os\nmarker = 'a'"))["ok"] is True
        assert structured(await execute(client, uid_b, "import os"))["ok"] is True
        pid_a = value(await execute(client, uid_a, "os.getpid()"))
        pid_b = value(await execute(client, uid_b, "os.getpid()"))
        assert pid_a != pid_b, "one UID must be one interpreter, not one directory"
        assert value(await execute(client, uid_a, "(marker, os.getpid())")) == ("a", pid_a)
        assert value(await execute(client, uid_b, "('marker' in dir(), os.getpid())")) == (False, pid_b)

        # A relative script resolves against the session's own directory, never
        # the dispatcher's: the file exists only under the second session.
        other = tmp_path / "other"
        other.mkdir()
        (other / "only-here.py").write_text("print('other')\n", encoding="utf-8")
        elsewhere = await open_session(client, other)
        ok = await client.call_tool(
            "repl_run_file",
            {"session_uid": elsewhere["session_uid"], "file_path": "only-here.py"},
        )
        assert structured(ok)["ok"] is True, "the bound directory must win over the dispatcher cwd"
        assert structured(ok)["stdout"].strip() == "other"
        assert same_path(Path(str(structured(ok)["file"])).parent, other)
        denied = await client.call_tool(
            "repl_run_file",
            {"session_uid": uid_a, "file_path": "only-here.py"},
        )
        assert error_code(denied) == "FileError", "a session must not read another session's directory"
        missing = await client.call_tool(
            "repl_run_file",
            {"session_uid": elsewhere["session_uid"], "file_path": "missing-here.py"},
        )
        assert error_code(missing) == "FileError"


async def test_every_tool_requires_an_explicit_uid(workdir: Path) -> None:
    async with connect(workdir, extra_env={"PYTHON_REPL_MCP_SESSION": "legacy-default"}) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert sorted(tools) == [
            "repl_execute",
            "repl_open_session",
            "repl_reset",
            "repl_run_file",
            "repl_stop",
        ], "the public surface is exactly the five explicit-session tools"
        for name in SESSION_TOOLS:
            schema = tools[name].input_schema or {}
            assert "session_uid" in (schema.get("properties") or {}), name
            assert "session_uid" in (schema.get("required") or []), name
        open_schema = tools["repl_open_session"].input_schema or {}
        assert "workdir" in (open_schema.get("required") or [])

        # Plausible legacy host identity must not select, create or execute anything.
        for name, arguments in (
            ("repl_execute", {"code": "value = 1"}),
            ("repl_run_file", {"file_path": "x.py"}),
            ("repl_reset", {}),
            ("repl_stop", {}),
        ):
            result = await client.call_tool(name, arguments, meta={LEGACY_META_KEY: "chat-a"})
            assert isinstance(result, CallToolResult) and result.is_error is True, name
            assert "InvalidSession" not in text(result), "a missing UID is a schema error, not a lookup"
        missing_workdir = await client.call_tool("repl_open_session", {})
        assert missing_workdir.is_error is True
        assert launcher_processes(server_process().pid) == []


async def test_open_requires_an_existing_absolute_directory(tmp_path: Path, workdir: Path) -> None:
    not_a_directory = workdir / "not-a-dir.txt"
    not_a_directory.write_text("not a directory", encoding="utf-8")
    absent = tmp_path / "absent" / "nested"
    candidates: dict[str, str] = {
        "relative": "sub",
        "missing": str(absent),
        "file": str(not_a_directory),
        "nul": str(workdir) + "\0tail",
    }
    if os.name == "nt":
        candidates["drive-relative"] = f"{workdir.drive}no-such-session-dir"
        candidates["root-relative"] = "\\no-such-session-dir"
    async with connect(workdir) as client:
        for label, requested in candidates.items():
            result = await client.call_tool("repl_open_session", {"workdir": requested})
            assert isinstance(result, CallToolResult) and result.is_error is True, label
            assert error_code(result) == "SessionDirectoryUnavailable", label
        empty = await client.call_tool("repl_open_session", {"workdir": ""})
        assert empty.is_error is True
        assert not (workdir / "sub").exists(), "a rejected open must not create the requested directory"
        assert not absent.exists()
        assert launcher_processes(server_process().pid) == []

        # The dispatcher's own existing absolute directory is a valid choice.
        opened = await open_session(client, workdir)
        assert same_path(opened["workdir"], workdir)

        # An existing drive root is an absolute directory too.
        drive_root = Path(f"{workdir.drive}\\")
        if drive_root.is_dir():  # noqa: ASYNC240 - test path check
            rooted = await open_session(client, drive_root)
            assert same_path(rooted["workdir"], drive_root)
            stopped = await call(client, "repl_stop", rooted["session_uid"])
            assert structured(stopped)["ok"] is True


async def test_unknown_and_stopped_uids_are_rejected_without_work(workdir: Path) -> None:
    async with connect(workdir) as client:
        opened = await open_session(client, workdir)
        uid = opened["session_uid"]
        assert structured(await client.call_tool("repl_stop", {"session_uid": uid}))["ok"] is True
        assert launcher_processes(server_process().pid) == [], "stop must confirm worker exit"
        for label, bogus in (("empty", ""), ("stopped", uid), ("unknown", "not-a-real-uid")):
            for name, arguments in REJECTABLE_CALLS:
                result = await client.call_tool(name, {"session_uid": bogus, **arguments})
                assert isinstance(result, CallToolResult) and result.is_error is True, (label, name)
                assert error_code(result) == "InvalidSession", (label, name)
                payload = structured(result)
                assert payload["error"]["message"] == RECOVERY_MESSAGE, (label, name)
                assert "traceback" not in payload, (label, name)
                if bogus:
                    assert bogus not in text(result), "a rejected UID must not be echoed"
        assert launcher_processes(server_process().pid) == [], "no rejected call may start a worker"


async def test_oversized_uids_get_the_generic_error_without_echo(workdir: Path) -> None:
    # Synthetic canary, deliberately longer than any accepted UID: the schema must
    # accept the required string so the service, not Pydantic, answers generically.
    canary = "synthetic-" + "u" * 640
    async with connect(workdir) as client:
        for name, arguments in REJECTABLE_CALLS:
            result = await client.call_tool(name, {"session_uid": canary, **arguments})
            assert isinstance(result, CallToolResult) and result.is_error is True, name
            assert error_code(result) == "InvalidSession", name
            payload = structured(result)
            assert payload["error"]["message"] == RECOVERY_MESSAGE, name
            assert "traceback" not in payload, name
            assert canary not in text(result), "an oversized rejected UID must not be echoed"
            assert canary not in json.dumps(payload), "the structured error must not carry the canary"
            assert canary not in result.model_dump_json(), "no part of the reply may echo the canary"
        assert launcher_processes(server_process().pid) == [], "no rejected call may start a worker"
