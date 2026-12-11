"""Writers of a document row and its job rows lock the document first (#865).

`_mark_stage_done` locks the document row across its given-up check. A writer
that took a job row first and then waited for the document could deadlock
against it, so each such writer is held to `DOC_BEFORE_JOB_LOCK_ORDER`: while
another session holds the document row, the writer waits without holding any of
the document's job rows.

Every one of those locks is FOR NO KEY UPDATE, the lock an UPDATE of the row
takes: a row inserted elsewhere that references the document (entities, links,
uploads, jobs) takes KEY SHARE on it and must not wait for these.
"""

import asyncio
import hashlib
import re
import threading
from contextlib import contextmanager

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError

from harbor_clerk.db_sync import get_sync_engine, get_sync_session
from harbor_clerk.models import Document, IngestionJob
from harbor_clerk.models.enums import JobStage, JobStatus, PipelineStatus
from harbor_clerk.worker.pipeline import EMBED_RETRY_MAX_ATTEMPTS, EMBED_RETRY_REASON
from tests.conftest import auth_header
from tests.worker.test_given_up_stage_is_terminal import _doc_in_fan_out, _jobs, wait_until_blocked_or_done


def _hold_document(doc_id):
    """A session holding the document row, and its backend pid."""
    holder = get_sync_session()
    holder.execute(select(Document).where(Document.doc_id == doc_id).with_for_update(key_share=True))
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


async def _settle(task, timeout: float = 15):
    """The task's result within ``timeout``, or None (wait_for cancels it on timeout)."""
    try:
        return await asyncio.wait_for(task, timeout)
    except Exception:
        return None


@pytest.mark.asyncio
async def test_a_queue_clear_locks_the_documents_before_the_jobs(client, db_session, admin_user, admin_token):
    doc_id = await _doc_in_fan_out(db_session, "order-clear", embed_status=JobStatus.queued, embed_metrics={})
    holder, holder_pid = _hold_document(doc_id)
    request = asyncio.create_task(client.post("/api/system/clear-queue", headers=auth_header(admin_token)))
    locked = None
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
        resp = await _settle(request)  # never left pending, whatever failed above
    assert resp is not None and resp.status_code == 200, resp and resp.text
    assert locked is False, "the clear held a job row while it waited for the document"


@pytest.mark.asyncio
async def test_a_queue_clear_leaves_a_job_queued_after_it_took_its_locks(
    client, db_session, admin_user, admin_token, monkeypatch
):
    """A job queued between the clear's document locks and its job select (an advance enqueuing the
    next stage) belongs to a document the clear does not hold: it is left, not cancelled job-first."""
    from harbor_clerk.api.routes import system

    held = await _doc_in_fan_out(db_session, "clear-held", embed_status=JobStatus.queued, embed_metrics={})
    late = await _doc_in_fan_out(
        db_session, "clear-late", embed_status=JobStatus.done, embed_metrics={}, entities=(JobStatus.done, None)
    )
    real_lock = system._lock_documents_with_active_jobs

    async def lock_then_an_advance_enqueues(session):
        locked_ids = await real_lock(session)
        assert held in locked_ids and late not in locked_ids, "premise"
        other = get_sync_session()
        try:
            other.add(IngestionJob(doc_id=late, stage=JobStage.finalize, status=JobStatus.queued, pipeline_seq=0))
            other.commit()
        finally:
            other.close()
        return locked_ids

    monkeypatch.setattr(system, "_lock_documents_with_active_jobs", lock_then_an_advance_enqueues)
    resp = await _settle(client.post("/api/system/clear-queue", headers=auth_header(admin_token)))

    assert resp is not None and resp.status_code == 200, resp and resp.text
    assert _jobs(held)[0][JobStage.entities].status == JobStatus.error, "premise: the clear cancelled"
    late_jobs, late_doc = _jobs(late)
    assert late_jobs[JobStage.finalize].status == JobStatus.queued
    assert late_doc.error is None


@pytest.mark.asyncio
async def test_a_queue_clear_sends_its_locked_ids_as_one_parameter(client, db_session, admin_user, admin_token):
    """The clear is the emergency stop for a large backlog: an expanding IN over the locked ids sends one
    bind parameter per id, and asyncpg refuses more than 32767. Every statement's parameter count must not
    grow with the backlog; a few hundred documents show it without the cost of 32768."""
    backlog = 400
    names = [f"backlog-{n}" for n in range(backlog)]
    docs = [
        Document(
            title=name,
            canonical_filename=f"{name}.txt",
            status="active",
            sha256=hashlib.sha256(name.encode()).digest(),
            pipeline_status=PipelineStatus.embedding,
            mime_type="text/plain",
            needs_ocr=False,
        )
        for name in names
    ]
    db_session.add_all(docs)
    await db_session.flush()
    db_session.add_all([IngestionJob(doc_id=d.doc_id, stage=JobStage.embed, status=JobStatus.queued) for d in docs])
    await db_session.commit()
    doc_ids = [d.doc_id for d in docs]

    widest: list[int] = []

    def count(_conn, _cursor, statement, parameters, _context, executemany):
        if "ingestion_jobs" in statement and not executemany:
            widest.append(len(parameters) if parameters is not None else 0)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        resp = await _settle(client.post("/api/system/clear-queue", headers=auth_header(admin_token)), timeout=60)
    finally:
        event.remove(engine, "before_cursor_execute", count)

    assert resp is not None and resp.status_code == 200, resp and resp.text
    assert resp.json()["cancelled"] == backlog
    assert widest and max(widest) < 20, f"a statement on ingestion_jobs took {max(widest)} parameters"
    session = get_sync_session()
    try:
        left = session.execute(
            select(func.count()).where(IngestionJob.doc_id.in_(doc_ids), IngestionJob.status != JobStatus.error)
        ).scalar()
    finally:
        session.close()
    assert left == 0


_DOCUMENT_ROW_LOCK = re.compile(r"\bFROM documents\b.*\bFOR (NO KEY )?UPDATE\b", re.S)


@contextmanager
def _key_share_probes(engine, doc_id, results: list):
    """After each statement that locks a documents row, try FOR KEY SHARE NOWAIT on ``doc_id``
    (what an insert referencing the document takes) from another session; record whether it got it."""

    def probe(_conn, _cursor, statement, *_args):
        if not _DOCUMENT_ROW_LOCK.search(statement):
            return
        other = get_sync_session()
        try:
            other.execute(text("SELECT 1 FROM documents WHERE doc_id = :d FOR KEY SHARE NOWAIT"), {"d": doc_id})
            results.append(True)
        except OperationalError:
            results.append(False)
        finally:
            other.rollback()
            other.close()

    event.listen(engine, "after_cursor_execute", probe)
    try:
        yield
    finally:
        event.remove(engine, "after_cursor_execute", probe)


@pytest.mark.asyncio
@pytest.mark.parametrize("site", ["mark_stage_done", "give_up", "stage_failure", "cancel", "clear_queue"])
async def test_a_document_lock_lets_inserts_that_reference_the_document_through(
    client, db_session, admin_user, admin_token, monkeypatch, site
):
    from harbor_clerk.worker import entry, pipeline

    doc_id = await _doc_in_fan_out(
        db_session,
        f"key-share-{site}",
        embed_status=JobStatus.running,
        embed_metrics={"reason": EMBED_RETRY_REASON, "retry_attempts": EMBED_RETRY_MAX_ATTEMPTS - 1},
    )
    jobs = _jobs(doc_id)[0]
    results: list[bool] = []
    if site == "clear_queue":
        with _key_share_probes(db_session.bind.sync_engine, doc_id, results):
            resp = await _settle(client.post("/api/system/clear-queue", headers=auth_header(admin_token)))
        assert resp is not None and resp.status_code == 200, resp and resp.text
    else:
        monkeypatch.setattr(pipeline, "advance_pipeline", lambda _doc_id: None)
        run = {
            "mark_stage_done": lambda: pipeline.mark_stage_done(doc_id, JobStage.entities),
            "give_up": lambda: entry._record_embed_unavailable_job(
                doc_id, 0, "HTTP 503", claimed_started_at=jobs[JobStage.embed].started_at
            ),
            "stage_failure": lambda: entry._record_job_failure(
                doc_id, JobStage.entities, 0, "boom", None, claimed_started_at=jobs[JobStage.entities].started_at
            ),
            "cancel": lambda: pipeline.cancel_doc_jobs(doc_id),
        }[site]
        with _key_share_probes(get_sync_engine(), doc_id, results):
            run()
    assert results, "premise: the path locked the document row"
    assert all(results), "an insert referencing the document would wait for this lock (FOR UPDATE, not NO KEY)"


@pytest.mark.asyncio
async def test_the_cancel_route_waits_for_the_document_off_the_event_loop(client, db_session, admin_user, admin_token):
    """cancel_doc_jobs waits for the document row; run on the event loop, that wait would freeze
    every request of the process (one holding a KEY SHARE on the row could never commit)."""
    doc_id = await _doc_in_fan_out(db_session, "cancel-off-loop", embed_status=JobStatus.queued, embed_metrics={})
    holder, holder_pid = _hold_document(doc_id)
    released = threading.Event()
    releasing = threading.Lock()

    def release():
        with releasing:
            if not released.is_set():
                released.set()
                holder.rollback()
                holder.close()

    backstop = threading.Timer(3.0, release)  # frees a blocked loop, so a failure cannot hang the run
    backstop.start()
    request = asyncio.create_task(client.post(f"/api/docs/{doc_id}/cancel", headers=auth_header(admin_token)))
    seen_waiting = False
    try:
        for _ in range(100):  # up to about 5 s
            await asyncio.sleep(0.05)
            if released.is_set():
                break
            if _blocked_by(holder_pid):
                seen_waiting = True
                break
    finally:
        backstop.cancel()
        release()
        resp = await _settle(request)
    assert seen_waiting, "the loop did not run while the cancel waited for the document row"
    assert resp is not None and resp.status_code == 200, resp and resp.text
    assert _jobs(doc_id)[0][JobStage.entities].status == JobStatus.error, "premise: it cancelled"
