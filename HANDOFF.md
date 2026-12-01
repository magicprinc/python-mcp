# Agent handoff — python-repl-mcp 0.2.6

Repository: <https://github.com/magicprinc/python-mcp>
Previous published version: `v0.1.4`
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

### Local shared venv (this machine)

The local agents use the shared server venv; do not create a project or
dispatcher venv. Install the candidate wheel there:

```powershell
uv pip install --python C:\Z\py\.venv\Scripts\python.exe D:\REPO\github\python-mcp\target\0.2.6\python_repl_mcp-0.2.6-py3-none-any.whl
C:\Z\py\.venv\Scripts\python.exe -c "import python_repl_mcp, atlawire; print(python_repl_mcp.__version__, atlawire.__version__)"
```

The dispatcher and every spawned worker use this interpreter and its
site-packages, so libraries such as AtlaWire are available to cells. The live
OpenCode entry and the shared venv are already wired; a wheel upgrade needs a
reconnect of the location.

### Isolated test or rollback venv

For acceptance or rollback, use a disposable venv outside the live setup:

```powershell
uv venv --python 3.14 <scratch>\.venv
uv pip install --python <scratch>\.venv\Scripts\python.exe D:\REPO\github\python-mcp\target\0.2.6\python_repl_mcp-0.2.6-py3-none-any.whl
```

Expected version: `0.2.6` (SHA-256 `9167ce1d86a891f3a77fa03cc8c1d32480ecf342ad3125dcdf79081eb9129256`).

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

Candidate `mcpServers` entry. DSH and Command Code acceptance is deferred to a
separate follow-up after this OpenCode handover (owner `ship_130`); the entry
below is a candidate, not a same-wheel pass:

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

Candidate `dsh-mcp-client` row (acceptance deferred; an isolated 0.2.2-rc.5
profile previously stopped at `MISSING_CREDENTIAL` before mounting MCP):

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

## Live OpenCode deployment (pooled)

The verified desktop setup uses one dispatcher for every connected location:

- dispatcher venv: the shared `C:/Z/py/.venv` with `python-repl-mcp 0.2.6`;
- dispatcher and workers use `C:/Z/py/.venv`; cells import that venv's site-packages
  (AtlaWire 0.9.18 is available there). An editable `.pth` install becomes visible
  after `repl_reset()` (a new worker).
- entry: `pool: true`, `disabled: true`, `cwd: C:/Z/py`;
- `PYTHON_REPL_MCP_OPENCODE_SERVER=auto` and the absolute native
  `opencode-cli.exe` path;
- the entry is connected per location; workers start only on first use.

The live user entry was updated after backing up
`~/.config/opencode/opencode.json`. To connect or inspect a location with the
native CLI:

```text
opencode-cli api experimental.mcp.connect --param server=python-repl --param "location[directory]=<project>"
opencode-cli api mcp.list --param "location[directory]=<project>"
opencode-cli api experimental.mcp.disconnect --param server=python-repl --param "location[directory]=<project>"
```

With `disabled: true`, the tools are absent from the agent catalog until the
explicit Connect. One dispatcher was observed serving two locations; it survived `repl_stop`,
which removed only the chat's worker. Use `auto` for the desktop background
service; an explicit loopback endpoint requires `OPENCODE_PASSWORD` in the
dispatcher launch environment.

### Result metadata

Successful execution results include optional `result_type`, `result_json`
(the parsed JSON value in structured content), `result_truncated`, `kernel_id`
and `workdir`. Use `result_json` for JSON-safe values; `result` remains the
bounded repr for compatibility. A displayed `None` has `result_type: NoneType`
and `result_json: null`; a docstring or statement has neither.

## First smoke test

```text
repl_execute("x = 41; x + 1")   -> result 42
repl_execute("x + 2")           -> result 43
repl_reset()
repl_execute("str('clean')")    -> result 'clean'
```

A cell that is only a string literal is a Python docstring and has no display
value; use `str('clean')` or another expression when you need a result.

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
   arguments.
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
- An idle worker stops after 30 minutes (`PYTHON_REPL_MCP_IDLE_TIMEOUT`, 0 disables).
- No persistence across MCP server restarts.
- Timeout/reset/stop discard in-memory state.
- OpenCode is deployed. DSH and Command Code acceptance is owner-run in those
  agents; a shared server without per-call metadata shares interpreter state.
- Stop/reset preserves readable partial output even when cleanup accounting fails
  (`capture_9` fixed).
- No callbacks/events, broker, or agent-to-agent messaging in this release.
- Worker stdio is UTF-8 (`PYTHONIOENCODING`), so `print()` of any Unicode text is
  captured intact; a child writing raw bytes in another code page is replaced.
- Local trust only: cells can read/write the user's files and network. Do not
  run untrusted code or expose the server to untrusted users.
- Running the full E2E suite requires the local test profile's `atlawire` and
  `matplotlib`. They are test-only and deliberately not runtime dependencies; a
  clean venv without them fails only those two E2E scripts.

## Troubleshooting

- `MissingSession`: the call's session metadata is present but invalid.
  An absent key uses the fallback. An invalid `PYTHON_REPL_MCP_SESSION` value
  instead prevents server startup; unset it or use a nonempty string of
  at most 512 characters.
- `python-repl-mcp` not found: launch the interpreter used to install the
  package with `-P -m python_repl_mcp.server`.
- Empty/odd result after `repl_execute`: call `repl_execute` again with a simple
  expression, or `repl_reset()` for a clean interpreter. A lone string literal
  is a docstring and has no display value; use `str(value)`.
- `could not remove REPL capture directory ... (PermissionError)` after a timeout
  or crash is the deferred-cleanup path: the path is retried once by the next
  `repl_stop()` or normal shutdown, then logged and dropped. It is not a worker
  or slot leak.
- Many `python_repl_mcp.server` processes: each standalone MCP connection owns
  one server. Use the pooled entry (`pool: true`, identical config and
  `cwd`) and explicit Connect to share one dispatcher; restart OpenCode after
  changing entries to release old servers. Idle servers do not start workers.
- Server diagnostics go to stderr; stdout is reserved for MCP JSON-RPC.

## Compatibility and rollback

Use the verification receipt next to the wheel for the exact source
revision, SHA-256 and tested host versions. The OpenCode configuration
sets `"protocol": "2026-07-28"`. For isolated rollback, reinstall the
previous published `v0.1.4` wheel into the disposable venv.

## Repository policy (GitHub)

The default branch is covered by the ruleset `main: review and CI required`
(id `28439081`): no deletion, no force push, a pull request with one approval
and resolved review threads, and the `Windows tests` status check.

The repository-admin role bypasses the ruleset. GitHub rejects approving your
own pull request, and this repository has a single maintainer, so without the
bypass `main` could not be merged at all. Direct pushes by the owner keep
working; outside contributors go through a reviewed pull request.

- Dependabot (`.github/dependabot.yml`) keeps the pinned actions and the Python
  dependencies current; minor and patch Python updates arrive as one grouped PR.
- CodeQL (`.github/workflows/codeql.yml`) analyses Python on every push, on pull
  requests and weekly; findings appear in the repository Security tab.
- `SECURITY.md` routes reports through GitHub private vulnerability reporting.

Every action in every workflow is pinned to a full commit SHA. Update a pin by
accepting the matching Dependabot pull request instead of editing the SHA by hand.

### SonarQube Cloud

Project `magicprinc_python-mcp` in organization `magicprinc`, free plan for open source.
It uses **automatic analysis**: no workflow step, no token, no secret. Every push to
`main` and every pull request is analysed by Sonar's own infrastructure.

`.sonarcloud.properties` scopes the analysis (`sonar.sources=src`, `sonar.tests=tests`) so
test helpers are not counted as production code. Automatic analysis cannot report coverage;
that needs CI-based analysis with a `SONAR_TOKEN`, which is a deliberate trade-off, not an
omission.

Standing findings and why they are not defects:

- `launcher.py` "command injection via command-line argument": `argv` comes from the parent
  server that spawned the isolated launcher, never from a request; the child argv is fixed.
- `opencode.py` "HTTP is insecure": the endpoint is constrained by regex to a loopback
  address with a validated port.
- `service.py` "re-raise `CancelledError`": `close()` deliberately keeps waiting on the
  shielded shutdown owner and re-raises once the native exits are confirmed.
- `pyproject.toml` "no lock file": dependencies are resolved from `pyproject.toml` by
  design; `mcp` is pinned exactly and `pydantic` is range-bounded.

## Releasing

A release is one tag push. `.github/workflows/release.yml` runs on `v*` tags and:

1. refuses a tag that disagrees with `project.version` in `pyproject.toml`;
2. builds the sdist and the wheel with `uv build`;
3. publishes both to PyPI through OpenID Connect trusted publishing — there is no
   `PYPI_TOKEN` secret anywhere;
4. creates the GitHub release and attaches the same two files, which is also the
   install path for people who do not want to use an index.

The PyPI trusted publisher is registered once, with exactly these values:

| Field | Value |
|-------|-------|
| PyPI project name | `python-repl-mcp` |
| Owner | `magicprinc` |
| Repository | `python-mcp` |
| Workflow name | `release.yml` |
| Environment | `pypi` |

Tag only a commit whose `Windows tests` run on `main` is green: the release workflow
does not repeat the test suite.

```powershell
git tag v0.2.6
git push origin v0.2.6
```

The package is published as `python-repl-mcp`:

```powershell
uv pip install --python C:\Z\py\.venv\Scripts\python.exe python-repl-mcp
```

`v0.2.6` was published from tag `v0.2.6` by the `Release` workflow. Installing from a
GitHub release asset works too:
`https://github.com/magicprinc/python-mcp/releases/download/v0.2.6/python_repl_mcp-0.2.6-py3-none-any.whl`.
