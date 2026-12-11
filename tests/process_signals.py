"""Helpers for tests that start a service process and signal it (#887)."""

import os
import select
import subprocess
import sys
import time


def await_marker(proc: subprocess.Popen, marker: str, deadline: float) -> tuple[bool, bytes]:
    """Read the child's stdout until a line equal to ``marker``, EOF or ``deadline``.

    Reads the raw fd with os.read into its own buffer, never a buffered readline:
    select() on the fd cannot see lines a file object has already buffered, so a
    line printed just before the marker could otherwise hide it. Returns whether
    the marker arrived and everything read so far.
    """
    fd = proc.stdout.fileno()
    seen = b""
    want = marker.encode()
    while (remaining := deadline - time.monotonic()) > 0:
        ready, _, _ = select.select([fd], [], [], min(remaining, 0.5))
        if not ready:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            return False, seen  # EOF: the child exited
        seen += chunk
        if want in (line.strip() for line in seen.split(b"\n")):
            return True, seen
    return False, seen


def start(script, env_extra: dict[str, str], stderr_path) -> subprocess.Popen:
    """Run ``script`` with unbuffered binary stdout and stderr in a file (heavy logging cannot block it)."""
    with open(stderr_path, "wb") as stderr_file:
        return subprocess.Popen(
            [sys.executable, str(script)],
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            bufsize=0,
            env={**os.environ, "NATIVE_CONFIG_FILE": "", **env_extra},
        )


def signal_and_wait(proc: subprocess.Popen, signum, budget: float) -> tuple[float | None, bytes]:
    """Send ``signum``; return (seconds to exit, or None past ``budget``) and the rest of stdout.

    The child is killed (bounded) when it outlives the budget.
    """
    sent = time.monotonic()
    proc.send_signal(signum)
    try:
        out, _ = proc.communicate(timeout=budget)
        return time.monotonic() - sent, out or b""
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=10)
        return None, out or b""
