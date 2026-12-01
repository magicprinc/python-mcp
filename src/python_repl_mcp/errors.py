"""Error taxonomy shared by the service and the MCP layer.

``ReplError`` instances become ``isError=true`` tool results; execution reports
are not exceptions and keep ``isError=false``.
"""

from __future__ import annotations

from typing import Final


class ReplError(Exception):
    """A tool-level failure: reported with ``isError=true``."""

    code: str = "Error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


INVALID_SESSION_MESSAGE: Final = "Open a session with repl_open_session first."


class InvalidSession(ReplError):
    """Empty, unknown, stopped or expired UID; the message never echoes it."""

    code = "InvalidSession"

    def __init__(self) -> None:
        super().__init__(INVALID_SESSION_MESSAGE)


class SessionDirectoryUnavailable(ReplError):
    code = "SessionDirectoryUnavailable"


class SessionBusy(ReplError):
    code = "SessionBusy"


class StaleWorker(ReplError):
    code = "StaleWorker"


class CapacityExceeded(ReplError):
    code = "CapacityExceeded"


class FileError(ReplError):
    code = "FileError"


class StartupFailed(ReplError):
    code = "StartupFailed"


class CleanupIncomplete(ReplError):
    code = "CleanupIncomplete"


class ShuttingDown(ReplError):
    code = "ShuttingDown"


class KernelStartError(Exception):
    """Internal startup failure raised by the kernel."""


class KernelNotReady(Exception):
    """The kernel cannot accept a cell."""
