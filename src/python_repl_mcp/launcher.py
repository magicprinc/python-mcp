"""Gated bootstrap that starts the real worker.

The launcher runs isolated (``-I -S -u``) so no user site hook can disturb it.
It waits for exactly one start byte, passes its own stdin/stdout to the worker
and then waits on the worker's process handle.  Waiting on the handle, never on
pipe EOF, is what makes the server's ``process_exited()`` mean "the worker is
gone" even when a descendant still holds an inherited pipe.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        return 2
    package_root, worker_python = argv[1], argv[2]
    gate = os.read(0, 1)
    if gate != b"\x01":
        return 2

    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = package_root if not existing else os.pathsep.join([package_root, existing])
    # The server decodes captured output as UTF-8; keep the worker and its
    # Python children on the same encoding instead of the console code page.
    environment["PYTHONIOENCODING"] = "utf-8"
    process = subprocess.Popen(  # nosec B603
        [worker_python, "-P", "-u", "-m", "python_repl_mcp.worker"],
        stdin=0,
        stdout=1,
        stderr=subprocess.DEVNULL,
        env=environment,
        close_fds=True,
    )
    return process.wait()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
