"""Writers of a document row and its job rows lock the document first (#865).

`_mark_stage_done` locks the document row across its given-up check. A writer
that took a job row first and then waited for the document could deadlock
against it, so each such writer is held to `DOC_BEFORE_JOB_LOCK_ORDER`: while
another session holds the document row, the writer waits without holding any of
the document's job rows.
"""

import asyncio
import threading

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from harbor_clerk.db_sync import get_sync_session
from harbor_clerk.models import Document
from harbor_clerk.models.enums import JobStage, JobStatus
from harbor_clerk.worker.pipeline import EMBED_RETRY_MAX_ATTEMPTS, EMBED_RETRY_REASON
from tests.conftest import auth_header
from tests.worker.test_given_up_stage_is_terminal import _doc_in_fan_out, _jobs, wait_until_blocked_or_done


def _hold_document(doc_id):
    """A session holding the document row, and its backend pid."""
    holder = get_sync_session()
    holder.execute(select(Document).where(Document.doc_id == doc_id).with_for_update())
    return holder, holder.execute(text("SELECT pg_backend_pid()")).scalar()


def _blocked_by(pid) -> bool:
    session = get_sync_session()
    try:
        return bool(
            session.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"), {"pid": pid}
            ).scalar()
        )
    finally:
        session.close()


def _job_rows_are_locked(doc_id) -> bool:
    probe = get_sync_session()
    try:
        probe.execute(text("SELECT 1 FROM ingestion_jobs WHERE doc_id = :d FOR UPDATE NOWAIT"), {"d": doc_id})
        return False
    except OperationalError:
        return True
    finally:
        probe.rollback()
        probe.close()


def _waits_holding_no_job_row(doc_id, run) -> bool:
    """Run ``run`` in a thread while the document row is held; whether it waited with a job row locked."""
    holder, holder_pid = _hold_document(doc_id)
    worker = threading.Thread(target=run, daemon=True)
    try:
        worker.start()
        wait_until_blocked_or_done(worker, holder_pid)
        assert worker.is_alive(), "premise: the writer waits for the document row"
        locked = _job_rows_are_locked(doc_id)
    finally:
        holder.rollback()
        holder.close()
        worker.join(timeout=15)
    assert not worker.is_alive(), "the writer never finished"
    return not locked


@pytest.mark.asyncio
async def test_the_embed_give_up_locks_the_document_before_the_job(db_session):
    from harbor_clerk.worker.entry import _record_embed_unavailable_job

    doc_id = await _doc_in_fan_out(
        db_session,
        "order-give-up",
        embed_status=JobStatus.running,
        embed_metrics={"reason": EMBED_RETRY_REASON, "retry_attempts": EMBED_RETRY_MAX_ATTEMPTS - 1},
    )
    claimed = _jobs(doc_id)[0][JobStage.embed].started_at
    assert _waits_holding_no_job_row(
        doc_id, lambda: _record_embed_unavailable_job(doc_id, 0, "HTTP 503", claimed_started_at=claimed)
    )
    assert _jobs(doc_id)[0][JobStage.embed].status == JobStatus.error, "premise: it gave up"


@pytest.mark.asyncio
async def test_a_stage_failure_locks_the_document_before_the_job(db_session):
    from harbor_clerk.worker.entry import _record_job_failure

    doc_id = await _doc_in_fan_out(db_session, "order-failure", embed_status=JobStatus.done, embed_metrics={})
    claimed = _jobs(doc_id)[0][JobStage.entities].started_at
    assert _waits_holding_no_job_row(
        doc_id,
        lambda: _record_job_failure(doc_id, JobStage.entities, 0, "boom", None, claimed_started_at=claimed),
    )
    assert _jobs(doc_id)[0][JobStage.entities].status == JobStatus.error, "premise: it failed the row"


@pytest.mark.asyncio
async def test_a_cancel_locks_the_document_before_the_jobs(db_session):
    from harbor_clerk.worker.pipeline import cancel_doc_jobs

    doc_id = await _doc_in_fan_out(db_session, "order-cancel", embed_status=JobStatus.queued, embed_metrics={})
    assert _waits_holding_no_job_row(doc_id, lambda: cancel_doc_jobs(doc_id))
    assert _jobs(doc_id)[0][JobStage.entities].status == JobStatus.error, "premise: it cancelled"


@pytest.mark.asyncio
async def test_a_queue_clear_locks_the_documents_before_the_jobs(client, db_session, admin_user, admin_token):
    doc_id = await _doc_in_fan_out(db_session, "order-clear", embed_status=JobStatus.queued, embed_metrics={})
    holder, holder_pid = _hold_document(doc_id)
    request = asyncio.create_task(client.post("/api/system/clear-queue", headers=auth_header(admin_token)))
    try:
        for _ in range(200):  # up to about 10 s
            await asyncio.sleep(0.05)
            assert not request.done(), "premise: the clear waits for the document row"
            if _blocked_by(holder_pid):
                break
        else:
            pytest.fail("the clear never waited for the document row")
        locked = _job_rows_are_locked(doc_id)
    finally:
        holder.rollback()
        holder.close()
    resp = await asyncio.wait_for(request, timeout=15)
    assert resp.status_code == 200, resp.text
    assert not locked, "the clear held a job row while it waited for the document"
