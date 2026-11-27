# References and design notes

## MCP-сервер проверки и запуска кода на Python (Habr, 2025-11-20)

- Author: Александр Казанцев (`akazant`)
- Source: <https://habr.com/ru/articles/967042/>
- Project: <https://github.com/vuguzum/python-mcp-sandbox>
- Topic: an MCP server that syntax-checks generated Python and executes it in a
  one-shot sandbox.

### What the article proposes

1. **Syntax check without execution** via `ast.parse`, returning structured
   `{valid, error, line, offset, context}` so the model can repair the code
   before anything runs.
2. **Layered execution isolation**:
   - a child process with a temporary `.py` file (auditable, ACL-friendly);
   - OS limits: `RLIMIT_CPU`/`RLIMIT_AS` on Unix; Job Objects on Windows
     (`PROCESS_MEMORY`, `JOB_MEMORY`, `ACTIVE_PROCESS`, `PROCESS_TIME`);
   - a restricted builtins/import/open environment inside the child;
   - a timeout followed by kill and a bounded drain.
3. **Clean environment** (`PYTHONPATH` removed, `PYTHONUNBUFFERED=1`), logging
   to a file so it cannot collide with the MCP stdout stream.
4. **AST security scanning** of dangerous names/modules before execution.

### What we already have

`python-repl-mcp` is a **persistent** per-chat REPL, not a one-shot sandbox, so
the trust model is different: cells run with the user's privileges and the
product says so. Already implemented:

- hard timeout and process-tree kill via a Windows Job Object with
  `KILL_ON_JOB_CLOSE`, plus `ActiveProcesses` drain;
- separate stdout/stderr capture with bounded snapshots and a truncation flag;
- one persistent namespace per chat, `repl_reset`/`repl_stop`, and structured
  execution reports (`ok`, `stdout`, `stderr`, `result`, `error`);
- a private JSONL protocol with strict validation, isolated from user output;
- `repl_run_file` with `__file__`/`sys.argv` and the same namespace;
- no server logs of code/output, and no false sandbox claim.

### Ideas worth adopting (and their status)

| Idea | Decision |
|---|---|
| Structured syntax location (`line`, `offset`, `context`) | **Adopted**: `ErrorInfo`/`WorkerError` now carry the location and the failing source line for `SyntaxError`. |
| Syntax preflight on the server before spawning a worker | **Candidate**: would avoid worker startup for obviously invalid cells, but duplicates compiler semantics (future flags, top-level constructs). Current behavior is correct; optimize only if measurement shows a real cost. |
| Optional Job Object resource limits (memory/CPU/active processes) | **Separate opt-in mode**, not default. A persistent REPL with arbitrary packages can legitimately need memory; a cap must be explicit and documented. |
| Lifecycle logging to a file | **Candidate, opt-in**: no code/output, only start/ready/reset/stop/timeout/death. Our protocol fds are already separate. |
| Temporary script file for audit/ACL | Only relevant to a sandbox mode. Our code travels over private pipes; capture files are already per-cell temp files. |
| Clean environment and disabled imports/open | **Rejected for the default REPL**: it breaks real packages (AtlaWire, pandas, matplotlib) and is bypassable, which would create a false security claim. |
| AST blocklist as security | **Rejected as enforcement**: `os.system`, `importlib`, `ctypes`, `pickle`, and native extensions bypass it. It could only be a warning, and warnings would be noisy. |
| `sys.settrace(None)` / removing debugpy | **Rejected**: breaks `pdb`-style debugging and user tracing. |

### Takeaway

The article is a good checklist for a **sandboxed, one-shot** code runner. This
project is a **persistent, local-trust** REPL with strong process lifecycle; the
useful overlap is structured syntax errors and optional, explicit resource
limits. Do not copy the blocklist/restricted-builtins approach into the default
mode: it breaks the AtlaWire/pandas/matplotlib workflows this server exists for.


## Ripple (yotsuda/ripple) — local clone

- Source: <https://github.com/yotsuda/ripple>
- Local clone studied: `d:/zcache/AGENT/ripple`
ipple`
- License: MIT. This is a **separate project**, not ours; it is a candidate
  runtime/tool, not a component we own.

### Architecture worth knowing

- `ripple.exe` in MCP mode is a proxy; `ripple.exe --console` is a worker that
  owns a ConPTY (Windows) or forkpty (Unix) PTY. Proxy and worker talk over a
  named pipe with framed JSON RPC.
- Adapter YAML describes shells/REPLs/debuggers; OSC 633 shell-integration
  markers delimit command output, exit code and cwd. A regex prompt strategy is
  the fallback for hosts without a prompt hook.
- Consoles are claimed/reused across MCP restarts; per-shell MRU routing keeps
  `shell=pwsh` and `shell=python` from contaminating each other.
- A cache/salvage layer keeps a result when the MCP client drops an in-flight
  response or a new call lands on a busy console; the next tool call drains it.
- Oversized output is spilled to a temp file with a head+tail preview and a
  path; spill files are lease-aware and cleaned opportunistically.

### Ideas for this project

| Idea | Decision |
|---|---|
| Head+tail preview plus a full-output spill file on truncation | **Candidate** for a later release: keeps the context bounded but lets the agent fetch the rest. Needs an explicit policy for secrets and cleanup; our current contract deliberately hides spool files. |
| Cache/salvage of a result after client cancellation or disconnect | **Candidate**: conflicts with the current contract (cancellation after submission kills the worker). Would need a separate opt-in mode and a clear side-effect policy. |
| Console persistence across MCP restart | **Not planned for v1**: our worker is owned by the server lifespan; the contract says state does not survive server restart. |
| Visible console, human typing, `pdb`, interactive prompts | **Complementary**: Ripple is the right tool for this; our server is headless and returns structured results. |
| Per-target routing and cwd drift detection | We already route by chat ID; no model-visible target. Cwd drift is irrelevant to our non-interactive worker. |
| Status line with exit code/duration/cwd | **Partial**: `duration_ms` is a reasonable future field; cwd is already available through `os.getcwd()`. |
| OSC 633 / ConPTY / adapter YAML / VT renderer | **Not adopted**: our private JSONL protocol is exact and much smaller; a PTY renderer is unnecessary for structured cells. |
| Debugger vocabulary (`step_in`, `step_over`, ...) | **Future**: only if a `pdb`-style debug tool is approved; Ripple's own docs note that `(Pdb)` bypasses the normal prompt hook. |
| Clean environment block, `SW_SHOWNOACTIVATE`, AppLocker constraints | Relevant only to a future visible-console/sandbox mode; not to the headless worker. |

### Review findings (v0.14.1, commit cd1ca32)

Static review of the clone; `dotnet` is not installed on this host, so no build or
test run. Three confirmed issues were opened upstream (no public PoC for the
security one):

- [#14](https://github.com/yotsuda/ripple/issues/14) — named pipes are created
  without `CurrentUserOnly`/`PipeSecurity`; predictable names; the proxy trusts
  an unbounded response length.
- [#15](https://github.com/yotsuda/ripple/issues/15) — `peek_console`/`send_input`
  resolve consoles globally without an owner check; `agent_id` is caller-supplied
  and defaults to a shared `default`.
- [#16](https://github.com/yotsuda/ripple/issues/16) — output truncation happens
  after the full cleaned output is materialized and spilled; no byte/disk cap.

Existing issues #1, #3, #4, #9 and #11 were checked; these findings are not
duplicates. Documented gotchas in `docs/GOTCHAS.md` were not re-reported.

### Gotchas worth remembering if we add a visible/REPL mode

- Python 3.13+ pyrepl calls `str(sys.ps1)` per keystroke; Ripple forces
  `PYTHON_BASIC_REPL=1` to emit prompt hooks once.
- Python's basic REPL has no line editor; sending Ctrl-A/Ctrl-K as source bytes
  produces a syntax error.
- `pdb`'s `(Pdb)` prompt bypasses `sys.ps1`; a future debug adapter needs a
  `pdb.Pdb` subclass or `sys.monitoring`, not a prompt string hook.
- A visible worker should use `STARTF_USESHOWWINDOW + SW_SHOWNOACTIVATE` so it
  does not steal keyboard focus; AppLocker may block ConPTY spawns from
  `%USERPROFILE%`.
