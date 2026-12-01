"""Bounded, terminable filesystem helpers for admission and file preflight.

``repl_open_session`` proves the requested directory in an isolated interpreter so
a stalled filesystem cannot hold the dispatcher open.  ``repl_run_file`` resolves
and reads one script the same way; the file never executes there.  The service
validates the requested path shape before either helper starts.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Final

from python_repl_mcp._helper import (
    BeforeExit,
    BeforePublish,
    HelperFailed,
    HelperOutput,
    HelperTimeout,
    base_environment,
    run_helper,
)
from python_repl_mcp.errors import FileError, SessionDirectoryUnavailable
from python_repl_mcp.protocol import MAX_FRAME_BYTES

# ``data`` is capped with one extra byte; three BOM bytes may precede the code.
FILE_BYTES_LIMIT: Final = MAX_FRAME_BYTES + 3
# The reply body adds the resolved path to the script bytes.
_OUTPUT_LIMIT: Final = FILE_BYTES_LIMIT + 32 * 1024
_EXIT_SECONDS: Final = 5.0
# A stable local launch directory: the session directory may be renamed while a
# warm worker keeps its namespace, and the script path is already absolute.
_LAUNCH_DIRECTORY: Final = Path(__file__).resolve().parent
_CHECK_CODE: Final = "import os, sys\nraise SystemExit(0 if os.path.isdir(sys.argv[1]) else 3)\n"
_CHECK_OUTPUT_LIMIT: Final = 1024
_READ_CODE: Final = """
import os, sys
try:
    raw, base, limit_text = sys.argv[1], sys.argv[2], sys.argv[3]
    limit = int(limit_text)
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        path = os.path.join(base, path)
    import pathlib
    path = str(pathlib.Path(path).resolve())
    if not os.path.isfile(path):
        raise SystemExit(4)
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        raise SystemExit(2)
    if len(data) > limit:
        raise SystemExit(3)
    encoded = os.fsencode(path)
    os.write(1, len(encoded).to_bytes(4, "big") + encoded + data)
except SystemExit:
    raise
except BaseException:
    raise SystemExit(2)
"""


def _python() -> str:
    # The base interpreter avoids a venv redirector child for a short read.
    return getattr(sys, "_base_executable", sys.executable)


async def require_directory(
    path: Path,
    deadline: float,
    before_publish: BeforePublish | None = None,
    before_exit: BeforeExit | None = None,
) -> None:
    """Prove in one bounded child that ``path`` is an existing directory.

    The child's cwd is the dispatcher package, never the directory it checks, so
    the answer cannot depend on the directory already being usable as a cwd.
    """
    argv = [_python(), "-I", "-S", "-B", "-c", _CHECK_CODE, str(path)]
    try:
        status, _ = await run_helper(
            argv,
            cwd=_LAUNCH_DIRECTORY,
            env=base_environment(),
            deadline=deadline,
            max_output=_CHECK_OUTPUT_LIMIT,
            exit_seconds=_EXIT_SECONDS,
            before_publish=before_publish,
            before_exit=before_exit,
        )
    except HelperTimeout as exc:
        raise SessionDirectoryUnavailable("the session directory check exceeded its budget") from exc
    except HelperOutput as exc:
        raise SessionDirectoryUnavailable("the session directory check produced unexpected output") from exc
    except HelperFailed as exc:
        raise SessionDirectoryUnavailable("the session directory check did not report a usable result") from exc
    if status != 0:
        raise SessionDirectoryUnavailable(f"the session directory is not an existing directory: {path}")


async def read_script(
    file_path: str,
    workdir: Path,
    deadline: float,
    before_publish: BeforePublish | None = None,
    before_exit: BeforeExit | None = None,
) -> tuple[Path, str]:
    """Resolve and read one UTF-8 script outside the dispatcher process."""
    status, output = await _run(file_path, workdir, deadline, before_publish, before_exit)
    if status == 4:
        raise FileError(f"file not found: {file_path}")
    if status == 3:
        raise FileError(f"file exceeds the private frame budget: {file_path}")
    if status == 2:
        raise FileError(f"could not read file: {file_path}")
    if len(output) < 4:
        raise FileError("the script read returned an invalid reply")
    size = int.from_bytes(output[:4], "big")
    if size <= 0 or size > len(output) - 4:
        raise FileError("the script read returned an invalid reply")
    path = Path(os.fsdecode(output[4 : 4 + size]))
    try:
        source = output[4 + size :].decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise FileError(f"file is not valid UTF-8: {file_path}") from exc
    return path, source


async def _run(
    file_path: str,
    workdir: Path,
    deadline: float,
    before_publish: BeforePublish | None,
    before_exit: BeforeExit | None,
) -> tuple[int, bytes]:
    argv = [
        _python(),
        "-I",
        "-S",
        "-B",
        "-c",
        _READ_CODE,
        file_path,
        str(workdir),
        str(FILE_BYTES_LIMIT),
    ]
    try:
        return await run_helper(
            argv,
            cwd=_LAUNCH_DIRECTORY,
            env=base_environment(),
            deadline=deadline,
            max_output=_OUTPUT_LIMIT,
            exit_seconds=_EXIT_SECONDS,
            before_publish=before_publish,
            before_exit=before_exit,
        )
    except HelperTimeout as exc:
        raise FileError("reading the script exceeded the file-preflight budget") from exc
    except HelperOutput as exc:
        raise FileError("the script read produced too much data") from exc
    except HelperFailed as exc:
        raise FileError("the script read did not report a usable result") from exc
