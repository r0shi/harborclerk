"""An idle worker exits promptly on SIGTERM and SIGINT (#887).

The idle worker blocks in ``_wait_for_notify``'s ``select``. PEP 475 retries a
select interrupted by a signal whose handler returns, so a handler that only set
the stop flag left the worker asleep until the poll timeout (30 s), past the 10 s
SIGKILL both supervisors apply; a signal the kernel delivered to another thread
did not interrupt the select at all. main() now makes a pipe in the select set
the process's ``signal.set_wakeup_fd``, which CPython's C handler writes to on
whichever thread takes the signal.

The process tests run the real ``main()`` with only its database touchpoints
stubbed: the listen connection is one end of a socketpair that never becomes
readable, so nothing but the signal can end the wait. The in-process tests drive
``_wait_for_notify`` itself. Every wait here is bounded.
"""

import os
import select
import signal
import socket
import sys
import textwrap
import time
import types

import pytest

from harbor_clerk.worker import entry
from tests import process_signals

# Well under the supervisors' 10 s kill; the poll timeout the bug waited out is 30 s.
EXIT_BUDGET_SECONDS = 5.0
READY_TIMEOUT_SECONDS = 60.0
READY_MARKER = "hc-test-worker-idle"

_WORKER = textwrap.dedent(
    """
    import os
    import signal
    import socket
    import sys
    import threading
    from unittest.mock import MagicMock, patch

    from harbor_clerk.worker import entry

    if os.environ["HC_TEST_DELIVERY"] == "other-thread":
        # The shape of a native thread an ML library left running: the only thread
        # that accepts the signal is not the one blocked in select().
        threading.Thread(target=threading.Event().wait, daemon=True).start()
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})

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
            print("MARKER", flush=True)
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
).replace("MARKER", READY_MARKER)


@pytest.mark.parametrize("delivery", ["main-thread", "other-thread"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_idle_worker_exits_promptly_on_signal(signum, delivery, tmp_path):
    script = tmp_path / "idle_worker.py"
    script.write_text(_WORKER)
    stderr_path = tmp_path / "stderr.log"
    proc = process_signals.start(script, {"HC_TEST_DELIVERY": delivery}, stderr_path)
    try:
        ready, _ = process_signals.await_marker(proc, READY_MARKER, time.monotonic() + READY_TIMEOUT_SECONDS)
        if not ready:
            proc.kill()
            proc.communicate(timeout=10)
            pytest.fail(f"worker never reached the idle wait; stderr: {stderr_path.read_text()[-2000:]}")
        time.sleep(0.5)  # let it settle into select() itself
        elapsed, out = process_signals.signal_and_wait(proc, signum, EXIT_BUDGET_SECONDS)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)

    err = stderr_path.read_text()[-2000:]
    assert elapsed is not None, f"idle worker still running {EXIT_BUDGET_SECONDS} s after {signum.name} ({delivery})"
    assert proc.returncode == 0, err
    assert b"exited" in out, err


# --- in process ---------------------------------------------------------------


class _Conn:
    """The parts of a psycopg2 connection _wait_for_notify uses, over a socketpair."""

    def __init__(self):
        self.sock, self.peer = socket.socketpair()
        self.notifies: list[str] = []
        self.polls = 0

    def fileno(self) -> int:
        return self.sock.fileno()

    def poll(self) -> None:
        self.polls += 1
        self.sock.setblocking(False)
        try:
            while self.sock.recv(512):
                self.notifies.append("job_enqueued_io")
        except BlockingIOError:
            pass

    def close(self) -> None:
        self.sock.close()
        self.peer.close()


@pytest.fixture
def conn():
    c = _Conn()
    yield c
    c.close()


@pytest.fixture
def wakeup(monkeypatch):
    """The worker's wake-up pipe installed as main() installs it, with its SIGTERM handler."""
    monkeypatch.setattr(entry, "_shutdown", False)
    previous = entry._install_wakeup_fd()
    signal.signal(signal.SIGTERM, entry._handle_signal)  # restored by the conftest fixture
    yield
    entry._uninstall_wakeup_fd(previous)


def _pipe_is_empty() -> bool:
    try:
        os.read(entry._wakeup_r, 1)
    except BlockingIOError:
        return True
    return False


def _select_raising_first(monkeypatch, signum) -> list[int]:
    """Make the wait's first select() raise ``signum`` just before it blocks.

    The handler runs at once and the C handler writes the wakeup fd, so this is a
    signal landing after the loop's _shutdown check and before the select.
    """
    calls: list[int] = []

    def _select(r, w, x, timeout):
        calls.append(1)
        if len(calls) == 1:
            signal.raise_signal(signum)
        return select.select(r, w, x, timeout)

    monkeypatch.setattr(entry, "select_mod", types.SimpleNamespace(select=_select))
    return calls


def test_signal_between_check_and_select_wakes_the_wait(wakeup, conn, monkeypatch):
    _select_raising_first(monkeypatch, signal.SIGTERM)
    started = time.monotonic()
    entry._wait_for_notify(conn, timeout=10)  # the select timeout bounds the test
    assert time.monotonic() - started < 2
    assert entry._shutdown is True
    assert _pipe_is_empty()
    assert conn.polls == 0


def test_a_wake_that_is_not_a_shutdown_keeps_waiting(wakeup, conn, monkeypatch):
    """SIGALRM (the stage alarm) also writes the wakeup fd: drained, and the wait goes on."""
    previous = signal.signal(signal.SIGALRM, lambda *_: None)
    try:
        calls = _select_raising_first(monkeypatch, signal.SIGALRM)
        started = time.monotonic()
        entry._wait_for_notify(conn, timeout=1.0)
        elapsed = time.monotonic() - started
    finally:
        signal.signal(signal.SIGALRM, previous)
    assert 0.9 <= elapsed < 3, elapsed
    assert len(calls) == 2  # woken once, then waited out the rest
    assert entry._shutdown is False
    assert _pipe_is_empty()
    assert conn.polls == 0


def test_a_notify_ends_the_wait(wakeup, conn):
    conn.peer.send(b"n")
    started = time.monotonic()
    entry._wait_for_notify(conn, timeout=10)
    assert time.monotonic() - started < 2
    assert conn.polls == 1


def test_drain_empties_the_pipe(wakeup):
    os.write(entry._wakeup_w, b"\0" * 2000)
    entry._drain_wakeup_pipe()
    assert _pipe_is_empty()


def test_drain_without_a_pipe_is_a_no_op(monkeypatch):
    monkeypatch.setattr(entry, "_wakeup_r", None)
    entry._drain_wakeup_pipe()


def _current_wakeup_fd() -> int:
    current = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(current)
    return current


@pytest.fixture
def sandboxed_main(monkeypatch):
    """entry.main() in-process with everything it would do to this process stubbed or rewound:
    no sentinel check, logging setup, TMPDIR rewrite, tessdata setup or native log file, and
    SHUTDOWN_GRACE_SECONDS (which main() overwrites from settings) restored afterwards."""
    from unittest.mock import MagicMock

    monkeypatch.setenv("NATIVE_CONFIG_FILE", "")
    monkeypatch.setattr(entry, "SHUTDOWN_GRACE_SECONDS", entry.SHUTDOWN_GRACE_SECONDS)
    monkeypatch.setattr(entry, "_shutdown", False)
    monkeypatch.setattr(entry, "_check_sentinel", lambda: None)
    monkeypatch.setattr(entry, "_resolve_tmpdir_symlinks", lambda: None)
    monkeypatch.setattr("harbor_clerk.log_setup.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr("harbor_clerk.lang_packs.tesseract_setup.setup_unified_tessdata_dir", lambda: None)
    monkeypatch.setattr(entry, "_get_listen_connection", MagicMock)
    monkeypatch.setattr(sys, "argv", ["harbor-clerk-worker", "--queues", "io"])
    return monkeypatch


def test_main_restores_the_wakeup_fd(sandboxed_main):
    """main() leaves no wakeup fd or pipe behind (the in-process sentinel test runs it)."""
    before = _current_wakeup_fd()
    seen: list[int | None] = []

    def _claim(stages):
        seen.append(entry._wakeup_r)
        entry._shutdown = True

    sandboxed_main.setattr(entry, "claim_next_job", _claim)
    entry.main()

    assert seen and seen[0] is not None  # the pipe was open while the loop ran
    assert entry._wakeup_r is None and entry._wakeup_w is None
    assert _current_wakeup_fd() == before


def test_main_restores_the_wakeup_fd_when_it_raises(sandboxed_main):
    """The outer finally runs on an error path too: the listen connection refused (database down).
    Asserted here, before the conftest fixture rewinds the fd and could hide a leak."""
    before = _current_wakeup_fd()

    def _refuse():
        assert entry._wakeup_r is not None  # installed before the failure
        raise ConnectionError("database down")

    sandboxed_main.setattr(entry, "_get_listen_connection", _refuse)
    with pytest.raises(ConnectionError):
        entry.main()

    assert entry._wakeup_r is None and entry._wakeup_w is None
    assert _current_wakeup_fd() == before
