"""No exception text in a response (CWE-209): a stable code and a reference to the log line with the detail."""

import json
import logging
import re

import httpx
import pytest

from harbor_clerk.error_text import error_code, public_error
from tests.conftest import auth_header

# Stands in for what an exception message can carry: a statement, a path, a host.
MARKER = "detail-marker-7f3a"
PUBLIC = re.compile(r"(timeout|unreachable|failed) \(ref ([0-9a-f]{8})\)")


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (TimeoutError(), "timeout"),
        (httpx.ReadTimeout(""), "timeout"),
        (httpx.ConnectTimeout(""), "timeout"),
        (httpx.ConnectError(MARKER), "unreachable"),
        (ConnectionRefusedError(MARKER), "unreachable"),
        (ValueError(MARKER), "failed"),
        (OSError(MARKER), "failed"),
    ],
)
def test_error_code_is_a_fixed_vocabulary(exc, code):
    assert error_code(exc) == code


def test_public_error_logs_the_detail_under_the_reference_it_returns(caplog):
    log = logging.getLogger("tests.public_error")
    with caplog.at_level(logging.ERROR, logger="tests.public_error"):
        text = public_error(ValueError(f"SELECT 1 FROM {MARKER}"), what="A check", log=log)
    match = PUBLIC.fullmatch(text)
    assert match and match.group(1) == "failed", text
    assert MARKER not in text
    [record] = caplog.records
    assert record.getMessage() == f"A check failed [ref {match.group(2)}]: ValueError: SELECT 1 FROM {MARKER}"
    assert record.exc_info is None


def test_public_error_attaches_the_traceback_when_asked(caplog):
    log = logging.getLogger("tests.public_error")
    with caplog.at_level(logging.ERROR, logger="tests.public_error"):
        try:
            raise ValueError(MARKER)
        except ValueError as exc:
            public_error(exc, what="A cancel", log=log, traceback=True)
    [record] = caplog.records
    assert record.exc_info is not None and record.exc_info[1].args == (MARKER,)


def test_each_call_gets_its_own_reference():
    log = logging.getLogger("tests.public_error")
    refs = {PUBLIC.fullmatch(public_error(ValueError("x"), what="x", log=log)).group(2) for _ in range(20)}
    assert len(refs) == 20


async def test_health_publishes_no_storage_exception_text(client, monkeypatch):
    """/api/system/health has no auth: a storage error's path stays in the log."""
    from harbor_clerk.api.routes import system

    class _BrokenStorage:
        def bucket_exists(self, _name):
            raise OSError(f"[Errno 13] Permission denied: '/srv/{MARKER}/originals'")

    monkeypatch.setattr(system, "get_storage", lambda: _BrokenStorage())

    resp = await client.get("/api/system/health")

    assert resp.status_code == 200
    assert MARKER not in resp.text
    storage = resp.json()["checks"]["storage"]
    assert re.fullmatch(r"error: failed \(ref [0-9a-f]{8}\)", storage), storage


async def test_stats_publish_no_exception_text(client, admin_token, monkeypatch):
    """/api/system/stats is admin-only, and still reachable from the network."""
    from harbor_clerk.api.routes import system

    async def _broken(_session):
        raise RuntimeError(f"relation {MARKER} does not exist")

    monkeypatch.setattr(system, "embedding_coverage_counts", _broken)

    resp = await client.get("/api/system/stats", headers=auth_header(admin_token))

    assert resp.status_code == 200
    assert MARKER not in resp.text
    error = resp.json()["embeddings"]["error"]
    assert re.fullmatch(r"failed \(ref [0-9a-f]{8}\)", error), error


def test_model_download_progress_publishes_no_exception_text(monkeypatch, tmp_path):
    """The download-progress stream is a response: a failed download reports a code, not the error."""
    from harbor_clerk.llm import download
    from harbor_clerk.llm.models import MODELS

    model_id = next(iter(MODELS))

    def _refused(*_args, **_kwargs):
        raise httpx.ConnectError(f"[Errno 8] nodename nor servname provided: {MARKER}")

    def _no_db():
        raise RuntimeError("no database in this test")

    monkeypatch.setattr(download, "_models_dir", lambda: tmp_path)
    monkeypatch.setattr(download.httpx, "stream", _refused)
    monkeypatch.setattr(download, "get_sync_session", _no_db)
    download.get_download_status()  # drain anything an earlier test left

    with pytest.raises(httpx.ConnectError):
        download.download_model(model_id)

    [entry] = [e for e in download.get_download_status() if e["model_id"] == model_id]
    assert entry["status"] == "error"
    assert MARKER not in json.dumps(entry)
    assert re.fullmatch(r"unreachable \(ref [0-9a-f]{8}\)", entry["error"]), entry["error"]


REFUSED = __import__("errno").ECONNREFUSED  # 61 on macOS, 111 on Linux: asyncio writes the platform's


# ── a database or service that cannot be reached is "unreachable", not "failed" (review round 1) ──


def _closed_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_a_real_refused_postgres_connect_is_unreachable():
    """asyncpg on localhost raises a plain OSError naming every address it tried (::1 and 127.0.0.1)."""
    import asyncio

    import asyncpg

    port = _closed_port()
    with pytest.raises(OSError) as info:
        await asyncio.wait_for(asyncpg.connect(host="localhost", port=port, user="x", database="x", timeout=5), 10)
    assert error_code(info.value) == "unreachable", repr(info.value)


async def test_a_real_refused_connect_through_sqlalchemy_is_unreachable():
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(f"postgresql+asyncpg://x@127.0.0.1:{_closed_port()}/x")
    try:

        async def _probe():
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

        with pytest.raises(Exception) as info:
            await asyncio.wait_for(_probe(), 10)
    finally:
        await engine.dispose()
    assert error_code(info.value) == "unreachable", repr(info.value)


def test_a_real_refused_socket_connect_is_unreachable():
    import socket

    with pytest.raises(OSError) as info:
        socket.create_connection(("127.0.0.1", _closed_port()), timeout=5)
    assert error_code(info.value) == "unreachable"


@pytest.mark.parametrize(
    "exc",
    [
        OSError(
            f"Multiple exceptions: [Errno {REFUSED}] Connect call failed ('::1', 5432, 0, 0), "
            f"[Errno {REFUSED}] Connect call failed ('127.0.0.1', 5432)"
        ),
        OSError(  # this platform's numbers, as asyncio writes them: refused, then no route
            f"Multiple exceptions: [Errno {__import__('errno').ECONNREFUSED}] Connect call failed ('::1', 5432, 0, 0), "
            f"[Errno {__import__('errno').EHOSTUNREACH}] Connect call failed ('10.0.0.5', 5432)"
        ),
        __import__("socket").gaierror(8, "nodename nor servname provided, or not known"),
        OSError(__import__("errno").EHOSTUNREACH, "No route to host"),
        OSError(__import__("errno").ENETUNREACH, "Network is unreachable"),
    ],
)
def test_connection_level_oserrors_are_unreachable(exc):
    assert error_code(exc) == "unreachable"


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError(2, "No such file or directory", "/srv/x"),
        PermissionError(13, "Permission denied", "/srv/x"),
        OSError(__import__("errno").ENOSPC, "No space left on device"),
        OSError(
            f"Multiple exceptions: [Errno {__import__('errno').ECONNREFUSED}] Connect call failed, "
            f"[Errno {__import__('errno').ENOENT}] No such file or directory"
        ),
        OSError("something else entirely"),
    ],
)
def test_other_oserrors_are_failed(exc):
    assert error_code(exc) == "failed"


def test_a_wrapped_connection_error_is_unreachable():
    try:
        try:
            raise OSError(f"Multiple exceptions: [Errno {REFUSED}] Connect call failed ('::1', 1), [Errno {REFUSED}] x")
        except OSError as inner:
            raise RuntimeError("could not connect") from inner
    except RuntimeError as outer:
        assert error_code(outer) == "unreachable"


async def test_health_reports_an_unreachable_postgres_as_unreachable(client, monkeypatch):
    """The outage the Status page most needs to name: the database refusing connections."""
    from harbor_clerk.db import get_session

    async def _refused_session():
        class _Session:
            async def execute(self, *_a, **_k):
                raise OSError(
                    f"Multiple exceptions: [Errno {REFUSED}] Connect call failed ('::1', 5432, 0, 0), "
                    f"[Errno {REFUSED}] Connect call failed ('127.0.0.1', 5432)"
                )

        yield _Session()

    client._transport.app.dependency_overrides[get_session] = _refused_session
    resp = await client.get("/api/system/health")
    assert re.fullmatch(r"error: unreachable \(ref [0-9a-f]{8}\)", resp.json()["checks"]["postgres"]), resp.text


def _hub_status(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"https://huggingface.co/x/resolve/main/{MARKER}.gguf")
    response = httpx.Response(status, request=request, text=f"body naming {MARKER}")
    return httpx.HTTPStatusError(f"Client error '{status}' for url '{request.url}'", request=request, response=response)


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (lambda: _hub_status(404), "HTTP 404"),
        (lambda: _hub_status(401), "HTTP 401 (gated or private)"),
        (lambda: _hub_status(403), "HTTP 403 (gated or private)"),
        (lambda: _hub_status(429), "HTTP 429 (rate limited)"),
        (lambda: _hub_status(503), "HTTP 5xx (the Hub)"),
        (lambda: _hub_status(418), "HTTP error"),
        (
            lambda: OSError(__import__("errno").ENOSPC, "No space left on device", f"/Users/x/{MARKER}.part"),
            "no space left on device",
        ),
        (lambda: httpx.ReadTimeout(f"timed out reading {MARKER}"), "timeout"),
        (lambda: httpx.ConnectError(f"[Errno 8] nodename nor servname provided: {MARKER}"), "unreachable"),
        (lambda: PermissionError(13, "Permission denied", f"/Users/x/{MARKER}.part"), "failed"),
        (lambda: ValueError(f"something about {MARKER}"), "failed"),
    ],
)
def test_a_failed_model_download_says_why_without_the_exception(monkeypatch, tmp_path, raised, reason):
    """Review round 2: the Models page shows "Download failed for <model>: <this>". It names the class of
    failure from a fixed vocabulary and the log reference, never the exception's text or a path."""
    from harbor_clerk.llm import download
    from harbor_clerk.llm.models import MODELS

    model_id = next(iter(MODELS))
    exc = raised()

    def _failing(*_args, **_kwargs):
        raise exc

    def _no_db():
        raise RuntimeError("no database in this test")

    monkeypatch.setattr(download, "_models_dir", lambda: tmp_path)
    monkeypatch.setattr(download.httpx, "stream", _failing)
    monkeypatch.setattr(download, "get_sync_session", _no_db)
    download.get_download_status()  # drain anything an earlier test left

    with pytest.raises(type(exc)):
        download.download_model(model_id)

    [entry] = [e for e in download.get_download_status() if e["model_id"] == model_id]
    assert MARKER not in json.dumps(entry) and "/Users/" not in json.dumps(entry)
    assert re.fullmatch(re.escape(reason) + r" \(ref [0-9a-f]{8}\)", entry["error"]), entry["error"]


def test_a_failed_model_download_is_logged_once_with_its_traceback(monkeypatch, tmp_path, caplog):
    """Review round 4: download_model logs it (public_error, with the traceback); the route no longer logs it
    again."""
    import logging

    from harbor_clerk.api.routes import chat as chat_routes
    from harbor_clerk.llm import download
    from harbor_clerk.llm.models import MODELS

    model_id = next(iter(MODELS))

    def _refused(*_args, **_kwargs):
        raise httpx.ConnectError("refused")

    def _no_db():
        raise RuntimeError("no database in this test")

    monkeypatch.setattr(download, "_models_dir", lambda: tmp_path)
    monkeypatch.setattr(download.httpx, "stream", _refused)
    monkeypatch.setattr(download, "get_sync_session", _no_db)
    monkeypatch.setattr(chat_routes, "download_model", download.download_model)
    with caplog.at_level(logging.ERROR), pytest.raises(httpx.ConnectError):
        download.download_model(model_id)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info is not None
    assert "Background model download failed" not in __import__("inspect").getsource(chat_routes)
