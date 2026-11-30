"""Chat-directory lookup: bounded helpers, reply validation and env isolation."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import psutil
import pytest

from conftest import wait_until
from python_repl_mcp import _helper, opencode
from python_repl_mcp.errors import SessionDirectoryUnavailable
from python_repl_mcp.opencode import OpenCode

pytestmark = pytest.mark.anyio


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> OpenCode:
    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic-test-password")
    return OpenCode("http://127.0.0.1:1", Path("C:/synthetic/opencode.exe"))


def reply_for(chat: str, directory: Path) -> bytes:
    return json.dumps({"data": {"id": chat, "location": {"directory": str(directory)}}}).encode()


def serve(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    async def reply(_host: OpenCode, _chat: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        return body

    monkeypatch.setattr(OpenCode, "_session_reply", reply)


async def test_lookup_accepts_an_existing_chat_directory(
    host: OpenCode, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, reply_for("ses_ok", workdir))
    assert await host.workdir("ses_ok", workdir) == workdir


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"data": {"id": "other", "location": {"directory": "C:/tmp"}}}',
        b'{"data": {"id": "ses_bad", "location": {"directory": "relative/dir"}}}',
    ],
    ids=["invalid-json", "not-an-object", "mismatched-id", "relative-directory"],
)
async def test_lookup_rejects_an_unusable_reply(
    host: OpenCode, workdir: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    serve(monkeypatch, body)
    with pytest.raises(SessionDirectoryUnavailable):
        await host.workdir("ses_bad", workdir)


async def test_lookup_rejects_a_directory_that_the_checker_cannot_open(
    host: OpenCode, workdir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vanished = tmp_path / "vanished"
    serve(monkeypatch, reply_for("ses_gone", vanished))
    with pytest.raises(SessionDirectoryUnavailable):
        await host.workdir("ses_gone", workdir)


async def test_lookup_bounds_and_reaps_a_blocked_directory_check(
    host: OpenCode, workdir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "checker.pid"
    serve(monkeypatch, reply_for("ses_blocked", workdir))
    monkeypatch.setattr(
        opencode,
        "_CHECK_CODE",
        f"import os, time\nopen({str(pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\ntime.sleep(60)\n",
    )
    monkeypatch.setattr(opencode, "_LOOKUP_SECONDS", 1.0)
    started = time.monotonic()
    with pytest.raises(SessionDirectoryUnavailable):
        await host.workdir("ses_blocked", workdir)
    assert time.monotonic() - started < 8
    await wait_until(pid_file.exists, timeout_seconds=5, message="the checker to start")
    pid = int(pid_file.read_text(encoding="utf-8"))
    assert not psutil.pid_exists(pid), "the blocked checker outlived the lookup"


async def test_lookup_does_not_start_a_helper_past_its_deadline(
    host: OpenCode, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, reply_for("ses_late", workdir))
    monkeypatch.setattr(_helper, "_remaining", lambda _deadline: -1.0)

    def fail(*_args: object) -> None:
        raise AssertionError("a helper was spawned after the deadline")

    monkeypatch.setattr(_helper, "_Reply", fail)
    with pytest.raises(SessionDirectoryUnavailable):
        await host.workdir("ses_late", workdir)


async def test_lookup_rejects_a_result_that_arrives_after_its_deadline(
    host: OpenCode, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, reply_for("ses_late", workdir))
    remaining = iter([5.0, 5.0, -1.0])
    monkeypatch.setattr(_helper, "_remaining", lambda _deadline: next(remaining, -1.0))
    with pytest.raises(SessionDirectoryUnavailable):
        await host.workdir("ses_late", workdir)


async def test_lookup_reports_an_unconfirmed_helper_exit(
    host: OpenCode, workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, reply_for("ses_mute", workdir))

    class Mute(_helper._Reply):
        def connection_lost(self, exc: Exception | None) -> None:
            # The transport closed, but the exit notification never arrives.
            self._lost = True
            self._check_ready()

    monkeypatch.setattr(_helper, "_Reply", Mute)
    monkeypatch.setattr(opencode, "_EXIT_SECONDS", 0.2)
    with pytest.raises(opencode.ExitUnconfirmed):
        await host.workdir("ses_mute", workdir)


async def test_runner_reports_the_real_exit_status(host: OpenCode, workdir: Path) -> None:
    deadline = asyncio.get_running_loop().time() + 10
    status, output = await host._run(
        [opencode._checker_python(), "-I", "-B", "-c", "import sys; print('ok'); raise SystemExit(7)"],
        cwd=workdir,
        env=opencode._checker_environment(),
        deadline=deadline,
    )
    assert status == 7 and output.strip() == b"ok"


def test_helper_environments_keep_the_host_credential_out_of_the_checker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENCODE_PASSWORD", "synthetic-test-password")
    monkeypatch.setenv("OPENCODE_USERNAME", "synthetic-test-user")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    checker = opencode._checker_environment()
    cli = opencode._cli_environment()
    assert not set(checker) & set(opencode.AUTH_ENV)
    assert cli["OPENCODE_PASSWORD"] == "synthetic-test-password"
    assert cli["OPENCODE_USERNAME"] == "synthetic-test-user"
    assert "HTTP_PROXY" not in {name.upper() for name in cli}
    assert "HTTP_PROXY" not in {name.upper() for name in checker}


def test_auto_server_uses_the_native_background_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHON_REPL_MCP_OPENCODE_SERVER", "auto")
    monkeypatch.setenv("PYTHON_REPL_MCP_OPENCODE_CLI", "C:/synthetic/opencode.exe")
    host = OpenCode.from_environment()
    assert host is not None and host.server is None and host.cli is not None


async def test_auto_session_reply_omits_the_server_flag(monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    host = OpenCode(None, Path("C:/synthetic/opencode.exe"))
    seen: list[list[str]] = []

    async def run(_host: OpenCode, argv: list[str], **_kwargs: object) -> tuple[int, bytes]:
        seen.append(argv)
        return 0, b"{}"

    monkeypatch.setattr(OpenCode, "_run", run)
    deadline = asyncio.get_running_loop().time() + 5
    assert await host._session_reply("ses_auto", workdir, deadline) == b"{}"
    assert seen and "--server" not in seen[0] and "session.get" in seen[0]


async def test_auto_lookup_does_not_require_a_password(monkeypatch: pytest.MonkeyPatch, workdir: Path) -> None:
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    host = OpenCode(None, Path("C:/synthetic/opencode.exe"))

    async def reply(_host: OpenCode, _session: str, _dispatcher: Path, _deadline: float, **_kwargs: object) -> bytes:
        return reply_for("ses_auto", workdir)

    async def is_directory(
        _host: OpenCode, _path: Path, _dispatcher: Path, _deadline: float, *_args: object, **_kwargs: object
    ) -> bool:
        return True

    monkeypatch.setattr(OpenCode, "_session_reply", reply)
    monkeypatch.setattr(OpenCode, "_is_directory", is_directory)
    assert await host.workdir("ses_auto", workdir) == workdir
