"""U01: Python cell semantics against plain-Python oracles."""

from __future__ import annotations

import contextlib
import msvcrt
import os
import sys
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from python_repl_mcp import worker
from python_repl_mcp.worker import _Namespace, _run_cell, _safe_repr_meta


def run(code: str, namespace: dict[str, object] | None = None) -> tuple[str | None, object, dict[str, object]]:
    ns = _Namespace({} if namespace is None else namespace)
    result, error, _type, _truncated, _json = _run_cell(code, ns)
    return result, error, ns


@given(
    st.integers(min_value=-(10**9), max_value=10**9),
    st.integers(min_value=-(10**9), max_value=10**9),
)
@settings(max_examples=60, deadline=None)
def test_integer_expressions_match_python_oracle(left: int, right: int) -> None:
    code = f"({left!r}) + ({right!r})"
    result, error, _ = run(code)
    assert error is None
    assert result == _safe_repr_meta(eval(code))[0]


@given(st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=40))
@settings(max_examples=40, deadline=None)
def test_string_values_match_python_oracle(value: str) -> None:
    code = f"({value!r},)[0]"
    result, error, _ = run(code)
    assert error is None
    assert result == _safe_repr_meta(value)[0]


def test_assignment_to_the_generated_binding_is_preserved() -> None:
    result, error, namespace = run('_repl_result_0 = "mine"\n42')
    assert error is None
    assert result == "42"
    assert namespace["_repl_result_0"] == "mine"


def test_preexisting_generated_binding_is_not_overwritten() -> None:
    namespace: dict[str, object] = {"_repl_result_0": "old"}
    result, error, _ = run("1", namespace)
    assert error is None and result == "1"
    assert namespace["_repl_result_0"] == "old"


def test_trailing_expression_is_evaluated_exactly_once() -> None:
    initial: dict[str, object] = {"counter": 0}
    result, error, namespace = run("(counter := counter + 1)", initial)
    assert error is None and result == "1"
    assert namespace["counter"] == 1


def test_surrogate_exception_message_does_not_crash_the_worker() -> None:
    _, error, _ = run("raise ValueError(chr(0xD800))")
    assert error is not None and error.type == "ValueError"
    assert "\ufffd" in (error.message or "")


def test_surrogate_repr_is_replaced_at_the_source() -> None:
    code = "class X:\n    def __repr__(self):\n        return chr(0xD800)\nX()"
    result, error, _ = run(code)
    assert error is None
    assert result is not None and "\ufffd" in result


def test_mapping_rest_binding_is_not_stolen_by_the_result_sentinel() -> None:
    result, error, namespace = run('match {"k": 1}:\n    case {**_repl_result_0}: pass\n42')
    assert error is None and result == "42"
    assert namespace["_repl_result_0"] == {"k": 1}


def test_namespace_changes_before_an_exception_survive() -> None:
    _, error, namespace = run("x = 7\n1 / 0")
    assert error is not None
    assert error.type == "ZeroDivisionError"
    assert namespace["x"] == 7


def test_traceback_starts_at_the_cell_and_names_the_line() -> None:
    _, error, _ = run("def f():\n    return 1 / 0\nf()")
    assert error is not None
    assert error.type == "ZeroDivisionError"
    assert "<cell>" in (error.traceback or "")
    assert "line 2" in (error.traceback or "")
    assert "worker.py" not in (error.traceback or "")


def test_lone_docstring_keeps_normal_exec_semantics() -> None:
    result, error, _ = run('"""documentation"""')
    assert error is None and result is None


def test_systemexit_is_a_cell_error_not_a_worker_crash() -> None:
    _, error, _ = run("raise SystemExit(3)")
    assert error is not None and error.type == "SystemExit"


def test_failing_repr_is_reported_without_crashing() -> None:
    code = "class X:\n    def __repr__(self):\n        raise RuntimeError('boom')\nX()"
    result, error, _ = run(code)
    assert error is None
    assert result == "<unrepresentable X>"


def test_future_flags_are_cell_local() -> None:
    _, error, _ = run("from __future__ import barry_as_FLUFL")
    assert error is None
    _, error, _ = run("1 <> 2")
    assert error is not None and error.type == "SyntaxError"


def test_result_repr_is_capped() -> None:
    result, error, _ = run('"a" * 100_000')
    assert error is None and result is not None
    assert len(result) == 8_192


def test_syntax_error_has_a_cell_location() -> None:
    _, error, _ = run("if True print(1)")
    assert error is not None and error.type == "SyntaxError"
    assert "<cell>" in (error.traceback or "")
    assert error.line == 1
    assert error.offset is not None
    assert error.context == "if True print(1)"


@pytest.mark.parametrize("code", ["# only a comment", "x = 1", "pass"])
def test_cells_without_a_trailing_expression_have_no_value(code: str) -> None:
    result, error, _ = run(code)
    assert error is None and result is None


def test_worker_module_future_flags_do_not_leak_into_cells() -> None:
    result, error, _ = run("def f(x: int): pass" + chr(10) + "f.__annotations__['x'] is int")
    assert error is None and result == "True"


def test_explicit_future_import_applies_to_its_cell_only() -> None:
    future_cell = (
        "from __future__ import annotations"
        + chr(10)
        + "def f(x: int): pass"
        + chr(10)
        + "type(f.__annotations__['x']) is str"
    )
    result, error, _ = run(future_cell)
    assert error is None and result == "True"
    result, error, _ = run("def f(x: int): pass" + chr(10) + "f.__annotations__['x'] is int")
    assert error is None and result == "True"


def test_overlong_exception_type_name_is_capped() -> None:
    _, error, _ = run('raise type("E" * 129, (Exception,), {})("boom")')
    assert error is not None
    assert len(error.type) <= 128


def test_runtime_sentinel_write_is_preserved() -> None:
    result, error, namespace = run(
        'globals().update({"_repl_result_0": 7})' + chr(10) + "42",
    )
    assert error is None and result == "42"
    assert namespace["_repl_result_0"] == 7


def test_display_value_never_becomes_a_namespace_binding() -> None:
    result, error, namespace = run("42")
    assert error is None and result == "42"
    assert not [name for name in namespace if name.startswith("_repl_result_")]


def test_frame_introspection_cannot_reveal_a_result_sentinel() -> None:
    code = (
        "import sys"
        + chr(10)
        + "names = [n for n in sys._getframe().f_code.co_names if n.startswith('_repl_result_')]"
        + chr(10)
        + "names"
    )
    result, error, _ = run(code)
    assert error is None and result == "[]"


def test_invalid_future_feature_is_a_located_syntax_error() -> None:
    result, error, _ = run("from __future__ import all_feature_names" + chr(10) + "42")
    assert result is None
    assert error is not None and error.type == "SyntaxError"
    assert "<cell>" in (error.traceback or "")


def test_interrupted_capture_restore_is_fatal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import python_repl_mcp.worker as worker
    from python_repl_mcp.protocol import Request

    calls = {"n": 0}

    def fake_redirect(fd: int, which: int) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("second redirect failed")
        if calls["n"] == 3:
            raise KeyboardInterrupt("restore interrupted")

    monkeypatch.setattr(worker, "_redirect", fake_redirect)
    devnull = os.open(os.devnull, os.O_RDWR)
    try:
        request = Request(
            id=0,
            code="1",
            stdout=str(tmp_path / "out.txt"),
            stderr=str(tmp_path / "err.txt"),
        )
        with pytest.raises(worker._WorkerFatal):
            worker._execute(request, {}, devnull)
    finally:
        os.close(devnull)


def test_globals_clear_does_not_remove_the_capture_helper() -> None:
    result, error, _ = run("globals().clear()" + chr(10) + "42")
    assert error is None and result == "42"


def test_restore_repairs_both_tables_after_a_flush_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising Python flush must not skip native descriptor restoration."""
    devnull = os.open(os.devnull, os.O_RDWR)
    out = os.open(tmp_path / "out.bin", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY, 0o600)
    err = os.open(tmp_path / "err.bin", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_BINARY, 0o600)
    saved_fd = {1: os.dup(1), 2: os.dup(2)}
    saved_handle = {1: worker._standard_handle(1), 2: worker._standard_handle(2)}
    original_streams = (sys.stdout, sys.stderr)

    class Wrapper:
        def flush(self) -> None:
            raise RuntimeError("flush boom")

    try:
        worker._redirect(out, 1)
        worker._redirect(err, 2)
        monkeypatch.setattr(sys, "stdout", Wrapper())
        monkeypatch.setattr(sys, "stderr", Wrapper())
        assert worker._restore(devnull) is False
        # CRT writes must reach the new destination, and each Win32 standard
        # handle must agree with its CRT descriptor.
        for descriptor, which in ((1, -11), (2, -12)):
            assert int(worker._kernel32.GetStdHandle(which & 0xFFFFFFFF)) == msvcrt.get_osfhandle(descriptor)
        os.write(1, b"after-restore")
        os.write(2, b"after-restore")
        assert (tmp_path / "out.bin").stat().st_size == 0
        assert (tmp_path / "err.bin").stat().st_size == 0
    finally:
        sys.stdout, sys.stderr = original_streams
        os.dup2(saved_fd[1], 1)
        os.dup2(saved_fd[2], 2)
        worker._set_std_handle(worker._STD_HANDLE[1], saved_handle[1])
        worker._set_std_handle(worker._STD_HANDLE[2], saved_handle[2])
        for descriptor in (saved_fd[1], saved_fd[2], out, err, devnull):
            with contextlib.suppress(OSError):
                os.close(descriptor)


def test_result_metadata_distinguishes_json_type_and_display_none() -> None:
    ns = _Namespace({})
    result, error, result_type, truncated, result_json = _run_cell('{"a": 1}', ns)
    assert error is None
    assert result == "{'a': 1}" and result_type == "dict"
    assert truncated is False and result_json == '{"a": 1}'

    _, _, object_type, _, object_json = _run_cell("object()", ns)
    assert object_type == "object" and object_json is None

    none_result, _, none_type, _, none_json = _run_cell("None", ns)
    assert none_result is None and none_type == "NoneType" and none_json == "null"

    doc_result, _, doc_type, _, doc_json = _run_cell('"""documentation"""', ns)
    assert doc_result is None and doc_type is None and doc_json is None


def test_result_truncation_is_reported() -> None:
    ns = _Namespace({})
    result, error, result_type, truncated, _ = _run_cell("'x' * 20_000", ns)
    assert error is None and result is not None
    assert len(result) == 8_192 and truncated is True and result_type == "str"
    assert _safe_repr_meta(eval("'x' * 20_000")) == (result, True)
