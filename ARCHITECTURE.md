# Python REPL MCP

**Design revision 6 · Windows / OpenCode baseline**

One local MCP stdio server keeps one Python interpreter per active OpenCode chat.
It starts on first execution or explicit reset and keeps its namespace in memory.
The agent sends complete Python cells and gets a structured result. The benefit is
reusing imports, helpers and data; a Python process still runs, and no end-to-end
speedup has been measured. A typical AtlaWire workflow reads once, then filters
and joins in memory. AtlaWire's public `get_json`/`request_json` open an HTTP client
per call; this project does not change that or handle Atlassian credentials.

This document describes the baseline design and intended behavior. The
[local completion plan](docs/completion-plan.md) records known deviations,
remaining host acceptance and the scope of notification work.

## 1. Migration

| Legacy project | Keep | Replace or leave behind |
|---|---|---|
| [`mcp-python`](old/mcp-python-main) | Simple persistent Python execution | Shared global state, in-process execution, evaluation of the final expression twice, v1 SDK decorators |
| [`mcp-py-repl`](old/mcp-py-repl-main) | Small execution interface and explicit working-directory intent | Server-wide `chdir`; use configured worker cwd and let cell `os.chdir()` affect only its worker. No `uv` or bundled data libraries. |
| [`mcp-python-repl`](old/mcp-python-repl-main) | Structured execution errors, bounded returned output, session separation | Generated session IDs, signal-based timeout, module blacklist, special `result` variable, session/history/variable tools and installer |

None starts on the installed MCP SDK 2.3.0. Integrate ideas in the new package
`python-repl-mcp` (`python_repl_mcp`); retain `old/` as reference. Migrate callers by
replacing the tool configuration and using `repl_execute` instead of the old
execute tool, `repl_reset` for a clean interpreter, and `repl_stop` to release it.
There is no live-memory migration, legacy alias layer, or data migration. Save
selected data and reusable `.py` files explicitly before switching if needed.

## 2. Public contract

Target CPython 3.14.x (acceptance host: 3.14.10), libraries in the server
interpreter/venv (user-site when enabled), installed with `uv` (or `pip`), native Windows; default OpenCode stdio interoperability. Use the official
`mcp` 2.3.0 `MCPServer` and its Pydantic dependency. OpenCode v2.4.2 is installed;
its [MCP documentation](https://opencode.ai/docs/mcp-servers#context) specifies
the per-call metadata. Verify the installed host separately from SDK fixtures.
Supported Python startup hooks must be quiet on stdout: customization code runs
before either entry point can reserve its protocol stream. Check for quiet
startup with the launch interpreter and environment before wiring OpenCode.
Worker startup garbage fails closed; there is no bootstrap for noisy hooks.

Resolve the session key in this order: OpenCode's
`ctx.request_context.meta["ai.opencode/sessionID"]` when the key is present;
otherwise the validated `PYTHON_REPL_MCP_SESSION` environment value; otherwise
the per-process `"default"` key. Validate a bounded, nonempty string, treat it as
an opaque key and use it only in `dict[str, KernelHandle]`. It is absent from tool
schemas, paths and diagnostics. Present but invalid metadata fails closed with
`MissingSession`; an absent key uses the fallback. Hosts without per-call
metadata need one long-lived server process per chat for isolation.
`PYTHON_REPL_MCP_SESSION` can name a process's session, but cannot
distinguish chats using the same process.

| Tool | Inputs exposed to the model | Successful effect |
|---|---|---|
| `repl_execute` | `code` (nonempty, ≤200,000 characters), optional finite `timeout_seconds` (default 30 s, maximum 600 s) | Lazily starts or reuses the current chat's worker and runs one cell; returns stdout, stderr and the final value when present. |
| `repl_run_file` | `file_path` (nonempty, relative to the configured workdir or absolute), optional string `args` (≤64, each ≤4,096 characters), optional finite `timeout_seconds`; the file/args combination must fit the private 2 MiB frame budget (preflighted before a worker starts) | Reads one UTF-8 `.py` file before any worker is started, then runs it in the **same** persistent namespace with `__file__`, `sys.argv` (`[path, *args]`) and `__name__ == "__main__"`, restoring the previous values afterwards. Returns the same structured output plus `file`; no trailing-expression display. |
| `repl_reset` | none | Ends the current chat's existing worker, if any; waits for a replacement to be `ready` before reporting success. Startup failure leaves no usable interpreter. |
| `repl_stop` | none | Ends the current chat's worker without replacement; succeeds as a no-op if absent. A later explicit `repl_execute` may start a clean worker. |

Use `Annotated[CallToolResult, ResultModel]` with validated structured JSON plus
matching text content. `repl_run_file` never starts a worker for a missing,
non-UTF-8 or oversized file: those are `FileError` tool errors. Keep `ok`, a compact error `{code, message}` and, for
execution, `stdout`, `stderr`, optional `result`, `result_type`,
`result_json`, `result_truncated`, `truncated`, `capture_complete`, `kernel_id`,
`workdir` and `fresh_kernel`; `repl_run_file` also reports the resolved `file`.
`result` is a bounded repr; `result_type` names its type; `result_json` is the
parsed JSON value when serialisable (the private frame carries JSON text); and
`result_truncated` marks a capped repr. `kernel_id` is the worker instance and
`workdir` the bound chat directory. `fresh_kernel` describes this call; it needs
no history or tombstones. Include capped cell traceback/location when useful. SDK input errors
are tool errors; missing identity, invalid bounds, startup failure, busy
lifecycle, capacity and failed cleanup are `isError=true`. A cell exception,
timeout, stopped/reset active cell, lost worker, or bad reply after readiness is
an execution report (`isError=false`, `ok=false`). A timeout can lose in-memory
state but does not roll back external effects. Never retry a cell automatically.

Limits are initial defaults, not measured capacity: maximum 16 owned slots
(including starting and closing), handshake 15 s, execution default/max above.
Idle workers are stopped after 30 min (`PYTHON_REPL_MCP_IDLE_TIMEOUT`, seconds;
0 disables); `repl_stop` releases a slot immediately. At capacity reject new
chats; an in-place reset retains its slot. Different chats can run independently.

## 3. Process ownership and lifecycle

```text
OpenCode ── MCP stdio ── server/lifespan ── private pipes ── worker per chat
```

`server.py` owns MCP and configuration; `service.py` owns the slot map and
admission; `kernel.py` owns child, protocol and cleanup; `worker.py` owns the
namespace, cell evaluation and fd capture. `fileio.py` owns the bounded script
preflight read; `_helper.py` owns the shared one-shot process mechanism used by
that read and the OpenCode directory lookup. Keep Windows handle code in a small
`_winjob.py` and gated bootstrap in `launcher.py`. No generic process framework.

Pooled deployment may serve several OpenCode locations from one dispatcher.
The host supplies the chat ID in request metadata; the dispatcher resolves that
chat's directory through the native CLI. `PYTHON_REPL_MCP_OPENCODE_SERVER=auto`
uses the CLI's background-service discovery, while an explicit loopback endpoint
requires the host credential. Every chat still owns one worker and `repl_stop`
is chat-scoped.

- All ownership and admission changes run on one asyncio event loop. Reserve
  the service-owned slot **before** creating a job, temp directory, or starter.
  Every resource is attached to that owner at acquisition; a request only
  borrows it. `STARTING → READY → CLOSING → removed` is sufficient. The slot
  persists until cleanup, including if an awaiter cancels. Only `reset` may
  replace a closing instance and only after its cleanup; remove/replace by
  object identity. Failed start follows the same rollback.
- On Windows, create a non-inheritable Job Object with `KILL_ON_JOB_CLOSE`.
  Run the stdlib launcher `-I -S -u` under the **base** interpreter
  (`sys._base_executable`): a venv `python.exe` is a redirector that forks the
  real process before the job assignment, which would put the tree outside the
  job. The launcher waits for one exact start byte and exits on EOF or any other
  byte. Acquire and assign the launcher to the job
  before sending that byte; no await between checking admission, storing
  ownership, assigning and writing the gate. Start the real worker with the
  server interpreter (passed to the launcher as an argument), `-P -u`, verified
  package path, the interpreter's site-packages and `PYTHONIOENCODING=utf-8`;
  user-site remains available only when enabled.
  The launcher passes fd 0/1 explicitly, suppresses startup stderr and waits
  on the worker's process handle (`Popen.wait()`), then exits with its status.
  It never waits for pipe EOF. Release the temporary Win32 process handle used
  for job assignment immediately after the attempt. Assignment failure closes the gate,
  terminates/reaps the unassigned launcher and fails start.
- The native spawn step is a service-owned task, separate from the readiness
  wait. Request cancellation or timeout cannot cancel the spawn owner. If close
  arrives before asyncio publishes the transport, leave the gate closed; when
  the task gets the transport, it must close/terminate the launcher and confirm
  its exit instead of assigning or opening the gate. A failed or internally
  cancelled spawn must run the asyncio rollback and confirm exit of any child
  it created before ownership is released.
- `repl_run_file` resolves `~` and the chat path in the server process, then
  reads the script in one isolated interpreter (`-I -S -B`, fixed code, path as
  an argument, no shell or user code). That helper has an absolute deadline
  starting before its admission permit, bounded output, and explicit
  termination plus confirmed exit. The dispatcher still validates the exact
  worker frame before dispatch; expiry or failure is `FileError` and starts no
  worker. Lookups and file reads use separate admission lanes and caps, so a
  failed lookup cannot disable warm file calls; an unconfirmed helper exit
  blocks new work in its lane.
- Own the public `asyncio` subprocess transport (`loop.subprocess_exec`) so
  pipes can be closed explicitly. Use `SubprocessProtocol.process_exited()`
  for direct process exit independently of EOF; also handle pipe and frame
  failure. A valid response already settled wins over later exit. The exit
  callback can mark an idle worker dead without waiting for inherited pipes.
- Serialize `execute` within a chat, checking slot identity after waiting.
  Client cancellation before a cell begins cannot kill another cell. After a
  cell is submitted, cancellation terminates that worker. `stop` and `reset`
  close admission and initiate termination without waiting for an active
  cell. Settle its pending response once; a queued request holding the retired
  slot fails as stale, and new calls while explicit lifecycle work is in
  progress get `SessionBusy`. The slot is continuously reserved through reset,
  and cancellation of a reset/stop caller after acceptance does not undo the
  service-owned operation. Lifespan shutdown supersedes any pending restart.
  No automatic requeue or restart on `stop`.
- A synchronous, idempotent closing transition rejects further work, settles the
  unresolved response and requests native termination. On an assigned launcher,
  `TerminateJobObject` begins tree shutdown; on an unassigned one close the gate
  and terminate it directly. Close the transport and drop the service's and
  protocol's references to it and to any retained process object before waiting
  for the bounded `ActiveProcesses` drain. A closed CPython transport can
  still retain the `Popen` and its process handle. Then finalize capture and
  remove temporary resources. Lifespan close
  marks admission closed and begins termination for **all** reserved, starting,
  ready and closing slots before its first await. It shields and joins native
  spawn/rollback steps before exiting the lifespan: the final sweep alone
  cannot reach a launcher whose transport is unpublished. It cancels file-read
  helper owners (their cleanup kills and confirms the child) and joins lookup
  owners and lifecycle operations through their bounded deadlines. This
  ownership barrier does not wait on worker readiness or user code; a stalled
  OS pipe setup can delay host shutdown, even though a tool waiter stays bounded.
  The final synchronous sweep closes any remaining job handles and transports
  even if a cleanup task never ran. A close invalidates the handle for later queries.
- Report `CleanupIncomplete` when exit/cleanup cannot be confirmed within the
  bounded cleanup window (initially 5 s); retain ownership/slot and never start
  a replacement while its previous tree is unconfirmed. Cleanup in progress is
  service-owned, not cancelled by a timed-out waiter. If the owner's drain
  attempt also expires, keep the job handle and let a later explicit `repl_stop`
  retry bounded cleanup; no unbounded retry loop. Final handle close on lifespan
  shutdown is a termination fallback, not a successful drain report. Deferred
  deletion of a capture file is separate from process exit. For an already
  submitted cell, keep the original execution failure (such as `Timeout`) and
  indicate incomplete capture; reset/stop report `CleanupIncomplete`.

The Windows Job Object covers ordinary descendants, including those spawned by
Python startup hooks. It does not sandbox local code or constrain it from using
the running user's filesystem, credentials, or network. A host that refuses
job assignment fails closed; no weaker process-tree fallback is offered.

## 4. Wire, capture and Python behavior

- Private UTF-8 JSON Lines, separate from user output: one `ready`, then one
  matching response per submitted request ID. No phase-2 extensions. Cap raw
  frames including LF at 2 MiB; do not keep accumulating beyond the cap. Validate
  strict UTF-8, newline, JSON shape, types including exact integer IDs, finite
  numbers, and Unicode scalar text in accepted fields. Fatal framing, invalid or
  unsolicited replies (including wrong ID while live) settle the request as
  `ProtocolError` and close the worker. No resynchronization or re-encoding as
  a size check. Discard callbacks for a closing instance. Never log raw frames,
  code, output, environment or arbitrary startup stderr.
- The server creates a per-worker temp directory under a user-private Windows
  temp root (inherited user-private ACL) and allocates absolute,
  unique per-cell stdout/stderr paths under it. The worker duplicates private
  control fds as non-inheritable and redirects standard input to devnull, so
  `input()` and `getpass()` raise a structured `InputRequired` execution report.
  Redirect fd 1/2 during each cell, including native
  and ordinary inherited child output; idle writes go to devnull. The worker and
  its Python children use UTF-8 stdio so captured bytes decode as UTF-8 rather
  than the console code page. Test real
  Windows child inheritance. Use a bounded per-stream snapshot before sending the
  normal response; on timeout/death the server reads those paths after drain,
  or reports `capture_complete=false` with a best-effort snapshot. No file
  is reused. Late inherited writers cannot send output to the next cell; their
  file may await deletion until exit/worker cleanup. A background thread writing
  through the worker's current fd follows the current cell, by write time.
- Cap returned text (16,384 characters per stream, 8,192 for repr/traceback,
  2,048 for the message); replace invalid Unicode in user-produced text at source.
  Finite sender cap and a small failure envelope cover encoder failure. File
  size on disk is **not** bounded by the response cap: a noisy or surviving
  child can consume disk until it exits or is stopped. Keep this known local
  trust limitation explicit; no automatic disk quota/supervisor in v1.
- Execute on the worker main thread in one persistent namespace. Use one
  compilation of the cell and rewrite only the trailing expression, with a
  fresh generated temporary binding that does not overwrite existing bindings.
  Clean it in `finally`; no reserved user variable. A lone docstring keeps
  normal `__doc__` semantics; future flags are cell-local. Do not re-evaluate the
  expression. Return a capped repr for a non-`None` value; handle failing repr
  or formatting without crashing the worker. `SystemExit` is a cell error,
  `os._exit` is worker death. No top-level await or general notebook emulation.

Direct subprocesses and pipes fit the machine-readable contract and permit
separate output and process lifetime. TTY/ConPTY/tmux are for interactive
terminals, not needed here. A larger framework (standalone FastMCP or Jupyter)
does not remove the local lifecycle and routing obligations. No package-install
tool, credential adapter, status/list tool, TTL, POSIX path, automatic snapshot or
replay, network listener, or callbacks in v1. Reopening the chat does not restore
the kernel after MCP server exit; data files and reusable scripts survive.
