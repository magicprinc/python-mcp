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

Chat identity comes from `_meta["ai.opencode/sessionID"]` on each call; it is not
a tool argument. Different chats are fully isolated and run independently.

## Requirements

- Windows 10/11, CPython 3.15+, `pip`, the `mcp` package.
- No virtualenv, no `uv`. User-site packages are available to executed cells.

## Install and run

```powershell
pip install .
python-repl-mcp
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
        "command": ["python-repl-mcp"],
        "environment": {
          "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project"
        }
      }
    }
  }
}
```

Do not add a chat/session argument: OpenCode supplies
`_meta["ai.opencode/sessionID"]` on every call, and that is the only routing key.

`PYTHON_REPL_MCP_WORKDIR` selects the working directory for executed cells
(defaults to the server's current directory). The server's `PYTHONPATH` is
prepended with the installed package path for the worker, and user-site imports
are enabled.

## Behaviour and limits

- Interactive `input()` raises `EOFError`; there is no TTY.
- `repl_run_file` resolves relative paths against the configured workdir and
  restores the previous `__file__`/`sys.argv` after the script. Files/arguments
  that cannot fit the private 2 MiB frame budget are rejected before a worker starts. Files written by
  a script (for example a matplotlib PNG) remain on disk and can be opened by the
  host's browser.
- `stdout`/`stderr` are captured per cell, bounded to 16,384 characters each;
  `truncated` reports a cut snapshot. Disk use by a surviving child process is
  not capped.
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
