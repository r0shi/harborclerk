"""Tests for /api/docs endpoints."""

import uuid

import pytest
from sqlalchemy import text

from harbor_clerk.models import Chunk, Document, Entity, IngestionJob
from harbor_clerk.models.enums import JobStage, JobStatus, PipelineStatus
from tests.conftest import auth_header, watch_document

# Minimal required fields for a Document row (sha256 NOT NULL, pipeline_status NOT NULL)
_DOC_DEFAULTS = {
    "sha256": b"\x00" * 32,
    "pipeline_status": PipelineStatus.ready,
}


async def test_list_documents_empty(client, admin_user, admin_token):
    resp = await client.get("/api/docs", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["items"] == []
    assert data["total"] == 0
    assert "limit" in data
    assert "offset" in data


async def test_list_documents_with_doc(client, admin_user, admin_token, db_session):
    doc = Document(title="Test Doc", status="active", **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    resp = await client.get("/api/docs", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["title"] == "Test Doc"


async def test_list_documents_excludes_deleted(client, admin_user, admin_token, db_session):
    doc_active = Document(title="Active", status="active", **_DOC_DEFAULTS)
    doc_deleted = Document(title="Deleted", status="deleted", **_DOC_DEFAULTS)
    db_session.add_all([doc_active, doc_deleted])
    await db_session.flush()

    resp = await client.get("/api/docs", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    titles = [d["title"] for d in data["items"]]
    assert "Active" in titles
    assert "Deleted" not in titles
    assert data["total"] == 1


async def test_list_documents_requires_auth(client):
    resp = await client.get("/api/docs")
    assert resp.status_code == 401


async def test_list_documents_filter(client, admin_user, admin_token, db_session):
    db_session.add_all(
        [
            Document(
                title="Budget Report 2024", canonical_filename="budget_2024.pdf", status="active", **_DOC_DEFAULTS
            ),
            Document(title="Meeting Notes", canonical_filename="notes.txt", status="active", **_DOC_DEFAULTS),
        ]
    )
    await db_session.flush()

    resp = await client.get("/api/docs?q=budget", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["title"] == "Budget Report 2024"


async def test_list_documents_filter_pipeline_status(client, admin_user, admin_token, db_session):
    db_session.add_all(
        [
            Document(title="Ready Doc", status="active", pipeline_status=PipelineStatus.ready, sha256=b"r" * 32),
            Document(title="Failed Doc", status="active", pipeline_status=PipelineStatus.error, sha256=b"f" * 32),
        ]
    )
    await db_session.flush()

    resp = await client.get("/api/docs?pipeline_status=error", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["title"] == "Failed Doc"


async def test_list_documents_filter_pipeline_status_rejects_unknown(client, admin_user, admin_token):
    resp = await client.get("/api/docs?pipeline_status=made_up", headers=auth_header(admin_token))
    assert resp.status_code == 422


async def test_list_documents_filter_summary_state(client, admin_user, admin_token, db_session):
    has_summary = Document(title="Has Summary", status="active", summary="Brief summary.", **_DOC_DEFAULTS)
    missing_summary = Document(title="Missing Summary", status="active", summary=None, **_DOC_DEFAULTS)
    failed_summary = Document(title="Failed Summary", status="active", summary=None, **_DOC_DEFAULTS)
    pending_summary = Document(title="Pending Summary", status="active", summary=None, **_DOC_DEFAULTS)
    db_session.add_all([has_summary, missing_summary, failed_summary, pending_summary])
    await db_session.flush()
    db_session.add_all(
        [
            IngestionJob(
                doc_id=failed_summary.doc_id,
                stage=JobStage.summarize,
                status=JobStatus.error,
                pipeline_seq=failed_summary.pipeline_seq,
            ),
            IngestionJob(
                doc_id=pending_summary.doc_id,
                stage=JobStage.summarize,
                status=JobStatus.queued,
                pipeline_seq=pending_summary.pipeline_seq,
            ),
        ]
    )
    await db_session.flush()

    resp = await client.get("/api/docs?summary_state=has", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["title"] == "Has Summary"

    resp = await client.get("/api/docs?summary_state=missing", headers=auth_header(admin_token))
    assert resp.status_code == 200
    assert {item["title"] for item in resp.json()["items"]} == {
        "Missing Summary",
        "Failed Summary",
        "Pending Summary",
    }

    resp = await client.get("/api/docs?summary_state=failed", headers=auth_header(admin_token))
    assert resp.status_code == 200
    assert resp.json()["items"][0]["title"] == "Failed Summary"

    resp = await client.get("/api/docs?summary_state=pending", headers=auth_header(admin_token))
    assert resp.status_code == 200
    assert resp.json()["items"][0]["title"] == "Pending Summary"


async def test_list_documents_filter_summary_state_rejects_unknown(client, admin_user, admin_token):
    resp = await client.get("/api/docs?summary_state=wat", headers=auth_header(admin_token))
    assert resp.status_code == 422


async def test_list_documents_pagination(client, admin_user, admin_token, db_session):
    for i in range(5):
        db_session.add(Document(title=f"Doc {i}", status="active", **_DOC_DEFAULTS))
    await db_session.flush()

    resp = await client.get("/api/docs?limit=2&offset=0", headers=auth_header(admin_token))
    data = resp.json()
    assert data["total"] == 5
    assert len(data["items"]) == 2
    assert data["limit"] == 2
    assert data["offset"] == 0

    resp2 = await client.get("/api/docs?limit=2&offset=2", headers=auth_header(admin_token))
    data2 = resp2.json()
    assert data2["total"] == 5
    assert len(data2["items"]) == 2
    assert data2["offset"] == 2


async def test_list_documents_limit_zero_returns_all(client, admin_user, admin_token, db_session):
    for i in range(3):
        db_session.add(Document(title=f"Doc {i}", status="active", **_DOC_DEFAULTS))
    await db_session.flush()

    resp = await client.get("/api/docs?limit=0", headers=auth_header(admin_token))
    data = resp.json()
    assert data["total"] == 3
    assert len(data["items"]) == 3


async def test_list_documents_filter_special_chars(client, admin_user, admin_token, db_session):
    db_session.add_all(
        [
            Document(title="100% Complete", canonical_filename="report.pdf", status="active", **_DOC_DEFAULTS),
            Document(title="Other Doc", canonical_filename="other.pdf", status="active", **_DOC_DEFAULTS),
        ]
    )
    await db_session.flush()

    resp = await client.get("/api/docs?q=100%25", headers=auth_header(admin_token))
    data = resp.json()
    assert data["total"] == 1
    assert data["items"][0]["title"] == "100% Complete"


async def test_list_docs_includes_summarize_job_status(client, admin_user, admin_token, db_session):
    """Doc list rows expose the latest summarize-stage job status so the
    frontend SummaryChip can pick its display state."""
    doc = Document(
        title="Status carrier",
        canonical_filename="status.pdf",
        status="active",
        sha256=b"s" * 32,
        pipeline_status=PipelineStatus.ready,
    )
    db_session.add(doc)
    await db_session.flush()

    db_session.add(
        IngestionJob(
            doc_id=doc.doc_id,
            stage=JobStage.summarize,
            status=JobStatus.running,
        )
    )
    await db_session.flush()

    response = await client.get("/api/docs", headers=auth_header(admin_token))
    assert response.status_code == 200
    data = response.json()
    row = next(r for r in data["items"] if r["doc_id"] == str(doc.doc_id))
    assert row["summarize_job_status"] == "running"


async def test_get_document_not_found(client, admin_user, admin_token):
    fake_id = uuid.uuid4()
    resp = await client.get(f"/api/docs/{fake_id}", headers=auth_header(admin_token))
    assert resp.status_code == 404


async def test_corpus_overview_happy(client, admin_user, admin_token, db_session):
    doc = Document(
        title="Overview Doc",
        status="active",
        sha256=b"\x00" * 32,
        mime_type="application/pdf",
        size_bytes=5000,
        pipeline_status=PipelineStatus.ready,
        source_path="test.pdf",
        summary="A summary.",
    )
    db_session.add(doc)
    await db_session.flush()

    for i in range(3):
        db_session.add(
            Chunk(
                doc_id=doc.doc_id,
                chunk_num=i,
                page_start=1,
                page_end=1,
                char_start=i * 100,
                char_end=(i + 1) * 100,
                chunk_text=f"Chunk {i}",
                language="en",
            )
        )
    await db_session.flush()

    resp = await client.get("/api/docs/overview", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["document_count"] == 1
    assert data["total_chunks"] == 3
    assert data["total_pages"] == 0
    assert data["languages"] == {"en": 3}
    assert data["mime_types"] == {"application/pdf": 1}
    assert data["date_range"]["oldest"] is not None
    assert data["date_range"]["newest"] is not None
    assert len(data["documents"]) == 1
    assert data["documents"][0]["title"] == "Overview Doc"
    assert data["truncated"] is False


async def test_corpus_overview_empty(client, admin_user, admin_token):
    resp = await client.get("/api/docs/overview", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["document_count"] == 0
    assert data["total_chunks"] == 0
    assert data["total_pages"] == 0
    assert data["languages"] == {}
    assert data["mime_types"] == {}
    assert data["date_range"] == {"oldest": None, "newest": None}
    assert data["documents"] == []


async def test_find_related_happy(client, admin_user, admin_token, db_session):
    doc1 = Document(title="ML Guide", status="active", **_DOC_DEFAULTS)
    doc2 = Document(title="DL Intro", status="active", **_DOC_DEFAULTS)
    db_session.add_all([doc1, doc2])
    await db_session.flush()

    emb = [0.9, 0.1] + [0.0] * 766
    for doc in [doc1, doc2]:
        db_session.add(
            Chunk(
                doc_id=doc.doc_id,
                chunk_num=0,
                page_start=1,
                page_end=1,
                char_start=0,
                char_end=100,
                chunk_text="text",
                language="en",
                embedding=emb,
            )
        )
    await db_session.flush()

    resp = await client.get(f"/api/docs/{doc1.doc_id}/related", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["doc_id"] == str(doc1.doc_id)
    assert len(data["related"]) == 1
    assert data["related"][0]["title"] == "DL Intro"
    assert data["related"][0]["similarity"] > 0


async def test_find_related_not_found(client, admin_user, admin_token):
    resp = await client.get(f"/api/docs/{uuid.uuid4()}/related", headers=auth_header(admin_token))
    assert resp.status_code == 404


async def test_delete_document_requires_admin(client, regular_user, user_token, db_session):
    doc = Document(title="To Delete", status="active", **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    resp = await client.delete(
        f"/api/docs/{doc.doc_id}",
        headers=auth_header(user_token),
    )
    assert resp.status_code == 403


async def test_get_document_entities_happy(client, admin_user, admin_token, db_session):
    doc = Document(title="Entity Doc", status="active", **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    chunk = Chunk(
        doc_id=doc.doc_id,
        chunk_num=0,
        page_start=1,
        page_end=1,
        char_start=0,
        char_end=100,
        chunk_text="John Smith works at Acme Corp.",
        language="en",
    )
    db_session.add(chunk)
    await db_session.flush()

    db_session.add_all(
        [
            Entity(
                chunk_id=chunk.chunk_id,
                doc_id=doc.doc_id,
                entity_text="John Smith",
                entity_type="PERSON",
                start_char=0,
                end_char=10,
            ),
            Entity(
                chunk_id=chunk.chunk_id,
                doc_id=doc.doc_id,
                entity_text="Acme Corp",
                entity_type="ORG",
                start_char=20,
                end_char=29,
            ),
        ]
    )
    await db_session.flush()

    resp = await client.get(f"/api/docs/{doc.doc_id}/entities", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["doc_id"] == str(doc.doc_id)
    assert data["total"] == 2
    assert len(data["entities"]) == 2
    assert set(data["entity_types"]) == {"PERSON", "ORG"}
    names = {e["entity_text"] for e in data["entities"]}
    assert "John Smith" in names
    assert "Acme Corp" in names


async def test_get_document_entities_pages_through_ties_without_skipping(client, admin_user, admin_token, db_session):
    """Each page is its own LIMIT/OFFSET query. Ordered by mention count alone, 60 entities with one mention
    each came back in a different order per page (Postgres's bounded sort depends on LIMIT + OFFSET), so
    paging to the end skipped some and repeated others. The order now covers the group key (#763 sweep)."""
    doc = Document(title="Tied Entity Doc", status="active", **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()
    chunk = Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="Tiedco " * 60, language="en")
    db_session.add(chunk)
    await db_session.flush()
    for i in range(60):
        db_session.add(
            Entity(
                chunk_id=chunk.chunk_id,
                doc_id=doc.doc_id,
                entity_text=f"Tiedco {i:02d}",
                entity_type="ORG",
                start_char=i,
                end_char=i + 6,
            )
        )
    await db_session.flush()

    seen: list[str] = []
    for offset in range(0, 60, 7):
        resp = await client.get(
            f"/api/docs/{doc.doc_id}/entities?limit=7&offset={offset}", headers=auth_header(admin_token)
        )
        assert resp.status_code == 200
        assert resp.json()["total"] == 60
        seen.extend(e["entity_text"] for e in resp.json()["entities"])
    assert len(seen) == 60 and len(set(seen)) == 60, sorted(seen)


@pytest.mark.parametrize("sort", ["title", "updated", "created"])
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
async def test_list_documents_pages_through_ties_without_skipping(
    client, admin_user, admin_token, db_session, sort, sort_dir
):
    """The list sorted by one column, and titles repeat (mail subjects, "Untitled") while timestamps tie
    (documents written in one transaction share now()). doc_id is now the last key of every sort, so the
    pages partition the list (#763 sweep)."""
    for _ in range(40):
        db_session.add(Document(title="Same Title", status="active", **_DOC_DEFAULTS))
    await db_session.flush()
    # An index scan returns ties in a stable physical order and would hide the defect; a sort (what the
    # planner picks once the filters or the table make the index unattractive) does not.
    await db_session.execute(text("SET LOCAL enable_indexscan = off"))
    await db_session.execute(text("SET LOCAL enable_bitmapscan = off"))

    seen: list[str] = []
    for offset in range(0, 40, 6):
        resp = await client.get(
            f"/api/docs?sort={sort}&sort_dir={sort_dir}&limit=6&offset={offset}", headers=auth_header(admin_token)
        )
        assert resp.status_code == 200
        assert resp.json()["total"] == 40
        seen.extend(d["doc_id"] for d in resp.json()["items"])
    assert len(seen) == 40 and len(set(seen)) == 40, sorted(seen)


async def test_get_document_entities_empty(client, admin_user, admin_token, db_session):
    doc = Document(title="Empty Entity Doc", status="active", **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    resp = await client.get(f"/api/docs/{doc.doc_id}/entities", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 0
    assert data["entities"] == []
    assert data["entity_types"] == []


async def test_download_returns_403_when_disabled_by_default(client, admin_user, admin_token, db_session, tmp_path):
    """allow_source_download defaults to False; download must 403 with a clear
    message instead of silently serving the bytes."""
    src = tmp_path / "secret.pdf"
    src.write_bytes(b"%PDF-1.4 secret content")
    doc = Document(title="Secret", status="active", source_path=str(src), **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    resp = await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    assert resp.status_code == 403
    body = resp.json()
    assert "disabled" in body["detail"].lower()
    # The error message should point at both the macOS and Docker remediations
    # so the user knows where to look.
    assert "ALLOW_SOURCE_DOWNLOAD" in body["detail"]
    assert "Reveal in Finder" in body["detail"]


async def test_download_returns_bytes_when_enabled(client, admin_user, admin_token, db_session, tmp_path):
    """When the operator explicitly enables source download, the endpoint
    serves the original bytes."""
    from harbor_clerk.config import get_settings

    src = tmp_path / "doc.pdf"
    payload = b"%PDF-1.4 hello world"
    src.write_bytes(payload)
    doc = Document(title="Permitted", status="active", source_path=str(src), **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()
    await watch_document(db_session, doc, src)

    s = get_settings()
    original = s.allow_source_download
    s.allow_source_download = True
    try:
        resp = await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    finally:
        s.allow_source_download = original

    assert resp.status_code == 200
    assert resp.content == payload
    # Content-Disposition uses RFC 8187 encoding with the filename
    assert "doc.pdf" in resp.headers["content-disposition"]


async def _download_watched_doc(
    client,
    admin_token,
    db_session,
    tmp_path,
    *,
    delete_file: bool,
    mime_type: str | None = "application/pdf",
    removed: bool = False,
):
    """Download a watched doc.txt (b"edited on disk") that also carries an older
    stored original, doc.pdf (b"stale stored"), with ``mime_type`` on the document."""
    import io

    from harbor_clerk.config import get_settings
    from harbor_clerk.models.watched import WatchedFile, WatchedFileStatus, WatchedFolder
    from harbor_clerk.storage import get_storage

    src = tmp_path / "doc.txt"
    src.write_bytes(b"edited on disk")
    key = f"originals/docs/{uuid.uuid4()}/doc.pdf"
    get_storage().put_object("originals", key, io.BytesIO(b"stale stored"), len(b"stale stored"), "application/pdf")
    doc = Document(
        title="Watched",
        status="active",
        source_path=str(src),
        original_bucket="originals",
        original_object_key=key,
        mime_type=mime_type,
        **_DOC_DEFAULTS,
    )
    db_session.add(doc)
    folder = WatchedFolder(path=str(tmp_path), display_name=tmp_path.name)
    db_session.add(folder)
    await db_session.flush()
    db_session.add(
        WatchedFile(
            folder_id=folder.folder_id,
            relative_path=src.name,
            bookmark_data=b"",
            sha256=doc.sha256,
            doc_id=doc.doc_id,
            status=WatchedFileStatus.removed if removed else WatchedFileStatus.active,
        )
    )
    await db_session.flush()
    if delete_file:
        src.unlink()

    s = get_settings()
    original = s.allow_source_download
    s.allow_source_download = True
    try:
        return await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    finally:
        s.allow_source_download = original
        get_storage().remove_object("originals", key)


async def test_download_serves_a_watched_doc_from_disk_despite_a_stale_stored_original(
    client, admin_user, admin_token, db_session, tmp_path
):
    """A watched document that also carries an older stored original (#859)
    downloads its file; with no mime on the document, the file's extension types it."""
    resp = await _download_watched_doc(client, admin_token, db_session, tmp_path, delete_file=False, mime_type=None)
    assert resp.status_code == 200
    assert resp.content == b"edited on disk"
    assert resp.headers["content-type"].startswith("text/plain")
    assert "doc.txt" in resp.headers["content-disposition"]


async def test_download_of_a_watched_doc_sends_the_documents_mime_when_set(
    client, admin_user, admin_token, db_session, tmp_path
):
    """doc.mime_type (set by the extract stage from the file and its magic bytes) wins over the extension."""
    resp = await _download_watched_doc(
        client, admin_token, db_session, tmp_path, delete_file=False, mime_type="image/png"
    )
    assert resp.status_code == 200
    assert resp.content == b"edited on disk"
    assert resp.headers["content-type"].startswith("image/png")


async def test_download_is_a_503_when_the_watched_file_lookup_fails(
    client, admin_user, admin_token, db_session, tmp_path, monkeypatch
):
    """A failed lookup never serves the stored original."""
    from sqlalchemy.exc import OperationalError

    import harbor_clerk.watched_source as watched_source

    def failing_query(doc_id):
        raise OperationalError("SELECT watched files", {}, Exception("database unavailable"))

    monkeypatch.setattr(watched_source, "watched_paths_query", failing_query)
    resp = await _download_watched_doc(client, admin_token, db_session, tmp_path, delete_file=False)
    assert resp.status_code == 503
    assert b"stale stored" not in resp.content


async def test_download_is_a_404_when_the_watched_file_is_missing(
    client, admin_user, admin_token, db_session, tmp_path
):
    """A missing watched file is a 404, never its stored original (maybe an older upload)."""
    resp = await _download_watched_doc(client, admin_token, db_session, tmp_path, delete_file=True)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Source file is missing"
    assert b"stale stored" not in resp.content


async def test_download_never_reads_an_unverified_source_path(client, admin_user, admin_token, db_session, tmp_path):
    """No watched file and no stored original: a 404, without reading the file at source_path."""
    from harbor_clerk.config import get_settings

    src = tmp_path / "label.txt"
    src.write_bytes(b"a file at the label")
    doc = Document(title="Label", status="active", source_path=str(src), **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    s = get_settings()
    original = s.allow_source_download
    s.allow_source_download = True
    try:
        resp = await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    finally:
        s.allow_source_download = original
    assert resp.status_code == 404
    assert b"a file at the label" not in resp.content


async def test_download_403_fires_before_doc_existence_check(client, admin_user, admin_token):
    """Verify the 403 short-circuits before the DB query — i.e. an attacker
    can't probe doc_id existence via differential 403 vs 404 responses."""
    fake_id = uuid.uuid4()
    resp = await client.get(f"/api/docs/{fake_id}/download", headers=auth_header(admin_token))
    assert resp.status_code == 403


async def test_list_documents_entity_filter_escapes_percent(client, admin_user, admin_token, db_session):
    """entity= filter must treat '%' as a literal character, not a wildcard."""
    doc_match = Document(title="50% off coupon", status="active", **_DOC_DEFAULTS)
    doc_nomatch = Document(title="50 percent off something", status="active", **_DOC_DEFAULTS)
    db_session.add_all([doc_match, doc_nomatch])
    await db_session.flush()

    chunk_match = Chunk(doc_id=doc_match.doc_id, chunk_num=0, chunk_text="text", language="en")
    chunk_nomatch = Chunk(doc_id=doc_nomatch.doc_id, chunk_num=0, chunk_text="text", language="en")
    db_session.add_all([chunk_match, chunk_nomatch])
    await db_session.flush()

    # Seed an entity with a literal % in the text only on doc_match
    db_session.add(
        Entity(
            doc_id=doc_match.doc_id,
            chunk_id=chunk_match.chunk_id,
            entity_text="50% discount",
            entity_type="MISC",
            start_char=0,
            end_char=11,
        )
    )
    # A distractor entity on doc_nomatch that should NOT match the literal query
    db_session.add(
        Entity(
            doc_id=doc_nomatch.doc_id,
            chunk_id=chunk_nomatch.chunk_id,
            entity_text="50 percent discount",
            entity_type="MISC",
            start_char=0,
            end_char=19,
        )
    )
    await db_session.flush()

    # URL-encode: %25 = literal %, so entity=50%25+discount -> entity="50% discount"
    resp = await client.get("/api/docs?entity=50%25+discount", headers=auth_header(admin_token))
    assert resp.status_code == 200
    data = resp.json()
    doc_ids = {item["doc_id"] for item in data["items"]}
    assert str(doc_match.doc_id) in doc_ids
    # Without escape, "50% discount" would ILIKE-match "50 percent discount" via the % wildcard.
    assert str(doc_nomatch.doc_id) not in doc_ids


async def test_entity_autocomplete_escapes_percent(client, admin_user, admin_token, db_session):
    """Autocomplete q= with literal % must not wildcard-match other entities."""
    doc = Document(title="Test doc", status="active", **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()

    chunk = Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="text", language="en")
    db_session.add(chunk)
    await db_session.flush()

    db_session.add(
        Entity(
            doc_id=doc.doc_id,
            chunk_id=chunk.chunk_id,
            entity_text="100% Complete",
            entity_type="MISC",
            start_char=0,
            end_char=13,
        )
    )
    db_session.add(
        Entity(
            doc_id=doc.doc_id,
            chunk_id=chunk.chunk_id,
            entity_text="100 percent complete",
            entity_type="MISC",
            start_char=0,
            end_char=20,
        )
    )
    await db_session.flush()

    # q=100%25 -> literal "100%" — should match only "100% Complete", not "100 percent complete"
    resp = await client.get("/api/docs/entities/autocomplete?q=100%25", headers=auth_header(admin_token))
    assert resp.status_code == 200
    texts = {row["entity_text"] for row in resp.json()}
    assert "100% Complete" in texts
    assert "100 percent complete" not in texts


async def test_download_never_serves_the_stored_original_of_a_removed_watched_file(
    client, admin_user, admin_token, db_session, tmp_path
):
    """A watched document whose watched file is removed (its file deleted) is a 404,
    not its stored original."""
    resp = await _download_watched_doc(client, admin_token, db_session, tmp_path, delete_file=True, removed=True)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Source file is missing"
    assert b"stale stored" not in resp.content


@pytest.mark.parametrize("breakage", ["not-a-directory", "permission"])
async def test_download_is_a_404_without_a_path_for_any_unreadable_watched_file(
    client, admin_user, admin_token, db_session, tmp_path, breakage, caplog
):
    """Its folder replaced by a file, or no permission: a 404 that names no path; the
    read error is logged at WARNING with its errno."""
    import logging
    import os
    import shutil

    from harbor_clerk.config import get_settings

    if breakage == "permission" and os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    folder = tmp_path / "folder"
    folder.mkdir()
    src = folder / "doc.txt"
    src.write_bytes(b"on disk")
    doc = Document(title="Watched", status="active", source_path=str(src), **_DOC_DEFAULTS)
    db_session.add(doc)
    await db_session.flush()
    await watch_document(db_session, doc, src)
    if breakage == "not-a-directory":
        shutil.rmtree(folder)
        folder.write_text("a file where the folder was")
    else:
        src.chmod(0)

    s = get_settings()
    original = s.allow_source_download
    s.allow_source_download = True
    try:
        with caplog.at_level(logging.INFO, logger="harbor_clerk.watched_source"):
            resp = await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    finally:
        s.allow_source_download = original
        if breakage == "permission":
            src.chmod(0o644)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Source file is missing"
    assert str(tmp_path) not in resp.text
    errname = "ENOTDIR" if breakage == "not-a-directory" else "EACCES"
    assert any(r.levelno == logging.WARNING and errname in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("key", ["originals/docs/x/..", "originals/docs/x/missing.pdf"], ids=["refused", "missing"])
async def test_download_of_an_unreadable_stored_original_is_a_404(client, db_session, admin_user, admin_token, key):
    """A stored key the filesystem backend refuses (#853), or a missing file, is a 404, not a 500."""
    from harbor_clerk.config import get_settings

    doc = Document(
        title="Stored",
        status="active",
        original_bucket="originals",
        original_object_key=key,
        mime_type="application/pdf",
        **_DOC_DEFAULTS,
    )
    db_session.add(doc)
    await db_session.commit()

    s = get_settings()
    original = s.allow_source_download
    s.allow_source_download = True
    try:
        resp = await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    finally:
        s.allow_source_download = original
    assert resp.status_code == 404, resp.text


def _minio_backend_raising(code: str):
    """A real MinIOBackend over a stubbed client whose get_object raises S3Error ``code``."""
    from unittest.mock import MagicMock, patch

    from minio.error import S3Error

    from harbor_clerk.storage import MinIOBackend

    client = MagicMock()
    client.get_object.side_effect = S3Error(MagicMock(), code, "stubbed", "/originals/k", "req", "host")
    with patch("harbor_clerk.storage.get_settings"), patch("minio.Minio", return_value=client):
        return MinIOBackend()


@pytest.mark.parametrize("code", ["NoSuchKey", "AccessDenied"])
async def test_download_of_a_missing_minio_object_is_a_404(
    client, db_session, admin_user, admin_token, monkeypatch, code
):
    """MinIO: a missing object is a 404, like a missing file; any other S3 error is not."""
    from minio.error import S3Error

    from harbor_clerk.config import get_settings

    doc = Document(
        title="Stored",
        status="active",
        original_bucket="originals",
        original_object_key="originals/docs/x/gone.pdf",
        mime_type="application/pdf",
        **_DOC_DEFAULTS,
    )
    db_session.add(doc)
    await db_session.commit()
    monkeypatch.setattr("harbor_clerk.api.routes.documents.get_storage", lambda: _minio_backend_raising(code))

    s = get_settings()
    original = s.allow_source_download
    s.allow_source_download = True
    try:
        if code == "NoSuchKey":
            resp = await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
            assert resp.status_code == 404, resp.text
        else:
            with pytest.raises(S3Error):
                await client.get(f"/api/docs/{doc.doc_id}/download", headers=auth_header(admin_token))
    finally:
        s.allow_source_download = original
