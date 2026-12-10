"""Centralized logging setup for Harbor Clerk services.

When running inside the macOS native app (native_config_file is set),
adds a RotatingFileHandler writing to the logs/ directory alongside
the config file. In Docker / dev mode, logs only go to stdout.
"""

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

# C0 and C1 controls (ESC included, so no ANSI sequences) and the Unicode line and
# paragraph separators, which `str.splitlines` and some log viewers treat as breaks.
_LOG_UNSAFE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _escape_control(match: re.Match[str]) -> str:
    code = ord(match.group())
    if code == 0x09:
        return "\\t"
    return f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}"


def log_safe(value: object) -> str:
    """``value`` as text that stays on one log line: a ``repr``-style escape of every control character.

    For any value a request or a user supplies (a path parameter, a body field, a
    file or tool name) interpolated into a log message: a CR or LF in it would
    otherwise start what reads as a new, forged log record (CWE-117). Backslash
    is escaped first, so an escaped newline and a literal ``\\n`` stay distinct.
    Printable text, non-ASCII letters included, is unchanged.
    """
    text = value if isinstance(value, str) else str(value)
    # The line breaks are replaced with `str.replace` explicitly, ahead of the general pass: CodeQL's
    # py/log-injection query recognises exactly this form as a sanitiser.
    text = text.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")
    return _LOG_UNSAFE_RE.sub(_escape_control, text)


def setup_logging(service_name: str, level: str = "INFO") -> None:
    """Configure root logger with console + optional file handler.

    Args:
        service_name: Used for the log filename (e.g. "api", "worker-io").
        level: Log level string (e.g. "INFO", "DEBUG").
    """
    log_level = getattr(logging, level.upper(), logging.INFO)
    fmt = "%(asctime)s %(levelname)s %(name)s %(message)s"
    formatter = logging.Formatter(fmt)

    root = logging.getLogger()
    root.setLevel(log_level)

    # File handler (only when running as macOS native app)
    config_file = os.environ.get("NATIVE_CONFIG_FILE", "")
    file_handler_installed = False
    if config_file:
        logs_dir = Path(config_file).parent / "logs"
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                logs_dir / f"{service_name}.log",
                maxBytes=5 * 1024 * 1024,  # 5 MB
                backupCount=3,
            )
            file_handler.setFormatter(formatter)
            root.addHandler(file_handler)
            file_handler_installed = True
        except OSError:
            logging.warning("Could not create log file in %s", logs_dir)

    # Console handler — skipped in native app mode because the Swift-side pipe
    # has a finite buffer (64KB) and Python's blocking stdio write() will
    # deadlock the event loop if the Swift reader falls behind. The file
    # handler above captures everything we need.
    if not file_handler_installed:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        root.addHandler(console)
