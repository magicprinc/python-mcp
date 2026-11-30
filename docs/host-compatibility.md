# Test python-repl-mcp in DSH and Command Code

Test the actual installed host on Windows. Use two disposable chats and an isolated host profile; direct `HOME`, `USERPROFILE`, `APPDATA` and `LOCALAPPDATA` to test-owned directories before running registration commands. Back up any existing configuration before editing it. Leave live profiles, workspaces, credentials and application databases untouched. Use the host's normal authentication if required, and do not open a browser automatically.

## Use the same candidate

- Source: the local `0.1.7` working tree (a clean commit is recorded in the task receipt).
- Wheel: `D:\REPO\github\python-mcp\target\0.1.7\python_repl_mcp-0.1.7-py3-none-any.whl`.
- SHA-256: `6acd253eac4f56d4bec941cb2c3c1f09814283d07294a7447fd4c7557391e8da`.

Verify the wheel's hash before running. This candidate supersedes `0.1.6` and is already installed in a disposable environment on this machine:

```text
C:\TMP\opencode\python-repl-mcp-host-probesudit_117\.venv\Scripts\python.exe
```

If necessary, create a fresh venv with `uv venv --python C:\Z\python\python.exe <test-venv>` and install this exact wheel using `uv pip install --python <test-venv>\Scripts\python.exe <wheel>`; do not reinstall into a shared venv. Use `-P -m python_repl_mcp.server`, set `PYTHONNOUSERSITE=1`, and run cells in a new scratch directory via `PYTHON_REPL_MCP_WORKDIR`.

## Connect natively

### DSH

Use an invocation-local `--patch` in an isolated `DSH_HOME`. Replace the example scratch path with yours:

```yaml
- insert:
    - id: python-repl
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: python-repl
        transport: stdio
        command: 'C:/TMP/opencode/python-repl-mcp-host-probes/audit_117/.venv/Scripts/python.exe'
        args: ['-P', '-m', 'python_repl_mcp.server']
        env:
          PYTHONNOUSERSITE: '1'
          PYTHON_REPL_MCP_WORKDIR: 'C:/TMP/opencode/dsh-repl-compat'
        cwd: 'C:/TMP/opencode/dsh-repl-compat'
```

Start an approved isolated DSH profile that supports continuing the same chat. If testing the web profile on DSH `0.2.2-rc.5`, use `dsh web --patch <file> --no-open --port 0` in this order; omit the web launch if it is not needed. An unauthenticated `headless` probe stopped at `MISSING_CREDENTIAL` before mounting MCP; that is a blocked result, not a compatibility verdict. Signing in inside a disposable `DSH_HOME` is required before this step can run. On this wheel, OpenCode 2.4.3 passed the full pooled probe and Command Code 1.93.5 passed a native single-session run (persistence, `.py` with shared state, exception retention, reset and stop). Concurrent two-chat isolation in Command Code and every DSH receipt remain pending; an unauthenticated disposable DSH profile is still a blocked result, not a compatibility verdict.

### Command Code

Command Code `1.93.5` already passed natively on this wheel with a disposable local entry and the signed-in profile; do not reinstall into a live config. To repeat it, create an empty scratch directory and run from there:

```text
command-code mcp add python-repl-017 -t stdio -s local -e PYTHONNOUSERSITE=1 -- C:/TMP/opencode/python-repl-mcp-host-probes/audit_117/.venv/Scripts/python.exe -P -m python_repl_mcp.server
command-code -p --no-session --skip-onboarding --trust --tools-all --max-turns 8 --output-format json "Use python-repl-017 repl_execute with code 'seed = 41', then 'seed + 1'"
```

Use a fresh `-p --no-session` run for the second chat; it starts its own MCP process, which isolates state. A local-scope entry belongs to that scratch directory only.

### Chat routing

Confirm whether the host sends `_meta["ai.opencode/sessionID"]` and whether A and B share a single MCP connection. If metadata is absent, require one long-lived MCP server process per chat. Setting one fixed `PYTHON_REPL_MCP_SESSION` on a process shared by both chats does not isolate them. Do not supply a `session` tool argument or simulate the host with a standalone SDK client.

## Acceptance cases

Run the tools through the native agent. Take the first two A calls in **separate turns** of the same chat. If it is difficult to inspect tool calls directly, record their sanitized structured results.

| Step | Call and expected result |
|---|---|
| Connect | See all four tools: `repl_execute`, `repl_run_file`, `repl_reset`, `repl_stop`. |
| A: set state | Run `seed = 41` and `def bump(x): return x + 1`; record `sys.version_info[:3]`, `python_repl_mcp.__file__`, and `os.getpid()` from inside the REPL. |
| A: reuse | Run `bump(seed)` in a new turn: `42`, same worker PID. |
| B: isolate | `"seed" in globals()` is `False`; set `marker = 'B'` and record the worker PID in B. |
| A: file | In the scratch directory create `compat.py` with `seed = bump(seed)` and `print(seed)` on separate lines; `repl_run_file` prints `42` and later A reads `seed == 42`. |
| A: error | `1 / 0` returns `ExecutionError` / `ZeroDivisionError`; `seed` still equals `42`. |
| A: prompt | `import getpass; getpass.getpass("Probe: ", echo_char="*")` returns `InputRequired` with the prompt and no instruction to put a secret in chat, code or tool arguments. |
| A: lifecycle | `repl_reset`, then `"seed" in globals()` is `False`; `repl_stop`, then A can start a fresh worker on its next explicit call. |
| A: timeout/crash | A cell sleeping for 60 seconds with `timeout_seconds: 0.5` returns `Timeout`; a later cell running `import os; os._exit(17)` reports worker death and A can execute again. |
| B: stability | `marker` is still `'B'` and B's worker PID is unchanged after A's lifecycle calls. |

Report: host/version, candidate SHA-256, interpreter/import path, whether the handshake succeeded, A/B session and process topology, outcome of each step, and the exact sanitized error for any blocked step. A registered entry, an SDK-only result or an authentication error is not a native-host pass. Notification delivery is outside this candidate's compatibility check.
