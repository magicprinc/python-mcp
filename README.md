# python-repl-mcp

A Windows MCP stdio server that keeps **one persistent CPython interpreter per
OpenCode chat**. State, imports and helpers survive between tool calls.
Connecting to the server does not start a worker.

For another agent, start with [HANDOFF.md](HANDOFF.md): install, OpenCode
configuration, tool rules and known limits. The
[local completion plan](docs/completion-plan.md) tracks the remaining fixes
and acceptance on OpenCode, DSH and Command Code.

## Tools

| Tool | Purpose |
|---|---|
| `repl_execute(code, timeout_seconds=30)` | Run one complete Python cell; returns `stdout`, `stderr`, the final value, and a structured error report. |
| `repl_run_file(file_path, args=[], timeout_seconds=30)` | Run a `.py` file in the same persistent namespace with `__file__` and `sys.argv`; useful for AtlaWire workflows and scripts that save plots to disk. |
| `repl_reset()` | End the chat's interpreter and wait for a clean replacement to be ready. |
| `repl_stop()` | End the chat's interpreter without replacement. |

Session resolution: OpenCode's `_meta["ai.opencode/sessionID"]` when present;
otherwise `PYTHON_REPL_MCP_SESSION`; otherwise the per-process `"default"` key.
There is no session tool argument. On a host without per-call metadata,
run one server process per chat to isolate state. An environment variable is
fixed for the lifetime of a process and cannot distinguish chats sharing it.

## Requirements

- Windows 10/11, CPython 3.14.x (verified on 3.14.10), and `uv`.
- Use the interpreter or venv that launches the server; its site-packages are available to executed cells. User-site imports are available only when enabled.
- Optional `PYTHON_REPL_MCP_SESSION` for hosts that do not send OpenCode
  metadata.

## Install and run

`uv` is the standard installer.

```powershell
uv venv --python 3.14 .venv
uv pip install --python .\.venv\Scripts\python.exe .
.\.venv\Scripts\python.exe -P -m python_repl_mcp.server
```

Configure OpenCode to launch the interpreter used to install the package. Replace
the example path with its absolute path. The server speaks MCP over stdin/stdout
only. Verified against OpenCode v2.4.2's
`mcp.servers.<name>` shape:

```json
{
  "mcp": {
    "servers": {
      "python-repl": {
        "type": "local",
        "protocol": "2026-07-28",
        "command": ["D:/work/my-project/.venv/Scripts/python.exe", "-P", "-m", "python_repl_mcp.server"],
        "environment": {
          "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project"
        }
      }
    }
  }
}
```

For calls made on behalf of a chat, OpenCode supplies
`_meta["ai.opencode/sessionID"]`. A host that starts a separate server for each
chat can use the `"default"` key without setting `PYTHON_REPL_MCP_SESSION`.

`PYTHON_REPL_MCP_WORKDIR` selects the working directory for executed cells
(defaults to the server's current directory). The server's `PYTHONPATH` is
prepended with the installed package path for the worker; the worker uses the
server interpreter and its site-packages, with user-site enabled only when the
environment allows it.

## Behaviour and limits

- `input()` and `getpass()` return a structured `InputRequired` report. Ask in
  chat only for non-secret input. Use an approved local mechanism for secrets;
  do not put them in chat, Python cells or tool arguments.
- `repl_run_file` resolves relative paths against the configured workdir and
  restores the previous `__file__`/`sys.argv` after the script. File and argument
  size are checked before a worker starts, with a private frame cap of 2 MiB
  including overhead. Files written by a script (for example a matplotlib PNG)
  remain on disk and can be opened by the host's browser.
- `stdout`/`stderr` are captured per cell, bounded to 16,384 characters each;
  `truncated` reports a cut snapshot, and `capture_complete=false` reports
  unavailable output or unconfirmed cleanup of an interrupted cell. Worker stdio
  is UTF-8. Disk use by a surviving child process is not capped.
- After idle exit or a fatal idle protocol error, the server frees the slot
  once it confirms the worker tree has exited. A capture directory that was
  locked at that moment is retried once by the next `repl_stop` (even for an
  absent chat) or by normal shutdown; a still-locked or overflow path is
  logged and dropped.
- An uncaught Python exception is a normal execution report; it does not kill
  the interpreter. `os._exit()` kills the worker; the next call starts clean.
- A timeout terminates the whole worker process tree (Windows Job Object) and
  loses in-memory state.
- At most 16 chats are owned at once; release one with `repl_stop`.
- Worker startup hooks must be quiet on stdout. Noisy startup output fails
  closed.

## Tests

```powershell
$env:PYTHONPATH = "src"
python -m pytest
python -m ruff check src tests
python -m pyright
```


## References

- [MCP-сервер проверки и запуска кода на Python](https://habr.com/ru/articles/967042/)
  — summary and design notes in [docs/references.md](docs/references.md).
