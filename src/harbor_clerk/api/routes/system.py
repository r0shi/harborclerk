import asyncio
import logging
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import any_, bindparam, delete, func, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from harbor_clerk import query_embed_health as embedder_evidence
from harbor_clerk.api.deps import Principal, require_admin
from harbor_clerk.api.schemas.documents import ErrorInfo
from harbor_clerk.api.schemas.system import (
    DeleteAllRequest,
    RetrievalSettingsResponse,
    RetrievalSettingsUpdate,
)
from harbor_clerk.api.scope import redact_paths_for_principal
from harbor_clerk.audit import log_audit
from harbor_clerk.config import get_settings, sync_native_config
from harbor_clerk.db import get_session
from harbor_clerk.document_failure import explain_failure
from harbor_clerk.embedding_coverage import embedding_coverage_counts
from harbor_clerk.error_text import error_ref, public_error
from harbor_clerk.log_setup import log_safe
from harbor_clerk.models import (
    Chunk,
    Document,
    DocumentPage,
    IngestionJob,
    User,
)
from harbor_clerk.models.enums import JobStage, JobStatus, PipelineStatus
from harbor_clerk.models.watched import WatchedFolder, folder_is_unavailable
from harbor_clerk.storage import get_storage

logger = logging.getLogger(__name__)
router = APIRouter(tags=["system"])

# The maintenance action's deadline for `alembic upgrade head`; past it the run is cancelled.
MIGRATION_TIMEOUT_SECONDS = 120

# Marker baked into every shim by CliShimInstaller.swift
_SHIM_MARKER = "# harbor-clerk — installed by Harbor Clerk Server"

# Default shim path; overridable in tests via monkeypatch.
_DEFAULT_SHIM_PATH: Path = Path.home() / ".local" / "bin" / "harbor-clerk"


def _cli_shim_install_status(_shim: Path | None = None) -> str | None:
    """Check whether the harbor-clerk CLI shim is installed in ~/.local/bin.

    Only meaningful on macOS native (``native_config_file`` is set). Returns
    ``None`` on Docker/Linux so the frontend can omit the section entirely.

    Logic mirrors CliShimInstaller.swift's ``currentStatus()``:
    - Reads ``~/.local/bin/harbor-clerk`` (or ``_shim`` when supplied by tests).
    - Confirms it contains our identity marker (don't touch foreign scripts).
    - Extracts the ``BUNDLE_RESOURCES=`` line and compares it against
      ``BUNDLE_RESOURCES`` env var (set by Swift to ``Bundle.main.resourceURL``).
    - Returns ``"installed"``, ``"installed_outdated"``, or ``"not_installed"``.
    """
    if not get_settings().native_config_file:
        # Docker / Linux — shim concept doesn't apply
        return None

    shim = _shim if _shim is not None else _DEFAULT_SHIM_PATH
    if not shim.exists():
        return "not_installed"

    try:
        contents = shim.read_text(encoding="utf-8")
    except OSError:
        return "not_installed"

    if _SHIM_MARKER not in contents:
        # Foreign harbor-clerk script — report not_installed so we don't mislead
        return "not_installed"

    # Extract the embedded BUNDLE_RESOURCES path
    bundle_line = next(
        (line for line in contents.splitlines() if line.startswith("BUNDLE_RESOURCES=")),
        None,
    )
    if bundle_line is None:
        return "not_installed"

    embedded_bundle = bundle_line.removeprefix("BUNDLE_RESOURCES=").strip().strip('"')

    # The native macOS app sets BUNDLE_RESOURCES env var to Bundle.main.resourceURL.path
    current_bundle = os.environ.get("BUNDLE_RESOURCES", "")
    if not current_bundle:
        # Can't compare without the current bundle path; treat as installed
        return "installed"

    if embedded_bundle == current_bundle:
        embedded_url = _extract_shim_default_url(contents)
        local_mcp_url = get_settings().local_mcp_url
        if local_mcp_url and embedded_url != local_mcp_url:
            return "installed_outdated"
        return "installed"
    return "installed_outdated"


def _extract_shim_default_url(contents: str) -> str | None:
    """Extract the default HARBOR_CLERK_URL from the native CLI shim."""
    for line in contents.splitlines():
        if not line.startswith("export HARBOR_CLERK_URL="):
            continue
        marker = ":-"
        start = line.find(marker)
        if start == -1:
            return None
        start += len(marker)
        end = line.find("}", start)
        if end == -1:
            return None
        return line[start:end]
    return None


def _local_gateway_addr(base_url: str) -> tuple[str, int] | str | None:
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    if parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return "not_probed"
    return (parsed.hostname, parsed.port or 443)


@router.get("/system/setup-status")
async def setup_status(
    session: AsyncSession = Depends(get_session),
) -> dict[str, bool]:
    """Check whether initial setup is needed (no users exist)."""
    count = await session.scalar(select(func.count()).select_from(User))
    return {"needs_setup": count == 0}


@router.get("/system/ping")
async def ping() -> dict[str, str]:
    """Liveness probe — no dependency checks, no DB session, no I/O.

    Deliberately distinct from ``/system/health`` (which probes Postgres,
    storage, Tika, and the reranker and is a *readiness/diagnostic* check). A
    200 from this endpoint means exactly one thing: the uvicorn listener is
    accepting connections and the asyncio event loop scheduled this handler.

    The macOS menubar's HealthChecker probes this to detect a *zombied* API
    listener — process alive but no longer serving HTTP, as observed after a
    system sleep — and trip its auto-restart. Using the heavy health endpoint
    for that would conflate API liveness with backend health: a slow or hung
    Tika would fail the probe and needlessly bounce a perfectly healthy API.
    """
    return {"status": "ok"}


# How stale the embedder evidence may get before health starts a background
# probe. /system/health is unauthenticated and polled (the Mac app every 2 s):
# it reports the last known verdict (query_embed_health) and, past this age,
# starts one single-flight probe. It waits on that probe, briefly, only once
# the evidence is past the maximum age (see _embedder_check). Defined beside the evidence it governs, with the
# maximum age a verdict may be reported at.
EMBEDDER_PROBE_TTL_SECONDS = embedder_evidence.EMBEDDER_PROBE_TTL_SECONDS
EMBEDDER_MAX_EVIDENCE_AGE_SECONDS = embedder_evidence.EMBEDDER_MAX_EVIDENCE_AGE_SECONDS
# The probe's /embed deadline. The embedder runs one encode at a time, so
# during a heavy ingest the probe queues behind 64-text batches (~3.5 s each on
# an M4): a timeout here is busy evidence, not failure.
EMBEDDER_PROBE_EMBED_TIMEOUT_SECONDS = 10.0
EMBEDDER_CHECKING_NOTE = "checking: the first embedder probe is still running"
# How long health waits for the fresh probe once the evidence is older than
# EMBEDDER_MAX_EVIDENCE_AGE_SECONDS. A caller polling less than once a minute
# always finds the evidence that old: without the wait, it was always told
# "checking" (healthy), a dead embedder included. A refused connection or a 5xx
# answers well inside this; a probe still running past it is an embedder busy
# with an encode.
EMBEDDER_STALE_PROBE_WAIT_SECONDS = 3.0

# (loop, task) of the in-flight probe; a task belongs to the loop that made it.
_embedder_probe: tuple[asyncio.AbstractEventLoop, asyncio.Task] | None = None


def _embedder_probe_task() -> asyncio.Task | None:
    """The in-flight (or last) background probe on the running loop, if any (tests await it)."""
    probe = _embedder_probe
    if probe is None or probe[0] is not asyncio.get_running_loop():
        return None
    return probe[1]


def _start_embedder_probe(embedder_url: str) -> None:
    """Start the background probe unless one is already running: single-flight, never awaited."""
    global _embedder_probe
    running = _embedder_probe_task()
    if running is not None and not running.done():
        return
    loop = asyncio.get_running_loop()
    _embedder_probe = (loop, loop.create_task(_probe_embedder(embedder_url)))


async def _embedder_check(embedder_url: str) -> tuple[str, str | None]:
    """The embedder's health as search sees it, (status, note).

    /health alone said 200 for the whole of #685 while every /embed returned
    500, so the app looked healthy while search ran keyword-only for hours. The
    verdict comes from the latest evidence (query_embed_health): search's own
    query embeds and the background probe (single-flight, shared by callers).

    - No evidence yet: start the probe and answer "checking" at once.
    - Evidence older than EMBEDDER_PROBE_TTL_SECONDS: start the probe and
      serve the last verdict meanwhile.
    - Evidence older than EMBEDDER_MAX_EVIDENCE_AGE_SECONDS: start the probe
      and wait for it up to EMBEDDER_STALE_PROBE_WAIT_SECONDS. If it lands, its
      verdict. If not, a failure is still an error, with its age in the note,
      and only an "ok" becomes "checking": an hour-old "ok" says nothing about
      a dead embedder, and an old failure must not read as healthy either.
    """
    evidence_age = embedder_evidence.age()
    if evidence_age is None or evidence_age >= EMBEDDER_PROBE_TTL_SECONDS:
        _start_embedder_probe(embedder_url)
    if evidence_age is not None and evidence_age >= EMBEDDER_MAX_EVIDENCE_AGE_SECONDS:
        probe = _embedder_probe_task()
        if probe is not None and not probe.done():
            # asyncio.wait never cancels the probe: past the bound it carries on.
            await asyncio.wait({probe}, timeout=EMBEDDER_STALE_PROBE_WAIT_SECONDS)
        evidence_age = embedder_evidence.age()
    known = embedder_evidence.verdict()
    if known is None:
        return "checking", EMBEDDER_CHECKING_NOTE
    if evidence_age is not None and evidence_age >= EMBEDDER_MAX_EVIDENCE_AGE_SECONDS:
        status, _note = known
        if status.startswith("error"):
            return status, f"the last embedder evidence is {evidence_age:.0f}s old; a fresh probe is running"
        return "checking", f"checking: the last embedder evidence is {evidence_age:.0f}s old; a fresh probe is running"
    return known


async def _probe_embedder(embedder_url: str) -> None:
    """/health, then a one-text POST /embed, recorded as evidence."""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{embedder_url}/health", timeout=5)
            if r.status_code != 200:
                failure = f"HTTP {r.status_code}"
            else:
                try:
                    r = await asyncio.wait_for(
                        client.post(
                            f"{embedder_url}/embed",
                            json={"texts": ["health check"], "task": "query"},
                            timeout=EMBEDDER_PROBE_EMBED_TIMEOUT_SECONDS,
                        ),
                        timeout=EMBEDDER_PROBE_EMBED_TIMEOUT_SECONDS,
                    )
                # Busy only once the request has landed (as classify_embed_error
                # has it); a connect or pool timeout falls to the failure path.
                except (TimeoutError, httpx.ReadTimeout, httpx.WriteTimeout):
                    logger.info("Embedder health probe: %s", embedder_evidence.BUSY_NOTE)
                    embedder_evidence.record_busy()
                    return
                if r.status_code != 200:
                    failure = f"/embed returned HTTP {r.status_code}"
                else:
                    embeddings = r.json().get("embeddings")
                    ok = isinstance(embeddings, list) and len(embeddings) == 1 and bool(embeddings[0])
                    failure = None if ok else "/embed returned no vector"
    except Exception as e:
        # Logged by public_error under the reference the status quotes.
        embedder_evidence.record_failure(public_error(e, what="Embedder health check", log=logger))
        return
    if failure is None:
        embedder_evidence.record_success()
        return
    logger.error("Embedder health check failed: %s", failure)
    embedder_evidence.record_failure(failure)


@router.get("/system/health")
async def health_check(
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Check connectivity to Postgres and storage."""
    checks: dict[str, Any] = {}

    # PostgreSQL
    try:
        result = await session.execute(text("SELECT 1"))
        result.scalar()
        checks["postgres"] = "ok"
    except Exception as e:
        checks["postgres"] = f"error: {public_error(e, what='Postgres health check', log=logger)}"

    # Storage
    try:
        storage = get_storage()
        storage.bucket_exists("originals")
        checks["storage"] = "ok"
    except Exception as e:
        checks["storage"] = f"error: {public_error(e, what='Storage health check', log=logger)}"

    settings = get_settings()

    # Tika
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(f"{settings.tika_url}/tika", timeout=5)
            checks["tika"] = "ok" if r.status_code == 200 else f"error: HTTP {r.status_code}"
    except Exception as e:
        checks["tika"] = f"error: {public_error(e, what='Tika health check', log=logger)}"

    # Embedder: the last known verdict; old evidence waits briefly for a probe (_embedder_check)
    notes: dict[str, str] = {}
    checks["embedder"], embedder_note = await _embedder_check(settings.embedder_url)
    if embedder_note:
        notes["embedder"] = embedder_note

    # Reranker — only probed when enabled; disabled is not a degraded state
    if settings.reranker_enabled:
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(f"{settings.reranker_url}/health", timeout=5)
                checks["reranker"] = "ok" if r.status_code == 200 else f"error: HTTP {r.status_code}"
        except Exception as e:
            checks["reranker"] = f"error: {public_error(e, what='Reranker health check', log=logger)}"
    else:
        checks["reranker"] = "disabled"

    if settings.local_mcp_url:
        gateway_addr = _local_gateway_addr(settings.local_mcp_url)
        if gateway_addr is None:
            checks["local_https_gateway"] = "error: local_mcp_url must be HTTPS"
        elif gateway_addr == "not_probed":
            checks["local_https_gateway"] = "not_probed"
        else:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(*gateway_addr), timeout=2)
                writer.close()
                await writer.wait_closed()
                checks["local_https_gateway"] = "ok"
            except Exception as e:
                checks["local_https_gateway"] = (
                    f"error: {public_error(e, what='Local HTTPS gateway health check', log=logger)}"
                )

    from harbor_clerk.api.app import BUILD_HASH, build_version

    # "checking" (the embedder's first background probe has not landed) is not
    # a degraded state: nothing has failed yet.
    overall = all(v in ("ok", "disabled", "not_probed", "checking") for v in checks.values())
    return {
        "status": "healthy" if overall else "degraded",
        # Commit of the running build ("dev" outside a packaged app) and the
        # tag-derived version: "0.9.3" only for a clean build of the tagged
        # commit, "0.9.3+2.g887c3fb[.dirty]" past it, "0.9.3+unstamped" where
        # no build stamp exists (Docker, uv run). See build_version().
        "build": BUILD_HASH,
        "version": build_version(),
        "checks": checks,
        # Deployment-wide capabilities the frontend needs to know about. Kept
        # in the health response so it's fetched on app boot without a
        # separate round-trip — see frontend/src/hooks/useSystemConfig.ts.
        "allow_source_download": get_settings().allow_source_download,
        "enable_cli_access": get_settings().enable_cli_access,
        "local_mcp_url": settings.local_mcp_url or None,
        # Only present on macOS native (native_config_file is set). Returns
        # one of "installed", "installed_outdated", "not_installed". Absent
        # (None → omitted by frontend) on Docker/Linux where the shim concept
        # doesn't apply.
        "cli_shim_install_status": _cli_shim_install_status(),
        # Context for a check that is "ok" but not idle, e.g. an embedder too
        # busy to answer the probe. Never a degraded state; empty when quiet.
        "notes": notes,
    }


_PROCESSING_STATUSES: tuple[PipelineStatus, ...] = tuple(
    status for status in PipelineStatus if status not in (PipelineStatus.ready, PipelineStatus.error)
)
_COMPLETED_READY_STAGES: tuple[JobStage, ...] = (
    JobStage.extract,
    JobStage.chunk,
    JobStage.entities,
    JobStage.embed,
    JobStage.finalize,
)
_BACKGROUND_JOB_STAGES: tuple[JobStage, ...] = (JobStage.summarize,)


def _humanize_retry_at(retry_after_iso: str | None, now: datetime) -> str | None:
    """ "in about 4 minutes (14:05 UTC)" for a stored ISO retry time; None if absent or unreadable."""
    if not retry_after_iso:
        return None
    try:
        retry_at = datetime.fromisoformat(retry_after_iso)
    except ValueError:
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    seconds = (retry_at - now).total_seconds()
    clock = retry_at.astimezone(UTC).strftime("%H:%M UTC")
    if seconds <= 0:
        return "due now"
    if seconds < 60:
        return f"in under a minute ({clock})"
    minutes = round(seconds / 60)
    return f"in about {minutes} minute{'s' if minutes != 1 else ''} ({clock})"


@router.get("/system/status-summary")
async def status_summary(
    _admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """User-facing readiness and recovery summary for the Status page.

    This endpoint intentionally stays one layer above raw service diagnostics.
    It answers: what needs attention, what is processing, and where should the
    operator go next?
    """
    status_rows = (
        await session.execute(
            select(Document.pipeline_status, func.count())
            .where(Document.status == "active")
            .group_by(Document.pipeline_status)
        )
    ).all()
    pipeline_counts = {
        (row[0].value if isinstance(row[0], PipelineStatus) else str(row[0])): int(row[1]) for row in status_rows
    }
    active_documents = sum(pipeline_counts.values())
    stored_ready_documents = pipeline_counts.get(PipelineStatus.ready.value, 0)
    failed_documents = pipeline_counts.get(PipelineStatus.error.value, 0)
    pipeline_processing_documents = sum(pipeline_counts.get(status.value, 0) for status in _PROCESSING_STATUSES)

    job_rows = (
        await session.execute(
            select(IngestionJob.stage, IngestionJob.status, func.count())
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(Document.status == "active")
            .where(IngestionJob.pipeline_seq == Document.pipeline_seq)
            .group_by(IngestionJob.stage, IngestionJob.status)
        )
    ).all()
    job_counts: dict[str, int] = {}
    foreground_job_counts: dict[str, int] = {}
    summarizing_job_counts: dict[str, int] = {}
    for stage, status, count in job_rows:
        if status is None:
            continue
        status_key = status.value if isinstance(status, JobStatus) else str(status)
        stage_key = stage.value if isinstance(stage, JobStage) else str(stage)
        count_int = int(count)
        job_counts[status_key] = job_counts.get(status_key, 0) + count_int
        target_counts = summarizing_job_counts if stage_key == JobStage.summarize.value else foreground_job_counts
        target_counts[status_key] = target_counts.get(status_key, 0) + count_int
    live_processing_documents = (
        await session.execute(
            select(func.count(func.distinct(IngestionJob.doc_id)))
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
                IngestionJob.stage.not_in(_BACKGROUND_JOB_STAGES),
                IngestionJob.pipeline_seq == Document.pipeline_seq,
            )
        )
    ).scalar() or 0
    live_summarizing_documents = (
        await session.execute(
            select(func.count(func.distinct(IngestionJob.doc_id)))
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
                IngestionJob.stage == JobStage.summarize,
                IngestionJob.pipeline_seq == Document.pipeline_seq,
            )
        )
    ).scalar() or 0
    live_foreground_job_doc_ids = (
        select(IngestionJob.doc_id)
        .join(Document, Document.doc_id == IngestionJob.doc_id)
        .where(
            Document.status == "active",
            IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
            IngestionJob.stage.not_in(_BACKGROUND_JOB_STAGES),
            IngestionJob.pipeline_seq == Document.pipeline_seq,
        )
        .distinct()
    )
    completed_pipeline_doc_ids = (
        select(IngestionJob.doc_id)
        .join(Document, Document.doc_id == IngestionJob.doc_id)
        .where(
            Document.status == "active",
            IngestionJob.stage.in_(_COMPLETED_READY_STAGES),
            IngestionJob.status == JobStatus.done,
            IngestionJob.pipeline_seq == Document.pipeline_seq,
        )
        .group_by(IngestionJob.doc_id)
        .having(func.count(func.distinct(IngestionJob.stage)) == len(_COMPLETED_READY_STAGES))
    )
    completed_status_stale_documents = (
        await session.execute(
            select(func.count(Document.doc_id)).where(
                Document.status == "active",
                Document.pipeline_status.in_(_PROCESSING_STATUSES),
                Document.doc_id.not_in(live_foreground_job_doc_ids),
                Document.doc_id.in_(completed_pipeline_doc_ids),
            )
        )
    ).scalar() or 0
    stranded_documents = (
        await session.execute(
            select(func.count(Document.doc_id)).where(
                Document.status == "active",
                Document.pipeline_status.in_(_PROCESSING_STATUSES),
                Document.doc_id.not_in(live_foreground_job_doc_ids),
                Document.doc_id.not_in(completed_pipeline_doc_ids),
            )
        )
    ).scalar() or 0
    ready_documents = stored_ready_documents + int(completed_status_stale_documents)

    # Only an unmounted Docker mount is an access failure (`folder_is_unavailable`); the watcher's
    # reasons (root missing, unreadable or empty) are reported per reason as informational notes.
    folder_reason_rows = (
        await session.execute(
            select(WatchedFolder.unavailable_reason, func.count(WatchedFolder.folder_id)).group_by(
                WatchedFolder.unavailable_reason
            )
        )
    ).all()
    watched_folders = sum(int(n) for _reason, n in folder_reason_rows)
    unavailable_folders = sum(int(n) for reason, n in folder_reason_rows if folder_is_unavailable(reason))
    folder_notes = {
        reason: int(n) for reason, n in folder_reason_rows if reason is not None and not folder_is_unavailable(reason)
    }

    ner_skipped_documents = (
        await session.execute(
            select(func.count(func.distinct(IngestionJob.doc_id)))
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.stage == JobStage.entities,
                IngestionJob.pipeline_seq == Document.pipeline_seq,
                IngestionJob.metrics["reason"].astext == "spacy_unavailable",
            )
        )
    ).scalar() or 0
    failed_summarize_jobs = (
        await session.execute(
            select(func.count(func.distinct(IngestionJob.doc_id)))
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.stage == JobStage.summarize,
                IngestionJob.status == JobStatus.error,
                IngestionJob.pipeline_seq == Document.pipeline_seq,
            )
        )
    ).scalar() or 0
    blocked_summarize_row = (
        await session.execute(
            select(
                func.count(func.distinct(IngestionJob.doc_id)),
                func.min(IngestionJob.metrics["retry_after"].astext),
            )
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.stage == JobStage.summarize,
                IngestionJob.status == JobStatus.queued,
                IngestionJob.pipeline_seq == Document.pipeline_seq,
                IngestionJob.metrics["reason"].astext == "apple_intelligence_unavailable",
            )
        )
    ).one()
    blocked_summarize_jobs = int(blocked_summarize_row[0] or 0)
    next_summarize_retry_at = blocked_summarize_row[1]
    # Embeds deferred because the embedder could not serve them (worker/entry.py,
    # #619): queued, so they would otherwise count only as "processing" while
    # the embedder is down.
    from harbor_clerk.worker.pipeline import EMBED_RETRY_REASON

    blocked_embed_row = (
        await session.execute(
            select(
                func.count(func.distinct(IngestionJob.doc_id)),
                # The next retry among those still waiting: a running row's
                # retry_after is the past one that let it be claimed.
                func.min(IngestionJob.metrics["retry_after"].astext).filter(IngestionJob.status == JobStatus.queued),
                func.count(func.distinct(IngestionJob.doc_id)).filter(IngestionJob.status == JobStatus.queued),
            )
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.stage == JobStage.embed,
                # Running too: a deferred embed being retried still carries its
                # retry state, and counting only queued rows made the item
                # vanish and reappear with every retry.
                IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
                IngestionJob.pipeline_seq == Document.pipeline_seq,
                IngestionJob.metrics["reason"].astext == EMBED_RETRY_REASON,
            )
        )
    ).one()
    blocked_embed_jobs = int(blocked_embed_row[0] or 0)
    next_embed_retry_at = blocked_embed_row[1]
    waiting_embed_jobs = int(blocked_embed_row[2] or 0)

    now = datetime.now(UTC)
    running_jobs = (
        (
            await session.execute(
                select(IngestionJob)
                .join(Document, Document.doc_id == IngestionJob.doc_id)
                .where(
                    Document.status == "active",
                    IngestionJob.status == JobStatus.running,
                    IngestionJob.pipeline_seq == Document.pipeline_seq,
                )
            )
        )
        .scalars()
        .all()
    )
    # The definition both reapers recover by, so "stuck" here is what "Recover stuck jobs" requeues.
    from harbor_clerk.worker.pipeline import is_orphaned_running_job

    stuck_jobs = [job for job in running_jobs if is_orphaned_running_job(now, job)]

    failed_docs = (
        (
            await session.execute(
                select(Document)
                .where(Document.status == "active", Document.pipeline_status == PipelineStatus.error)
                .order_by(Document.updated_at.desc())
                .limit(8)
            )
        )
        .scalars()
        .all()
    )
    failed_doc_ids = [doc.doc_id for doc in failed_docs]
    failed_jobs_by_doc: dict[uuid.UUID, list[IngestionJob]] = {}
    if failed_doc_ids:
        error_jobs = (
            (
                await session.execute(
                    select(IngestionJob)
                    .join(Document, Document.doc_id == IngestionJob.doc_id)
                    .where(
                        IngestionJob.doc_id.in_(failed_doc_ids),
                        IngestionJob.status == JobStatus.error,
                        IngestionJob.pipeline_seq == Document.pipeline_seq,
                    )
                    .order_by(IngestionJob.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
        for job in error_jobs:
            failed_jobs_by_doc.setdefault(job.doc_id, []).append(job)

    recent_failed_documents = []
    for doc in failed_docs:
        # The stage whose error failed the document: summarize runs beside embed and
        # entities, so the newest error job may be a background stage's (#555).
        candidates = failed_jobs_by_doc.get(doc.doc_id, [])
        # A cancel or queue clear writes one text on every job, summarize included, so among
        # the exact matches a gating stage wins; summarize only when it is the only match.
        matches = [j for j in candidates if doc.error and j.error == doc.error]
        gating = [j for j in candidates if j.stage not in _BACKGROUND_JOB_STAGES]
        failed_job = next(
            (j for j in matches if j.stage not in _BACKGROUND_JOB_STAGES),
            matches[0] if matches else (gating[0] if gating else (candidates[0] if candidates else None)),
        )
        error = doc.error or (failed_job.error if failed_job else None)
        recent_failed_documents.append(
            {
                "doc_id": str(doc.doc_id),
                "title": doc.title,
                "canonical_filename": doc.canonical_filename,
                "pipeline_status": doc.pipeline_status.value,
                "error": error,
                # Every document here is in `error` (the query filters on it): the list's rule.
                "error_info": ErrorInfo.from_explanation(explain_failure(error)),
                "failed_stage": failed_job.stage.value if failed_job else None,
                "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
            }
        )
    # Admin-only today; redacted like every document-shaped payload all the same.
    recent_failed_documents = redact_paths_for_principal(recent_failed_documents, _admin)

    processing_docs = (
        await session.execute(
            select(
                Document,
                IngestionJob.stage,
                IngestionJob.status,
            )
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
                IngestionJob.stage.not_in(_BACKGROUND_JOB_STAGES),
                IngestionJob.pipeline_seq == Document.pipeline_seq,
            )
            .order_by(IngestionJob.started_at.desc().nullslast(), IngestionJob.created_at.desc())
            .limit(5)
        )
    ).all()
    recent_processing_documents = [
        {
            "doc_id": str(doc.doc_id),
            "title": doc.title,
            "canonical_filename": doc.canonical_filename,
            "pipeline_status": doc.pipeline_status.value,
            "processing_stage": stage.value,
            "job_status": status.value,
            "updated_at": doc.updated_at.isoformat() if doc.updated_at else None,
        }
        for doc, stage, status in processing_docs
    ]

    needs_attention: list[dict[str, Any]] = []
    if failed_documents:
        needs_attention.append(
            {
                "kind": "failed_documents",
                "severity": "error",
                "title": "Documents failed ingest",
                "detail": f"{failed_documents} active document{'s' if failed_documents != 1 else ''} need review.",
                "count": failed_documents,
                "action_label": "Review failed documents",
                "action_href": "/docs?pipeline_status=error",
            }
        )
    if stuck_jobs:
        needs_attention.append(
            {
                "kind": "stuck_jobs",
                "severity": "error",
                "title": "Processing jobs may be stuck",
                "detail": f"{len(stuck_jobs)} running job{'s' if len(stuck_jobs) != 1 else ''} appear stale.",
                "count": len(stuck_jobs),
                "action_label": "Recover stuck jobs",
                "action_kind": "reaper",
            }
        )
    if unavailable_folders:
        needs_attention.append(
            {
                "kind": "folder_access",
                "severity": "error",
                "title": "Folder access needs repair",
                "detail": (
                    f"{unavailable_folders} watched folder{'s are' if unavailable_folders != 1 else ' is'} "
                    "unmounted: the mount under WATCH_ROOT is gone."
                ),
                "count": unavailable_folders,
                "action_label": "Open Folders",
                "action_href": "/folders",
            }
        )
    if stranded_documents:
        needs_attention.append(
            {
                "kind": "stranded_pipeline_state",
                "severity": "warning",
                "title": "Some documents are marked processing without active jobs",
                "detail": (
                    f"{stranded_documents} active document{'s' if stranded_documents != 1 else ''} "
                    "have an in-progress pipeline state but no queued or running ingest job. "
                    "They may need reprocessing or cleanup if they do not clear after the current queue finishes."
                ),
                "count": int(stranded_documents),
                "action_label": "Open maintenance",
                "action_href": "/settings/maintenance",
            }
        )
    if completed_status_stale_documents:
        needs_attention.append(
            {
                "kind": "completed_status_stale",
                "severity": "warning",
                "title": "Completed documents need status cleanup",
                "detail": (
                    f"{completed_status_stale_documents} active document"
                    f"{'s' if completed_status_stale_documents != 1 else ''} completed ingest but still "
                    "show an in-progress document status. Search is available; repair statuses to normalize "
                    "the document list and queue counters."
                ),
                "count": int(completed_status_stale_documents),
                "action_label": "Repair statuses",
                "action_kind": "repair_completed_statuses",
            }
        )
    if failed_summarize_jobs:
        summary_label = "document summary" if failed_summarize_jobs == 1 else "document summaries"
        needs_attention.append(
            {
                "kind": "summary_generation_failed",
                "severity": "warning",
                "title": "Summaries failed to generate",
                "detail": (
                    f"{failed_summarize_jobs} {summary_label} failed to generate. "
                    "Documents remain searchable; check the summary backend, then retry summaries."
                ),
                "count": int(failed_summarize_jobs),
                "action_label": "Open maintenance",
                "action_href": "/settings/maintenance",
            }
        )
    if blocked_summarize_jobs:
        summary_label = "summary job" if blocked_summarize_jobs == 1 else "summary jobs"
        retry_detail = f" Next retry is scheduled around {next_summarize_retry_at}." if next_summarize_retry_at else ""
        needs_attention.append(
            {
                "kind": "summary_generation_blocked",
                "severity": "warning",
                "title": "Apple Intelligence summaries are paused",
                "detail": (
                    f"{blocked_summarize_jobs} {summary_label} are waiting because Apple Intelligence is unavailable. "
                    f"Harbor Clerk will retry automatically with backoff.{retry_detail}"
                ),
                "count": blocked_summarize_jobs,
                "action_label": "Open Models",
                "action_href": "/settings/models",
            }
        )
    if blocked_embed_jobs:
        embed_label = "document is" if blocked_embed_jobs == 1 else "documents are"
        when = _humanize_retry_at(next_embed_retry_at, datetime.now(UTC))
        retry_detail = f" The next retry is {when}." if when else ""
        # "Failing" only when the embedder's current verdict says so: a deferred
        # embed outlives the outage that deferred it, and once the embedder is
        # back the retry is just waiting for its time.
        embedder_verdict = embedder_evidence.verdict()
        embedder_failing = embedder_verdict is not None and embedder_verdict[0].startswith("error")
        if waiting_embed_jobs and embedder_failing:
            title = "Embedding is paused: the embedding service is failing"
            detail = (
                f"{blocked_embed_jobs} {embed_label} waiting for the embedding service. Until they are embedded, "
                "search finds them by keyword only. Harbor Clerk will retry automatically with backoff."
                f"{retry_detail}"
            )
        elif waiting_embed_jobs:
            documents = "document" if blocked_embed_jobs == 1 else "documents"
            title = f"Embedding of {blocked_embed_jobs} {documents} is being retried"
            detail = (
                f"{blocked_embed_jobs} {embed_label} waiting to be embedded again after an earlier embedder failure. "
                f"Until they are embedded, search finds them by keyword only.{retry_detail}"
            )
        else:
            # Every deferred embed is being retried right now, and a retry of a
            # large document can run for many minutes while it succeeds: say
            # what is happening, without claiming the service is failing.
            title = "Embedding is retrying after an embedder outage"
            detail = (
                f"{blocked_embed_jobs} {embed_label} being embedded again after an earlier embedder outage. "
                "Until they finish, search finds them by keyword only."
            )
        needs_attention.append(
            {
                "kind": "embedding_blocked",
                "severity": "warning",
                "title": title,
                "detail": detail,
                "count": blocked_embed_jobs,
                "action_label": "Open diagnostics",
                "action_href": "/settings/diagnostics",
            }
        )
    if ner_skipped_documents:
        needs_attention.append(
            {
                "kind": "entity_extraction_skipped",
                "severity": "warning",
                "title": "Entity extraction skipped some documents",
                "detail": (
                    f"{ner_skipped_documents} document{'s' if ner_skipped_documents != 1 else ''} "
                    "were processed while spaCy NER models were unavailable. Search still works, "
                    "but entity filters and Explore may be incomplete. If NER models are installed now, "
                    "open Maintenance and reprocess to populate entities."
                ),
                "count": int(ner_skipped_documents),
                "action_label": "Open maintenance",
                "action_href": "/settings/maintenance",
            }
        )

    state = "ready"
    if needs_attention:
        state = "needs_attention"
    elif (
        live_processing_documents
        or live_summarizing_documents
        or foreground_job_counts.get(JobStatus.queued.value, 0)
        or foreground_job_counts.get(JobStatus.running.value, 0)
        or summarizing_job_counts.get(JobStatus.queued.value, 0)
        or summarizing_job_counts.get(JobStatus.running.value, 0)
    ):
        state = "processing"

    return {
        "state": state,
        "counts": {
            "active_documents": active_documents,
            "ready_documents": ready_documents,
            "stored_ready_documents": stored_ready_documents,
            "processing_documents": int(live_processing_documents),
            "summarizing_documents": int(live_summarizing_documents),
            "pipeline_processing_documents": pipeline_processing_documents,
            "stranded_documents": int(stranded_documents),
            "completed_status_stale_documents": int(completed_status_stale_documents),
            "failed_documents": failed_documents,
            "queued_jobs": foreground_job_counts.get(JobStatus.queued.value, 0),
            "running_jobs": foreground_job_counts.get(JobStatus.running.value, 0),
            "summarizing_queued_jobs": summarizing_job_counts.get(JobStatus.queued.value, 0),
            "summarizing_running_jobs": summarizing_job_counts.get(JobStatus.running.value, 0),
            "total_queued_jobs": job_counts.get(JobStatus.queued.value, 0),
            "total_running_jobs": job_counts.get(JobStatus.running.value, 0),
            "failed_jobs": job_counts.get(JobStatus.error.value, 0),
            "watched_folders": watched_folders,
            "unavailable_folders": unavailable_folders,
            # Informational, never in needs_attention: {reason: count} for the watcher's reasons
            # (root_missing, root_unreadable, root_empty). The folder's documents stay searchable.
            "folder_notes": folder_notes,
            "ner_skipped_documents": int(ner_skipped_documents),
            "failed_summarize_jobs": int(failed_summarize_jobs),
            "blocked_summarize_jobs": blocked_summarize_jobs,
            "blocked_embed_jobs": blocked_embed_jobs,
            "stuck_jobs": len(stuck_jobs),
        },
        "needs_attention": needs_attention,
        "recent_failed_documents": recent_failed_documents,
        "recent_processing_documents": recent_processing_documents,
    }


@router.get("/system/stats")
async def system_stats(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Return per-service performance/health stats (admin only)."""
    result: dict[str, Any] = {}

    # ── PostgreSQL stats ──
    try:
        row = await session.execute(text("SELECT pg_database_size(current_database()) AS db_size"))
        db_size = row.scalar() or 0

        row = await session.execute(text("SELECT count(*) FROM pg_stat_activity WHERE state IS NOT NULL"))
        active_conns = row.scalar() or 0

        row = await session.execute(
            text(
                "SELECT sum(heap_blks_hit)::float "
                "/ nullif(sum(heap_blks_hit + heap_blks_read), 0) "
                "FROM pg_statio_user_tables"
            )
        )
        cache_hit = row.scalar()

        row = await session.execute(text("SELECT count(*) FROM chunks"))
        total_chunks = row.scalar() or 0

        row = await session.execute(text("SELECT coalesce(sum(n_dead_tup), 0) FROM pg_stat_user_tables"))
        dead_tuples = row.scalar() or 0

        result["postgres"] = {
            "db_size_mb": round(db_size / (1024 * 1024), 1),
            "active_connections": int(active_conns),
            "cache_hit_ratio": round(float(cache_hit), 4) if cache_hit is not None else None,
            "total_chunks": int(total_chunks),
            "dead_tuples": int(dead_tuples),
        }
    except Exception as e:
        result["postgres"] = {"error": public_error(e, what="Collecting Postgres stats", log=logger)}

    # ── Embedding coverage (active documents) ──
    # Chunks without a vector are invisible to semantic search. After #685 the
    # only way to learn that 29% of a corpus had none was to query Postgres.
    # The same aggregate search's corpus coverage reads (embedding_coverage.py).
    try:
        result["embeddings"] = await embedding_coverage_counts(session)
    except Exception as e:
        result["embeddings"] = {"error": public_error(e, what="Collecting embedding coverage", log=logger)}

    # ── Queue stats (from ingestion_jobs table) ──
    try:
        from harbor_clerk.worker.pipeline import STAGE_CONFIG

        rows = (
            await session.execute(
                select(IngestionJob.stage, IngestionJob.status, func.count())
                .join(Document, IngestionJob.doc_id == Document.doc_id)
                .where(IngestionJob.status.in_((JobStatus.queued, JobStatus.running)))
                .where(IngestionJob.pipeline_seq == Document.pipeline_seq)
                .where(Document.status == "active")
                .group_by(IngestionJob.stage, IngestionJob.status)
            )
        ).all()
        queue_stats = {
            "io_queued": 0,
            "io_running": 0,
            "cpu_queued": 0,
            "cpu_running": 0,
            "llm_queued": 0,
            "llm_running": 0,
        }
        for stage, status, count in rows:
            stage_enum = stage if isinstance(stage, JobStage) else JobStage(str(stage))
            status_key = status.value if isinstance(status, JobStatus) else str(status)
            if status_key not in ("queued", "running"):
                continue
            queue_name = STAGE_CONFIG[stage_enum][0]
            stat_key = f"{queue_name}_{status_key}"
            if stat_key in queue_stats:
                queue_stats[stat_key] += int(count)
        result["queues"] = queue_stats
    except Exception as e:
        result["queues"] = {"error": public_error(e, what="Collecting queue stats", log=logger)}

    # ── Storage stats ──
    try:
        storage = get_storage()
        objects = storage.list_objects("originals", recursive=True)
        obj_count = len(objects)
        total_size = sum(o["size"] for o in objects)
        result["storage"] = {
            "object_count": obj_count,
            "total_size_mb": round(total_size / (1024 * 1024), 1),
        }
    except Exception as e:
        result["storage"] = {"error": public_error(e, what="Collecting storage stats", log=logger)}

    return result


@router.post("/system/purge-run")
async def purge_run(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Hard-delete documents soft-deleted more than 60 days ago, including MinIO objects."""
    cutoff = datetime.now(UTC) - timedelta(days=60)

    result = await session.execute(
        select(Document).where(
            Document.status == "deleted",
            Document.updated_at < cutoff,
        )
    )
    docs = result.scalars().all()

    if not docs:
        return {"purged": 0}

    storage = get_storage()
    purged = 0

    for doc in docs:
        # Delete stored object if present
        if doc.original_bucket and doc.original_object_key:
            try:
                storage.remove_object(doc.original_bucket, doc.original_object_key)
            except Exception as e:
                logger.warning(
                    "Failed to delete object %s/%s: %s",
                    doc.original_bucket,
                    log_safe(doc.original_object_key),
                    log_safe(e),
                )

        # Cascade delete child rows (FK cascades handle most, but explicit for clarity)
        await session.execute(delete(Chunk).where(Chunk.doc_id == doc.doc_id))
        await session.execute(delete(DocumentPage).where(DocumentPage.doc_id == doc.doc_id))
        await session.execute(delete(IngestionJob).where(IngestionJob.doc_id == doc.doc_id))
        await session.delete(doc)
        purged += 1

    await log_audit(
        session,
        user_id=admin.id,
        action="purge_run",
        detail={"purged_count": purged},
    )
    await session.commit()

    logger.info("Purged %d documents", purged)
    return {"purged": purged}


@router.post("/system/reaper-run")
async def reaper_run(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Requeue orphaned ingestion jobs (running, worker gone), as the background reaper does.

    Which jobs, and how, is ``worker/pipeline.py``'s (``requeue_orphaned_jobs``),
    shared with the background reaper and the status summary's stuck count.
    ``reaped`` counts the rows actually requeued.
    """
    from harbor_clerk.worker.pipeline import announce_requeued_jobs, requeue_orphaned_jobs

    requeued = await requeue_orphaned_jobs(session, datetime.now(UTC))
    reaped = len(requeued)
    await log_audit(
        session,
        user_id=admin.id,
        action="reaper_run",
        detail={"reaped_count": reaped},
    )
    await session.commit()
    try:
        await asyncio.to_thread(announce_requeued_jobs, requeued)
    except Exception:
        # Committed: the jobs are queued and a worker claims them at its idle poll. Not a 500.
        logger.exception("Reaper: announcing %d requeued jobs failed", reaped)

    logger.info("Reaped %d orphan jobs", reaped)
    return {"reaped": reaped}


@router.post("/system/repair-completed-statuses")
async def repair_completed_statuses(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Mark finalized active documents ready when only the document status is stale."""
    live_job_doc_ids = (
        select(IngestionJob.doc_id)
        .join(Document, Document.doc_id == IngestionJob.doc_id)
        .where(
            Document.status == "active",
            IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
            IngestionJob.pipeline_seq == Document.pipeline_seq,
        )
        .distinct()
    )

    completed_pipeline_doc_ids = (
        select(IngestionJob.doc_id)
        .join(Document, Document.doc_id == IngestionJob.doc_id)
        .where(
            Document.status == "active",
            IngestionJob.stage.in_(_COMPLETED_READY_STAGES),
            IngestionJob.status == JobStatus.done,
            IngestionJob.pipeline_seq == Document.pipeline_seq,
        )
        .group_by(IngestionJob.doc_id)
        .having(func.count(func.distinct(IngestionJob.stage)) == len(_COMPLETED_READY_STAGES))
    )
    docs = (
        (
            await session.execute(
                select(Document).where(
                    Document.status == "active",
                    Document.pipeline_status.in_(_PROCESSING_STATUSES),
                    Document.doc_id.not_in(live_job_doc_ids),
                    Document.doc_id.in_(completed_pipeline_doc_ids),
                )
            )
        )
        .scalars()
        .all()
    )

    for doc in docs:
        doc.pipeline_status = PipelineStatus.ready
        doc.error = None

    await log_audit(
        session,
        user_id=admin.id,
        action="repair_completed_statuses",
        detail={"repaired_count": len(docs)},
    )
    await session.commit()

    logger.info("Repaired %d completed document statuses", len(docs))
    return {"repaired": len(docs)}


@router.post("/system/recompute-topics")
async def recompute_topics_endpoint(
    admin: Principal = Depends(require_admin),
):
    """Trigger topic recomputation as a fire-and-forget background task.

    BERTopic + numba JIT is CPU-intensive (minutes on first run).
    Returns immediately; check /stats/topics for results.
    """
    import asyncio

    from harbor_clerk.topics import recompute_topics

    asyncio.create_task(recompute_topics())
    return {"status": "started", "message": "Topic computation running in background. Check /stats/topics for results."}


async def _lock_documents_with_active_jobs(session: AsyncSession) -> list[uuid.UUID]:
    """Lock (FOR NO KEY UPDATE), in doc_id order, every active document with a queued or running job of its generation."""
    active_job = (
        select(IngestionJob.job_id)
        .where(
            IngestionJob.doc_id == Document.doc_id,
            IngestionJob.status.in_([JobStatus.queued, JobStatus.running]),
            IngestionJob.pipeline_seq == Document.pipeline_seq,
        )
        .exists()
    )
    result = await session.execute(
        select(Document.doc_id)
        .where(Document.status == "active", active_job)
        .order_by(Document.doc_id)
        .with_for_update(key_share=True)
    )
    return list(result.scalars().all())


def _locked_doc_ids_param(doc_ids: list[uuid.UUID]):
    """``doc_ids`` as one ``uuid[]`` bind parameter, however many there are."""
    return bindparam("locked_doc_ids", value=doc_ids, type_=ARRAY(PG_UUID(as_uuid=True)))


@router.post("/system/clear-queue")
async def clear_queue(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Cancel all queued and running ingestion jobs, reset documents to their last stable state.

    Use when the queue is in a bad state from bugs/restarts and needs a clean slate.
    Does NOT delete documents or re-trigger ingestion — just clears stuck jobs.
    """
    # Lock the affected documents first, in a fixed order, before any job row
    # (worker.pipeline.DOC_BEFORE_JOB_LOCK_ORDER): the job updates below
    # autoflush before the documents are written. Only the locked documents'
    # jobs are cancelled: a job queued after the lock (an advance enqueuing the
    # next stage) belongs to a document this transaction does not hold. The
    # ids go as one uuid[] parameter: an expanding IN sends one bind parameter
    # per id, and asyncpg refuses more than 32767, which is the backlog this
    # route exists to clear.
    locked_doc_ids = await _lock_documents_with_active_jobs(session)

    # Cancel all queued/running jobs
    result = await session.execute(
        select(IngestionJob)
        .join(Document, Document.doc_id == IngestionJob.doc_id)
        .where(
            IngestionJob.doc_id == any_(_locked_doc_ids_param(locked_doc_ids)),
            Document.status == "active",
            IngestionJob.status.in_([JobStatus.queued, JobStatus.running]),
            IngestionJob.pipeline_seq == Document.pipeline_seq,
        )
    )
    jobs = result.scalars().all()
    cancelled = 0
    doc_ids_affected: set[uuid.UUID] = set()
    for job in jobs:
        job.status = JobStatus.error
        job.error = "Cancelled by admin (queue clear)"
        doc_ids_affected.add(job.doc_id)
        cancelled += 1

    # Reset affected documents: if finalize completed, set ready; otherwise error
    for did in doc_ids_affected:
        doc = await session.get(Document, did)
        if doc and doc.pipeline_status not in (PipelineStatus.ready, PipelineStatus.error):
            fin_result = await session.execute(
                select(IngestionJob).where(
                    IngestionJob.doc_id == did,
                    IngestionJob.stage == JobStage.finalize,
                    IngestionJob.status == JobStatus.done,
                    IngestionJob.pipeline_seq == doc.pipeline_seq,
                )
            )
            if fin_result.scalar_one_or_none():
                doc.pipeline_status = PipelineStatus.ready
            else:
                doc.pipeline_status = PipelineStatus.error
                doc.error = "Queue cleared before pipeline completed"

    await log_audit(session, user_id=admin.id, action="clear_queue", detail={"cancelled": cancelled})
    await session.commit()

    logger.info("Queue cleared: %d jobs cancelled, %d documents affected", cancelled, len(doc_ids_affected))
    return {"cancelled": cancelled, "versions_affected": len(doc_ids_affected)}


@router.post("/system/run-migrations")
async def run_migrations(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Run alembic upgrade head. Returns current schema version after completion.

    Refuses (409) while another migration run holds the migration lock, instead of queueing a
    second run behind it. Audited once per request with its outcome: ok, error, timeout, busy or
    cancelled.
    """
    from harbor_clerk import migration_session

    # "cancelled" stays only if the request task is cancelled in-process (an asyncio cancellation:
    # a BaseException, so not the `except Exception` below).
    audit: dict[str, Any] = {"outcome": "cancelled", "version": None}
    try:
        if await migration_session.migration_lock_holder(session) is not None:
            audit.update(outcome="busy", version=await _schema_version(session))
            raise HTTPException(
                status_code=409, detail="Another migration run is in progress; try again when it has finished."
            )
        # End this request's transaction before alembic starts (the session require_admin
        # authenticated with, cached per request): an idle-in-transaction session holds a snapshot,
        # and CREATE INDEX CONCURRENTLY (0008) waits for every older snapshot in the database, so
        # alembic would wait on this very request until the deadline.
        await session.commit()

        session_name = migration_session.unique_application_name()
        proc = _start_alembic(session_name)
        finished = False
        try:
            try:
                _stdout, stderr = await asyncio.to_thread(proc.communicate, timeout=MIGRATION_TIMEOUT_SECONDS)
                finished = True
            except subprocess.TimeoutExpired:
                stop = await asyncio.shield(_stop_alembic(proc, session_name))
                audit.update(outcome="busy" if stop.queued else "timeout", version=stop.version)
                raise HTTPException(status_code=504, detail=_timeout_detail(stop)) from None
        finally:
            if not finished and proc.returncode is None:
                # Any other way out (the request task cancelled in-process, an error): alembic must
                # not outlive the request, nor its backend keep a lock. Shielded, so a second
                # cancellation does not interrupt the cleanup. A client disconnect does not cancel
                # this handler, and a forced exit (SIGKILL of the API) skips this too: the orphaned
                # alembic then finishes on its own, and the next runner waits for its lock.
                stop = await asyncio.shield(_stop_alembic(proc, session_name))
                audit["version"] = stop.version
        if proc.returncode != 0:
            audit.update(outcome="error", version=await _schema_version(session))
            # alembic's stderr is a traceback: it goes to the log, and the response quotes where.
            ref = error_ref()
            logger.error("Migration failed [ref %s]; alembic's output:\n%s", ref, (stderr or "")[-4000:])
            raise HTTPException(
                status_code=500, detail=f"Migration failed (ref {ref}); alembic's output is in the server log."
            )

        version = await _schema_version(session)
        audit.update(outcome="ok", version=version)
        return {"status": "ok", "schema_version": version}
    except HTTPException:
        raise
    except Exception:
        # Anything else that failed (alembic could not be started, the pre-check query, ...).
        audit["outcome"] = "error"
        raise
    finally:
        await asyncio.shield(_audit_run(session, admin.id, audit))


async def _audit_run(session: AsyncSession, user_id, detail: dict[str, Any]) -> None:
    """The run's audit row, on every path; never raises (an audit failure must not mask the outcome)."""
    try:
        await log_audit(session, user_id=user_id, action="run_migrations", detail=detail)
        await session.commit()
    except Exception:
        logger.exception("Could not audit the migration run (%s)", detail)


# How long the timeout path waits for the cancelled backends to exit before reporting.
MIGRATION_CANCEL_WAIT_SECONDS = 10.0
# Connect timeout of the dedicated connection that cancels a run.
STOP_CONNECT_TIMEOUT_SECONDS = 10.0
# lock_timeout for reading alembic_version after a cancelled run.
SCHEMA_VERSION_LOCK_TIMEOUT = "5s"


def _start_alembic(session_name: str) -> subprocess.Popen:
    """``alembic upgrade head`` in a child process whose database session carries ``session_name``."""
    from harbor_clerk.migration_session import APPLICATION_NAME_ENV

    return subprocess.Popen(
        # This interpreter, not whichever "python" is first on PATH.
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "DATABASE_URL": get_settings().database_url, APPLICATION_NAME_ENV: session_name},
    )


@dataclass(frozen=True)
class _Stopped:
    """What stopping a run established; ``error`` is set when the cancel could not be confirmed.
    ``queued``: another run held the migration lock, so this one had only been waiting for it."""

    sessions: int = 0
    exited: bool = False
    version: str = "unknown"
    error: str | None = None
    queued: bool = False


async def _stop_alembic(proc: subprocess.Popen, session_name: str) -> _Stopped:
    """Kill alembic, cancel every backend carrying its name, wait for them to exit, read the version.

    Killing the client does not stop its backend: a statement already sent (0009's table rewrite)
    runs to its end under its locks and only then rolls back. Never raises: a failure is reported
    in the result.
    """
    from harbor_clerk.migration_session import cancel_backends, migration_lock_holder, wait_for_exit

    try:
        proc.kill()
    except ProcessLookupError:
        pass
    engine = None
    try:
        await asyncio.to_thread(proc.wait)
        _close_pipes(proc)
        # A connection of its own, not the API pool: the deadline fires exactly when requests are
        # queued behind the rewrite, each holding a pooled connection, so the pool is likely
        # exhausted and its checkout would wait out the pool timeout while the lock stays held.
        engine = create_async_engine(
            get_settings().database_url, poolclass=NullPool, connect_args={"timeout": STOP_CONNECT_TIMEOUT_SECONDS}
        )
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            # Past the route's pre-check, a run can still start just behind another and spend the
            # whole deadline polling for the lock: then the lock's holder is someone else.
            holder = await migration_lock_holder(db)
            queued = holder is not None and holder != session_name
            await db.rollback()
            cancelled = await cancel_backends(db, session_name)
            await db.commit()
            exited = await wait_for_exit(db, session_name, seconds=MIGRATION_CANCEL_WAIT_SECONDS)
            version = await _schema_version(db)
    except Exception as exc:
        what = f"Cancelling the migration run {session_name}"
        return _Stopped(error=public_error(exc, what=what, log=logger, traceback=True))
    finally:
        if engine is not None:
            await engine.dispose()
    logger.warning(
        "Stopped migration run %s: %d session(s) cancelled (%d backend(s)); exited=%s; schema at %s",
        session_name,
        cancelled.sessions,
        cancelled.backends,
        exited,
        version,
    )
    return _Stopped(sessions=cancelled.sessions, exited=exited, version=version, queued=queued)


def _close_pipes(proc: subprocess.Popen) -> None:
    """Close the killed child's pipes (communicate() did not finish, so nothing else will)."""
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:  # a reader thread may still be draining it; the fd goes with the object
                pass


def _timeout_detail(stop: _Stopped) -> str:
    prefix = f"Migration timed out after {MIGRATION_TIMEOUT_SECONDS}s"
    if stop.error is not None:
        return (
            f"{prefix}; it was killed, but cancelling its database session could not be confirmed "
            f"({stop.error}; the server log has the detail). A search may wait until it ends. Restart the app (or the API container) to finish the migration at startup."
        )
    still = "" if stop.exited else " (still stopping)"
    if stop.queued:
        return (
            f"{prefix} waiting for another migration run, which is still in progress; this run was "
            f"stopped before it started and changed nothing ({stop.sessions} database session(s) stopped{still}). "
            f"The database is at revision {stop.version}. Try again when the other run has finished."
        )
    head = _expected_schema_head()
    if head is not None and stop.version == head:
        return (
            f"{prefix}, but it had already committed: the migration completed, and the database is at "
            f"revision {stop.version} ({stop.sessions} database session(s) stopped{still})."
        )
    return (
        f"{prefix} and was cancelled ({stop.sessions} database session(s) stopped{still}); the database "
        f"is at revision {stop.version}. Restart the app (or the API container) to finish the migration at startup."
    )


def _expected_schema_head() -> str | None:
    from harbor_clerk.api.app import _get_expected_schema_version

    return _get_expected_schema_version()


async def _schema_version(db: AsyncSession) -> str:
    """The committed alembic revision, or "unknown" (no row, or alembic_version locked too long)."""
    try:
        await db.execute(text(f"SET LOCAL lock_timeout = '{SCHEMA_VERSION_LOCK_TIMEOUT}'"))
        row = (await db.execute(text("SELECT version_num FROM alembic_version"))).first()
    except DBAPIError:
        await db.rollback()
        return "unknown"
    await db.rollback()
    return row[0] if row else "unknown"


async def _notify_bulk_queue(session: AsyncSession, queue_name: str, count: int) -> None:
    if count <= 0:
        return
    await session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": f"job_enqueued_{queue_name}", "payload": "bulk"},
    )


async def _bulk_queue_reprocess_all(session: AsyncSession) -> int:
    """Reset all active docs and queue extract with set-based DB work."""
    result = await session.execute(
        text(
            """
            WITH target_docs AS (
                UPDATE documents
                SET pipeline_status = 'extracting'::pipeline_status,
                    pipeline_seq = COALESCE(pipeline_seq, 0) + 1,
                    error = NULL
                WHERE status = 'active'
                RETURNING doc_id, pipeline_seq
            ),
            deleted_other_jobs AS (
                DELETE FROM ingestion_jobs AS job
                USING target_docs
                WHERE job.doc_id = target_docs.doc_id
                  AND job.stage <> 'extract'::job_stage
                RETURNING job.job_id
            ),
            queued_extract AS (
                INSERT INTO ingestion_jobs (
                    doc_id,
                    stage,
                    status,
                    pipeline_seq,
                    progress_current,
                    progress_total,
                    metrics,
                    priority,
                    error,
                    created_at,
                    started_at,
                    finished_at,
                    heartbeat_at
                )
                SELECT
                    doc_id,
                    'extract'::job_stage,
                    'queued'::job_status,
                    pipeline_seq,
                    0,
                    0,
                    '{}'::jsonb,
                    0,
                    NULL,
                    now(),
                    NULL,
                    NULL,
                    NULL
                FROM target_docs
                ON CONFLICT (doc_id, stage) DO UPDATE SET
                    status = 'queued'::job_status,
                    pipeline_seq = EXCLUDED.pipeline_seq,
                    progress_current = 0,
                    progress_total = 0,
                    metrics = '{}'::jsonb,
                    priority = 0,
                    error = NULL,
                    created_at = now(),
                    started_at = NULL,
                    finished_at = NULL,
                    heartbeat_at = NULL
                RETURNING doc_id
            )
            SELECT
                (SELECT count(*) FROM target_docs) AS target_count,
                (SELECT count(*) FROM deleted_other_jobs) AS deleted_count,
                (SELECT count(*) FROM queued_extract) AS queued_count
            """
        )
    )
    row = result.mappings().one()
    return int(row["target_count"] or 0)


async def _bulk_queue_reprocess_all_skip_summarize(session: AsyncSession) -> int:
    """Reset all active docs, queue extract, and pre-mark summarize skipped."""
    result = await session.execute(
        text(
            """
            WITH target_docs AS (
                UPDATE documents
                SET pipeline_status = 'extracting'::pipeline_status,
                    pipeline_seq = COALESCE(pipeline_seq, 0) + 1,
                    error = NULL
                WHERE status = 'active'
                RETURNING doc_id, pipeline_seq
            ),
            deleted_other_jobs AS (
                DELETE FROM ingestion_jobs AS job
                USING target_docs
                WHERE job.doc_id = target_docs.doc_id
                  AND job.stage NOT IN ('extract'::job_stage, 'summarize'::job_stage)
                RETURNING job.job_id
            ),
            skipped_summarize AS (
                INSERT INTO ingestion_jobs (
                    doc_id,
                    stage,
                    status,
                    pipeline_seq,
                    progress_current,
                    progress_total,
                    metrics,
                    priority,
                    error,
                    created_at,
                    started_at,
                    finished_at,
                    heartbeat_at
                )
                SELECT
                    doc_id,
                    'summarize'::job_stage,
                    'done'::job_status,
                    pipeline_seq,
                    0,
                    0,
                    '{"skipped": true, "reason": "reprocess_all_skip_summarize"}'::jsonb,
                    0,
                    NULL,
                    now(),
                    now(),
                    now(),
                    NULL
                FROM target_docs
                ON CONFLICT (doc_id, stage) DO UPDATE SET
                    status = 'done'::job_status,
                    pipeline_seq = EXCLUDED.pipeline_seq,
                    progress_current = 0,
                    progress_total = 0,
                    metrics = '{"skipped": true, "reason": "reprocess_all_skip_summarize"}'::jsonb,
                    priority = 0,
                    error = NULL,
                    created_at = now(),
                    started_at = now(),
                    finished_at = now(),
                    heartbeat_at = NULL
                RETURNING doc_id
            ),
            queued_extract AS (
                INSERT INTO ingestion_jobs (
                    doc_id,
                    stage,
                    status,
                    pipeline_seq,
                    progress_current,
                    progress_total,
                    metrics,
                    priority,
                    error,
                    created_at,
                    started_at,
                    finished_at,
                    heartbeat_at
                )
                SELECT
                    doc_id,
                    'extract'::job_stage,
                    'queued'::job_status,
                    pipeline_seq,
                    0,
                    0,
                    '{}'::jsonb,
                    0,
                    NULL,
                    now(),
                    NULL,
                    NULL,
                    NULL
                FROM target_docs
                ON CONFLICT (doc_id, stage) DO UPDATE SET
                    status = 'queued'::job_status,
                    pipeline_seq = EXCLUDED.pipeline_seq,
                    progress_current = 0,
                    progress_total = 0,
                    metrics = '{}'::jsonb,
                    priority = 0,
                    error = NULL,
                    created_at = now(),
                    started_at = NULL,
                    finished_at = NULL,
                    heartbeat_at = NULL
                RETURNING doc_id
            )
            SELECT
                (SELECT count(*) FROM target_docs) AS target_count,
                (SELECT count(*) FROM deleted_other_jobs) AS deleted_count,
                (SELECT count(*) FROM skipped_summarize) AS skipped_count,
                (SELECT count(*) FROM queued_extract) AS queued_count
            """
        )
    )
    row = result.mappings().one()
    return int(row["target_count"] or 0)


async def _bulk_queue_resummarize_all(session: AsyncSession) -> int:
    """Queue summarize for every active ready document without per-doc sync calls."""
    result = await session.execute(
        text(
            """
            WITH target_docs AS (
                UPDATE documents
                SET error = NULL
                WHERE status = 'active'
                  AND pipeline_status = 'ready'::pipeline_status
                RETURNING doc_id, pipeline_seq
            ),
            queued_summarize AS (
                INSERT INTO ingestion_jobs (
                    doc_id,
                    stage,
                    status,
                    pipeline_seq,
                    progress_current,
                    progress_total,
                    metrics,
                    priority,
                    error,
                    created_at,
                    started_at,
                    finished_at,
                    heartbeat_at
                )
                SELECT
                    doc_id,
                    'summarize'::job_stage,
                    'queued'::job_status,
                    pipeline_seq,
                    0,
                    0,
                    '{}'::jsonb,
                    0,
                    NULL,
                    now(),
                    NULL,
                    NULL,
                    NULL
                FROM target_docs
                ON CONFLICT (doc_id, stage) DO UPDATE SET
                    status = 'queued'::job_status,
                    pipeline_seq = EXCLUDED.pipeline_seq,
                    progress_current = 0,
                    progress_total = 0,
                    metrics = '{}'::jsonb,
                    priority = 0,
                    error = NULL,
                    created_at = now(),
                    started_at = NULL,
                    finished_at = NULL,
                    heartbeat_at = NULL
                WHERE ingestion_jobs.pipeline_seq <> EXCLUDED.pipeline_seq
                   OR ingestion_jobs.status NOT IN ('queued'::job_status, 'running'::job_status)
                RETURNING doc_id
            )
            SELECT
                (SELECT count(*) FROM target_docs) AS target_count,
                (SELECT count(*) FROM queued_summarize) AS queued_count
            """
        )
    )
    row = result.mappings().one()
    return int(row["target_count"] or 0)


async def _clear_redundant_summary_backlog(session: AsyncSession) -> int:
    """Skip queued summarize jobs for docs that already have summaries.

    This is a recovery action for accidental summary-only backlogs, not a
    replacement for explicit resummarization. It deliberately leaves running
    jobs untouched and only updates the current document pipeline generation.
    """
    result = await session.execute(
        text(
            """
            UPDATE ingestion_jobs AS job
            SET status = 'done'::job_status,
                progress_current = 0,
                progress_total = 0,
                error = NULL,
                started_at = COALESCE(job.started_at, now()),
                finished_at = now(),
                heartbeat_at = NULL,
                metrics = COALESCE(job.metrics, '{}'::jsonb)
                    || '{"skipped": true, "reason": "existing_summary_cleanup"}'::jsonb
            FROM documents AS doc
            WHERE doc.doc_id = job.doc_id
              AND doc.status = 'active'
              AND doc.pipeline_seq = job.pipeline_seq
              AND job.stage = 'summarize'::job_stage
              AND job.status = 'queued'::job_status
              AND length(trim(COALESCE(doc.summary, ''))) > 0
            RETURNING job.job_id
            """
        )
    )
    return len(result.fetchall())


@router.post("/system/reprocess-all")
async def reprocess_all(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Re-run ingestion pipeline on every active document's latest version."""
    count = await _bulk_queue_reprocess_all(session)

    await log_audit(
        session,
        user_id=admin.id,
        action="reprocess_all",
        detail={"reprocessed_count": count},
    )
    await _notify_bulk_queue(session, "io", count)
    await session.commit()

    logger.info("Reprocess-all: %d documents queued", count)
    return {"reprocessed": count}


@router.post("/system/reprocess-all-skip-summarize")
async def reprocess_all_skip_summarize(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Re-run the ingestion pipeline on every active document, skipping summarize.

    `summarize` is the only LLM-bound stage; for pipelines hitting only
    in-process work (extract/ocr/chunk/entities/embed/finalize) it dominates
    wall-clock by 2-3 orders of magnitude. This endpoint exists so iterative
    work on the non-summarize stages (e.g. metadata extractor changes, chunker
    tweaks) can re-ingest the full corpus in seconds-per-doc instead of
    minutes-per-doc. Use `/system/resummarize-all` afterwards to populate
    summaries once the iteration is done.

    Mechanism: pre-inserts a "done with skipped=True" IngestionJob row for
    summarize on each doc as part of the bulk reset. The cascade in
    `advance_pipeline` then sees an existing summarize row and won't enqueue
    a new one.
    """
    count = await _bulk_queue_reprocess_all_skip_summarize(session)

    await log_audit(
        session,
        user_id=admin.id,
        action="reprocess_all_skip_summarize",
        detail={"reprocessed_count": count, "skipped_stages": ["summarize"]},
    )
    await _notify_bulk_queue(session, "io", count)
    await session.commit()

    logger.info("Reprocess-all-skip-summarize: %d documents queued", count)
    return {"reprocessed": count, "skipped_stages": ["summarize"]}


@router.post("/system/resummarize-all")
async def resummarize_all(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Re-run only the summarize stage on every active document's latest version.

    Useful after upgrading the LLM model or changing summary settings.
    Skips documents that have no chunks (not yet fully ingested).
    """
    count = await _bulk_queue_resummarize_all(session)

    await log_audit(
        session,
        user_id=admin.id,
        action="resummarize_all",
        detail={"resummarized_count": count},
    )
    await _notify_bulk_queue(session, "llm", count)
    await session.commit()

    logger.info("Resummarize-all: %d documents queued", count)
    return {"resummarized": count}


@router.post("/system/clear-redundant-summary-backlog")
async def clear_redundant_summary_backlog(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Clear queued summarize jobs for documents that already have summaries."""
    cleared = await _clear_redundant_summary_backlog(session)

    await log_audit(
        session,
        user_id=admin.id,
        action="clear_redundant_summary_backlog",
        detail={"cleared": cleared},
    )
    await session.commit()

    logger.info("Cleared %d redundant queued summarize jobs", cleared)
    return {"cleared": cleared}


@router.post("/system/delete-all-documents")
async def delete_all_documents(
    body: DeleteAllRequest,
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Delete ALL documents and related data. Keeps users, api_keys, audit_log, conversations, chat_messages."""
    if body.confirmation != "DELETE EVERYTHING":
        raise HTTPException(
            status_code=400,
            detail="Confirmation text must be exactly 'DELETE EVERYTHING'",
        )

    # Delete all storage objects
    try:
        storage = get_storage()
        objects = storage.list_objects("originals", recursive=True)
        for obj in objects:
            try:
                storage.remove_object("originals", obj["key"])
            except Exception as e:
                logger.warning("Failed to delete storage object %s: %s", log_safe(obj["key"]), log_safe(e))
    except Exception as e:
        logger.warning("Failed to list storage objects for deletion: %s", e)

    # TRUNCATE CASCADE all document-related tables
    await session.execute(
        text("TRUNCATE entities, chunks, document_headings, document_pages, ingestion_jobs, documents, uploads CASCADE")
    )

    await log_audit(
        session,
        user_id=admin.id,
        action="delete_all_documents",
        detail={},
    )
    await session.commit()

    logger.info("All documents deleted by admin %s", admin.id)
    return {"status": "ok"}


@router.get("/system/retrieval-settings")
async def get_retrieval_settings(
    admin: Principal = Depends(require_admin),
) -> RetrievalSettingsResponse:
    """Return current retrieval-related settings."""
    s = get_settings()
    return _retrieval_response(s)


@router.put("/system/retrieval-settings")
async def update_retrieval_settings(
    body: RetrievalSettingsUpdate,
    admin: Principal = Depends(require_admin),
) -> RetrievalSettingsResponse:
    """Update retrieval-related settings (mutates singleton, syncs native config)."""
    s = get_settings()
    for key in body.model_fields_set:
        value = getattr(body, key)
        if value is not None:
            setattr(s, key, value)
            sync_native_config(key, value)

    return _retrieval_response(s)


def _retrieval_response(s) -> RetrievalSettingsResponse:
    return RetrievalSettingsResponse(
        max_history_messages=s.max_history_messages,
        mcp_max_k=s.mcp_max_k,
        mcp_brief_chars=s.mcp_brief_chars,
        chat_search_paginated=s.chat_search_paginated,
        chat_search_k=s.chat_search_k,
        research_search_paginated=s.research_search_paginated,
        research_search_k=s.research_search_k,
    )


class RateLimitSettingsUpdate(BaseModel):
    default_rate_limit_rpm: int | None = None
    default_rate_limit_rph: int | None = None

    @field_validator("default_rate_limit_rpm", "default_rate_limit_rph")
    @classmethod
    def validate_min(cls, v):
        if v is not None and v < 1:
            raise ValueError("must be >= 1")
        return v


@router.get("/system/rate-limit-settings")
async def get_rate_limit_settings(
    admin: Principal = Depends(require_admin),
):
    s = get_settings()
    return {
        "default_rate_limit_rpm": s.default_rate_limit_rpm,
        "default_rate_limit_rph": s.default_rate_limit_rph,
    }


@router.put("/system/rate-limit-settings")
async def update_rate_limit_settings(
    body: RateLimitSettingsUpdate,
    admin: Principal = Depends(require_admin),
):
    s = get_settings()
    if body.default_rate_limit_rpm is not None:
        s.default_rate_limit_rpm = body.default_rate_limit_rpm
        sync_native_config("default_rate_limit_rpm", body.default_rate_limit_rpm)
    if body.default_rate_limit_rph is not None:
        s.default_rate_limit_rph = body.default_rate_limit_rph
        sync_native_config("default_rate_limit_rph", body.default_rate_limit_rph)
    return {
        "default_rate_limit_rpm": s.default_rate_limit_rpm,
        "default_rate_limit_rph": s.default_rate_limit_rph,
    }


@router.get("/system/logs")
async def list_logs(
    admin: Principal = Depends(require_admin),
) -> dict[str, Any]:
    """List service log files with sizes and paths."""
    config_file = os.environ.get("NATIVE_CONFIG_FILE", "")
    if not config_file:
        return {"mode": "docker", "logs_dir": None, "files": []}

    logs_dir = Path(config_file).parent / "logs"
    if not logs_dir.is_dir():
        return {"mode": "native", "logs_dir": str(logs_dir), "files": []}

    service_labels = {
        "api": "API Server",
        "gateway": "HTTPS Gateway",
        "llm": "LLM",
        "worker": "Worker",
        "watcher": "Watcher",
        "embedder": "Embedder",
        "reranker": "Reranker",
        "postgres": "PostgreSQL",
        "tika": "Tika",
    }

    files = []
    for p in sorted(logs_dir.iterdir()):
        if not p.is_file() or not p.name.endswith(".log"):
            continue
        stat = p.stat()
        # Match service from filename (e.g. "api.log", "worker-io.log", "postgres-Mon.log")
        stem = p.stem.split("-")[0] if "-" in p.stem else p.stem
        label = service_labels.get(stem, stem.title())
        if stem == "worker" and "-io" in p.name:
            label = "Worker IO"
        elif stem == "worker" and "-cpu" in p.name:
            label = "Worker CPU"
        elif stem == "worker" and "-llm" in p.name:
            label = "Worker LLM"
        files.append(
            {
                "name": p.name,
                "path": str(p),
                "size_bytes": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
                "service": label,
            }
        )

    return {"mode": "native", "logs_dir": str(logs_dir), "files": files}


@router.get("/system/summary-backlog")
async def get_summary_backlog(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Stats for the Observatory Summary Backlog widget.

    - queue_depth: count of summarize jobs currently queued or running
    - throughput_per_min: completed summarize jobs / minute over the
      last 10 minutes
    - p50_seconds: median wall time of summarize jobs completed in the
      last 100 jobs
    - depth_history: [(unix_ts, depth), ...] sampled every 5 minutes
      over the last hour for the trend sparkline
    """
    now = datetime.now(UTC)

    queue_depth = (
        await session.execute(
            select(func.count())
            .select_from(IngestionJob)
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.stage == JobStage.summarize,
                IngestionJob.status.in_((JobStatus.queued, JobStatus.running)),
                IngestionJob.pipeline_seq == Document.pipeline_seq,
            )
        )
    ).scalar() or 0

    ten_min_ago = now - timedelta(minutes=10)
    completed_in_window = (
        await session.execute(
            select(func.count())
            .select_from(IngestionJob)
            .join(Document, Document.doc_id == IngestionJob.doc_id)
            .where(
                Document.status == "active",
                IngestionJob.stage == JobStage.summarize,
                IngestionJob.status == JobStatus.done,
                IngestionJob.pipeline_seq == Document.pipeline_seq,
                IngestionJob.finished_at >= ten_min_ago,
            )
        )
    ).scalar() or 0
    throughput_per_min = round(completed_in_window / 10.0, 2)

    # p50 over the last 100 completed summarize jobs
    durations = (
        (
            await session.execute(
                select(func.extract("epoch", IngestionJob.finished_at - IngestionJob.started_at).label("dur"))
                .join(Document, Document.doc_id == IngestionJob.doc_id)
                .where(
                    Document.status == "active",
                    IngestionJob.stage == JobStage.summarize,
                    IngestionJob.status == JobStatus.done,
                    IngestionJob.pipeline_seq == Document.pipeline_seq,
                    IngestionJob.started_at.is_not(None),
                    IngestionJob.finished_at.is_not(None),
                )
                .order_by(IngestionJob.finished_at.desc())
                .limit(100)
            )
        )
        .scalars()
        .all()
    )
    if durations:
        sorted_d = sorted(float(d) for d in durations if d is not None)
        p50 = sorted_d[len(sorted_d) // 2] if sorted_d else 0.0
    else:
        p50 = 0.0

    # Depth history: sample every 5 minutes over the last hour, in a
    # single query using generate_series + LEFT JOIN so the endpoint
    # stays at one DB roundtrip instead of 13. Use CAST(...) rather
    # than ::timestamptz because SQLAlchemy's bind-parameter syntax
    # (`:start_ts`) collides with PostgreSQL's `::` cast operator.
    hour_ago = now - timedelta(minutes=60)
    result = await session.execute(
        text(
            """
            SELECT gs.ts AS ts,
                   COUNT(d.doc_id) AS depth
            FROM generate_series(
                CAST(:start_ts AS timestamptz),
                CAST(:end_ts AS timestamptz),
                interval '5 minutes'
            ) AS gs(ts)
            LEFT JOIN ingestion_jobs j
                ON j.stage = 'summarize'
               AND j.created_at <= gs.ts
               AND (j.finished_at IS NULL OR j.finished_at > gs.ts)
            LEFT JOIN documents d
                ON d.doc_id = j.doc_id
               AND d.status = 'active'
               AND j.pipeline_seq = d.pipeline_seq
            GROUP BY gs.ts
            ORDER BY gs.ts
            """
        ),
        {"start_ts": hour_ago, "end_ts": now},
    )
    depth_history: list[tuple[float, int]] = [(row.ts.timestamp(), int(row.depth)) for row in result]

    return {
        "queue_depth": int(queue_depth),
        "throughput_per_min": float(throughput_per_min),
        "p50_seconds": float(round(p50, 1)),
        "depth_history": depth_history,
    }
