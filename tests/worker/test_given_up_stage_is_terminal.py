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
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from harbor_clerk.db_sync import get_sync_session
from harbor_clerk.embedder_client import EmbedderUnavailableError
from harbor_clerk.models import Chunk, Document, IngestionJob
from harbor_clerk.models.enums import JobStage, JobStatus, PipelineStatus
from harbor_clerk.worker.pipeline import EMBED_RETRY_MAX_ATTEMPTS, EMBED_RETRY_REASON, mark_stage_done


async def _doc_in_fan_out(db_session, name: str, *, embed_status: JobStatus, embed_metrics: dict, embed_error=None):
    """A document past chunk: entities running, summarize done, embed as given."""
    doc = Document(
        title=name,
        canonical_filename=f"{name}.txt",
        status="active",
        sha256=hashlib.sha256(name.encode()).digest(),
        pipeline_status=PipelineStatus.embedding,
        mime_type="text/plain",
        needs_ocr=False,
    )
    db_session.add(doc)
    await db_session.flush()
    db_session.add(Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="chunk 0", language="english"))
    now = datetime.now(UTC)
    for stage in (JobStage.extract, JobStage.ocr, JobStage.chunk, JobStage.summarize):
        db_session.add(
            IngestionJob(doc_id=doc.doc_id, stage=stage, status=JobStatus.done, started_at=now, finished_at=now)
        )
    db_session.add(IngestionJob(doc_id=doc.doc_id, stage=JobStage.entities, status=JobStatus.running, started_at=now))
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

    mark_stage_done(doc_id, JobStage.entities)  # entities finishes later, and advances the pipeline

    jobs, doc = _jobs(doc_id)
    embed = jobs[JobStage.embed]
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
