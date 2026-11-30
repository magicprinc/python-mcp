"""Private JSON Lines protocol shared by the server and the worker.

The wire is deliberately small: one ``ready`` frame, then exactly one reply per
submitted request.  Both ends validate with the same Pydantic models, so framing,
strict types (``true`` is not ``1``) and size limits cannot drift apart.  A
violation is fatal for the worker: there is no resynchronisation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

MAX_FRAME_BYTES: Final = 2 * 1024 * 1024
MAX_CODE_CHARS: Final = 200_000
MAX_RESULT_CHARS: Final = 8_192
MAX_RESULT_JSON_CHARS: Final = 32_768
MAX_MESSAGE_CHARS: Final = 2_048
MAX_TRACEBACK_CHARS: Final = 8_192
MAX_ERROR_TYPE_CHARS: Final = 128
MAX_FILENAME_CHARS: Final = 4_096
MAX_ARGV: Final = 65  # argv[0] is the script path
MAX_ARG_CHARS: Final = 4_096
MAX_CONTEXT_CHARS: Final = 512
MAX_CAPTURE_CHARS: Final = 16_384
CAPTURE_BYTES: Final = MAX_CAPTURE_CHARS * 4 + 16
_MAX_REPORTED_ERROR_CHARS: Final = 500


class ProtocolError(Exception):
    """The peer sent something that is not a valid protocol frame."""


class _Frame(BaseModel):
    """Strict base: no unknown keys, exact JSON types, no non-finite numbers."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


def _require_utf8(value: str) -> str:
    """Reject lone surrogates, which JSON permits but UTF-8 cannot encode."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("text contains an unpaired surrogate") from exc
    return value


class Ready(_Frame):
    type: Literal["ready"]


class Request(_Frame):
    id: int = Field(ge=0)
    # File mode is bounded by the encoded frame, not the public cell limit.
    code: str = Field(min_length=1, max_length=MAX_FRAME_BYTES)
    stdout: str
    stderr: str
    mode: Literal["cell", "file"] = "cell"
    filename: str = Field(default="<cell>", max_length=MAX_FILENAME_CHARS)
    argv: list[str] = Field(default_factory=list)

    @field_validator("code", "stdout", "stderr", "filename")
    @classmethod
    def _text(cls, value: str) -> str:
        return _require_utf8(value)

    @field_validator("argv")
    @classmethod
    def _arguments(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_ARGV:
            raise ValueError("too many script arguments")
        for item in value:
            if len(item) > MAX_ARG_CHARS:
                raise ValueError("script argument exceeds the size limit")
            _require_utf8(item)
        return value


class WorkerError(_Frame):
    type: str = Field(min_length=1, max_length=MAX_ERROR_TYPE_CHARS)
    message: str = Field(max_length=MAX_MESSAGE_CHARS)
    traceback: str | None = Field(default=None, max_length=MAX_TRACEBACK_CHARS)
    line: int | None = None
    offset: int | None = None
    context: str | None = Field(default=None, max_length=MAX_CONTEXT_CHARS)

    @field_validator("type", "message", "traceback", "context")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        return None if value is None else _require_utf8(value)


class Reply(_Frame):
    id: int = Field(ge=0)
    ok: bool
    result: str | None = Field(default=None, max_length=MAX_RESULT_CHARS)
    result_type: str | None = Field(default=None, max_length=MAX_ERROR_TYPE_CHARS)
    result_truncated: bool = False
    result_json: str | None = Field(default=None, max_length=MAX_RESULT_JSON_CHARS)
    stdout: str = Field(default="", max_length=MAX_CAPTURE_CHARS)
    stderr: str = Field(default="", max_length=MAX_CAPTURE_CHARS)
    truncated: bool = False
    capture_complete: bool = True
    error: WorkerError | None = None

    @field_validator("result", "result_type", "result_json", "stdout", "stderr")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        return None if value is None else _require_utf8(value)

    @model_validator(mode="after")
    def _consistent(self) -> Reply:
        if self.ok and self.error is not None:
            raise ValueError("a successful reply cannot carry an error")
        if not self.ok and self.error is None:
            raise ValueError("a failed reply must carry an error")
        return self


type Frame = Ready | Request | Reply


def _describe(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        path = cast("tuple[object, ...]", error["loc"])
        location = ".".join(str(item) for item in path) or "<frame>"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)[:_MAX_REPORTED_ERROR_CHARS]


def _parse[T: BaseModel](model: type[T], frame: object) -> T:
    try:
        return model.model_validate(frame)
    except ValidationError as exc:
        raise ProtocolError(_describe(exc)) from exc


def parse_ready(frame: object) -> Ready:
    ready = _parse(Ready, frame)
    if ready.type != "ready":  # pragma: no cover - Literal already guarantees it
        raise ProtocolError("first frame must be the ready frame")
    return ready


def parse_request(frame: object) -> Request:
    return _parse(Request, frame)


def parse_reply(frame: object) -> Reply:
    return _parse(Reply, frame)


def encode_frame(frame: Frame) -> bytes:
    """Encode one frame, including its terminating LF, or raise ``ProtocolError``."""
    try:
        body = frame.model_dump_json().encode("utf-8")
    except (UnicodeEncodeError, ValueError) as exc:
        raise ProtocolError("frame cannot be encoded") from exc
    if len(body) + 1 > MAX_FRAME_BYTES:
        raise ProtocolError("outgoing frame exceeds the size limit")
    return body + b"\n"


def _reject_constant(token: str) -> object:
    raise ValueError(f"non-finite JSON number: {token}")


def _decode_line(line: bytes) -> object:
    if not line:
        raise ProtocolError("empty frame")
    if len(line) + 1 > MAX_FRAME_BYTES:
        raise ProtocolError("frame exceeds the size limit")
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("frame is not valid UTF-8") from exc
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("frame is not valid JSON") from exc


@dataclass(slots=True)
class FrameReader:
    """Incremental line splitter with a hard size limit."""

    _buffer: bytearray = field(default_factory=bytearray)

    @property
    def has_partial(self) -> bool:
        return bool(self._buffer)

    def feed(self, chunk: bytes) -> list[object]:
        self._buffer.extend(chunk)
        frames: list[object] = []
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                break
            line = bytes(self._buffer[:newline])
            del self._buffer[: newline + 1]
            frames.append(_decode_line(line))
        if len(self._buffer) + 1 > MAX_FRAME_BYTES:
            raise ProtocolError("unterminated frame exceeds the size limit")
        return frames
