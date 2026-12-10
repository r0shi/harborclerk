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
