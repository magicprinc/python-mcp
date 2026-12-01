# Independent acceptance report — python-repl-mcp 0.1.10

Run date: 2026-11-30 · Host: Windows x64 · CPython 3.14.10 · uv 0.13.10
Repository: `D:\REPO\github\python-mcp` · HEAD `a204abc` (docs) · code `c0ce1c4`
Artifact: `target\0.1.10\python_repl_mcp-0.1.10-py3-none-any.whl`
Disposable root: `C:\TMP\opencode\repl-accept-20261130` (venv, work dirs, scripts, logs)

Verdict: **PASS** — all required artifact checks passed; the optional native
Command Code step was inconclusive (not the candidate wheel) and is outside the
required scope.

## 1. Control point

| Check | Command | Result |
|---|---|---|
| Git status | `git status --short` | `?? HANDOFF-test-report.md` only (this report) |
| HEAD | `git log -1` / `rev-parse HEAD` | `a204abc` "docs: correct the handoff smoke cell and test prerequisites"; history contains `c0ce1c4`, `2623455`, `a204abc` |
| Wheel SHA-256 | `Get-FileHash ... -Algorithm SHA256` | `bd6aa555662a9efd1dc95dcb116fa4974213256e5317dc2f54e6127fccbda83a` — matches expected; re-checked identical after all runs |
| Tags at HEAD | `git tag --points-at HEAD` | none |

## 2. Clean install (offline)

| Check | Command | Result |
|---|---|---|
| Create venv | `uv venv --python 3.14 <scratch>\.venv` | CPython 3.14.10 created |
| Install wheel | `uv pip install --offline --python <venv>\python.exe <wheel>` | exit 0 |
| Dependency check | `uv pip check --python <venv>\python.exe` | exit 0, "Checked 30 packages … All installed packages are compatible" |
| Version / path | `python -P -c "import python_repl_mcp as m; ..."` from `C:\TMP\opencode` | `version 0.1.10`; `file C:\TMP\opencode\repl-accept-20261130\.venv\Lib\site-packages\python_repl_mcp\__init__.py`; `exe` = venv python |

## 3. Full test suite

Test-profile interpreter = the disposable venv. Test-only third-party modules
(`atlawire 0.9.10` from `D:\REPO\github\AtlaWire`, `matplotlib 3.11.2`) were
installed into that venv; other versions: `pytest 9.2.0`, `psutil 7.2.2`,
`hypothesis 6.170.25`, `anyio 4.16.0`.

```text
<venv>\python.exe -B -m pytest -q -p no:cacheprovider -W error::pytest.PytestUnraisableExceptionWarning
```

Result: **196 passed in 96.80 s**, exit 0, 0 failed, 0 skipped. No
unraisable-exception failures. Tests import the package from `src`
(`pythonpath = ["src"]`), not from the installed wheel.

## 4. Installed-wheel smoke over real MCP stdio

Server: `<venv>\python.exe -P -m python_repl_mcp.server` (site-packages, no
`PYTHONPATH` to `src`), cells run in a scratch `PYTHON_REPL_MCP_WORKDIR`.
Script: `C:\TMP\opencode\repl-accept-20261130\smoke14.py`; exit 0; **15/15
checks passed** (14 required + 1 extra B-isolation check).

| Point | Evidence | Result |
|---|---|---|
| 1 start without worker; execute creates one | `launchers=0` before; `launchers=1`, `fresh_kernel=true` after | PASS |
| 2 `seed=41` → `seed+1`=42, same chat | `result=42`, `fresh=false` | PASS |
| 3 second chat isolated | B sees `seed=False`; worker PIDs differ (`53108` vs `65492`) | PASS |
| 4 `repl_run_file` same namespace | stdout `shared-ok 42`; later `seed=42` | PASS |
| 5 ordinary exception keeps namespace | `ExecutionError`/`ZeroDivisionError`, `seed=42` | PASS |
| 6 `InputRequired` for `input()`/`getpass()` | both `InputRequired`; prompt echoed | PASS |
| 7 timeout → Timeout, server alive | `Timeout`; server alive; next cell `fresh_kernel=true` | PASS |
| 8 `os._exit(17)` → WorkerDied, recovers | `WorkerDied`; next cell `REVIVED`, `fresh_kernel=true` | PASS |
| 9 `repl_reset` clears namespace | `'pinned' in globals()` = False; `fresh_kernel=true` | PASS |
| 10 `repl_stop` ends worker, server alive | launchers `2→1`; server alive | PASS |
| 11 repeated `repl_stop` is a no-op | `ok=true` | PASS |
| 12 `fresh_kernel` correctness | true on first worker cell / after timeout/crash/reset; false on reuse | PASS |
| 13 UTF-8/BOM and relative `.py` | `bom.py` with UTF-8 BOM → stdout `привет ✓`; relative path resolved | PASS |
| 14 no workers/launchers after stop | `launchers=0`, `worker_tree=[]`; only the server's own venv redirector and `conhost.exe` remained | PASS |
| extra B intact after A churn | `B=('B', False)` | PASS |

Process check note: the server is itself a venv redirector with a child
interpreter, so the first version of point 14 counted the server's own process.
After narrowing to `launcher.py` / `python_repl_mcp.worker` processes, the
worker tree is empty; this was a measurement fix, not a product change.

## 5. Static analysis and audit

| Check | Command | Result |
|---|---|---|
| Ruff lint | `<venv>\python.exe -m ruff check src tests` | exit 0, "All checks passed!" |
| Ruff format | `<venv>\python.exe -m ruff format --check src tests` | exit 0, "22 files already formatted" |
| Pyright | `<venv>\python.exe -m pyright` | exit 0, "0 errors, 0 warnings, 0 informations" |
| Mypy | `<venv>\python.exe -m mypy src` | exit 0, "Success: no issues found in 13 source files" |
| Bandit | `<venv>\python.exe -m bandit -q -c pyproject.toml -r src` | exit 0, no findings; comment-parsing warnings only, `nosec B110` noted in `worker.py:459` |
| Whitespace | `git diff --check` | exit 0 |
| Dependency audit | `<venv>\python.exe -m pip_audit --path <venv>\Lib\site-packages` | exit 0, "No known vulnerabilities found"; `atlawire` and `python-repl-mcp` skipped as absent from PyPI (expected) |

## 6. Corrected HANDOFF smoke example on the installed wheel

Script `handoff_examples.py`; exit 0; 6/6 checks.

```text
'x = 41; x + 1' -> result "42", fresh_kernel true
'x + 2'         -> result "43", fresh_kernel false
repl_reset      -> ok true
'clean'         -> ok true, no "result" key   (docstring semantics)
first cell after reset -> fresh_kernel true
"str('clean')"  -> result "'clean'", fresh_kernel false
```

This matches the current `HANDOFF.md` text at `a204abc` (`str('clean')` plus the
docstring note). No discrepancy remains against the shipped documentation.

## 7. Optional native Command Code

Attempted, **not counted as a candidate pass**.

- `command-code --version` → `1.93.5`; baseline `command-code mcp list` → 7 user-scope servers.
- Disposable local entry `python-repl-accept0730` added in an empty scratch dir
  (list showed 8, scope `local`), one headless run with
  `-p --no-session --skip-onboarding --trust --tools-all --max-turns 16`,
  then the entry was removed (list back to 7).
- The run exposed `mcp__python-repl__*` and resolved the server workdir to the
  live entry's `D:\REPO\github\AtlaWire`; the live entry command is bare
  `python`, which imports `python_repl_mcp 0.1.4`. So the observed results came
  from 0.1.4, not this wheel — no same-wheel native acceptance.
- Side effect: the run created `D:\REPO\github\AtlaWire\probe.py` (untracked,
  exactly the two requested lines). It was removed; `git -C D:\REPO\github\AtlaWire status --short` is clean.
- Live MCP list unchanged (7 servers); no live entry added, edited or removed.

## Discrepancies, blockers, not performed

- Documented discrepancies: none in the tested behavior. The earlier handoff
  smoke-cell error is already fixed at `a204abc`.
- Blockers: none for required checks. `atlawire`/`matplotlib` are not in the
  `dev` extra; they were installed as test dependencies (environmental, not a
  server defect).
- Known non-defect observation: `could not remove REPL capture directory … (PermissionError)`
  after timeout/crash — documented deferred cleanup; responses stayed
  `capture_complete=true`.
- Not performed: DSH and Command Code native acceptance (optional, and the
  attempt above was inconclusive), live OpenCode host run, non-Windows
  platforms, capacity/load testing.

## Safety confirmation

- Wheel SHA-256 unchanged before and after: `bd6aa555662a9efd1dc95dcb116fa4974213256e5317dc2f54e6127fccbda83a`.
- No commits, tags, pushes or publications. `git diff --stat` empty; only this
  untracked report file was added to the repository.
- No source file, host setting, credential or database was modified. The live
  Command Code MCP list is identical to the baseline (7 servers). The live
  `python-repl` user entry was only read, never edited.
- Pre-existing live `python_repl_mcp.server` processes (`opencode-cli.exe` and an
  old `node.exe` tree) were left untouched; no process from this run remains.
- Disposable artifacts are confined to `C:\TMP\opencode\repl-accept-20261130`.
