# Security Policy

## Supported versions

Only the most recent published release receives fixes. This repository ships a desktop
tool, so there is no long-term support branch.

## Reporting a vulnerability

Report vulnerabilities privately through GitHub Security Advisories:

<https://github.com/magicprinc/python-mcp/security/advisories/new>

Please do not open a public issue for a vulnerability. If GitHub's advisory form is
unavailable to you, open a public issue that contains no details and asks for a private
channel.

Useful reports include: the affected release, the operating system, the exact tool calls
or cells involved, and the observable impact. Avoid attaching real credentials or private
file contents.

## What counts as a vulnerability

- Code execution outside the REPL cell that a caller submitted, or escaping the worker
  process tree on shutdown, timeout, or crash.
- Exposing host credentials, environment variables, or files that the server does not
  explicitly return.
- Path handling that reads or writes outside the requested path.
- Privilege escalation through the MCP transport, the OpenCode service lookup, or the
  server's own error messages.

Limitations that are documented behaviour, such as executed cells having the launching
interpreter's permissions, are not vulnerabilities.

## Disclosure process

- We acknowledge a report within 7 days.
- We aim to publish a fix, or an explanation of why the report does not qualify, within
  90 days.
- We coordinate disclosure with the reporter and credit them in the advisory unless they
  prefer otherwise. We publish the advisory at the same time as the fixed release.
