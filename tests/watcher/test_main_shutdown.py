"""The watcher exits promptly on SIGTERM and SIGINT, whichever thread takes the signal (#887).

Its handler (daemon.stop(), then exit) runs only on the main thread, once that
thread is back in Python. The main thread used to sleep in time.sleep(60): a
signal the kernel handed to an observer or mail thread was seen up to 60 s
later, past both supervisors' 10 s kill. It now waits on a pipe that is the
process's wakeup fd, which CPython's C handler writes on any thread.

The process tests run the real ``main()`` with the daemon and the database
engine stubbed. Every wait here is bounded.
"""

import signal
import sys
import textwrap
import time

import pytest

from tests import process_signals

EXIT_BUDGET_SECONDS = 5.0
READY_TIMEOUT_SECONDS = 60.0
READY_MARKER = "hc-test-watcher-started"

_WATCHER = textwrap.dedent(
    """
    import os
    import signal
    import threading
    from unittest.mock import MagicMock, patch

    from harbor_clerk.watcher import main as watcher_main

    if os.environ["HC_TEST_DELIVERY"] == "other-thread":
        # The shape of an observer or mail thread: the only thread that accepts
        # the signal is not the one waiting in main().
        threading.Thread(target=threading.Event().wait, daemon=True).start()
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})


    class FakeDaemon:
        def __init__(self, factory):
            pass

        def start(self):
            print("MARKER", flush=True)

        def stop(self):
            print("stopped", flush=True)


    with (
        patch.object(watcher_main, "setup_logging"),
        patch.object(watcher_main, "get_sync_engine", return_value=MagicMock()),
        patch.object(watcher_main, "WatcherDaemon", FakeDaemon),
    ):
        watcher_main.main()
    """
).replace("MARKER", READY_MARKER)


@pytest.mark.parametrize("delivery", ["main-thread", "other-thread"])
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT], ids=["SIGTERM", "SIGINT"])
def test_watcher_exits_promptly_on_signal(signum, delivery, tmp_path):
    script = tmp_path / "watcher.py"
    script.write_text(_WATCHER)
    stderr_path = tmp_path / "stderr.log"
    proc = process_signals.start(script, {"HC_TEST_DELIVERY": delivery}, stderr_path)
    try:
        ready, _ = process_signals.await_marker(proc, READY_MARKER, time.monotonic() + READY_TIMEOUT_SECONDS)
        if not ready:
            proc.kill()
            proc.communicate(timeout=10)
            pytest.fail(f"watcher never started; stderr: {stderr_path.read_text()[-2000:]}")
        time.sleep(0.5)  # let it settle into its wait
        elapsed, out = process_signals.signal_and_wait(proc, signum, EXIT_BUDGET_SECONDS)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)

    err = stderr_path.read_text()[-2000:]
    assert elapsed is not None, f"watcher still running {EXIT_BUDGET_SECONDS} s after {signum.name} ({delivery})"
    assert proc.returncode == 0, err
    assert b"stopped" in out, err  # the handler ran daemon.stop()


def _current_wakeup_fd() -> int:
    current = signal.set_wakeup_fd(-1)
    signal.set_wakeup_fd(current)
    return current


def test_main_restores_the_wakeup_fd_when_it_raises(monkeypatch):
    """main()'s finally puts the previous wakeup fd back on an error path (asserted here,
    before the conftest fixture rewinds the fd and could hide a leak)."""
    from unittest.mock import MagicMock

    from harbor_clerk.watcher import main as watcher_main

    installed: list[int] = []

    class FailingDaemon:
        def __init__(self, factory):
            pass

        def start(self):
            installed.append(_current_wakeup_fd())
            raise RuntimeError("start failed")

    before = _current_wakeup_fd()
    monkeypatch.setenv("NATIVE_CONFIG_FILE", "")
    monkeypatch.setattr(watcher_main, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(watcher_main, "get_sync_engine", MagicMock)
    monkeypatch.setattr(watcher_main, "WatcherDaemon", FailingDaemon)
    monkeypatch.setattr(sys, "argv", ["harbor-clerk-watcher"])
    with pytest.raises(RuntimeError, match="start failed"):
        watcher_main.main()

    assert installed and installed[0] not in (-1, before)  # its own pipe was the wakeup fd
    assert _current_wakeup_fd() == before
