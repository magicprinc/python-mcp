# python-repl-mcp

A Windows MCP stdio server that keeps **one persistent CPython interpreter per
OpenCode chat**. State, imports and helpers survive between tool calls; a chat
that never executes starts nothing.

For another agent, start with [HANDOFF.md](HANDOFF.md): install, OpenCode
configuration, tool rules and known limits.

## Tools

| Tool | Purpose |
|---|---|
| `repl_execute(code, timeout_seconds=30)` | Run one complete Python cell; returns `stdout`, `stderr`, the final value, and a structured error report. |
| `repl_run_file(file_path, args=[], timeout_seconds=30)` | Run a `.py` file in the same persistent namespace with `__file__` and `sys.argv`; useful for AtlaWire workflows and scripts that save plots to disk. |
| `repl_reset()` | End the chat's interpreter and wait for a clean replacement to be ready. |
| `repl_stop()` | End the chat's interpreter without replacement. |

Session resolution: OpenCode's `_meta["ai.opencode/sessionID"]` when present;
otherwise `PYTHON_REPL_MCP_SESSION`; otherwise the per-process `"default"` key.
There is no session tool argument. For Command Code or DSH, set a unique
`PYTHON_REPL_MCP_SESSION` per chat or run one server process per chat.

## Requirements

- Windows 10/11, CPython 3.14+, `uv`, the `mcp` package.
- Use the interpreter or venv that launches the server; its site-packages are available to executed cells. User-site imports are available only when enabled.
- Optional `PYTHON_REPL_MCP_SESSION` for hosts that do not send OpenCode
  metadata.

## Install and run

`uv` is the standard installer.

```powershell
uv venv
uv pip install .
uv run python-repl-mcp
```

Configure OpenCode's MCP server entry to launch that command. The server speaks
MCP over stdin/stdout only. Verified against OpenCode v2.4.2's
`mcp.servers.<name>` shape:

```json
{
  "mcp": {
    "servers": {
      "python-repl": {
        "type": "local",
        "protocol": "2026-07-28",
        "command": ["python-repl-mcp"],
        "environment": {
          "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project"
        }
      }
    }
  }
}
```

Do not add a chat/session argument. OpenCode supplies
`_meta["ai.opencode/sessionID"]` on every call; other hosts can set
`PYTHON_REPL_MCP_SESSION` in the server environment, or run one server process
per chat and use the `"default"` key.

`PYTHON_REPL_MCP_WORKDIR` selects the working directory for executed cells
(defaults to the server's current directory). The server's `PYTHONPATH` is
prepended with the installed package path for the worker; the worker uses the
server interpreter and its site-packages, with user-site enabled only when the
environment allows it.

## Behaviour and limits

- `input()` and `getpass()` raise a structured `InputRequired` report; there is no TTY. Ask the user in chat and pass values as arguments/literals.
- `repl_run_file` resolves relative paths against the configured workdir and
  restores the previous `__file__`/`sys.argv` after the script. Files/arguments
  that cannot fit the private 2 MiB frame budget are rejected before a worker starts. Files written by
  a script (for example a matplotlib PNG) remain on disk and can be opened by the
  host's browser.
- `stdout`/`stderr` are captured per cell, bounded to 16,384 characters each;
  `truncated` reports a cut snapshot. Worker stdio is UTF-8, so Unicode text and
  Python child output are captured intact. Disk use by a surviving child process is
  not capped.
- If a worker dies while idle, its slot, spool and remaining descendants are
  released; the next call starts a clean interpreter.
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
