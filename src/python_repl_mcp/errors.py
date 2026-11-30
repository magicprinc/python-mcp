"""Error taxonomy shared by the service and the MCP layer.

``ReplError`` instances become ``isError=true`` tool results; execution reports
are not exceptions and keep ``isError=false``.
"""

from __future__ import annotations


class ReplError(Exception):
    """A tool-level failure: reported with ``isError=true``."""

    code: str = "Error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code


class MissingSession(ReplError):
    code = "MissingSession"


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
