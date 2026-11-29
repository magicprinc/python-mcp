# Agent handoff — python-repl-mcp 0.1.4

Repository: <https://github.com/magicprinc/python-mcp>
Release tag: `v0.1.4`
Local checkout on this machine: `D:\REPO\github\python-mcp`

This is the note to give another **local** agent. It explains what the server
does, how to install it, how to wire it into OpenCode, and how to use the tools.

## What it is

A stdio MCP server that keeps **one persistent CPython interpreter per OpenCode
chat**. Imports, variables, open DuckDB/SQLite connections, pandas data and
helpers survive between tool calls. Connecting to the server starts no worker.
It is not a sandbox: cells run with the user's privileges.

Use it for stateful Python work, data analysis, in-memory DuckDB/SQLite,
matplotlib/plot scripts, and multi-step exploration where re-importing or
re-reading data every call would be wasteful.

## Install from this repository

`uv` is the standard installer here; use CPython 3.14.x. For evaluation,
use a disposable checkout and its own venv:

```powershell
git clone https://github.com/magicprinc/python-mcp.git
cd python-mcp
git checkout v0.1.4
uv venv --python 3.14 .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
uv pip install --python $python .
& $python -c "import python_repl_mcp; print(python_repl_mcp.__version__)"
```

Install into the interpreter that launches the server. Installing into a
shared venv or changing a live host's wiring is a separate rollout step.

Expected version: `0.1.4`.

If the wheel is available, install it into the same isolated venv instead.
Use the actual wheel path:

```powershell
uv pip install --python $python .\target\0.1.4\python_repl_mcp-0.1.4-py3-none-any.whl
```

Requirements: Windows 10/11, CPython 3.14.x, `uv`, `mcp==2.3.0`,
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
        "command": ["D:/work/my-project/.venv/Scripts/python.exe", "-P", "-m", "python_repl_mcp.server"],
        "environment": {
          "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project"
        }
      }
    }
  }
}
```

`PYTHON_REPL_MCP_WORKDIR` selects the working directory for executed cells.
Use the absolute path of the interpreter into which you installed the wheel.
Do not add a `session` tool argument. The session key is resolved as:
OpenCode `_meta["ai.opencode/sessionID"]` when present, then
`PYTHON_REPL_MCP_SESSION`, then the per-process `"default"`.

### Command Code

Candidate `mcpServers` entry (verify against the installed Command Code
version before use; full host acceptance is pending):

```json
{
  "mcpServers": {
    "python-repl": {
      "transport": "stdio",
      "enabled": true,
      "command": "D:/work/my-project/.venv/Scripts/python.exe",
      "args": ["-P", "-m", "python_repl_mcp.server"],
      "env": {
        "PYTHON_REPL_MCP_WORKDIR": "D:/work/my-project",
        "PYTHON_REPL_MCP_SESSION": "command-code-chat"
      }
    }
  }
}
```

### DSH

Candidate `dsh-mcp-client` row (full host acceptance is pending):

```yaml
- insert:
    - id: python-repl
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: python-repl
        transport: stdio
        command: 'D:/work/my-project/.venv/Scripts/python.exe'
        args: ["-P", "-m", "python_repl_mcp.server"]
        env:
          PYTHON_REPL_MCP_WORKDIR: 'D:/work/my-project'
          PYTHON_REPL_MCP_SESSION: 'dsh-chat'
        cwd: 'D:/work/my-project'
```

For a host without per-call metadata, launch one MCP process per chat and
keep it running between that chat's turns. Every chat using a shared process
without metadata gets the same interpreter, regardless of whether the
process-wide environment key is set.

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

`fresh_kernel` marks the first cell executed in an interpreter, including one
already started by `repl_reset()`.

## Usage rules

1. Send a complete cell, not a fragment. Use real newlines for blocks.
2. The final expression is returned as `result`; use `print()` for formatted
   stdout.
3. State persists. Do not re-import or reconnect unless needed.
4. A timeout kills the worker and loses in-memory state. Do not retry
   side-effecting cells automatically.
5. `input()` and `getpass()` are not interactive. Both return `InputRequired`
   with the prompt. Ask in chat only for non-secret input. For a secret,
   use an approved local mechanism; keep it out of chat, cells and tool
   arguments. The 0.1.4 `getpass()` response can still show generic input advice.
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
- Command Code and DSH have documented candidate setups; native multi-chat
  acceptance still needs to be run. A shared server without per-call metadata
  shares interpreter state.
- Stop/reset preserves readable partial output even when cleanup accounting fails
  (`capture_9` fixed).
- No callbacks/events, broker, or agent-to-agent messaging in this release.
- Worker stdio is UTF-8 (`PYTHONIOENCODING`), so `print()` of any Unicode text is
  captured intact; a child writing raw bytes in another code page is replaced.
- Local trust only: cells can read/write the user's files and network. Do not
  run untrusted code or expose the server to untrusted users.

## Troubleshooting

- `MissingSession`: the call's session metadata is present but invalid.
  An absent key uses the fallback. An invalid `PYTHON_REPL_MCP_SESSION` value
  instead prevents server startup; unset it or use a nonempty string of
  at most 512 characters.
- `python-repl-mcp` not found: launch the interpreter used to install the
  package with `-P -m python_repl_mcp.server`.
- Empty/odd result after `repl_execute`: call `repl_execute` again with a simple
  expression, or `repl_reset()` for a clean interpreter.
- Server diagnostics go to stderr; stdout is reserved for MCP JSON-RPC.

## Verification receipt

- `python -m pytest -q`: 105 passed
- Ruff check/format, Pyright strict, Mypy strict: green
- Installed shared-Python smoke: `41+1 -> 42`, then `x+2 -> 43`
- OpenCode 2.4.2 host smoke: `python-repl` connected and `repl_execute`
  returned `42`, then `43` in the same kernel; no shell/Jupyter used
- The verified OpenCode configuration sets `"protocol": "2026-07-28"`.
- Release tag: `v0.1.4`
- Verified on CPython 3.14.10 in a venv with `PYTHONNOUSERSITE=1`
- 0.1.4 fixes: base-interpreter bootstrap for Job Object containment, UTF-8
  worker output, `getpass(..., echo_char=...)` support, and background cleanup
  on ordinary idle exit. The file-read guard handles stop of an existing
  slot; reset and stop before the first worker still have a race.
- The [completion plan](docs/completion-plan.md) records the remaining host
  acceptance and regression checks.
