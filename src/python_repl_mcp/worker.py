"""Worker process: one persistent namespace, one cell at a time.

The launcher hands us the private request pipe on fd 0 and the reply pipe on
fd 1.  Both are duplicated to non-inheritable descriptors before fd 1/2 are
redirected to per-cell capture files, so user code and its native children can
never write into the protocol stream.  Windows keeps CRT descriptors and the
Win32 standard-handle table separate, so both are redirected together.
"""

from __future__ import annotations

import ast
import builtins
import contextlib
import ctypes
import getpass
import json
import msvcrt
import os
import sys
import traceback
from ctypes import wintypes
from types import CodeType, TracebackType
from typing import Final

from python_repl_mcp.protocol import (
    CAPTURE_BYTES,
    MAX_CAPTURE_CHARS,
    MAX_CONTEXT_CHARS,
    MAX_ERROR_TYPE_CHARS,
    MAX_MESSAGE_CHARS,
    MAX_RESULT_CHARS,
    MAX_RESULT_JSON_CHARS,
    MAX_TRACEBACK_CHARS,
    FrameReader,
    ProtocolError,
    Ready,
    Reply,
    Request,
    WorkerError,
    encode_frame,
    parse_request,
)

_FILENAME: Final = "<cell>"
_READ_CHUNK: Final = 65_536
_STD_HANDLE: Final = {0: -10, 1: -11, 2: -12}

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
_kernel32.SetStdHandle.restype = wintypes.BOOL


class _WorkerFatal(Exception):
    """Capture redirection is compromised; the worker must not serve again."""


class _Exit(Exception):
    """Raised to leave the worker loop with a specific status."""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class _InputRequired(Exception):
    """Raised instead of blocking on a terminal the server does not have."""

    def __init__(self, kind: str, prompt: object) -> None:
        super().__init__(kind, prompt)
        self.kind = kind
        self.prompt = str(prompt)


def _install_input_guard() -> None:
    def guarded_input(prompt: object = "") -> str:
        raise _InputRequired("input", prompt)

    def guarded_getpass(prompt: str = "Password: ", stream: object = None, *, echo_char: object = None) -> str:
        raise _InputRequired("getpass", prompt)

    builtins.input = guarded_input
    getpass.getpass = guarded_getpass


def _sanitize(text: str) -> str:
    """Replace lone surrogates at the source so every frame stays UTF-8 encodable."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return "".join("�" if 0xD800 <= ord(char) <= 0xDFFF else char for char in text)
    return text


def _cap(text: str, limit: int) -> str:
    return _sanitize(text)[:limit]


def _safe_type_name(value: object) -> str:
    """Read ``type(value).__name__`` without trusting user-defined lookups."""
    try:
        name = type.__getattribute__(type(value), "__name__")
    except BaseException:
        return "object"
    return _cap(name, MAX_ERROR_TYPE_CHARS) if isinstance(name, str) else "object"


def _exception_name(exc_type: type[BaseException]) -> str:
    try:
        name = type.__getattribute__(exc_type, "__name__")
    except BaseException:
        return "Exception"
    return _cap(name, MAX_ERROR_TYPE_CHARS) if isinstance(name, str) else "Exception"


def _safe_repr_meta(value: object) -> tuple[str, bool]:
    try:
        text = _sanitize(repr(value))
    except BaseException:  # a failing repr must not crash the worker
        return _cap(f"<unrepresentable {_safe_type_name(value)}>", MAX_RESULT_CHARS), False
    truncated = len(text) > MAX_RESULT_CHARS
    return text[:MAX_RESULT_CHARS], truncated


def _json_value(value: object) -> str | None:
    """JSON text for a JSON-serialisable display value, or None."""
    try:
        encoded = json.dumps(value, ensure_ascii=True, allow_nan=False)
    except BaseException:
        return None
    return encoded if len(encoded) <= MAX_RESULT_JSON_CHARS else None


def _attribute(exc: BaseException, name: str) -> object:
    try:
        return getattr(exc, name)
    except BaseException:
        return None


def _position(value: object) -> int | None:
    # ``bool`` is an ``int`` subclass, but the strict wire model rejects it.
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _format_error(
    exc_type: type[BaseException],
    exc: BaseException,
    tb: TracebackType | None,
) -> WorkerError:
    name = _exception_name(exc_type)
    try:
        message = str(exc) or name
    except BaseException:
        message = name
    try:
        rendered = "".join(traceback.format_exception(exc_type, exc, tb))
    except BaseException:
        rendered = f"{name}: {message}"
    context = _attribute(exc, "text")
    return WorkerError(
        type=name,
        message=_cap(message, MAX_MESSAGE_CHARS),
        traceback=_cap(rendered, MAX_TRACEBACK_CHARS),
        line=_position(_attribute(exc, "lineno")),
        offset=_position(_attribute(exc, "offset")),
        context=_cap(context.strip(), MAX_CONTEXT_CHARS) if isinstance(context, str) else None,
    )


class _Namespace(dict[str, object]):
    """Persistent globals that resolve the capture helper without storing it."""

    def __init__(self, initial: dict[str, object]) -> None:
        super().__init__(initial)
        self._capture_name: str | None = None
        self._capture: list[object] | None = None

    def begin_capture(self, name: str, capture: list[object]) -> None:
        self._capture_name = name
        self._capture = capture

    def end_capture(self) -> None:
        self._capture_name = None
        self._capture = None

    def __missing__(self, key: str) -> object:
        if self._capture is not None and key == self._capture_name:
            return self._capture.append
        raise KeyError(key)


def _is_lone_docstring(tree: ast.Module) -> bool:
    if len(tree.body) != 1:
        return False
    statement = tree.body[0]
    return (
        isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Constant)
        and isinstance(statement.value.value, str)
    )


def _bound_names(tree: ast.AST) -> set[str]:
    """Every name the cell could bind, so the capture helper stays fresh."""
    names: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Name(id=name):
                names.add(name)
            case ast.arg(arg=name):
                names.add(name)
            case ast.alias(name=name, asname=asname):
                names.add(asname or name.split(".")[0])
            case ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name) | ast.ClassDef(name=name):
                names.add(name)
            case ast.ExceptHandler(name=name) if name is not None:
                names.add(name)
            case ast.MatchAs(name=name) if name is not None:
                names.add(name)
            case ast.MatchStar(name=name) if name is not None:
                names.add(name)
            case ast.MatchMapping(rest=name) if name is not None:
                names.add(name)
            case _:
                pass
    return names


def _fresh_name(namespace: dict[str, object], bound: set[str]) -> str:
    while True:
        candidate = f"_repl_capture_{os.urandom(8).hex()}"
        if candidate not in namespace and candidate not in bound:
            return candidate


def _compile_cell(
    code: str,
    namespace: _Namespace,
    filename: str,
    *,
    file_mode: bool,
) -> tuple[CodeType, list[object] | None]:
    """Compile the cell once; capture the tail with a temporary helper, not a binding.

    The expression value is appended to a private list, so no display value is
    ever stored under a user-visible name and no predicate can collide with it.
    """
    tree = ast.parse(code, filename=filename, mode="exec")
    capture: list[object] | None = None
    helper: str | None = None
    if not file_mode and tree.body and isinstance(tree.body[-1], ast.Expr) and not _is_lone_docstring(tree):
        capture = []
        helper = _fresh_name(namespace, _bound_names(tree))
        last = tree.body[-1]
        call = ast.Expr(
            value=ast.Call(
                func=ast.Name(id=helper, ctx=ast.Load()),
                args=[last.value],
                keywords=[],
            )
        )
        ast.copy_location(call, last)
        tree.body[-1] = call
        ast.fix_missing_locations(tree)
        namespace.begin_capture(helper, capture)
    try:
        compiled = compile(tree, filename, "exec", dont_inherit=True)
    except BaseException:
        namespace.end_capture()
        raise
    return compiled, capture


_MISSING: Final = object()


def _run_cell(
    code: str,
    namespace: _Namespace,
    *,
    filename: str = _FILENAME,
    argv: list[str] | None = None,
    file_mode: bool = False,
) -> tuple[str | None, WorkerError | None, str | None, bool, str | None]:
    try:
        compiled, capture = _compile_cell(code, namespace, filename, file_mode=file_mode)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        return None, _format_error(type(exc), exc, None), None, False, None

    saved_file = namespace.get("__file__", _MISSING)
    saved_name = namespace.get("__name__", _MISSING)
    saved_argv = sys.argv
    if file_mode:
        namespace["__file__"] = filename
        namespace["__name__"] = "__main__"
        sys.argv = list(argv) if argv is not None else [filename]
    try:
        # Executing a submitted cell or file is the product, not an injection boundary.
        exec(compiled, namespace)  # nosec B102
    except _InputRequired as exc:
        prompt = _cap(exc.prompt, 500)
        if exc.kind == "getpass":
            guidance = (
                "Use an approved local mechanism (an environment variable or a local "
                "file) and keep the secret out of chat, Python cells and tool arguments."
            )
        else:
            guidance = (
                "Ask the user in chat only for non-secret input and re-run with the value "
                "as an argument or literal. For secrets use an approved local mechanism."
            )
        message = _cap(f"{exc.kind}() requested {prompt!r}; this server has no TTY. {guidance}", MAX_MESSAGE_CHARS)
        return None, WorkerError(type="InputRequired", message=message), None, False, None
    except BaseException as exc:
        # Drop this helper's own frame so the report starts at the cell/file.
        traceback_obj = exc.__traceback__
        return (
            None,
            _format_error(type(exc), exc, None if traceback_obj is None else traceback_obj.tb_next),
            None,
            False,
            None,
        )
    finally:
        namespace.end_capture()
        if file_mode:
            sys.argv = saved_argv
            if saved_file is _MISSING:
                namespace.pop("__file__", None)
            else:
                namespace["__file__"] = saved_file
            if saved_name is _MISSING:
                namespace.pop("__name__", None)
            else:
                namespace["__name__"] = saved_name
    if capture is None or not capture:
        return None, None, None, False, None
    value = capture[0]
    if value is None:
        # A displayed None is not the same as a cell with no display value.
        return None, None, "NoneType", False, "null"
    text, truncated = _safe_repr_meta(value)
    return text, None, _safe_type_name(value), truncated, _json_value(value)


def _flush_streams() -> bool:
    """Best-effort user-level flush; a broken wrapper is not fatal."""
    ok = True
    for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
        if stream is not None:
            try:
                stream.flush()
            except BaseException:
                ok = False
    return ok


def _standard_handle(fd: int) -> int:
    handle = msvcrt.get_osfhandle(fd)
    if handle == -1:
        raise OSError("descriptor has no OS handle")
    return handle


def _set_std_handle(which: int, handle: int) -> None:
    if not _kernel32.SetStdHandle(which & 0xFFFFFFFF, wintypes.HANDLE(handle)):
        raise OSError(ctypes.get_last_error(), "SetStdHandle failed")


def _redirect(fd: int, which: int) -> None:
    """Point CRT descriptor and Win32 standard handle at the same inheritable file."""
    os.set_inheritable(fd, True)
    os.dup2(fd, which)
    _set_std_handle(_STD_HANDLE[which], _standard_handle(which))


def _restore(devnull: int) -> bool:
    """Restore both descriptor tables; report whether user streams flushed."""
    flushed = _flush_streams()
    _redirect(devnull, 1)
    _redirect(devnull, 2)
    return flushed


def _open_capture(path: str) -> int:
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY, 0o600)


def _snapshot(path: str) -> tuple[str, bool, bool]:
    """Bounded, sanitised snapshot; third value says whether the file was readable."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(CAPTURE_BYTES + 1)
    except OSError:
        return "", False, False
    truncated = len(data) > CAPTURE_BYTES
    if truncated:
        data = data[:CAPTURE_BYTES]
    text = data.decode("utf-8", "replace")
    if len(text) > MAX_CAPTURE_CHARS:
        return text[:MAX_CAPTURE_CHARS], True, True
    return text, truncated, True


def _execute(request: Request, namespace: _Namespace, devnull: int) -> Reply:
    out_fd = err_fd = None
    try:
        out_fd = _open_capture(request.stdout)
        err_fd = _open_capture(request.stderr)
    except OSError:
        for descriptor in (out_fd, err_fd):
            if descriptor is not None:
                os.close(descriptor)
        return Reply(
            id=request.id,
            ok=False,
            capture_complete=False,
            error=WorkerError(
                type="CaptureError",
                message="the worker could not create its capture files",
            ),
        )
    try:
        try:
            _redirect(out_fd, 1)
            _redirect(err_fd, 2)
        except BaseException as exc:
            with contextlib.suppress(BaseException):
                _restore(devnull)
            raise _WorkerFatal("capture redirection failed") from exc
        flushed = True
        try:
            result, error, result_type, result_truncated, result_json = _run_cell(
                request.code,
                namespace,
                filename=request.filename,
                argv=request.argv if request.mode == "file" else None,
                file_mode=request.mode == "file",
            )
        finally:
            try:
                # A Python-level flush failure loses the trailing user output but
                # never the descriptors or the namespace.
                flushed = _restore(devnull)
            except BaseException as exc:
                raise _WorkerFatal("capture redirection could not be restored") from exc
    finally:
        os.close(out_fd)
        os.close(err_fd)
    stdout, stdout_cut, stdout_ok = _snapshot(request.stdout)
    stderr, stderr_cut, stderr_ok = _snapshot(request.stderr)
    truncated = stdout_cut or stderr_cut
    capture_complete = stdout_ok and stderr_ok and flushed
    if error is not None:
        return Reply(
            id=request.id,
            ok=False,
            result=None,
            result_type=None,
            result_truncated=False,
            result_json=None,
            stdout=stdout,
            stderr=stderr,
            truncated=truncated,
            capture_complete=capture_complete,
            error=error,
        )
    return Reply(
        id=request.id,
        ok=True,
        result=result,
        result_type=result_type,
        result_truncated=result_truncated,
        result_json=result_json,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
        capture_complete=capture_complete,
    )


def _encode_reply(reply: Reply) -> bytes:
    try:
        return encode_frame(reply)
    except Exception:  # nosec B110 - the fallback envelope is fixed ASCII
        fallback = Reply(
            id=reply.id,
            ok=False,
            capture_complete=False,
            error=WorkerError(type="InternalError", message="the worker could not encode its reply"),
        )
        return encode_frame(fallback)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise _Exit(3)
        view = view[written:]


def main() -> int:
    control_in = os.dup(0)
    control_out = os.dup(1)
    os.set_inheritable(control_in, False)
    os.set_inheritable(control_out, False)
    devnull = os.open(os.devnull, os.O_RDWR)
    for which in (0, 1, 2):
        _redirect(devnull, which)

    _install_input_guard()
    namespace = _Namespace({"__name__": "__main__", "__builtins__": builtins})
    reader = FrameReader()
    try:
        _write_all(control_out, encode_frame(Ready(type="ready")))
        while True:
            chunk = os.read(control_in, _READ_CHUNK)
            if not chunk:
                return 0
            try:
                frames = reader.feed(chunk)
                requests = [parse_request(frame) for frame in frames]
            except ProtocolError:
                return 2
            for request in requests:
                try:
                    reply = _execute(request, namespace, devnull)
                except _WorkerFatal:
                    return 3
                except BaseException:
                    reply = Reply(
                        id=request.id,
                        ok=False,
                        capture_complete=False,
                        error=WorkerError(
                            type="InternalError",
                            message="the worker could not format its reply",
                        ),
                    )
                _write_all(control_out, _encode_reply(reply))
    except _Exit as exit_request:
        return exit_request.status


if __name__ == "__main__":
    sys.exit(main())
