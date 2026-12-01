# Test python-repl-mcp 0.3.0 in DSH and Command Code

Test the actual installed host on Windows. Use two disposable chats and an isolated host profile; direct `HOME`, `USERPROFILE`, `APPDATA` and `LOCALAPPDATA` to test-owned directories before running registration commands. Back up any existing configuration before editing it. Leave live profiles, workspaces, credentials and application databases untouched. Use the host's normal authentication if required, and do not open a browser automatically.

## Use the same candidate

- Wheel: the local `python_repl_mcp-0.3.0-py3-none-any.whl` identified by the candidate SHA-256 from the handoff.
- Interpreter: `<candidate-venv>\Scripts\python.exe`, with that exact wheel installed. Verify its digest before installing and run the host outside the source checkout.
- Do not use an editable install or a published `0.2.6` artifact; neither qualifies the 0.3.0 wheel.
- Historical 0.2.6-era handoff and acceptance notes are in `HANDOFF.md` and `HANDOFF-test-report.md`; they are not evidence for this candidate.

If needed, create the disposable venv with `uv venv --python C:\Z\python\python.exe <candidate-venv>` and install the candidate with `uv pip install --python <candidate-venv>\Scripts\python.exe <candidate-wheel>`. Use `-I -m python_repl_mcp.server` and open sessions in a fresh scratch directory.

## Connect natively

### DSH

Use an invocation-local `--patch` in an isolated `DSH_HOME`. Replace the example placeholders with yours; DSH needs **no metadata field**: the session UID is an ordinary tool argument carried by the chat.

```yaml
- insert:
    - id: python-repl
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: python-repl
        transport: stdio
        command: '<candidate-venv>/Scripts/python.exe'
        args: ['-I', '-m', 'python_repl_mcp.server']
        env:
          PYTHONNOUSERSITE: '1'
        cwd: '<scratch>/dsh-repl-compat'
```

Start an approved isolated DSH profile that supports continuing the same chat. If testing the web profile, use `dsh web --patch <file> --no-open --port 0` in this order; omit the web launch if it is not needed. An unauthenticated `headless` probe stops at `MISSING_CREDENTIAL` before mounting MCP; that is a blocked result, not a compatibility verdict. Signing in inside a disposable `DSH_HOME` is required before this step can run. DSH is owner-run in this candidate and **unverified until the owner runs it**.

Run both chats against **one long-lived dispatcher process** (one stdio MCP entry), not one process per chat. Each chat calls `repl_open_session` with the **same absolute scratch directory**; the server must return two different UIDs and start two workers with different PIDs. Keep each UID in its own chat context and never paste the value into the transcript or a report.

### Command Code

Command Code `1.93.5` has a candidate local-scope setup; native acceptance of this 0.3.0 candidate is still owner-deferred. A historical 2026-11-30 attempt exposed a live `python-repl` entry that ran an old `python_repl_mcp 0.1.4`, so it was rejected and is not a pass. If retested, register the candidate interpreter in a scratch directory and run the same explicit flow:

```text
command-code mcp add python-repl-030 -t stdio -s local -e PYTHONNOUSERSITE=1 -- <candidate-venv>\Scripts\python.exe -P -m python_repl_mcp.server
command-code -p --no-session --skip-onboarding --trust --tools-all --max-turns 10 --output-format json "Call python-repl-030 repl_open_session with workdir '<scratch>', then repl_execute with the returned session_uid and code 'seed = 41'"
```

A local-scope entry belongs to that scratch directory only. Use a fresh `-p --no-session` run for the second chat; confirm from the transcript that its tool prefix belongs to the scratch entry and that the REPL reports the candidate import path, not an older installed copy.

## Acceptance cases

Run the tools through the native agent. Take the first two A calls in **separate turns** of the same chat. Record sanitized structured results — never a real UID value; refer to "A's UID" or a local handle.

| Step | Call and expected result |
|---|---|
| Connect | See all five tools: `repl_open_session`, `repl_execute`, `repl_run_file`, `repl_reset`, `repl_stop`. |
| A: open | `repl_open_session` with the absolute scratch directory: `ok`, `workdir` equals that directory, a `kernel_id`, and a nonempty UID kept in A's context. Two consecutive opens of that same folder return **different** UIDs and different worker PIDs. |
| A: set state | With A's UID, run `seed = 41` and `def bump(x): return x + 1`; record `sys.version_info[:3]`, `python_repl_mcp.__file__`, and `os.getpid()` from inside the REPL. |
| A: reuse | In a new turn, run `bump(seed)` with the same UID: `42`, same worker PID. |
| B: isolate | Open B with the **same** absolute scratch directory: a different UID, a different worker PID. `"seed" in globals()` is `False`; set `marker = 'B'`. |
| A: file | In the scratch directory create `compat.py` with `seed = bump(seed)` and `print(seed)` on separate lines; `repl_run_file` with A's UID prints `42` and later A reads `seed == 42`. |
| A: error | `1 / 0` returns `ExecutionError` / `ZeroDivisionError`; `seed` still equals `42` and A's PID is unchanged. |
| A: prompt | `import getpass; getpass.getpass("Probe: ", echo_char="*")` returns `InputRequired` with the prompt and no instruction to put a secret in chat, code or tool arguments. |
| A: reset | `repl_reset` with A's UID keeps the UID and `workdir`, replaces the kernel: `"seed" in globals()` is `False`, the worker PID changes. |
| A: stop | `repl_stop` with A's UID returns `ok`; reusing that UID yields `InvalidSession` with `Open a session with repl_open_session first.` Opening a new session works. |
| A: timeout/crash | A cell sleeping 60 seconds with `timeout_seconds: 0.5` returns `Timeout` and retires A's UID; a later call with it is `InvalidSession`. A fresh open, then `import os; os._exit(17)`, reports worker death; that UID is also retired and a fresh open works. |
| B: stability | `marker` is still `'B'` and B's worker PID is unchanged after A's reset, stop and new opens. |
| Restart probe | Restart **only** that MCP entry/dispatcher (not the whole host). A's old UID must return `InvalidSession`; open a new session and run `1 + 1` → `2`. If the host keeps the same dispatcher alive across a chat restart, the old UID stays valid by design; record that topology rather than treating it as a failure. Do not print the UID. |

Report: host/version, wheel SHA-256 and interpreter import path, whether the handshake succeeded, A/B UID and process topology (fresh UIDs and distinct PIDs, values withheld), outcome of each step, and the exact sanitized error for any blocked step. A registered entry, an SDK-only result or an authentication error is not a native-host pass. This candidate's DSH/Command Code results are owner-run and remain unverified until executed.
