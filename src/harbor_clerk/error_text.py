"""One way to render an exception for a human.

Three formats had grown up independently:

    f"error: {e}"                  api/routes/system.py, mcp_server.py
    f"{type(e).__name__}: {e}"     worker/entry.py, lang_packs/manager.py
    str(e)                         the /system/stats blocks

All three lose information on exactly the exceptions that matter most.
`httpx.ReadTimeout('')`, `httpx.ConnectTimeout('')` and a bare `TimeoutError()`
all carry an empty message, so the first renders the literal `"error: "`, the
second renders `"ReadTimeout: "` with a dangling colon, and the third renders
nothing at all.

That is not hypothetical. The Mac mini reported
`{"checks":{"embedder":"error: "}}` while its embedder was timing out, and the
Status page rendered "Search services need attention — embedder: error:". A
timeout is precisely the failure worth naming, and the blank string is part of
why an investigation went looking for a crash that had not happened.

The worker path matters more than the health path: `worker/entry.py` writes its
rendering into `ingestion_jobs.error` and `documents.error`, which is what a
user sees as the reason a document failed.

The health, stats, migration and model-download responses do not carry that
rendering: they carry `public_error`, a stable code (which still names a
timeout) and a reference to the log line holding the detail.
"""

from __future__ import annotations

import errno
import logging
import re
import socket
import uuid

import httpx

# Bound on the embedder detail `query_embed_health` records for /api/system/health,
# which has no auth dependency. That detail is a type name and an HTTP status, never
# exception text: a response carries `public_error`, below, for an exception.
HEALTH_DETAIL_LIMIT = 200


def error_code(exc: BaseException) -> str:
    """A stable code for the kind of failure ``exc`` is, from a fixed vocabulary, never its text.

    ``timeout`` and ``unreachable`` keep what the health surfaces exist to say (a
    timed-out embedder once read as a bare ``"error: "``, see the module docstring);
    everything else is ``failed``.
    """
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, (ConnectionError, httpx.NetworkError)) or _connection_failed(exc):
        return "unreachable"
    return "failed"


# The errnos of a connection that could not be made or was lost. A file error (ENOENT, EACCES, ENOSPC...) is
# not among them: an OSError from the disk is a failure, not an unreachable service.
_CONNECTION_ERRNOS = frozenset(
    {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.EHOSTDOWN,
        errno.ENETDOWN,
        errno.EADDRNOTAVAIL,
        errno.ETIMEDOUT,
    }
)
_ERRNO_IN_TEXT = re.compile(r"\[Errno (\d+)\]")


def _connection_failed(exc: BaseException) -> bool:
    """Whether ``exc``, or the exception it wraps, is an ``OSError`` from failing to reach a host.

    asyncpg (and SQLAlchemy above it, which passes it on) raises a plain ``OSError`` with no errno when
    every address of a name fails: asyncio's ``Multiple exceptions: [Errno 61] Connect call failed ('::1',
    ...), [Errno 61] ...`` for ``localhost``. That counts when every errno it lists is a connection errno.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):  # the name did not resolve
            return True
        if isinstance(current, OSError):
            if current.errno in _CONNECTION_ERRNOS:
                return True
            if current.errno is None and str(current).startswith("Multiple exceptions: "):
                listed = [int(code) for code in _ERRNO_IN_TEXT.findall(str(current))]
                if listed and all(code in _CONNECTION_ERRNOS for code in listed):
                    return True
        current = getattr(current, "orig", None) or current.__cause__ or current.__context__
    return False


def error_ref() -> str:
    """A fresh reference that ties a response's generic error to the log line with its detail."""
    return uuid.uuid4().hex[:8]


def public_error(
    exc: BaseException, *, what: str, log: logging.Logger, traceback: bool = False, code: str | None = None
) -> str:
    """The text an HTTP or MCP response may carry for ``exc``: ``"<code> (ref <id>)"``.

    Exception text is for the server log, not a response (CWE-209): a SQLAlchemy
    error carries the statement and the connection detail, an OSError a path, and
    a subprocess its traceback, and an admin-only route is still reachable from
    the network. The full ``describe_error`` goes to ``log`` under a fresh
    reference that the response quotes, so an operator can find it; with the
    traceback too when ``traceback`` (not for a check that runs on every poll).
    ``code`` replaces ``error_code(exc)`` for a caller with a finer fixed vocabulary of its own.
    """
    ref = error_ref()
    log.error("%s failed [ref %s]: %s", what, ref, describe_error(exc), exc_info=exc if traceback else None)
    return f"{code or error_code(exc)} (ref {ref})"


class ToolInputError(ValueError):
    """A refusal of the caller's input, written for the caller: its message is the point and may be shown.

    Raised where a tool or search function validates what it was asked (an unknown ``sort_by``, a malformed
    ``metadata_filter`` key, a date that does not parse). The chat tools (``llm/tools.py::execute_tool``), the MCP
    server (``mcp_server.ScopedFastMCP._run_tool``) and the REST search routes return its message, so a model or
    an agent can correct its call. Any other ``ValueError`` is not authored and goes through ``public_error``. That
    is defence in depth: asyncpg's own ``DataError`` subclasses ``ValueError`` and quotes query arguments, but
    SQLAlchemy wraps it in a ``DBAPIError`` (not a ``ValueError``) before it reaches these handlers, so the
    narrowing guards against a ``ValueError`` raised by code or a library below a tool, whose text was never
    written for the caller. A ``ValueError``, so a caller that catches that still does.
    """


def message_or_type(exc: BaseException) -> str:
    """The exception's own message, falling back to its type when empty.

    For exceptions whose message was *written for the reader* — a validation
    error, an `AuthError` built as `AuthError(detail or "IMAP LOGIN failed")` —
    the message is the point and the class name is noise. An operator reading
    "AuthError: AUTHENTICATIONFAILED Invalid credentials" in the account banner
    is worse served than by the message alone.

    Use `describe_error` for anything unexpected, where the type *is* the
    information. Use this where the message is authored and never empty, and the
    fallback is only a guard against a future caller raising a bare instance.
    """
    return str(exc).strip() or type(exc).__name__


def describe_error(exc: BaseException, *, max_detail: int | None = None) -> str:
    """Render `exc` as ``"TypeName: message"``, or ``"TypeName"`` when empty.

    Never returns a string ending in a dangling colon, which is the whole point
    — a reader must always learn at least what kind of failure occurred.

    `max_detail` truncates the message (not the type name) for callers that
    expose the result to an unauthenticated reader.
    """
    name = type(exc).__name__
    detail = str(exc).strip()
    if not detail:
        return name
    if max_detail is not None and len(detail) > max_detail:
        detail = detail[:max_detail].rstrip() + "…"
    return f"{name}: {detail}"
