"""#865: a parallel stage that gave up stays given up when its sibling finishes.

`advance_pipeline`'s fan-out re-enqueues a parallel stage that is neither done
nor in flight. An embed that spent its retry-later budget (#619/#862) ends
`error` with `retry_exhausted`; if `entities` finished after that, the embed was
queued again with its metrics wiped, starting another hour of retries, and the
document's failure was cleared. Given up is terminal until a human reprocesses.
A deferred embed (queued with `retry_after`) and an embed that failed without
giving up are not affected.
"""

import hashlib
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from harbor_clerk.db_sync import get_sync_session
from harbor_clerk.embedder_client import EmbedderUnavailableError
from harbor_clerk.models import Chunk, Document, IngestionJob
from harbor_clerk.models.enums import JobStage, JobStatus, PipelineStatus
from harbor_clerk.worker.pipeline import EMBED_RETRY_MAX_ATTEMPTS, EMBED_RETRY_REASON, mark_stage_done

GAVE_UP = "Embedder unavailable: gave up after 7 attempts over about 63 minutes with no progress."


async def _doc_in_fan_out(
    db_session,
    name: str,
    *,
    embed_status: JobStatus,
    embed_metrics: dict,
    embed_error=None,
    entities=(JobStatus.running, None),
    summarize_status=JobStatus.done,
    doc_status=PipelineStatus.embedding,
    doc_error=None,
):
    """A document past chunk: entities and summarize as given (running, done), embed as given."""
    doc = Document(
        title=name,
        canonical_filename=f"{name}.txt",
        status="active",
        sha256=hashlib.sha256(name.encode()).digest(),
        pipeline_status=doc_status,
        error=doc_error,
        mime_type="text/plain",
        needs_ocr=False,
    )
    db_session.add(doc)
    await db_session.flush()
    db_session.add(Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="chunk 0", language="english"))
    now = datetime.now(UTC)
    for stage in (JobStage.extract, JobStage.ocr, JobStage.chunk):
        db_session.add(
            IngestionJob(doc_id=doc.doc_id, stage=stage, status=JobStatus.done, started_at=now, finished_at=now)
        )
    db_session.add(IngestionJob(doc_id=doc.doc_id, stage=JobStage.summarize, status=summarize_status, started_at=now))
    db_session.add(
        IngestionJob(doc_id=doc.doc_id, stage=JobStage.entities, status=entities[0], error=entities[1], started_at=now)
    )
    db_session.add(
        IngestionJob(
            doc_id=doc.doc_id,
            stage=JobStage.embed,
            status=embed_status,
            metrics=embed_metrics,
            error=embed_error,
            started_at=now if embed_status == JobStatus.running else None,
        )
    )
    await db_session.commit()
    return doc.doc_id


def _jobs(doc_id):
    session = get_sync_session()
    try:
        jobs = {
            j.stage: j for j in session.execute(select(IngestionJob).where(IngestionJob.doc_id == doc_id)).scalars()
        }
        doc = session.execute(select(Document).where(Document.doc_id == doc_id)).scalar_one()
        session.expunge_all()
        return jobs, doc
    finally:
        session.close()


def _raise_unavailable(texts, *, task, timeout):
    raise EmbedderUnavailableError("embedder call failed after 7/7 attempts: HTTP 503")


@pytest.mark.asyncio
async def test_an_embed_that_gave_up_stays_given_up_when_entities_finishes(db_session, monkeypatch):
    from harbor_clerk.worker.entry import execute_job

    doc_id = await _doc_in_fan_out(
        db_session,
        "gave-up",
        embed_status=JobStatus.running,
        embed_metrics={"reason": EMBED_RETRY_REASON, "retry_attempts": EMBED_RETRY_MAX_ATTEMPTS - 1},
    )
    monkeypatch.setattr("harbor_clerk.worker.stages.embed.embed_texts", _raise_unavailable)
    execute_job(doc_id, JobStage.embed, 0)  # the last attempt: the budget is spent
    jobs, doc = _jobs(doc_id)
    gave_up = jobs[JobStage.embed]
    assert (gave_up.status, gave_up.metrics.get("retry_exhausted")) == (JobStatus.error, True), "premise"
    assert doc.pipeline_status == PipelineStatus.error, "premise"

    events = []
    monkeypatch.setattr(
        "harbor_clerk.worker.pipeline.publish_job_event", lambda _d, stage, status, **kw: events.append((stage, status))
    )
    mark_stage_done(doc_id, JobStage.entities)  # entities finishes later, and advances the pipeline

    jobs, doc = _jobs(doc_id)
    embed = jobs[JobStage.embed]
    assert events == [("entities", "done"), ("embed", "error")], "the failure shown again was not announced"
    assert embed.status == JobStatus.error, "the given-up embed was queued again"
    assert embed.error == gave_up.error
    assert embed.metrics == gave_up.metrics, "the give-up record was wiped"
    assert jobs[JobStage.entities].status == JobStatus.done
    assert JobStage.finalize not in jobs
    assert (doc.pipeline_status, doc.error) == (PipelineStatus.error, gave_up.error), "the failure was hidden"


@pytest.mark.asyncio
async def test_a_deferred_embed_keeps_its_schedule_when_entities_finishes(db_session):
    """Not given up: queued for a later retry, which the advance must leave alone."""
    retry_after = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    metrics = {"reason": EMBED_RETRY_REASON, "retry_attempts": 2, "retry_after": retry_after}
    doc_id = await _doc_in_fan_out(db_session, "deferred", embed_status=JobStatus.queued, embed_metrics=metrics)

    mark_stage_done(doc_id, JobStage.entities)

    jobs, doc = _jobs(doc_id)
    assert (jobs[JobStage.embed].status, jobs[JobStage.embed].metrics) == (JobStatus.queued, metrics)
    assert doc.pipeline_status != PipelineStatus.error


@pytest.mark.asyncio
async def test_an_embed_that_failed_without_giving_up_is_still_requeued(db_session):
    """Only a give-up record is terminal; an ordinary failure keeps today's re-enqueue on the sibling's advance."""
    doc_id = await _doc_in_fan_out(
        db_session, "failed", embed_status=JobStatus.error, embed_metrics={}, embed_error="EmbedderError: HTTP 500"
    )

    mark_stage_done(doc_id, JobStage.entities)

    jobs, doc = _jobs(doc_id)
    assert (jobs[JobStage.embed].status, jobs[JobStage.embed].error) == (JobStatus.queued, None)
    assert doc.pipeline_status == PipelineStatus.embedding


def _given_up_metrics() -> dict:
    return {"reason": EMBED_RETRY_REASON, "retry_attempts": EMBED_RETRY_MAX_ATTEMPTS, "retry_exhausted": True}


@pytest.mark.asyncio
async def test_a_later_skip_of_entities_does_not_hide_the_give_up(db_session, monkeypatch):
    """Summarize finishes after the give-up while entities sits in an ordinary error and spaCy is gone:
    the advance must not go on to mark entities skipped and leave the document `entities_done` for good."""
    doc_id = await _doc_in_fan_out(
        db_session,
        "skip-after-give-up",
        embed_status=JobStatus.error,
        embed_metrics=_given_up_metrics(),
        embed_error=GAVE_UP,
        entities=(JobStatus.error, "spaCy crashed"),
        summarize_status=JobStatus.running,
        doc_status=PipelineStatus.error,
        doc_error=GAVE_UP,
    )
    monkeypatch.setattr("harbor_clerk.worker.pipeline._is_ner_available", lambda: False)

    mark_stage_done(doc_id, JobStage.summarize)

    jobs, doc = _jobs(doc_id)
    assert (doc.pipeline_status, doc.error) == (PipelineStatus.error, GAVE_UP)
    assert (jobs[JobStage.entities].status, jobs[JobStage.embed].status) == (JobStatus.error, JobStatus.error)
    assert JobStage.finalize not in jobs


@pytest.mark.asyncio
async def test_a_document_with_no_error_text_gets_the_give_up_reason(db_session):
    doc_id = await _doc_in_fan_out(
        db_session,
        "no-error-text",
        embed_status=JobStatus.error,
        embed_metrics=_given_up_metrics(),
        embed_error=GAVE_UP,
    )

    mark_stage_done(doc_id, JobStage.entities)

    _jobs_, doc = _jobs(doc_id)
    assert (doc.pipeline_status, doc.error) == (PipelineStatus.error, GAVE_UP)


@pytest.mark.asyncio
async def test_a_reprocess_committed_meanwhile_is_not_painted_failed(db_session, monkeypatch):
    """The restore is guarded on pipeline_seq: a reprocess between the advance's read and its write owns the row."""
    from sqlalchemy import update

    from harbor_clerk.worker import pipeline

    doc_id = await _doc_in_fan_out(
        db_session, "raced", embed_status=JobStatus.error, embed_metrics=_given_up_metrics(), embed_error=GAVE_UP
    )
    real_filename = pipeline._doc_filename

    def _reprocess_lands_now(doc, session=None):
        other = get_sync_session()
        try:
            other.execute(
                update(Document)
                .where(Document.doc_id == doc_id)
                .values(pipeline_seq=Document.pipeline_seq + 1, pipeline_status=PipelineStatus.extracting, error=None)
            )
            other.commit()
        finally:
            other.close()
        return real_filename(doc, session)

    monkeypatch.setattr(pipeline, "_doc_filename", _reprocess_lands_now)
    pipeline.advance_pipeline(doc_id)

    _jobs_, doc = _jobs(doc_id)
    assert (doc.pipeline_seq, doc.pipeline_status, doc.error) == (1, PipelineStatus.extracting, None)


@pytest.mark.asyncio
async def test_a_reprocess_runs_a_given_up_embed_again(db_session, monkeypatch):
    """Terminal until a reprocess, not beyond: the new generation enqueues a fresh embed."""
    from harbor_clerk.worker.pipeline import reset_and_queue_extract_for_doc

    doc_id = await _doc_in_fan_out(
        db_session,
        "reprocessed",
        embed_status=JobStatus.error,
        embed_metrics=_given_up_metrics(),
        embed_error=GAVE_UP,
        entities=(JobStatus.done, None),
        doc_status=PipelineStatus.error,
        doc_error=GAVE_UP,
    )
    assert await reset_and_queue_extract_for_doc(db_session, doc_id) is not None
    await db_session.commit()
    monkeypatch.setattr("harbor_clerk.worker.pipeline._is_ner_available", lambda: True)

    mark_stage_done(doc_id, JobStage.extract, worker_seq=1)  # OCR is skipped, chunk queued
    mark_stage_done(doc_id, JobStage.chunk, worker_seq=1)  # fan-out

    jobs, doc = _jobs(doc_id)
    embed = jobs[JobStage.embed]
    assert (embed.status, embed.pipeline_seq, embed.error, embed.metrics) == (JobStatus.queued, 1, None, {})
    assert doc.pipeline_status != PipelineStatus.error


@pytest.mark.asyncio
async def test_the_siblings_done_commit_itself_keeps_the_document_failed(db_session, monkeypatch):
    """A give-up committed before the sibling's done commit: with the advance never running (the
    worker died right after the done commit), the document is still `error` with the give-up reason,
    where reprocess-failed finds it. A give-up committing during the done commit's check is
    `test_a_give_up_committing_during_the_siblings_check_is_not_overwritten`."""
    doc_id = await _doc_in_fan_out(
        db_session,
        "crash-window",
        embed_status=JobStatus.error,
        embed_metrics=_given_up_metrics(),
        embed_error=GAVE_UP,
        doc_status=PipelineStatus.error,
        doc_error=GAVE_UP,
    )
    monkeypatch.setattr("harbor_clerk.worker.pipeline.advance_pipeline", lambda _doc_id: None)

    mark_stage_done(doc_id, JobStage.entities)

    jobs, doc = _jobs(doc_id)
    assert jobs[JobStage.entities].status == JobStatus.done
    assert (doc.pipeline_status, doc.error) == (PipelineStatus.error, GAVE_UP)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["mark_stage_done", "advance_pipeline"])
async def test_the_give_up_reason_wins_over_older_error_text(db_session, monkeypatch, path):
    """Each writer on its own: the done commit with no advance after it, and the advance's restore."""
    from harbor_clerk.worker import pipeline

    doc_id = await _doc_in_fan_out(
        db_session,
        f"older-error-{path}",
        embed_status=JobStatus.error,
        embed_metrics=_given_up_metrics(),
        embed_error=GAVE_UP,
        entities=(JobStatus.running, None) if path == "mark_stage_done" else (JobStatus.done, None),
        doc_status=PipelineStatus.entities_done,
        doc_error="EntitiesError: an older, unrelated failure",
    )

    if path == "mark_stage_done":
        monkeypatch.setattr(pipeline, "advance_pipeline", lambda _doc_id: None)
        mark_stage_done(doc_id, JobStage.entities)
    else:
        pipeline.advance_pipeline(doc_id)

    _jobs_, doc = _jobs(doc_id)
    assert (doc.pipeline_status, doc.error) == (PipelineStatus.error, GAVE_UP)


def wait_until_blocked_or_done(thread: threading.Thread, blocker_pid: int, *, timeout: float = 10.0) -> None:
    """Return once ``thread`` has finished or a backend waits for a lock ``blocker_pid`` holds; fail after ``timeout``."""
    deadline = time.monotonic() + timeout
    while thread.is_alive():
        session = get_sync_session()
        try:
            waiting = session.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE :blocker = ANY(pg_blocking_pids(pid))"),
                {"blocker": blocker_pid},
            ).scalar()
        finally:
            session.close()
        if waiting:
            return
        assert time.monotonic() < deadline, "neither finished nor waiting for the lock"
        time.sleep(0.05)


@pytest.mark.asyncio
async def test_a_give_up_committing_during_the_siblings_check_is_not_overwritten(db_session, monkeypatch):
    """The embed's last attempt gives up after entities' done commit checked for a given-up sibling
    and before it commits. The two serialise on the document row, so the give-up lands after the
    done commit and the document ends `error`, with the advance never running (the worker died)."""
    from harbor_clerk.worker import entry, pipeline

    doc_id = await _doc_in_fan_out(
        db_session,
        "give-up-race",
        embed_status=JobStatus.running,
        embed_metrics={"reason": EMBED_RETRY_REASON, "retry_attempts": EMBED_RETRY_MAX_ATTEMPTS - 1},
    )
    claimed = _jobs(doc_id)[0][JobStage.embed].started_at
    outcome = {}

    def give_up():
        outcome["deferral"] = entry._record_embed_unavailable_job(
            doc_id, 0, "embedder call failed: HTTP 503", claimed_started_at=claimed
        )

    racer = threading.Thread(target=give_up, daemon=True)
    real_check = pipeline._given_up_parallel_job

    def check_then_give_up(session, *args, **kwargs):
        found = real_check(session, *args, **kwargs)
        assert found is None, "premise: the embed has not given up when entities checks"
        racer.start()
        own_pid = session.execute(text("SELECT pg_backend_pid()")).scalar()
        wait_until_blocked_or_done(racer, own_pid)  # unserialised, the give-up commits right here
        return found

    monkeypatch.setattr(pipeline, "_given_up_parallel_job", check_then_give_up)
    monkeypatch.setattr(pipeline, "advance_pipeline", lambda _doc_id: None)

    mark_stage_done(doc_id, JobStage.entities)
    racer.join(timeout=15)

    assert not racer.is_alive(), "the give-up never finished"
    assert outcome["deferral"] is not None and outcome["deferral"].disposition == "error", "premise"
    jobs, doc = _jobs(doc_id)
    assert jobs[JobStage.entities].status == JobStatus.done
    assert jobs[JobStage.embed].metrics.get("retry_exhausted") is True
    assert (doc.pipeline_status, doc.error) == (PipelineStatus.error, jobs[JobStage.embed].error), (
        "the give-up was overwritten by the sibling's done status"
    )
