# Agent handoff — python-repl-mcp 0.1.4

Repository: <https://github.com/magicprinc/python-mcp>
Release tag: `v0.1.4`
Local checkout on this machine: `D:\REPO\github\python-mcp`

This is the note to give another **local** agent. It explains what the server
does, how to install it, how to wire it into OpenCode, and how to use the tools.

## What it is

A stdio MCP server that keeps **one persistent CPython interpreter per OpenCode
chat**. Imports, variables, open DuckDB/SQLite connections, pandas data and
helpers survive between tool calls. A chat that never executes starts nothing.
It is not a sandbox: cells run with the user's privileges.

Use it for stateful Python work, data analysis, in-memory DuckDB/SQLite,
matplotlib/plot scripts, and multi-step exploration where re-importing or
re-reading data every call would be wasteful.

## Install from this repository

`uv` is the standard installer here; Python 3.14+ is required.

```powershell
git clone https://github.com/magicprinc/python-mcp.git
cd python-mcp
git checkout v0.1.4
uv pip install --python C:\Z\py\.venv\Scripts\python.exe .
C:\Z\py\.venv\Scripts\python.exe -c "import python_repl_mcp; print(python_repl_mcp.__version__)"
```

Install into the interpreter that launches the server, or the cells will miss
its packages. With no shared venv, `uv venv` + `uv pip install .` also works.

Expected version: `0.1.4`.

If the agent runs on this same machine and `target/` is present, it can install
the wheel instead:

```powershell
uv pip install --python C:\Z\py\.venv\Scripts\python.exe .\target\0.1.4\python_repl_mcp-0.1.4-py3-none-any.whl
```

Requirements: Windows 10/11, CPython 3.14+, `uv`, `mcp==2.3.0`,
`pydantic>=2.14,<3`. Use the interpreter/venv that launches the server; its
site-packages are available to executed cells. User-site imports are available
only when enabled.

## OpenCode configuration

Add a local stdio server and start a new chat:

```json
{
  "mcp": {
    "servers": {
      "python-repl": {
        "type": "local",
        "protocol": "2026-07-28",
        "command": ["python", "-m", "python_repl_mcp.server"],
        "environment": {
          "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project"
        }
      }
    }
  }
}
```

`PYTHON_REPL_MCP_WORKDIR` selects the working directory for executed cells.
Do not add a `session` tool argument. The session key is resolved as:
OpenCode `_meta["ai.opencode/sessionID"]` when present, then
`PYTHON_REPL_MCP_SESSION`, then the per-process `"default"`.

### Command Code

Example `mcpServers` entry (adapt to the installed Command Code schema):

```json
{
  "mcpServers": {
    "python-repl": {
      "transport": "stdio",
      "enabled": true,
      "command": "python",
      "args": ["-m", "python_repl_mcp.server"],
      "env": {
        "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project",
        "PYTHON_REPL_MCP_SESSION": "command-code-chat"
      }
    }
  }
}
```

### DSH

Example `dsh-mcp-client` row:

```yaml
- insert:
    - id: python-repl
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: python-repl
        transport: stdio
        command: python
        args: ["-m", "python_repl_mcp.server"]
        env:
          PYTHON_REPL_MCP_WORKDIR: 'D:/work/my-project'
          PYTHON_REPL_MCP_SESSION: 'dsh-chat'
        cwd: 'D:/work/my-project'
```

Set a unique `PYTHON_REPL_MCP_SESSION` per chat, or run one server process per
chat. If a host shares one server and provides neither metadata nor a unique
environment value, those chats share the `"default"` interpreter.

## Tools

| Tool | Purpose |
|---|---|
| `repl_execute(code, timeout_seconds=30)` | Run one complete Python cell in the chat's persistent interpreter. Returns stdout/stderr, the final expression value, and a structured error. |
| `repl_run_file(file_path, args=[], timeout_seconds=30)` | Run a `.py` file in the same namespace with `__file__`/`sys.argv`; bounded by the 2 MiB frame budget. |
| `repl_reset()` | Replace the chat's interpreter with a clean one. |
| `repl_stop()` | End the chat's interpreter without replacement. |

## First smoke test

```text
repl_execute("x = 41; x + 1")   -> result 42
repl_execute("x + 2")           -> result 43
repl_reset()
repl_execute("'clean'")         -> result 'clean'
```

`fresh_kernel` is true on the call that starts a new interpreter.

## Usage rules

1. Send a complete cell, not a fragment. Use real newlines for blocks.
2. The final expression is returned as `result`; use `print()` for formatted
   stdout.
3. State persists. Do not re-import or reconnect unless needed.
4. A timeout kills the worker and loses in-memory state. Do not retry
   side-effecting cells automatically.
5. `input()` and `getpass()` are not interactive. They return an
   `InputRequired` execution report with the prompt. Ask the user in chat, then
   pass values as arguments/literals or through `repl_run_file` args. Do not ask
   the user to paste secrets into chat.
6. `repl_reset` gives a clean namespace; `repl_stop` releases the slot.
7. `is_error=true` means the tool failed; `is_error=false, ok=false` is a normal
   Python execution report (exception/timeout/stopped).

## Persistent database examples

DuckDB, one connection across calls:

```python
import duckdb
con = duckdb.connect()
con.execute("CREATE TABLE t AS SELECT * FROM range(100) tbl(x)")
```

Later:

```python
con.execute("SELECT sum(x) FROM t").fetchone()[0]
```

SQLite, one connection across calls:

```python
import sqlite3
s = sqlite3.connect(":memory:")
s.execute("CREATE TABLE t(x)")
s.execute("INSERT INTO t VALUES (41)")
s.commit()
```

Later:

```python
s.execute("SELECT x + 1 FROM t").fetchone()[0]   # 42
```

## Limits and known edges

- 200,000 chars per `repl_execute` cell; 2 MiB private frame budget for
  `repl_run_file`; 16,384 chars per captured stream; 16 chats per server.
- No persistence across MCP server restarts.
- Timeout/reset/stop discard in-memory state.
- Command Code and DSH work through `PYTHON_REPL_MCP_SESSION` or the
  per-process `"default"`; a shared server without unique env values shares one
  interpreter across chats.
- Stop/reset preserves readable partial output even when cleanup accounting fails
  (`capture_9` fixed).
- No callbacks/events, broker, or agent-to-agent messaging in this release.
- Worker stdio is UTF-8 (`PYTHONIOENCODING`), so `print()` of any Unicode text is
  captured intact; a child writing raw bytes in another code page is replaced.
- Local trust only: cells can read/write the user's files and network. Do not
  run untrusted code or expose the server to untrusted users.

## Troubleshooting

- `MissingSession`: present metadata is malformed (wrong type or empty), or
  `PYTHON_REPL_MCP_SESSION` is invalid. Omit the metadata or set a valid env
  value; absent metadata is not an error.
- `python-repl-mcp` not found: use `python -m python_repl_mcp.server` as the
  configured command.
- Empty/odd result after `repl_execute`: call `repl_execute` again with a simple
  expression, or `repl_reset()` for a clean interpreter.
- Server diagnostics go to stderr; stdout is reserved for MCP JSON-RPC.

## Verification receipt

- `python -m pytest -q`: 105 passed
- Ruff check/format, Pyright strict, Mypy strict: green
- Installed shared-Python smoke: `41+1 -> 42`, then `x+2 -> 43`
- OpenCode 2.4.2 host smoke: `python-repl` connected and `repl_execute`
  returned `42`, then `43` in the same kernel; no shell/Jupyter used
- OpenCode local MCP entries must set `"protocol": "2026-07-28"` (SDK 2.3.0
  advertises that protocol; without it OpenCode rejects the initialize handshake)
- Release tag: `v0.1.4`
- Verified on CPython 3.14.10 in a venv with `PYTHONNOUSERSITE=1`
- 0.1.4 fixes: the worker tree is inside its Job Object (base-interpreter
  bootstrap), `stop` during a file read cannot start a worker, captured output is
  UTF-8 on Windows, `getpass(..., echo_char=...)` reports `InputRequired`, and an
  idle worker death releases its slot, spool and descendants.
