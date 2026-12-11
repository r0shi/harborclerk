"""An idle worker exits promptly on SIGTERM and SIGINT (#887).

The idle worker blocks in ``_wait_for_notify``'s ``select``. PEP 475 retries a
select interrupted by a signal whose handler returns, so a handler that only set
the stop flag left the worker asleep until the poll timeout (30 s), past the 10 s
SIGKILL both supervisors apply. The handler now writes to a self-pipe that is in
the select set.

The worker runs as a real process through ``main()``, with only its database
touchpoints stubbed: the listen connection is one end of a socketpair that
never becomes readable, so nothing but the signal can end the wait. Every wait
here is bounded.
"""

import os
import select
import signal
import subprocess
import sys
import textwrap
import time

import pytest

# Well under the supervisors' 10 s kill; the poll timeout the bug waited out is 30 s.
EXIT_BUDGET_SECONDS = 5.0
READY_TIMEOUT_SECONDS = 60.0

_WORKER = textwrap.dedent(
    """
    import socket
    import sys
    from unittest.mock import MagicMock, patch

    from harbor_clerk.worker import entry

    quiet, _peer = socket.socketpair()  # never written: select sees no NOTIFY
    conn = MagicMock()
    conn.fileno.return_value = quiet.fileno()
    conn.notifies = []
    conn.cursor.return_value.__enter__.return_value = MagicMock()

    original_wait = entry._wait_for_notify
    announced = False

    def wait_and_announce(c, timeout=30):
        global announced
        if not announced:
            announced = True
            print("idle", flush=True)
        return original_wait(c, timeout=timeout)

    with (
        patch.object(entry, "_check_sentinel"),
        patch.object(entry, "_get_listen_connection", return_value=conn),
        patch.object(entry, "claim_next_job", return_value=None),
        patch.object(entry, "_next_afm_retry_wait_seconds", return_value=30),
        patch.object(entry, "_wait_for_notify", side_effect=wait_and_announce),
        patch("harbor_clerk.lang_packs.tesseract_setup.setup_unified_tessdata_dir"),
        patch.object(sys, "argv", ["harbor-clerk-worker", "--queues", "io"]),
    ):
        entry.main()
    print("exited", flush=True)
    """
)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_idle_worker_exits_promptly_on_signal(signum, tmp_path):
    script = tmp_path / "idle_worker.py"
    script.write_text(_WORKER)
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "NATIVE_CONFIG_FILE": ""},
    )
    try:
        # Wait (bounded) for the worker to reach the idle wait.
        deadline = time.monotonic() + READY_TIMEOUT_SECONDS
        line = ""
        while time.monotonic() < deadline and proc.poll() is None:
            ready, _, _ = select.select([proc.stdout], [], [], 0.5)
            if ready:
                line = proc.stdout.readline().strip()
                break
        if line != "idle":
            proc.kill()
            _, err = proc.communicate(timeout=10)
            pytest.fail(f"worker never reached the idle wait: {line!r}, stderr: {err}")
        time.sleep(0.5)  # let it settle into select() itself

        sent = time.monotonic()
        proc.send_signal(signum)
        try:
            out, err = proc.communicate(timeout=EXIT_BUDGET_SECONDS)
        except subprocess.TimeoutExpired:
            pytest.fail(f"idle worker still running {EXIT_BUDGET_SECONDS} s after {signum.name}")
        elapsed = time.monotonic() - sent
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)

    assert proc.returncode == 0, err
    assert "exited" in out, err
    assert elapsed < EXIT_BUDGET_SECONDS
