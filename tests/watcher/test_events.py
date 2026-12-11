import hashlib
import json
import os
import unicodedata
from types import SimpleNamespace

import pytest

from harbor_clerk.file_types import guess_mime_type
from harbor_clerk.ingest.metadata_extractors.sidecar import SidecarExtractor
from harbor_clerk.models.chunk import Chunk
from harbor_clerk.models.document import Document
from harbor_clerk.models.document_heading import DocumentHeading
from harbor_clerk.models.document_page import DocumentPage
from harbor_clerk.models.entity import Entity
from harbor_clerk.models.enums import JobStage, JobStatus, PipelineStatus
from harbor_clerk.models.ingestion_job import IngestionJob
from harbor_clerk.models.watched import WatchedFile, WatchedFileStatus, WatchedFolder
from harbor_clerk.watcher.events import (
    EventKind,
    FileEvent,
    _should_ignore,
    file_exists_exact,
    handle_event,
    is_sidecar,
)
from tests.watcher._fs import case_insensitive_only, normalization_insensitive_only, volume_is_case_insensitive


@pytest.fixture
def folder(sync_session):
    f = WatchedFolder(path="/tmp/test", display_name="test", bookmark_data=None)
    sync_session.add(f)
    sync_session.commit()
    return f


# ---------------------------------------------------------------------------
# Core state-machine tests (4 active-event branches + deleted-event branch)
# ---------------------------------------------------------------------------


def test_new_file_creates_document_and_extract_job(sync_session, folder, tmp_path):
    """A created event for a fresh path → 1 Document, 1 IngestionJob (extract)."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"hello world")
    event = FileEvent(
        kind=EventKind.created,
        folder_id=folder.folder_id,
        relative_path="doc.pdf",
        absolute_path=str(f),
    )
    handle_event(sync_session, event)
    sync_session.commit()

    assert sync_session.query(Document).count() == 1
    doc = sync_session.query(Document).one()
    assert doc.pipeline_status == PipelineStatus.queued
    assert doc.pipeline_seq == 0
    assert doc.sha256 == hashlib.sha256(b"hello world").digest()
    # mime_type is populated at create-time so the extract stage and the
    # Observatory file-type breakdown both have something better than NULL.
    assert doc.mime_type == "application/pdf"

    wf = sync_session.query(WatchedFile).one()
    assert wf.relative_path == "doc.pdf"
    assert wf.sha256 == hashlib.sha256(b"hello world").digest()
    assert wf.status == WatchedFileStatus.active
    assert wf.doc_id == doc.doc_id

    job = sync_session.query(IngestionJob).one()
    assert job.doc_id == doc.doc_id
    assert job.stage == JobStage.extract
    assert job.status == JobStatus.queued


_SAMPLE_EML = (
    b'From: "Alice" <alice@example.com>\r\n'
    b"To: bob@example.com\r\n"
    b"Cc: carol@example.com, dave@example.com\r\n"
    b"Subject: Project status update\r\n"
    b"Message-ID: <eml-fixture-001@example.com>\r\n"
    b"Date: Wed, 28 May 2026 12:00:00 +0000\r\n"
    b"\r\n"
    b"Body of the email here.\r\n"
)


def test_new_eml_file_populates_email_metadata_columns(sync_session, folder, tmp_path):
    """For .eml ingest, the watcher must populate email_* columns by calling
    parse_eml on the bytes. Pre-this-PR these were NULL on every watched-folder
    .eml, leaving PR #414's preamble injection + email.* metadata_filter
    dormant on the entire Enron-style corpus."""
    f = tmp_path / "msg.eml"
    f.write_bytes(_SAMPLE_EML)
    handle_event(
        sync_session,
        FileEvent(EventKind.created, folder.folder_id, "msg.eml", str(f)),
    )
    sync_session.commit()

    doc = sync_session.query(Document).one()
    assert doc.mime_type == "message/rfc822"
    assert doc.email_message_id == "<eml-fixture-001@example.com>"
    assert doc.email_from_address == "alice@example.com"
    assert doc.email_from_name == "Alice"
    assert doc.email_subject == "Project status update"
    assert doc.email_to_addresses == ["bob@example.com"]
    assert doc.email_cc_addresses == ["carol@example.com", "dave@example.com"]
    assert doc.email_date_sent is not None
    # Match IMAP-path semantics: title = subject, not filename.stem.
    assert doc.title == "Project status update"
    # created_at = date_sent so Documents page sorts by send date. updated_at
    # tracks created_at at first-ingest (matches IMAP `create_email_document`).
    assert doc.created_at == doc.email_date_sent
    assert doc.updated_at == doc.email_date_sent


def test_new_eml_file_with_unparseable_content_falls_through(sync_session, folder, tmp_path):
    """A malformed .eml shouldn't crash ingest — the doc is created with
    email_* NULL and the standard extract job is still enqueued."""
    f = tmp_path / "broken.eml"
    # `parse_eml` is best-effort and tolerates most malformed content; force a
    # parse failure by making the file non-readable as RFC 5322. The Python
    # `email` module is famously forgiving, so the surest way to exercise the
    # except branch is a unicode-decode error inside the parser path. We
    # achieve that obliquely by writing a header line that triggers the
    # downstream `decode_header` to choke. Empty bytes round-trip cleanly
    # through `message_from_bytes` returning an empty Message — that exercises
    # the "no headers" fallback (synthetic message_id) and so does NOT hit
    # the except branch. To exercise the except, we monkeypatch parse_eml.
    f.write_bytes(b"this is not really an email\r\n\r\n")
    import harbor_clerk.watcher.events as ev

    original = ev.parse_eml

    def _exploding_parse(_data: bytes):
        raise RuntimeError("simulated parser failure")

    ev.parse_eml = _exploding_parse
    try:
        handle_event(
            sync_session,
            FileEvent(EventKind.created, folder.folder_id, "broken.eml", str(f)),
        )
        sync_session.commit()
    finally:
        ev.parse_eml = original

    doc = sync_session.query(Document).one()
    assert doc.mime_type == "message/rfc822"
    assert doc.email_message_id is None  # fell through cleanly
    # Filename-stem title (parsing failed → no subject)
    assert doc.title == "broken"
    # Extract job still enqueued — ingest is best-effort about email metadata
    # but never blocks the pipeline.
    assert sync_session.query(IngestionJob).count() == 1


def test_new_non_eml_file_leaves_email_metadata_null(sync_session, folder, tmp_path):
    """Sanity guard: parse_eml only runs for .eml. A PDF must NOT accidentally
    populate email_* columns."""
    f = tmp_path / "report.pdf"
    f.write_bytes(b"%PDF-1.4\nfake pdf body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "report.pdf", str(f)))
    sync_session.commit()

    doc = sync_session.query(Document).one()
    assert doc.email_message_id is None
    assert doc.email_subject is None
    assert doc.title == "report"  # filename stem


def test_modify_eml_refreshes_email_metadata(sync_session, folder, tmp_path):
    """In-place .eml edit (SHA change) must re-parse so email_* reflects the
    new contents instead of the old."""
    f = tmp_path / "msg.eml"
    f.write_bytes(_SAMPLE_EML)
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "msg.eml", str(f)))
    sync_session.commit()

    doc_id = sync_session.query(Document).one().doc_id

    # Replace with a fresh email — different subject + sender.
    updated = (
        b"From: bob@example.com\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: RE: Project status update\r\n"
        b"Message-ID: <eml-fixture-002@example.com>\r\n"
        b"Date: Thu, 29 May 2026 09:00:00 +0000\r\n"
        b"\r\n"
        b"Thanks for the update.\r\n"
    )
    f.write_bytes(updated)
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "msg.eml", str(f)))
    sync_session.commit()

    # Same doc_id, refreshed email_* columns.
    doc = sync_session.query(Document).one()
    assert doc.doc_id == doc_id
    assert doc.email_message_id == "<eml-fixture-002@example.com>"
    assert doc.email_subject == "RE: Project status update"
    assert doc.email_from_address == "bob@example.com"
    assert doc.title == "RE: Project status update"
    # `created_at` refreshes from the new Date header (it's a property of the
    # email content). `updated_at` MUST NOT slide backwards to date_sent on
    # reprocess — `_apply_email_fields` intentionally doesn't touch it, only
    # `_create_doc_and_enqueue` does for first-ingest. The reprocess path
    # otherwise has the same first-set value updated_at held before the modify,
    # which is the correct "record was meaningfully touched at first-ingest
    # time" answer for the IMAP-parity model.
    assert doc.created_at == doc.email_date_sent  # = 2026-05-29 from new Date header
    # The first-ingest set updated_at to the OLD date_sent (2026-05-28); the
    # reprocess must NOT have slid it to the NEW date_sent (2026-05-29). The
    # `<` assertion catches both the original bug (would have been ==) and any
    # future change that incorrectly clobbers updated_at on reprocess.
    assert doc.updated_at < doc.email_date_sent, (
        f"updated_at ({doc.updated_at}) should NOT slide forward to the new date_sent "
        f"({doc.email_date_sent}) on reprocess"
    )


def test_modify_same_sha_is_noop(sync_session, folder, tmp_path):
    """Branch 1: existing+active+same SHA → no-op (no new job, no state change)."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"unchanged")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    original_doc = sync_session.query(Document).one()
    original_seq = original_doc.pipeline_seq

    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    assert sync_session.query(Document).count() == 1
    doc = sync_session.query(Document).one()
    assert doc.pipeline_seq == original_seq
    # Only one job from the original create
    assert sync_session.query(IngestionJob).count() == 1


def test_modify_replaces_in_place(sync_session, folder, tmp_path):
    """Branch 2: existing+active+different SHA → bumps pipeline_seq, deletes children, enqueues extract.

    The doc_id is preserved (chat citations / conversation references stay valid).
    Old chunks/entities/pages/headings/jobs are wiped.
    """
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"v1")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    wf = sync_session.query(WatchedFile).one()
    original_doc_id = wf.doc_id

    # Simulate child rows that exist after v1 ingestion
    doc = sync_session.query(Document).one()
    chunk = Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="old content")
    page = DocumentPage(doc_id=doc.doc_id, page_num=1)
    heading = DocumentHeading(doc_id=doc.doc_id, level=1, title="Old heading", position=0)
    sync_session.add_all([chunk, page, heading])
    sync_session.flush()
    entity = Entity(
        chunk_id=chunk.chunk_id, doc_id=doc.doc_id, entity_text="Alice", entity_type="PERSON", start_char=0, end_char=5
    )
    sync_session.add(entity)
    sync_session.commit()

    # Sanity: child rows exist
    assert sync_session.query(Chunk).count() == 1
    assert sync_session.query(DocumentPage).count() == 1
    assert sync_session.query(DocumentHeading).count() == 1
    assert sync_session.query(Entity).count() == 1

    # Write new content and fire a modify event
    f.write_bytes(b"v2")
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    doc = sync_session.query(Document).one()
    assert doc.doc_id == original_doc_id  # same doc, replace in place
    assert doc.pipeline_seq == 1  # was 0
    assert doc.sha256 == hashlib.sha256(b"v2").digest()
    assert doc.pipeline_status == PipelineStatus.queued
    assert doc.error is None

    # Old child rows wiped
    assert sync_session.query(Chunk).count() == 0
    assert sync_session.query(Entity).count() == 0
    assert sync_session.query(DocumentPage).count() == 0
    assert sync_session.query(DocumentHeading).count() == 0

    # Exactly one new extract job for the same doc_id
    jobs = sync_session.query(IngestionJob).all()
    assert len(jobs) == 1
    assert jobs[0].doc_id == original_doc_id
    assert jobs[0].stage == JobStage.extract


def test_no_cross_path_dedup(sync_session, tmp_path):
    """Two different paths with the same SHA → two distinct Documents (no cross-content dedup)."""
    folder_a = WatchedFolder(path="/tmp/a", display_name="a", bookmark_data=None)
    folder_b = WatchedFolder(path="/tmp/b", display_name="b", bookmark_data=None)
    sync_session.add_all([folder_a, folder_b])
    sync_session.commit()

    f_a = tmp_path / "a.pdf"
    f_a.write_bytes(b"shared content")
    handle_event(sync_session, FileEvent(EventKind.created, folder_a.folder_id, "a.pdf", str(f_a)))
    sync_session.commit()

    f_b = tmp_path / "b.pdf"
    f_b.write_bytes(b"shared content")  # same content → same SHA
    handle_event(sync_session, FileEvent(EventKind.created, folder_b.folder_id, "b.pdf", str(f_b)))
    sync_session.commit()

    # Two independent Documents (no dedup)
    assert sync_session.query(Document).count() == 2
    assert sync_session.query(WatchedFile).count() == 2
    assert sync_session.query(IngestionJob).count() == 2

    doc_ids = {wf.doc_id for wf in sync_session.query(WatchedFile).all()}
    assert len(doc_ids) == 2  # each WatchedFile points to a different Document


def test_deleted_event_marks_removed(sync_session, folder, tmp_path):
    """Active row + deleted event → status=removed, removed_at set."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"x")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    wf = sync_session.query(WatchedFile).one()
    assert wf.status == WatchedFileStatus.removed
    assert wf.removed_at is not None


def test_resurrect_same_sha(sync_session, folder, tmp_path):
    """Branch 3: removed row + created event with same SHA → status=active, no new ingestion."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"hello")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    original_doc_id = sync_session.query(WatchedFile).one().doc_id
    original_seq = sync_session.query(Document).one().pipeline_seq

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    f.write_bytes(b"hello")  # same content
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    wf = sync_session.query(WatchedFile).one()
    assert wf.status == WatchedFileStatus.active
    assert wf.removed_at is None
    assert wf.doc_id == original_doc_id

    doc = sync_session.query(Document).one()
    assert doc.pipeline_seq == original_seq  # no re-ingest
    # No new jobs beyond the original extract job (which may have been deleted/run)
    # But there must NOT be a second extract job created for the resurrect
    assert sync_session.query(IngestionJob).count() == 1  # only the original


def test_resurrect_different_sha(sync_session, folder, tmp_path):
    """Branch 4: removed row + created event with different SHA → status=active + reprocess."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"v1")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    original_doc_id = sync_session.query(WatchedFile).one().doc_id

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    f.write_bytes(b"v2")  # different content
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    wf = sync_session.query(WatchedFile).one()
    assert wf.status == WatchedFileStatus.active
    assert wf.removed_at is None
    assert wf.doc_id == original_doc_id  # same Document (replace in place)

    doc = sync_session.query(Document).one()
    assert doc.pipeline_seq == 1  # was 0
    assert doc.sha256 == hashlib.sha256(b"v2").digest()
    assert doc.pipeline_status == PipelineStatus.queued

    # One extract job (old deleted, new one created)
    jobs = sync_session.query(IngestionJob).all()
    assert len(jobs) == 1
    assert jobs[0].doc_id == original_doc_id
    assert jobs[0].stage == JobStage.extract


# ---------------------------------------------------------------------------
# 0-byte file regression tests (preserved from PR #252)
# ---------------------------------------------------------------------------


def test_zero_byte_file_is_skipped(sync_session, folder, tmp_path):
    """Regression: 0-byte files (network share mid-copy, etc.) MUST NOT be ingested."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"")  # 0 bytes
    handle_event(
        sync_session,
        FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)),
    )
    sync_session.commit()
    assert sync_session.query(WatchedFile).count() == 0
    assert sync_session.query(Document).count() == 0


def test_zero_byte_files_dont_collide_into_one_doc(sync_session, folder, tmp_path):
    """Regression for the empty-sha-collision bug: two 0-byte files at
    different paths must not get linked to a single Document via dedup."""
    a = tmp_path / "a.pdf"
    b = tmp_path / "b.pdf"
    a.write_bytes(b"")
    b.write_bytes(b"")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "a.pdf", str(a)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "b.pdf", str(b)))
    sync_session.commit()
    # Neither should have been ingested at all (both 0 bytes).
    assert sync_session.query(WatchedFile).count() == 0
    assert sync_session.query(Document).count() == 0


def test_file_grows_from_zero_to_real_content_ingests_normally(sync_session, folder, tmp_path):
    """After the 0-byte event is skipped, the next event with real content
    must ingest cleanly — with no stale watched_file row poisoning the
    'active+different sha' modify branch."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()
    assert sync_session.query(WatchedFile).count() == 0  # skipped

    f.write_bytes(b"real content")
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    wfs = sync_session.query(WatchedFile).all()
    assert len(wfs) == 1
    assert wfs[0].sha256 == hashlib.sha256(b"real content").digest()

    doc = sync_session.query(Document).one()
    assert doc.pipeline_status == PipelineStatus.queued


# ---------------------------------------------------------------------------
# _should_ignore filter tests
# ---------------------------------------------------------------------------


class TestShouldIgnore:
    def test_apple_double_top_level_ignored(self):
        assert _should_ignore("._Document.pdf") is True

    def test_apple_double_nested_ignored(self):
        assert _should_ignore("subfolder/._Document.pdf") is True

    def test_ds_store_ignored(self):
        assert _should_ignore(".DS_Store") is True
        assert _should_ignore("subdir/.DS_Store") is True

    def test_macosx_metadata_dir_ignored(self):
        assert _should_ignore("__MACOSX/foo.pdf") is True

    def test_dotfile_ignored(self):
        assert _should_ignore(".gitignore") is True
        assert _should_ignore(".git/HEAD") is True

    def test_unsupported_extension_ignored(self):
        assert _should_ignore("malware.exe") is True
        assert _should_ignore("library.dll") is True
        assert _should_ignore("vimswap.swp") is True

    def test_no_extension_ignored(self):
        # Files without an extension can't be classified — skip.
        assert _should_ignore("README") is True

    def test_allowed_files_pass(self):
        assert _should_ignore("contract.pdf") is False
        assert _should_ignore("notes.md") is False
        assert _should_ignore("subdir/photo.jpg") is False
        assert _should_ignore("Spreadsheet.XLSX") is False  # case insensitive

    def test_newly_allowed_extensions_pass(self):
        """Phase 1 broadened the allowlist — these text formats now ingest."""
        for name in ("notes.rst", "script.py", "config.toml", "data.json", "subs.srt", "doc.markdown"):
            assert _should_ignore(name) is False, name

    def test_excalidraw_md_ignored(self):
        """*.excalidraw.md carries a JSON blob, not prose — must be skipped."""
        assert _should_ignore("Diagram.excalidraw.md") is True
        assert _should_ignore("vault/sub/Sketch.excalidraw.md") is True


def test_handle_event_ignores_apple_double(sync_session, folder, tmp_path):
    """._foo.pdf events MUST NOT create a WatchedFile or IngestionJob."""
    f = tmp_path / "._stuff.pdf"
    f.write_bytes(b"binary metadata garbage")
    handle_event(
        sync_session,
        FileEvent(EventKind.created, folder.folder_id, "._stuff.pdf", str(f)),
    )
    sync_session.commit()
    assert sync_session.query(WatchedFile).count() == 0
    assert sync_session.query(IngestionJob).count() == 0


def test_handle_event_ignores_unsupported_extension(sync_session, folder, tmp_path):
    f = tmp_path / "malware.exe"
    f.write_bytes(b"MZ...")
    handle_event(
        sync_session,
        FileEvent(EventKind.created, folder.folder_id, "malware.exe", str(f)),
    )
    sync_session.commit()
    assert sync_session.query(WatchedFile).count() == 0


def test_handle_event_ignores_macosx_archive_metadata(sync_session, folder, tmp_path):
    sub = tmp_path / "__MACOSX"
    sub.mkdir()
    f = sub / "foo.pdf"
    f.write_bytes(b"metadata")
    handle_event(
        sync_session,
        FileEvent(EventKind.created, folder.folder_id, "__MACOSX/foo.pdf", str(f)),
    )
    sync_session.commit()
    assert sync_session.query(WatchedFile).count() == 0


# --- classify_skip tests ---


from harbor_clerk.watcher.events import SkipReason, classify_skip  # noqa: E402


class TestClassifySkip:
    def test_returns_none_for_allowed_file(self):
        assert classify_skip("contract.pdf") is None
        assert classify_skip("notes.md") is None
        assert classify_skip("subdir/photo.jpg") is None
        assert classify_skip("Spreadsheet.XLSX") is None  # case insensitive

    def test_noise_dotfile(self):
        assert classify_skip(".gitignore") is SkipReason.NOISE
        assert classify_skip(".git/HEAD") is SkipReason.NOISE
        assert classify_skip(".DS_Store") is SkipReason.NOISE
        assert classify_skip("subdir/.DS_Store") is SkipReason.NOISE

    def test_noise_apple_double(self):
        assert classify_skip("._Document.pdf") is SkipReason.NOISE
        assert classify_skip("subfolder/._Document.pdf") is SkipReason.NOISE

    def test_noise_macosx_dir(self):
        assert classify_skip("__MACOSX/foo.pdf") is SkipReason.NOISE

    def test_noise_excalidraw(self):
        assert classify_skip("diagram.excalidraw.md") is SkipReason.NOISE
        assert classify_skip("subdir/whiteboard.excalidraw.md") is SkipReason.NOISE

    def test_unsupported_extension(self):
        assert classify_skip("malware.exe") is SkipReason.UNSUPPORTED_EXTENSION
        assert classify_skip("library.dll") is SkipReason.UNSUPPORTED_EXTENSION
        assert classify_skip("vimswap.swp") is SkipReason.UNSUPPORTED_EXTENSION
        # NB: the plan suggested ``.canvas`` here, but Phase 1 added that to
        # the plain-text allowlist. Use a truly non-allowlisted extension.
        assert classify_skip("blueprint.dwg") is SkipReason.UNSUPPORTED_EXTENSION

    def test_no_extension_is_unsupported(self):
        """README, LICENSE — these are files the user might reasonably expect
        ingested. Counting them as unsupported (not noise) gives a more useful
        UX prompt than silently filtering."""
        assert classify_skip("README") is SkipReason.UNSUPPORTED_EXTENSION
        assert classify_skip("LICENSE") is SkipReason.UNSUPPORTED_EXTENSION


# ---------------------------------------------------------------------------
# JSON metadata sidecars (#728): `<stem>.json` beside a document is attached
# to it by SidecarExtractor and must not become a document of its own.
# ---------------------------------------------------------------------------


class TestSidecarClassification:
    def test_json_beside_admitted_sibling_is_a_sidecar(self, tmp_path):
        (tmp_path / "INV-001.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / "INV-001.json").write_text('{"vendor": "Acme"}')
        sidecar = str(tmp_path / "INV-001.json")
        assert is_sidecar(sidecar) is True
        assert classify_skip("INV-001.json", sidecar) is SkipReason.SIDECAR

    def test_json_alone_is_an_ordinary_document(self, tmp_path):
        (tmp_path / "data.json").write_text("{}")
        alone = str(tmp_path / "data.json")
        assert is_sidecar(alone) is False
        assert classify_skip("data.json", alone) is None

    def test_sibling_must_itself_be_admitted(self, tmp_path):
        """A neighbour the watcher rejects (unsupported extension, AppleDouble
        noise) does not make the .json a sidecar: nothing would carry its facts."""
        (tmp_path / "dump.exe").write_bytes(b"MZ")
        (tmp_path / "._dump.pdf").write_bytes(b"AppleDouble")
        # A payload the extractor would accept, so only the sibling rule is under test.
        (tmp_path / "dump.json").write_text('{"vendor": "Acme"}')
        assert is_sidecar(str(tmp_path / "dump.json")) is False

    def test_stem_must_match_exactly(self, tmp_path):
        (tmp_path / "report.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / "report-notes.json").write_text("{}")
        assert is_sidecar(str(tmp_path / "report-notes.json")) is False

    def test_non_json_is_never_a_sidecar(self, tmp_path):
        (tmp_path / "notes.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / "notes.md").write_text("# notes\n")
        assert is_sidecar(str(tmp_path / "notes.md")) is False

    def test_name_only_classification_never_says_sidecar(self, tmp_path):
        """The API validates by name and has no folder to look at."""
        (tmp_path / "INV-001.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / "INV-001.json").write_text("{}")
        assert classify_skip("INV-001.json") is None
        assert _should_ignore("INV-001.json") is False

    def test_unlistable_directory_is_not_a_sidecar(self, tmp_path):
        assert is_sidecar(str(tmp_path / "missing-dir" / "x.json")) is False

    def test_suffix_case_follows_what_the_extractor_opens(self, tmp_path):
        """`with_suffix(".json")` opens `INV-001.JSON` on a case-insensitive
        volume (a sidecar there) and not on a case-sensitive one (a document
        there); the watcher agrees with the extractor on either."""
        pdf = tmp_path / "INV-001.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        (tmp_path / "INV-001.JSON").write_text('{"vendor": "Acme"}')
        attached = SidecarExtractor().extract(doc=SimpleNamespace(doc_id="d"), raw_bytes=b"", source_path=str(pdf))
        assert is_sidecar(str(tmp_path / "INV-001.JSON")) is (attached is not None)
        assert (attached is not None) is volume_is_case_insensitive(tmp_path)

    @pytest.mark.parametrize(
        ("payload", "attached"),
        [
            ('{"vendor": "Acme"}', True),
            ("[1, 2, 3]", False),
            ("{}", False),
            ("{not json", False),
            (json.dumps({"blob": "x" * 70_000}), False),
        ],
        ids=["object", "list", "empty", "malformed", "oversize"],
    )
    def test_watcher_and_extractor_agree(self, tmp_path, payload, attached):
        """One predicate on both sides: a .json beside a document is either
        attached by the extract stage or indexed by the watcher, never neither."""
        pdf = tmp_path / "INV-001.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        sidecar = tmp_path / "INV-001.json"
        sidecar.write_text(payload)

        extracted = SidecarExtractor().extract(doc=SimpleNamespace(doc_id="d"), raw_bytes=b"", source_path=str(pdf))
        assert (extracted is not None) is attached
        assert is_sidecar(str(sidecar)) is attached
        assert (classify_skip("INV-001.json", str(sidecar)) is SkipReason.SIDECAR) is attached

    def test_sibling_names_spare_the_listing(self, tmp_path):
        """The initial scan already holds the directory listing; it decides."""
        (tmp_path / "INV-001.json").write_text('{"vendor": "Acme"}')
        assert is_sidecar(str(tmp_path / "INV-001.json"), sibling_names=["INV-001.pdf"]) is True
        assert is_sidecar(str(tmp_path / "INV-001.json"), sibling_names=[]) is False

    def test_missing_json_is_judged_by_its_sibling(self, tmp_path):
        """A deleted sidecar has no contents to check; the sibling alone
        decides here, and handle_event asks the database what it was."""
        (tmp_path / "INV-001.pdf").write_bytes(b"%PDF-1.4")
        assert is_sidecar(str(tmp_path / "INV-001.json")) is True
        assert is_sidecar(str(tmp_path / "other.json")) is False


def _sidecar_pair(tmp_path, stem="INV-001"):
    pdf = tmp_path / f"{stem}.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    sidecar = tmp_path / f"{stem}.json"
    sidecar.write_text('{"vendor": "Acme", "total_usd": 1200}')
    return pdf, sidecar


def test_sidecar_json_beside_document_is_not_indexed(sync_session, folder, tmp_path):
    """Event path: the document is indexed once, the sidecar not at all."""
    pdf, sidecar = _sidecar_pair(tmp_path)
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    doc = sync_session.query(Document).one()
    assert doc.canonical_filename == "INV-001.pdf"
    assert sync_session.query(WatchedFile).one().relative_path == "INV-001.pdf"
    assert sync_session.query(IngestionJob).one().doc_id == doc.doc_id


def test_json_without_sibling_is_indexed(sync_session, folder, tmp_path):
    f = tmp_path / "settings-export.json"
    f.write_text('{"theme": "dark"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "settings-export.json", str(f)))
    sync_session.commit()

    doc = sync_session.query(Document).one()
    assert doc.canonical_filename == "settings-export.json"
    assert doc.mime_type == "application/json"
    assert doc.status == "active"


def test_sidecar_landing_first_is_retired_when_its_document_arrives(sync_session, folder, tmp_path):
    """The sidecar may be written before the document it describes. It is
    an ordinary document until the sibling lands, then leaves the index."""
    sidecar = tmp_path / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    json_doc = sync_session.query(Document).one()
    assert json_doc.status == "active"

    pdf = tmp_path / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    sync_session.commit()

    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.json").one()
    assert json_wf.status == WatchedFileStatus.removed
    assert json_wf.removed_at is not None
    sync_session.refresh(json_doc)
    assert json_doc.status == "removed"
    pdf_doc = sync_session.query(Document).filter_by(canonical_filename="INV-001.pdf").one()
    assert pdf_doc.status == "active"
    assert sync_session.query(IngestionJob).filter_by(doc_id=pdf_doc.doc_id).count() == 1

    # A later event for the sidecar itself does not bring the row back.
    sidecar.write_text('{"vendor": "Acme", "total_usd": 1200}')
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    sync_session.refresh(json_wf)
    assert json_wf.status == WatchedFileStatus.removed
    assert sync_session.query(Document).count() == 2


def _index_pair_as_an_earlier_build_did(sync_session, folder, tmp_path, monkeypatch):
    """Rows as builds before #728 left them: document and sidecar both active.

    The document is indexed first so its arrival has no sidecar row to
    retire; the sidecar is then admitted with the sibling check disabled.
    """
    import harbor_clerk.watcher.events as ev

    pdf, sidecar = _sidecar_pair(tmp_path)
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    with monkeypatch.context() as m:
        m.setattr(ev, "sidecar_owner_names", lambda _path, *_args, **_kwargs: [])
        handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    assert sync_session.query(WatchedFile).filter_by(status=WatchedFileStatus.active).count() == 2
    return pdf, sidecar


def test_sidecar_indexed_by_an_earlier_build_is_retired_by_a_no_op_sibling_event(
    sync_session, folder, tmp_path, monkeypatch
):
    """The initial scan revisits every file with an unchanged hash; that
    no-op visit of the document is what retires the sidecar's stale row."""
    pdf, _ = _index_pair_as_an_earlier_build_did(sync_session, folder, tmp_path, monkeypatch)

    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    sync_session.commit()

    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.json").one()
    assert json_wf.status == WatchedFileStatus.removed
    assert sync_session.query(Document).filter_by(doc_id=json_wf.doc_id).one().status == "removed"
    pdf_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.pdf").one()
    assert pdf_wf.status == WatchedFileStatus.active
    assert sync_session.query(Document).filter_by(doc_id=pdf_wf.doc_id).one().status == "active"


def test_sidecar_indexed_by_an_earlier_build_is_retired_by_its_own_event(sync_session, folder, tmp_path, monkeypatch):
    _, sidecar = _index_pair_as_an_earlier_build_did(sync_session, folder, tmp_path, monkeypatch)

    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.json").one()
    assert json_wf.status == WatchedFileStatus.removed
    assert sync_session.query(Document).filter_by(doc_id=json_wf.doc_id).one().status == "removed"


def test_deleting_a_sidecar_an_earlier_build_indexed_is_an_ordinary_delete(sync_session, folder, tmp_path, monkeypatch):
    """The file is gone, so its active row says it was a document too: the
    delete branch handles it as for any deleted file (its document is hidden,
    #604), and the sibling is left alone because its metadata never carried
    the sidecar namespace."""
    pdf, sidecar = _index_pair_as_an_earlier_build_did(sync_session, folder, tmp_path, monkeypatch)
    pdf_doc = sync_session.query(Document).filter_by(canonical_filename="INV-001.pdf").one()

    sidecar.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.json").one()
    assert json_wf.status == WatchedFileStatus.removed
    assert json_wf.removed_at is not None
    assert sync_session.query(Document).filter_by(doc_id=json_wf.doc_id).one().status == "removed"
    sync_session.refresh(pdf_doc)
    assert pdf_doc.status == "active"
    assert pdf_doc.pipeline_seq == 0


@pytest.mark.parametrize(
    "content_after", [b"same bytes", b"changed bytes"], ids=["branch3-same-sha", "branch4-new-sha"]
)
def test_resurrected_row_restores_document_visibility(sync_session, folder, tmp_path, content_after):
    """A row retired with its document hidden (a sidecar whose sibling has
    gone, or the API's /watch/remove) comes back visible when its file does."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"same bytes")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()
    wf = sync_session.query(WatchedFile).one()
    doc = sync_session.query(Document).one()
    wf.status = WatchedFileStatus.removed
    doc.status = "removed"
    sync_session.commit()

    f.write_bytes(content_after)
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    sync_session.refresh(wf)
    sync_session.refresh(doc)
    assert wf.status == WatchedFileStatus.active
    assert doc.status == "active"


@pytest.mark.parametrize(
    ("row_status", "content_after"),
    [
        (WatchedFileStatus.active, b"changed bytes"),
        (WatchedFileStatus.removed, b"same bytes"),
        (WatchedFileStatus.removed, b"changed bytes"),
    ],
    ids=["branch2-active-edit", "branch3-removed-same-sha", "branch4-removed-new-sha"],
)
def test_admin_deleted_document_is_not_revived_by_filesystem_events(
    sync_session, folder, tmp_path, row_status, content_after
):
    """DELETE /docs/{id} sets "deleted" and leaves the WatchedFile alone. No
    edit, trash or restore of the file on disk may undo an admin's decision;
    only the watcher's own "removed" is the watcher's to reverse."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"same bytes")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()
    wf = sync_session.query(WatchedFile).one()
    doc = sync_session.query(Document).one()
    doc.status = "deleted"
    wf.status = row_status
    sync_session.commit()

    f.write_bytes(content_after)
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "doc.pdf", str(f)))
    sync_session.commit()

    sync_session.refresh(wf)
    sync_session.refresh(doc)
    assert wf.status == WatchedFileStatus.active
    assert doc.status == "deleted"


def test_retiring_a_sidecar_row_leaves_an_admin_deleted_document_deleted(sync_session, folder, tmp_path, monkeypatch):
    """The retire hides an active duplicate; an admin's "deleted" outranks it
    and stays what the audit log says it is (the reaper hard-deletes the row
    and document 30 days after `removed_at` whatever the status)."""
    pdf, _ = _index_pair_as_an_earlier_build_did(sync_session, folder, tmp_path, monkeypatch)
    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.json").one()
    json_doc = sync_session.query(Document).filter_by(doc_id=json_wf.doc_id).one()
    json_doc.status = "deleted"
    sync_session.commit()

    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    sync_session.commit()

    sync_session.refresh(json_wf)
    sync_session.refresh(json_doc)
    assert json_wf.status == WatchedFileStatus.removed
    assert json_doc.status == "deleted"


# ---------------------------------------------------------------------------
# The extract stage is the sidecar's only reader, so a sidecar event after the
# document was extracted must extract it again (#760).
# ---------------------------------------------------------------------------


def _mark_extracted(sync_session, doc_id):
    """As the worker leaves a document once extract has run: no queued job."""
    for job in sync_session.query(IngestionJob).filter_by(doc_id=doc_id).all():
        job.status = JobStatus.done
    sync_session.commit()


def _queued_extract_jobs(sync_session, doc_id) -> int:
    return (
        sync_session.query(IngestionJob)
        .filter_by(doc_id=doc_id, stage=JobStage.extract, status=JobStatus.queued)
        .count()
    )


def test_sidecar_written_after_document_is_extracted_requeues_extract(sync_session, folder, tmp_path):
    pdf = tmp_path / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    _mark_extracted(sync_session, doc.doc_id)

    sidecar = tmp_path / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    assert sync_session.query(Document).count() == 1, "the sidecar is still not a document"
    sync_session.refresh(doc)
    assert doc.pipeline_seq == 1
    assert doc.pipeline_status == PipelineStatus.queued
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1

    # An edit once that extraction has run queues another.
    _mark_extracted(sync_session, doc.doc_id)
    sidecar.write_text('{"vendor": "Acme", "total_usd": 1200}')
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    sync_session.refresh(doc)
    assert doc.pipeline_seq == 2
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1


_EXTRACTED_WITH_SIDECAR = {
    "tika": {"content_type": "application/pdf"},
    "sidecar": {"vendor": "Acme"},
    "_source_provenance": {"tika": "2026-09-27T10:00:00+00:00", "sidecar": "2026-09-27T10:00:00+00:00"},
}


def _mark_extracted_with_sidecar(sync_session, doc) -> None:
    """As the extract stage leaves a document whose sidecar it read (see `_run_extractors`)."""
    _mark_extracted(sync_session, doc.doc_id)
    doc.doc_metadata = dict(_EXTRACTED_WITH_SIDECAR)
    sync_session.commit()


def test_deleted_sidecar_drops_its_namespace_from_the_document_that_read_it(sync_session, folder, tmp_path):
    """Removing the sidecar removes `metadata.sidecar.*` and its provenance
    stamp in place, leaving the other namespaces, the chunks and the pipeline
    alone: there is nothing on disk to extract."""
    pdf = tmp_path / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    sidecar = tmp_path / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    _mark_extracted_with_sidecar(sync_session, doc)
    sync_session.add(Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="invoice body"))
    sync_session.commit()

    sidecar.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    sync_session.refresh(doc)
    assert doc.doc_metadata == {
        "tika": {"content_type": "application/pdf"},
        "_source_provenance": {"tika": "2026-09-27T10:00:00+00:00"},
    }
    assert doc.pipeline_seq == 0
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 0
    assert sync_session.query(Chunk).filter_by(doc_id=doc.doc_id).count() == 1
    assert sync_session.query(WatchedFile).count() == 1, "no row was ever created for the sidecar"


def test_deleting_document_and_sidecar_together_sidecar_event_first(sync_session, folder, tmp_path):
    """Trash both; the `.json` event is handled while the document is still
    on disk (Finder removes files one after another). The owner must keep its
    chunks and its pipeline: a re-extraction here would race its own deletion
    a moment later, strip the chunks and queue an extract of a path that is
    gone, leaving an empty, erroring document. Its own delete event then marks
    its row removed and hides the document (#604), chunks intact for a return."""
    pdf = tmp_path / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    sidecar = tmp_path / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    _mark_extracted_with_sidecar(sync_session, doc)
    sync_session.add(Chunk(doc_id=doc.doc_id, chunk_num=0, chunk_text="invoice body"))
    sync_session.commit()

    sidecar.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    pdf.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "INV-001.pdf", str(pdf)))
    sync_session.commit()

    sync_session.refresh(doc)
    assert doc.pipeline_seq == 0
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 0
    assert sync_session.query(Chunk).filter_by(doc_id=doc.doc_id).count() == 1, "its chunks are kept"
    assert "sidecar" not in doc.doc_metadata
    assert sync_session.query(WatchedFile).one().status == WatchedFileStatus.removed
    assert doc.status == "removed"


def test_sidecar_in_a_subdirectory(sync_session, folder, tmp_path):
    """Relative paths carry the directory; the owner lookup must too."""
    sub = tmp_path / "invoices" / "2024-Q3"
    sub.mkdir(parents=True)
    pdf = sub / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "invoices/2024-Q3/INV-001.pdf", str(pdf)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    _mark_extracted(sync_session, doc.doc_id)

    sidecar = sub / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    handle_event(
        sync_session, FileEvent(EventKind.created, folder.folder_id, "invoices/2024-Q3/INV-001.json", str(sidecar))
    )
    sync_session.commit()

    assert sync_session.query(Document).count() == 1
    sync_session.refresh(doc)
    assert doc.pipeline_seq == 1
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1


def test_sidecar_with_two_owners_requeues_both(sync_session, folder, tmp_path):
    """`x.json` beside `x.md` and `x.pdf`: the extractor attaches it to both, so both are refreshed."""
    md = tmp_path / "x.md"
    md.write_text("# x\n")
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "x.md", str(md)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "x.pdf", str(pdf)))
    sync_session.commit()
    docs = sync_session.query(Document).all()
    assert len(docs) == 2
    for d in docs:
        _mark_extracted(sync_session, d.doc_id)

    sidecar = tmp_path / "x.json"
    sidecar.write_text('{"topic": "x"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "x.json", str(sidecar)))
    sync_session.commit()

    assert sync_session.query(Document).count() == 2
    for d in docs:
        sync_session.refresh(d)
        assert d.pipeline_seq == 1, d.canonical_filename
        assert _queued_extract_jobs(sync_session, d.doc_id) == 1, d.canonical_filename


def test_deleting_an_ordinary_json_beside_a_document_is_an_ordinary_delete(sync_session, folder, tmp_path):
    """`list.json` (a JSON list) beside `list.md` was never a sidecar: its
    deletion does not re-extract `list.md`, whose metadata never carried the
    sidecar namespace; the `.json` document is hidden as any deleted file's is."""
    md = tmp_path / "list.md"
    md.write_text("# list\n")
    listing = tmp_path / "list.json"
    listing.write_text("[1, 2, 3]")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "list.md", str(md)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "list.json", str(listing)))
    sync_session.commit()
    md_doc = sync_session.query(Document).filter_by(canonical_filename="list.md").one()
    json_doc = sync_session.query(Document).filter_by(canonical_filename="list.json").one()
    _mark_extracted(sync_session, md_doc.doc_id)

    listing.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "list.json", str(listing)))
    sync_session.commit()

    sync_session.refresh(md_doc)
    assert md_doc.pipeline_seq == 0
    assert _queued_extract_jobs(sync_session, md_doc.doc_id) == 0
    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="list.json").one()
    assert json_wf.status == WatchedFileStatus.removed
    sync_session.refresh(json_doc)
    assert json_doc.status == "removed"
    sync_session.refresh(md_doc)
    assert md_doc.status == "active"


@pytest.mark.parametrize("md_after", [b"# list\n", b"# list, edited\n"], ids=["same-sha", "new-sha"])
def test_sibling_event_leaves_a_declined_json_document_alone(sync_session, folder, tmp_path, md_after):
    """A same-stem `.json` the extractor would decline is a document in its
    own right; an event on its neighbour, the same-hash visit of every
    initial scan included, must not hide it."""
    md = tmp_path / "list.md"
    md.write_bytes(b"# list\n")
    listing = tmp_path / "list.json"
    listing.write_text("[1, 2, 3]")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "list.md", str(md)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "list.json", str(listing)))
    sync_session.commit()
    assert sync_session.query(Document).count() == 2

    md.write_bytes(md_after)
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "list.md", str(md)))
    sync_session.commit()

    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="list.json").one()
    assert json_wf.status == WatchedFileStatus.active
    assert sync_session.query(Document).filter_by(doc_id=json_wf.doc_id).one().status == "active"


def test_sidecar_arriving_while_extract_is_queued_is_read_by_that_extract(sync_session, folder, tmp_path):
    """Document and sidecar dropped together: the queued extract will read the
    sidecar as it is, so it is not re-queued with a bumped generation."""
    pdf, sidecar = _sidecar_pair(tmp_path)
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    doc = sync_session.query(Document).one()
    assert doc.pipeline_seq == 0
    assert sync_session.query(IngestionJob).filter_by(doc_id=doc.doc_id).count() == 1


def test_sidecar_event_does_not_requeue_an_admin_deleted_sibling(sync_session, folder, tmp_path):
    pdf = tmp_path / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.pdf", str(pdf)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    _mark_extracted(sync_session, doc.doc_id)
    doc.status = "deleted"
    sync_session.commit()

    sidecar = tmp_path / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()

    sync_session.refresh(doc)
    assert doc.pipeline_seq == 0
    assert doc.status == "deleted"
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 0


def test_declined_json_beside_document_is_indexed_and_does_not_requeue(sync_session, folder, tmp_path):
    """What the extractor would refuse (here a JSON list) must not vanish
    from both sides: it is a document, and its neighbour is left alone."""
    md = tmp_path / "list.md"
    md.write_text("# list\n")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "list.md", str(md)))
    sync_session.commit()
    md_doc = sync_session.query(Document).one()
    _mark_extracted(sync_session, md_doc.doc_id)

    listing = tmp_path / "list.json"
    listing.write_text("[1, 2, 3]")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "list.json", str(listing)))
    sync_session.commit()

    assert sorted(d.canonical_filename for d in sync_session.query(Document).all()) == ["list.json", "list.md"]
    sync_session.refresh(md_doc)
    assert md_doc.pipeline_seq == 0
    assert _queued_extract_jobs(sync_session, md_doc.doc_id) == 0


# ---------------------------------------------------------------------------
# Deletes hide the document; moves keep it; a delete is checked on disk
# (#604, #847)
# ---------------------------------------------------------------------------


def _index(sync_session, folder, path, rel):
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, rel, str(path)))
    sync_session.commit()
    wf = sync_session.query(WatchedFile).filter_by(relative_path=rel).one()
    return wf, sync_session.query(Document).filter_by(doc_id=wf.doc_id).one()


def _moved(folder, tmp_path, src_rel, dest_rel):
    return FileEvent(
        EventKind.moved,
        folder.folder_id,
        src_rel,
        str(tmp_path / src_rel),
        dest_relative_path=dest_rel,
        dest_absolute_path=str(tmp_path / dest_rel),
    )


def test_deleted_file_hides_its_document_and_its_return_restores_it(sync_session, folder, tmp_path):
    """#604: the document leaves search with the file, and comes back with it, unreprocessed."""
    f = tmp_path / "doc.txt"
    f.write_text("body")
    wf, doc = _index(sync_session, folder, f, "doc.txt")

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    assert (wf.status, doc.status) == (WatchedFileStatus.removed, "removed")

    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    assert (wf.status, doc.status, doc.pipeline_seq) == (WatchedFileStatus.active, "active", 0)


def test_hiding_then_restoring_a_watched_document_leaves_updated_at(sync_session, folder, tmp_path):
    """#618: neither hiding (retire_watched_file) nor restoring (restore_document) moves updated_at.
    A removed row is reaped by WatchedFile.removed_at, not by updated_at; a hide that moved it would
    re-date the document for good once the file came back (a sub-folder rename caught by move detection)."""
    from datetime import UTC, datetime

    long_ago = datetime(2020, 1, 1, tzinfo=UTC)
    f = tmp_path / "doc.txt"
    f.write_text("body")
    wf, doc = _index(sync_session, folder, f, "doc.txt")
    doc.updated_at = long_ago
    sync_session.commit()

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    sync_session.expire_all()
    assert doc.status == "removed"
    assert doc.updated_at == long_ago

    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    sync_session.expire_all()
    assert doc.status == "active"
    assert doc.updated_at == long_ago


def test_deleted_file_leaves_an_admin_deleted_document_deleted(sync_session, folder, tmp_path):
    f = tmp_path / "doc.txt"
    f.write_text("body")
    wf, doc = _index(sync_session, folder, f, "doc.txt")
    doc.status = "deleted"
    sync_session.commit()

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    assert (wf.status, doc.status) == (WatchedFileStatus.removed, "deleted")


def test_delete_event_for_a_file_on_disk_is_a_modify(sync_session, folder, tmp_path):
    """#847: an atomic save reports a delete after the new content is in place.
    The file exists, so the row stays active and the new content is indexed."""
    f = tmp_path / "doc.txt"
    f.write_text("v1")
    wf, doc = _index(sync_session, folder, f, "doc.txt")

    f.write_text("v2")
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    assert (wf.status, doc.status) == (WatchedFileStatus.active, "active")
    assert doc.sha256 == hashlib.sha256(b"v2").digest()
    assert doc.pipeline_seq == 1


def test_delete_then_create_of_the_same_path_ends_active_and_reindexed(sync_session, folder, tmp_path):
    f = tmp_path / "doc.txt"
    f.write_text("v1")
    wf, doc = _index(sync_session, folder, f, "doc.txt")

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "doc.txt", str(f)))
    f.write_text("v2")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    assert (wf.status, doc.status, doc.pipeline_seq) == (WatchedFileStatus.active, "active", 1)
    assert doc.sha256 == hashlib.sha256(b"v2").digest()


def test_case_only_rename_does_not_keep_the_old_name_alive(sync_session, folder, tmp_path):
    """On a case-insensitive volume `isfile("Doc.txt")` is true after a rename to
    `doc.txt`; the existence check must still call the old name gone."""
    f = tmp_path / "Doc.txt"
    f.write_text("body")
    wf, doc = _index(sync_session, folder, f, "Doc.txt")
    f.rename(tmp_path / "doc.txt")

    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "Doc.txt", str(f)))
    sync_session.commit()
    assert wf.status == WatchedFileStatus.removed


def test_rename_keeps_the_document_and_moves_its_path(sync_session, folder, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("body")
    wf, doc = _index(sync_session, folder, src, "a.txt")
    _mark_extracted(sync_session, doc.doc_id)
    (tmp_path / "sub").mkdir()
    src.rename(tmp_path / "sub" / "b.txt")

    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "sub/b.txt"))
    sync_session.commit()

    assert sync_session.query(WatchedFile).count() == 1
    assert (wf.relative_path, wf.status) == ("sub/b.txt", WatchedFileStatus.active)
    assert doc.source_path == str(tmp_path / "sub" / "b.txt")
    assert (doc.canonical_filename, doc.title, doc.status) == ("b.txt", "b", "active")
    assert doc.pipeline_seq == 0, "unchanged content is not re-indexed"
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 0


def test_rename_to_another_type_reextracts_under_the_same_document(sync_session, folder, tmp_path):
    src = tmp_path / "notes.txt"
    src.write_text("# notes\n")
    wf, doc = _index(sync_session, folder, src, "notes.txt")
    _mark_extracted(sync_session, doc.doc_id)
    src.rename(tmp_path / "notes.md")

    handle_event(sync_session, _moved(folder, tmp_path, "notes.txt", "notes.md"))
    sync_session.commit()

    assert wf.relative_path == "notes.md"
    assert doc.mime_type == guess_mime_type("notes.md")
    assert doc.pipeline_seq == 1
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1


def test_rename_with_changed_content_reprocesses_in_place(sync_session, folder, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("v1")
    wf, doc = _index(sync_session, folder, src, "a.txt")
    src.rename(tmp_path / "b.txt")
    (tmp_path / "b.txt").write_text("v2")

    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "b.txt"))
    sync_session.commit()

    assert wf.relative_path == "b.txt"
    assert (doc.pipeline_seq, doc.sha256) == (1, hashlib.sha256(b"v2").digest())


def test_rename_over_a_known_path_keeps_the_destination_document(sync_session, folder, tmp_path):
    """`mv a.txt b.txt` over an indexed b.txt, or an atomic save whose temp file
    has an admitted name: b.txt's document, the one its path cites, takes the
    content; a.txt's row is retired as a deleted file."""
    a = tmp_path / "a.txt"
    a.write_text("new content")
    b = tmp_path / "b.txt"
    b.write_text("old content")
    a_wf, a_doc = _index(sync_session, folder, a, "a.txt")
    b_wf, b_doc = _index(sync_session, folder, b, "b.txt")
    a.replace(b)

    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "b.txt"))
    sync_session.commit()

    assert (a_wf.status, a_doc.status) == (WatchedFileStatus.removed, "removed")
    assert (b_wf.status, b_doc.status) == (WatchedFileStatus.active, "active")
    assert b_doc.sha256 == hashlib.sha256(b"new content").digest()
    assert b_doc.pipeline_seq == 1


def test_rename_from_an_ignored_temp_name_is_a_modify(sync_session, folder, tmp_path):
    """The editor's atomic save: write `doc.txt.tmp`, rename it over `doc.txt`."""
    f = tmp_path / "doc.txt"
    f.write_text("v1")
    wf, doc = _index(sync_session, folder, f, "doc.txt")
    tmp = tmp_path / "doc.txt.tmp"
    tmp.write_text("v2")
    tmp.replace(f)

    handle_event(sync_session, _moved(folder, tmp_path, "doc.txt.tmp", "doc.txt"))
    sync_session.commit()

    assert (wf.status, doc.status, doc.pipeline_seq) == (WatchedFileStatus.active, "active", 1)
    assert doc.sha256 == hashlib.sha256(b"v2").digest()


def test_rename_to_an_ignored_name_is_a_delete(sync_session, folder, tmp_path):
    f = tmp_path / "doc.txt"
    f.write_text("body")
    wf, doc = _index(sync_session, folder, f, "doc.txt")
    f.rename(tmp_path / "doc.txt~")

    handle_event(sync_session, _moved(folder, tmp_path, "doc.txt", "doc.txt~"))
    sync_session.commit()
    assert (wf.status, doc.status) == (WatchedFileStatus.removed, "removed")


def test_rename_of_an_unknown_file_indexes_the_destination(sync_session, folder, tmp_path):
    (tmp_path / "b.txt").write_text("body")
    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "b.txt"))
    sync_session.commit()
    assert [wf.relative_path for wf in sync_session.query(WatchedFile).all()] == ["b.txt"]


def test_rename_of_a_removed_row_resurrects_it_under_the_new_name(sync_session, folder, tmp_path):
    """A reconciliation can retire the source a moment before the move event lands."""
    src = tmp_path / "a.txt"
    src.write_text("body")
    wf, doc = _index(sync_session, folder, src, "a.txt")
    src.rename(tmp_path / "b.txt")
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "a.txt", str(src)))
    sync_session.commit()
    assert doc.status == "removed"

    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "b.txt"))
    sync_session.commit()
    assert (wf.relative_path, wf.status, doc.status, doc.pipeline_seq) == (
        "b.txt",
        WatchedFileStatus.active,
        "active",
        0,
    )


def test_deleted_directory_retires_only_the_files_gone_from_under_it(sync_session, folder, tmp_path):
    """FSEvents reports a directory moved out of the tree as the directory alone."""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("a")
    (tmp_path / "sub2").mkdir()
    (tmp_path / "sub2" / "c.txt").write_text("c")
    (tmp_path / "top.txt").write_text("t")
    for rel in ("sub/a.txt", "sub2/c.txt", "top.txt"):
        _index(sync_session, folder, tmp_path / rel, rel)
    (sub / "a.txt").unlink()
    sub.rmdir()

    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "sub", str(sub), is_directory=True))
    sync_session.commit()

    status = {wf.relative_path: wf.status for wf in sync_session.query(WatchedFile).all()}
    assert status == {
        "sub/a.txt": WatchedFileStatus.removed,
        "sub2/c.txt": WatchedFileStatus.active,
        "top.txt": WatchedFileStatus.active,
    }
    hidden = {d.canonical_filename: d.status for d in sync_session.query(Document).all()}
    assert hidden == {"a.txt": "removed", "c.txt": "active", "top.txt": "active"}


# ---------------------------------------------------------------------------
# Moves and metadata sidecars, retired destinations, exact existence (#860 review)
# ---------------------------------------------------------------------------


def test_rename_away_from_its_sidecar_rereads_and_releases_the_sidecar(sync_session, folder, tmp_path):
    """`mv INV-001.pdf INV-002.pdf` beside `INV-001.json`: the document's
    `metadata.sidecar` came from INV-001.json and is stale, so it is extracted
    again (reading INV-002.json, or none); INV-001.json, owned by nothing now,
    becomes an ordinary document rather than vanishing from both places."""
    pdf = tmp_path / "INV-001.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice body")
    sidecar = tmp_path / "INV-001.json"
    sidecar.write_text('{"vendor": "Acme"}')
    wf, doc = _index(sync_session, folder, pdf, "INV-001.pdf")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "INV-001.json", str(sidecar)))
    sync_session.commit()
    _mark_extracted_with_sidecar(sync_session, doc)
    assert sync_session.query(WatchedFile).count() == 1, "the sidecar is not a document while it is owned"

    pdf.rename(tmp_path / "INV-002.pdf")
    handle_event(sync_session, _moved(folder, tmp_path, "INV-001.pdf", "INV-002.pdf"))
    sync_session.commit()

    assert (wf.relative_path, doc.status) == ("INV-002.pdf", "active")
    assert doc.pipeline_seq == 1
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1
    json_wf = sync_session.query(WatchedFile).filter_by(relative_path="INV-001.json").one()
    json_doc = sync_session.query(Document).filter_by(doc_id=json_wf.doc_id).one()
    assert (json_wf.status, json_doc.status) == (WatchedFileStatus.active, "active")


def test_rename_onto_the_stem_of_an_indexed_json_reads_it_as_the_sidecar(sync_session, folder, tmp_path):
    """`mv draft.pdf INV-003.pdf` where INV-003.json was indexed as a document
    (it had no sibling): it is retired as a document and read as the PDF's
    sidecar, so it is in exactly one of the two places."""
    sidecar = tmp_path / "INV-003.json"
    sidecar.write_text('{"vendor": "Acme"}')
    json_wf, json_doc = _index(sync_session, folder, sidecar, "INV-003.json")
    draft = tmp_path / "draft.pdf"
    draft.write_bytes(b"%PDF-1.4 draft body")
    wf, doc = _index(sync_session, folder, draft, "draft.pdf")
    _mark_extracted(sync_session, doc.doc_id)

    draft.rename(tmp_path / "INV-003.pdf")
    handle_event(sync_session, _moved(folder, tmp_path, "draft.pdf", "INV-003.pdf"))
    sync_session.commit()

    assert (json_wf.status, json_doc.status) == (WatchedFileStatus.removed, "removed")
    assert (wf.relative_path, doc.status, doc.pipeline_seq) == ("INV-003.pdf", "active", 1)
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1


def test_rename_within_a_stem_change_without_sidecars_does_not_reextract(sync_session, folder, tmp_path):
    src = tmp_path / "a.pdf"
    src.write_bytes(b"%PDF-1.4 body")
    wf, doc = _index(sync_session, folder, src, "a.pdf")
    _mark_extracted(sync_session, doc.doc_id)
    src.rename(tmp_path / "b.pdf")

    handle_event(sync_session, _moved(folder, tmp_path, "a.pdf", "b.pdf"))
    sync_session.commit()
    assert doc.pipeline_seq == 0
    assert sync_session.query(WatchedFile).count() == 1


def test_rename_onto_a_retired_path_deletes_nothing(sync_session, folder, tmp_path):
    """Delete report.txt, later `mv draft.txt report.txt`: the path's own row
    comes back with the moved content (reprocessed), as on main, and draft's row
    is retired, still there to be adopted. Nothing on the event path deletes a
    row or a document: an earlier version dropped the retired report row and its
    document, which a stale event could aim at a live one."""
    report = tmp_path / "report.txt"
    report.write_text("old report")
    old_wf, old_doc = _index(sync_session, folder, report, "report.txt")
    old_doc_id = old_doc.doc_id
    report.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "report.txt", str(report)))
    sync_session.commit()
    draft = tmp_path / "draft.txt"
    draft.write_text("draft body")
    wf, doc = _index(sync_session, folder, draft, "draft.txt")

    draft.rename(report)
    handle_event(sync_session, _moved(folder, tmp_path, "draft.txt", "report.txt"))
    sync_session.commit()

    rows = sync_session.query(WatchedFile).order_by(WatchedFile.relative_path).all()
    assert [(r.relative_path, r.status, r.doc_id) for r in rows] == [
        ("draft.txt", WatchedFileStatus.removed, doc.doc_id),
        ("report.txt", WatchedFileStatus.active, old_doc_id),
    ]
    old_doc = sync_session.get(Document, old_doc_id)
    assert (old_doc.status, old_doc.pipeline_seq) == ("active", 1)
    assert old_doc.sha256 == hashlib.sha256(b"draft body").digest()
    assert doc.status == "removed"


def test_file_exists_exact_finds_the_spelling_on_disk(tmp_path):
    nfd = unicodedata.normalize("NFD", "café.txt")
    (tmp_path / nfd).write_text("x")
    assert file_exists_exact(str(tmp_path), nfd)
    assert not file_exists_exact(str(tmp_path), "cafe.txt")


@normalization_insensitive_only
def test_file_exists_exact_follows_the_other_normal_form(tmp_path):
    """macOS may report a name in either normal form; the listing holds one."""
    (tmp_path / unicodedata.normalize("NFD", "café")).mkdir()
    (tmp_path / unicodedata.normalize("NFD", "café") / unicodedata.normalize("NFD", "été.txt")).write_text("x")
    assert file_exists_exact(str(tmp_path), unicodedata.normalize("NFC", "café/été.txt"))


def test_a_missing_file_is_answered_without_listing_its_directory(tmp_path, monkeypatch):
    """A delete in a large directory must not list it: `rm *.pdf` of 10k files
    would list a 20,000-entry directory 10k times under the folder lock."""
    big = tmp_path / "big"
    big.mkdir()
    for i in range(2000):
        (big / f"{i:05d}.pdf").write_bytes(b"x")
    calls = []
    real_listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda path=".": calls.append(path) or real_listdir(path))

    assert not file_exists_exact(str(tmp_path), "big/gone.pdf")
    assert calls == [], "a path that does not resolve needs no listing"
    assert file_exists_exact(str(tmp_path), "big/00001.pdf")
    assert calls == [], "a path that resolves has its spelling read without a listing"


def test_a_resolving_path_under_an_unlistable_directory_is_not_guessed_deleted(tmp_path, monkeypatch):
    (tmp_path / "locked").mkdir()
    (tmp_path / "locked" / "doc.txt").write_text("x")
    real_listdir = os.listdir

    def refusing_listdir(path="."):
        if os.path.basename(str(path)) == "locked":
            raise PermissionError(13, "Permission denied", path)
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", refusing_listdir)
    assert file_exists_exact(str(tmp_path), "locked/doc.txt")
    assert not file_exists_exact(str(tmp_path), "locked/gone.txt"), "a path that does not resolve is still gone"


def test_delete_under_a_search_only_directory_keeps_the_live_document(sync_session, folder, tmp_path):
    """Mode 0311: the file can be reached but its directory cannot be listed.
    A delete event for a file that is there must not retire it."""
    locked = tmp_path / "locked"
    locked.mkdir()
    f = locked / "doc.txt"
    f.write_text("body")
    wf, doc = _index(sync_session, folder, f, "locked/doc.txt")
    locked.chmod(0o311)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running with privileges that list a search-only directory")
        handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "locked/doc.txt", str(f)))
        sync_session.commit()
    finally:
        locked.chmod(0o755)
    assert (wf.status, doc.status) == (WatchedFileStatus.active, "active")


def test_file_exists_exact_requires_a_regular_file(tmp_path):
    (tmp_path / "sub").mkdir()
    assert not file_exists_exact(str(tmp_path), "sub")
    assert not file_exists_exact(str(tmp_path), "sub/missing.txt")


@case_insensitive_only
def test_file_exists_exact_checks_every_component_case(tmp_path):
    """`isfile("Invoices/x.txt")` is true after `mv Invoices invoices` on APFS."""
    (tmp_path / "Invoices").mkdir()
    (tmp_path / "Invoices" / "x.txt").write_text("x")
    (tmp_path / "Invoices").rename(tmp_path / "invoices")
    assert os.path.isfile(tmp_path / "Invoices" / "x.txt"), "the premise: the volume ignores case"
    assert not file_exists_exact(str(tmp_path), "Invoices/x.txt")
    assert file_exists_exact(str(tmp_path), "invoices/x.txt")


@case_insensitive_only
def test_delete_under_a_case_renamed_directory_is_believed(sync_session, folder, tmp_path):
    (tmp_path / "Invoices").mkdir()
    f = tmp_path / "Invoices" / "x.txt"
    f.write_text("x")
    wf, doc = _index(sync_session, folder, f, "Invoices/x.txt")
    (tmp_path / "Invoices").rename(tmp_path / "invoices")

    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "Invoices/x.txt", str(f)))
    sync_session.commit()
    assert (wf.status, doc.status) == (WatchedFileStatus.removed, "removed")


@case_insensitive_only
def test_directory_delete_under_its_old_case_retires_its_files(sync_session, folder, tmp_path):
    (tmp_path / "Invoices").mkdir()
    f = tmp_path / "Invoices" / "x.txt"
    f.write_text("x")
    wf, _doc = _index(sync_session, folder, f, "Invoices/x.txt")
    (tmp_path / "Invoices").rename(tmp_path / "invoices")

    handle_event(
        sync_session,
        FileEvent(EventKind.deleted, folder.folder_id, "Invoices", str(tmp_path / "Invoices"), is_directory=True),
    )
    sync_session.commit()
    assert wf.status == WatchedFileStatus.removed


# ---------------------------------------------------------------------------
# Fifth review of #860: sidecars judged on disk, directory re-creation, queued extracts
# ---------------------------------------------------------------------------


@case_insensitive_only
def test_case_only_rename_keeps_the_sidecar_a_sidecar(sync_session, folder, tmp_path):
    """`mv Report.txt report.txt` beside Report.json: the extractor opens
    `report.json`, which the volume resolves to Report.json, so it stays the
    document's sidecar: not a second document, and nothing to extract again."""
    txt = tmp_path / "Report.txt"
    txt.write_text("report body")
    sidecar = tmp_path / "Report.json"
    sidecar.write_text('{"vendor": "Acme"}')
    wf, doc = _index(sync_session, folder, txt, "Report.txt")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "Report.json", str(sidecar)))
    sync_session.commit()
    _mark_extracted_with_sidecar(sync_session, doc)

    txt.rename(tmp_path / "report.txt")
    handle_event(sync_session, _moved(folder, tmp_path, "Report.txt", "report.txt"))
    sync_session.commit()

    assert [(r.relative_path, r.status) for r in sync_session.query(WatchedFile).all()] == [
        ("report.txt", WatchedFileStatus.active)
    ]
    assert (doc.status, doc.pipeline_seq) == ("active", 0)
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 0
    assert is_sidecar(str(sidecar))


@case_insensitive_only
def test_a_case_variant_sidecar_indexed_as_a_document_is_retired_by_its_owner(sync_session, folder, tmp_path):
    """The duplicate a case-only rename used to leave heals: the owner's next
    event finds the sidecar under the spelling on disk and retires its row."""
    txt = tmp_path / "report.txt"
    txt.write_text("report body")
    sidecar = tmp_path / "Report.json"
    sidecar.write_text('{"vendor": "Acme"}')
    json_wf, json_doc = _index_as_a_document(sync_session, folder, sidecar, "Report.json")

    txt.write_text("report body, edited")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "report.txt", str(txt)))
    sync_session.commit()
    assert (json_wf.status, json_doc.status) == (WatchedFileStatus.removed, "removed")


def _index_as_a_document(sync_session, folder, path, rel):
    """Index a `.json` as an earlier build would have, before sidecar rules applied."""
    import harbor_clerk.watcher.events as ev

    real = ev.sidecar_owner_names
    ev.sidecar_owner_names = lambda _path, *_args, **_kwargs: []
    try:
        return _index(sync_session, folder, path, rel)
    finally:
        ev.sidecar_owner_names = real


def test_a_directory_delete_reported_after_the_directory_is_back_keeps_its_live_files(sync_session, folder, tmp_path):
    """FSEvents can deliver the deletion of `sub/` after `sub/` was re-created and
    refilled (a restore, a sync client): the files there now stay."""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("a")
    wf, doc = _index(sync_session, folder, sub / "a.txt", "sub/a.txt")
    (sub / "a.txt").unlink()
    sub.rmdir()
    sub.mkdir()
    (sub / "a.txt").write_text("a")

    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "sub", str(sub), is_directory=True))
    sync_session.commit()
    assert (wf.status, doc.status) == (WatchedFileStatus.active, "active")


def test_a_move_with_an_extract_still_queued_does_not_extract_twice(sync_session, folder, tmp_path):
    """The queued extract reads the document as it is when it runs (new path,
    new type), so the move adds no second extraction."""
    src = tmp_path / "notes.txt"
    src.write_text("# notes\n")
    wf, doc = _index(sync_session, folder, src, "notes.txt")
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1
    src.rename(tmp_path / "notes.md")

    handle_event(sync_session, _moved(folder, tmp_path, "notes.txt", "notes.md"))
    sync_session.commit()
    assert (wf.relative_path, doc.mime_type) == ("notes.md", guess_mime_type("notes.md"))
    assert doc.pipeline_seq == 0
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1


# ---------------------------------------------------------------------------
# Seventh review of #860: a swap through a temp name, adoption of a split rename
# ---------------------------------------------------------------------------


def _swap_on_disk(tmp_path):
    """`mv a.txt t.txt; mv b.txt a.txt; mv t.txt b.txt`: the state every event is handled against."""
    (tmp_path / "a.txt").rename(tmp_path / "t.txt")
    (tmp_path / "b.txt").rename(tmp_path / "a.txt")
    (tmp_path / "t.txt").rename(tmp_path / "b.txt")


def _active_rows(sync_session) -> dict[str, tuple]:
    return {
        wf.relative_path: (wf.doc_id, wf.sha256)
        for wf in sync_session.query(WatchedFile).filter_by(status=WatchedFileStatus.active).all()
    }


def _seed_pair(sync_session, folder, tmp_path):
    (tmp_path / "a.txt").write_text("alpha")
    (tmp_path / "b.txt").write_text("beta")
    _a_wf, a_doc = _index(sync_session, folder, tmp_path / "a.txt", "a.txt")
    _b_wf, b_doc = _index(sync_session, folder, tmp_path / "b.txt", "b.txt")
    return a_doc.doc_id, b_doc.doc_id


def test_a_swap_whose_last_rename_was_dropped_leaves_no_phantom(sync_session, folder, tmp_path):
    """watchdog 6's FSEvents emitter reports the swap as `a→t`, `b→a` and a
    create of `b`. Both sources are still on disk when the moves are handled, so
    nothing moves: each path keeps its document and is reprocessed with the
    content it now holds (main's by-path result). Nothing is left at t.txt."""
    a_id, b_id = _seed_pair(sync_session, folder, tmp_path)
    _swap_on_disk(tmp_path)

    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "t.txt"))
    handle_event(sync_session, _moved(folder, tmp_path, "b.txt", "a.txt"))
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "b.txt", str(tmp_path / "b.txt")))
    sync_session.commit()

    assert _active_rows(sync_session) == {
        "a.txt": (a_id, hashlib.sha256(b"beta").digest()),
        "b.txt": (b_id, hashlib.sha256(b"alpha").digest()),
    }
    assert {d.doc_id: (d.status, d.pipeline_seq) for d in sync_session.query(Document).all()} == {
        a_id: ("active", 1),
        b_id: ("active", 1),
    }
    assert sync_session.query(WatchedFile).filter_by(relative_path="t.txt").count() == 0


def test_a_swap_reported_with_coalesced_history_leaves_no_phantom(sync_session, folder, tmp_path):
    """The same swap as logged live, with the coalesced create/modify events
    FSEvents adds before each move. Content and paths end right, each path
    keeping its document (main's by-path result), and nothing at t.txt."""
    a_id, b_id = _seed_pair(sync_session, folder, tmp_path)
    _swap_on_disk(tmp_path)

    def ev(kind, rel):
        return FileEvent(kind, folder.folder_id, rel, str(tmp_path / rel))

    for event in (
        ev(EventKind.created, "a.txt"),
        ev(EventKind.modified, "a.txt"),
        _moved(folder, tmp_path, "a.txt", "t.txt"),
        ev(EventKind.created, "b.txt"),
        ev(EventKind.modified, "b.txt"),
        _moved(folder, tmp_path, "b.txt", "a.txt"),
        ev(EventKind.created, "b.txt"),
    ):
        handle_event(sync_session, event)
        sync_session.commit()

    assert _active_rows(sync_session) == {
        "a.txt": (a_id, hashlib.sha256(b"beta").digest()),
        "b.txt": (b_id, hashlib.sha256(b"alpha").digest()),
    }
    assert sync_session.query(WatchedFile).filter_by(relative_path="t.txt").count() == 0


def test_a_move_whose_destination_is_gone_by_handling_time_is_retired(sync_session, folder, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("alpha")
    wf, doc = _index(sync_session, folder, src, "a.txt")
    src.rename(tmp_path / "t.txt")
    (tmp_path / "t.txt").unlink()

    handle_event(sync_session, _moved(folder, tmp_path, "a.txt", "t.txt"))
    sync_session.commit()
    assert (wf.relative_path, wf.status, doc.status) == ("t.txt", WatchedFileStatus.removed, "removed")


@pytest.mark.parametrize("why", ["old-path-still-there", "too-long-ago", "other-content"])
def test_a_retired_document_is_adopted_only_by_a_recent_move_of_the_same_content(sync_session, folder, tmp_path, why):
    from datetime import UTC, datetime, timedelta

    from harbor_clerk.watcher.visibility import retire_watched_file

    old = tmp_path / "old.txt"
    old.write_text("alpha")
    wf, doc = _index(sync_session, folder, old, "old.txt")
    if why == "old-path-still-there":
        # Retired while its file is on disk (a /watch/remove): a create of the same content is a copy.
        retire_watched_file(wf, doc)
    else:
        old.unlink()
        handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "old.txt", str(old)))
    if why == "too-long-ago":
        wf.removed_at = datetime.now(UTC) - timedelta(minutes=5)
    sync_session.commit()

    new = tmp_path / "new.txt"
    new.write_text("beta" if why == "other-content" else "alpha")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "new.txt", str(new)))
    sync_session.commit()
    new_wf = sync_session.query(WatchedFile).filter_by(relative_path="new.txt").one()
    assert new_wf.doc_id != doc.doc_id
    assert (wf.relative_path, wf.status) == ("old.txt", WatchedFileStatus.removed)


def test_a_delete_then_a_create_of_the_same_content_elsewhere_is_a_move(sync_session, folder, tmp_path):
    """A rename whose halves arrive as a delete and a create keeps its document."""
    old = tmp_path / "old.txt"
    old.write_text("alpha")
    wf, doc = _index(sync_session, folder, old, "old.txt")
    old.rename(tmp_path / "new.txt")
    handle_event(sync_session, FileEvent(EventKind.deleted, folder.folder_id, "old.txt", str(old)))
    sync_session.commit()
    assert doc.status == "removed"

    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "new.txt", str(tmp_path / "new.txt")))
    sync_session.commit()
    assert (wf.relative_path, wf.status, doc.status, doc.pipeline_seq) == (
        "new.txt",
        WatchedFileStatus.active,
        "active",
        0,
    )
    assert sync_session.query(WatchedFile).count() == 1


# ---------------------------------------------------------------------------
# Tenth review of #860: a sidecar that moves along with its document
# ---------------------------------------------------------------------------


def _annotated_pair(sync_session, folder, tmp_path, sub="proj"):
    (tmp_path / sub).mkdir()
    pdf = tmp_path / sub / "INV-1.pdf"
    pdf.write_bytes(b"%PDF-1.4 invoice one")
    sidecar = tmp_path / sub / "INV-1.json"
    sidecar.write_text('{"vendor": "Acme"}')
    _wf, doc = _index(sync_session, folder, pdf, f"{sub}/INV-1.pdf")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, f"{sub}/INV-1.json", str(sidecar)))
    sync_session.commit()
    _mark_extracted(sync_session, doc.doc_id)
    doc.doc_metadata = {"sidecar": {"vendor": "Acme"}, "_source_provenance": {"sidecar": "2026-10-18T00:00:00+00:00"}}
    sync_session.commit()
    return doc


@pytest.mark.parametrize("order", ["document-first", "sidecar-first"])
def test_a_directory_rename_with_unchanged_sidecars_does_not_re_extract(sync_session, folder, tmp_path, order):
    """`mv proj proj2023`: each document's sidecar moves with it, unchanged, so
    nothing leaves search to be re-extracted (4,000 pairs would be 4,000)."""
    doc = _annotated_pair(sync_session, folder, tmp_path)
    (tmp_path / "proj").rename(tmp_path / "proj2023")
    moves = [
        _moved(folder, tmp_path, "proj/INV-1.pdf", "proj2023/INV-1.pdf"),
        _moved(folder, tmp_path, "proj/INV-1.json", "proj2023/INV-1.json"),
    ]
    for event in moves if order == "document-first" else reversed(moves):
        handle_event(sync_session, event)
        sync_session.commit()

    wf = sync_session.query(WatchedFile).filter_by(doc_id=doc.doc_id).one()
    assert (wf.relative_path, wf.status) == ("proj2023/INV-1.pdf", WatchedFileStatus.active)
    assert doc.pipeline_seq == 0
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 0


def test_a_moved_sidecar_whose_content_changed_is_re_extracted(sync_session, folder, tmp_path):
    doc = _annotated_pair(sync_session, folder, tmp_path)
    (tmp_path / "proj").rename(tmp_path / "proj2023")
    (tmp_path / "proj2023" / "INV-1.json").write_text('{"vendor": "Acme Corporation"}')

    handle_event(sync_session, _moved(folder, tmp_path, "proj/INV-1.pdf", "proj2023/INV-1.pdf"))
    sync_session.commit()
    assert doc.pipeline_seq == 1
    assert _queued_extract_jobs(sync_session, doc.doc_id) == 1


def test_an_edited_sidecar_whose_content_is_unchanged_does_not_re_extract(sync_session, folder, tmp_path):
    """A touched or re-saved sidecar with the same content: nothing to re-read."""
    doc = _annotated_pair(sync_session, folder, tmp_path)
    sidecar = tmp_path / "proj" / "INV-1.json"
    sidecar.write_text('{"vendor":  "Acme"}')
    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "proj/INV-1.json", str(sidecar)))
    sync_session.commit()
    assert doc.pipeline_seq == 0


# ---------------------------------------------------------------------------
# A document whose read failed is queued again when the watcher sees its file
# ---------------------------------------------------------------------------


@pytest.fixture
def real_folder(sync_session, tmp_path):
    """A watched folder at tmp_path, so source paths verify as read in place."""
    f = WatchedFolder(path=str(tmp_path), display_name="real", bookmark_data=None)
    sync_session.add(f)
    sync_session.commit()
    return f


def _fail_like_the_worker(sync_session, doc_id, exc: BaseException) -> None:
    """What the worker's error handler (worker/entry.py) records when a stage raises ``exc``."""
    from harbor_clerk.error_text import describe_error

    doc = sync_session.get(Document, doc_id)
    doc.pipeline_status = PipelineStatus.error
    doc.error = describe_error(exc)
    for job in sync_session.query(IngestionJob).filter_by(doc_id=doc_id).all():
        job.status = JobStatus.error
        job.error = describe_error(exc)
    sync_session.commit()


def test_a_file_deleted_and_restored_with_the_same_bytes_is_extracted_again(sync_session, real_folder, tmp_path):
    """Deleted: the read fails as missing and the document errors. Restored with the
    same bytes (Branch 3): the document is queued again and extracted from the file."""
    from harbor_clerk.watched_source import WatchedFileMissing
    from harbor_clerk.worker.stages.extract import run_extract

    f = tmp_path / "doc.txt"
    f.write_text("restored body")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    doc_id = sync_session.query(Document).one().doc_id

    f.unlink()
    handle_event(sync_session, FileEvent(EventKind.deleted, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    with pytest.raises(WatchedFileMissing) as raised:
        run_extract(doc_id)
    _fail_like_the_worker(sync_session, doc_id, raised.value)

    f.write_text("restored body")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    sync_session.expire_all()
    assert sync_session.get(Document, doc_id).pipeline_status == PipelineStatus.queued
    assert _queued_extract_jobs(sync_session, doc_id) == 1

    run_extract(doc_id)
    sync_session.expire_all()
    pages = sync_session.query(DocumentPage).filter_by(doc_id=doc_id).all()
    assert [p.page_text for p in pages] == ["restored body"]


def test_an_errored_doc_is_queued_again_on_an_unchanged_file_event(sync_session, real_folder, tmp_path):
    """Branch 1 (active, same bytes): a document whose last run failed because its
    file was missing (mid save) is queued again."""
    from harbor_clerk.watched_source import WatchedFileMissing

    f = tmp_path / "doc.txt"
    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    doc_id, seq = doc.doc_id, doc.pipeline_seq
    _fail_like_the_worker(sync_session, doc_id, WatchedFileMissing("the watched file is missing"))

    handle_event(sync_session, FileEvent(EventKind.modified, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    sync_session.expire_all()
    doc = sync_session.get(Document, doc_id)
    assert doc.pipeline_status == PipelineStatus.queued
    assert doc.pipeline_seq == seq + 1
    assert _queued_extract_jobs(sync_session, doc_id) == 1


@pytest.mark.parametrize("kind", [EventKind.modified, EventKind.created], ids=["unchanged", "resurrect"])
def test_a_doc_errored_for_another_reason_is_not_queued_again(sync_session, real_folder, tmp_path, kind):
    """A document that failed for any other reason (here, extraction) stays in error
    on an unchanged-file event (Branch 1) or a resurrect with the same bytes (Branch 3)."""
    f = tmp_path / "doc.txt"
    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    doc_id, seq = doc.doc_id, doc.pipeline_seq
    _fail_like_the_worker(sync_session, doc_id, RuntimeError("Tika could not parse the file"))
    if kind is EventKind.created:
        sync_session.query(WatchedFile).one().status = WatchedFileStatus.removed
        sync_session.commit()

    handle_event(sync_session, FileEvent(kind, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    sync_session.expire_all()
    doc = sync_session.get(Document, doc_id)
    assert doc.pipeline_status == PipelineStatus.error
    assert doc.pipeline_seq == seq
    assert _queued_extract_jobs(sync_session, doc_id) == 0


def test_resurrect_canonicalizes_an_aliased_source_path(sync_session, tmp_path):
    """Branch 3 repairs a source_path stored as an alias of the watched file's path."""
    real = (tmp_path / "real").resolve()
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    folder = WatchedFolder(path=str(real), display_name="real", bookmark_data=None)
    sync_session.add(folder)
    sync_session.commit()

    f = real / "doc.txt"
    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    doc_id = doc.doc_id
    doc.source_path = str(link / "doc.txt")  # as an older client stored it
    sync_session.query(WatchedFile).one().status = WatchedFileStatus.removed
    sync_session.commit()

    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    sync_session.expire_all()
    assert sync_session.get(Document, doc_id).source_path == str(real / "doc.txt")
    assert sync_session.query(WatchedFile).one().status == WatchedFileStatus.active


def test_an_atomic_save_keeps_the_document_readable(sync_session, real_folder, tmp_path):
    """The sequence a live observer records on macOS for an atomic save, replayed
    through the watcher's handler: moved(tmp -> target), modified(target), then
    deleted(target) while the target is present. The document stays read in place
    and extracts the new content."""
    import os

    from watchdog.events import FileDeletedEvent, FileModifiedEvent, FileMovedEvent

    from harbor_clerk.watched_source import read_document_bytes
    from harbor_clerk.watcher.observer import _Handler
    from harbor_clerk.worker.stages.extract import run_extract

    target = tmp_path / "note.txt"
    target.write_text("first version")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "note.txt", str(target)))
    sync_session.commit()
    doc_id = sync_session.query(Document).one().doc_id
    run_extract(doc_id)

    def sink(event):
        handle_event(sync_session, event)
        sync_session.commit()

    handler = _Handler(real_folder.folder_id, str(tmp_path), sink)
    tmp = tmp_path / ".note.txt.tmp"
    tmp.write_text("second version")
    os.replace(tmp, target)
    handler.dispatch(FileMovedEvent(str(tmp), str(target)))
    handler.dispatch(FileModifiedEvent(str(target)))
    handler.dispatch(FileDeletedEvent(str(target)))

    sync_session.expire_all()
    assert sync_session.query(WatchedFile).one().status == WatchedFileStatus.active
    data, in_place = read_document_bytes(sync_session, sync_session.get(Document, doc_id))
    assert (data, in_place) == (b"second version", str(target))

    run_extract(doc_id)
    sync_session.expire_all()
    pages = sync_session.query(DocumentPage).filter_by(doc_id=doc_id).all()
    assert [p.page_text for p in pages] == ["second version"]


def test_a_delete_event_for_a_file_present_only_under_another_case_still_removes(sync_session, real_folder, tmp_path):
    """The presence check is exact-case: a delete for Note.txt removes it even when
    note.txt exists (on a case-insensitive filesystem lexists alone would say yes)."""
    import os

    f = tmp_path / "Note.txt"
    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "Note.txt", str(f)))
    sync_session.commit()
    os.rename(f, tmp_path / "note.txt")

    handle_event(sync_session, FileEvent(EventKind.deleted, real_folder.folder_id, "Note.txt", str(f)))
    sync_session.commit()

    assert sync_session.query(WatchedFile).filter_by(relative_path="Note.txt").one().status == WatchedFileStatus.removed


def test_an_errored_doc_whose_path_does_not_verify_is_not_queued_again(sync_session, tmp_path):
    """A document whose repair the watcher declines (its watched file is a symlink
    resolving outside the folder) is not queued again on every scan, even with a
    missing-source error."""
    from harbor_clerk.watched_source import WatchedFileMissing

    folder_dir = tmp_path / "w"
    folder_dir.mkdir()
    folder = WatchedFolder(path=str(folder_dir), display_name="w", bookmark_data=None)
    sync_session.add(folder)
    sync_session.commit()
    outside = tmp_path / "outside.txt"
    outside.write_text("body")
    f = folder_dir / "doc.txt"
    f.symlink_to(outside)
    handle_event(sync_session, FileEvent(EventKind.created, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    doc_id, seq = doc.doc_id, doc.pipeline_seq
    doc.source_path = "doc.txt"
    sync_session.commit()
    _fail_like_the_worker(sync_session, doc_id, WatchedFileMissing("the watched file is missing"))

    handle_event(sync_session, FileEvent(EventKind.modified, folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    sync_session.expire_all()
    doc = sync_session.get(Document, doc_id)
    assert doc.source_path == "doc.txt"
    assert doc.pipeline_status == PipelineStatus.error
    assert doc.pipeline_seq == seq
    assert _queued_extract_jobs(sync_session, doc_id) == 0


@pytest.mark.parametrize("replacement", ["dangling-symlink", "directory"])
def test_a_delete_event_for_a_path_no_longer_a_regular_file_removes_it(
    sync_session, real_folder, tmp_path, replacement
):
    """A delete whose path now holds a dangling symlink or a directory is a delete."""
    f = tmp_path / "doc.txt"
    f.write_text("body")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()
    f.unlink()
    if replacement == "dangling-symlink":
        f.symlink_to(tmp_path / "nowhere.txt")
    else:
        f.mkdir()

    handle_event(sync_session, FileEvent(EventKind.deleted, real_folder.folder_id, "doc.txt", str(f)))
    sync_session.commit()

    assert sync_session.query(WatchedFile).one().status == WatchedFileStatus.removed


def test_a_later_atomic_save_sending_only_a_delete_reprocesses_the_new_content(sync_session, real_folder, tmp_path):
    """After the first atomic save, live FSEvents sends only `deleted target` for later
    saves (the file present, its content changed): that is reprocessed as a modify."""
    import os

    from harbor_clerk.worker.stages.extract import run_extract

    target = tmp_path / "note.txt"
    target.write_text("first version")
    handle_event(sync_session, FileEvent(EventKind.created, real_folder.folder_id, "note.txt", str(target)))
    sync_session.commit()
    doc = sync_session.query(Document).one()
    doc_id, seq = doc.doc_id, doc.pipeline_seq
    run_extract(doc_id)

    tmp = tmp_path / ".note.txt.tmp"
    tmp.write_text("third version")
    os.replace(tmp, target)
    handle_event(sync_session, FileEvent(EventKind.deleted, real_folder.folder_id, "note.txt", str(target)))
    sync_session.commit()

    sync_session.expire_all()
    assert sync_session.query(WatchedFile).one().status == WatchedFileStatus.active
    assert sync_session.get(Document, doc_id).pipeline_seq == seq + 1
    run_extract(doc_id)
    sync_session.expire_all()
    pages = sync_session.query(DocumentPage).filter_by(doc_id=doc_id).all()
    assert [p.page_text for p in pages] == ["third version"]


# ---------------------------------------------------------------------------
# A burst of moves lists each directory once, not once per file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("n", [4, 40])
def test_moves_into_one_directory_list_it_a_bounded_number_of_times(sync_session, folder, tmp_path, monkeypatch, n):
    """`mv proj proj2023`: every document's move checks its destination exactly
    (every component) and finds its sidecar's on-disk spelling, which listed
    proj2023 once per file: 8,000 files cost 17 s under the folder lock. Both are
    read without a listing now, so none is made however many files move. (A
    `.json`'s own event still lists its directory once to find its owners, as on
    main.)"""
    from collections import Counter

    (tmp_path / "proj").mkdir()
    docs = {}
    for i in range(n):
        pdf = tmp_path / "proj" / f"INV-{i:03d}.pdf"
        pdf.write_bytes(f"%PDF-1.4 invoice {i}".encode())
        (tmp_path / "proj" / f"INV-{i:03d}.json").write_text(json.dumps({"vendor": f"V{i}"}))
        _wf, doc = _index(sync_session, folder, pdf, f"proj/INV-{i:03d}.pdf")
        docs[f"proj2023/INV-{i:03d}.pdf"] = doc.doc_id
    (tmp_path / "proj").rename(tmp_path / "proj2023")

    listed: Counter[str] = Counter()
    real_listdir, real_scandir = os.listdir, os.scandir
    monkeypatch.setattr(os, "listdir", lambda path=".": listed.update([str(path)]) or real_listdir(path))
    monkeypatch.setattr(os, "scandir", lambda path=".": listed.update([str(path)]) or real_scandir(path))
    for i in range(n):
        name = f"INV-{i:03d}.pdf"
        handle_event(sync_session, _moved(folder, tmp_path, f"proj/{name}", f"proj2023/{name}"))
    sync_session.commit()

    rows = sync_session.query(WatchedFile).filter(WatchedFile.status == WatchedFileStatus.active).all()
    assert {r.relative_path: r.doc_id for r in rows} == docs
    assert listed[str(tmp_path / "proj2023")] == 0, listed
    assert listed[str(tmp_path)] == 0, listed


# ---------------------------------------------------------------------------
# Events are hints: act only on what is on disk now, never hard-delete
# ---------------------------------------------------------------------------


def _ev(folder, tmp_path, kind, rel):
    return FileEvent(kind, folder.folder_id, rel, str(tmp_path / rel))


def test_a_safe_save_swapping_a_temp_file_in_keeps_the_document(sync_session, folder, tmp_path):
    """An editor's safe save with RENAME_SWAP: the new content is written to a
    temp file, swapped with the original, and the temp file (now holding the old
    content) deleted. FSEvents reports `a→tmp`, a modify of tmp, a create of a,
    `a→tmp` again and a delete of tmp. Each move's source is still on disk when
    it is handled, so nothing moves: a keeps its document, reprocessed with the
    new content, and no document is deleted (an earlier version moved a's row to
    tmp, then dropped it with its document)."""
    a = tmp_path / "a.txt"
    a.write_text("version one")
    _wf, doc = _index(sync_session, folder, a, "a.txt")
    doc_id = doc.doc_id
    tmp = tmp_path / "a-tmp.txt"
    tmp.write_text("version two")
    (tmp_path / "swap").write_bytes(b"")
    a.rename(tmp_path / "swap")
    tmp.rename(a)
    (tmp_path / "swap").rename(tmp)
    tmp.unlink()

    for event in (
        _moved(folder, tmp_path, "a.txt", "a-tmp.txt"),
        _ev(folder, tmp_path, EventKind.modified, "a-tmp.txt"),
        _ev(folder, tmp_path, EventKind.created, "a.txt"),
        _moved(folder, tmp_path, "a.txt", "a-tmp.txt"),
        _ev(folder, tmp_path, EventKind.deleted, "a-tmp.txt"),
    ):
        handle_event(sync_session, event)
        sync_session.commit()

    sync_session.expire_all()
    assert _active_rows(sync_session) == {"a.txt": (doc_id, hashlib.sha256(b"version two").digest())}
    assert [(d.doc_id, d.status, d.pipeline_seq) for d in sync_session.query(Document).all()] == [(doc_id, "active", 1)]


@pytest.mark.parametrize(("old", "new"), [("Report.txt", "report.txt"), ("draft.txt", "final.txt")])
def test_a_rename_split_into_two_creates_keeps_its_document(sync_session, folder, tmp_path, old, new):
    """FSEvents can report a rename as two creates, the old name's first. The old
    name is gone under that exact spelling (a case-only rename still resolves on
    a case-insensitive volume), so its event retires it, and the new name's
    create adopts the document: no duplicate for the reconcile to keep instead."""
    path = tmp_path / old
    path.write_text("the body")
    _wf, doc = _index(sync_session, folder, path, old)
    path.rename(tmp_path / new)

    handle_event(sync_session, _ev(folder, tmp_path, EventKind.created, old))
    handle_event(sync_session, _ev(folder, tmp_path, EventKind.created, new))
    sync_session.commit()

    assert _active_rows(sync_session) == {new: (doc.doc_id, hashlib.sha256(b"the body").digest())}
    assert sync_session.query(Document).count() == 1
    assert sync_session.query(WatchedFile).count() == 1


@pytest.mark.parametrize("rel", [".DS_Store", ".git/config", "._report.txt", "photo.heic"])
@pytest.mark.parametrize("kind", [EventKind.created, EventKind.modified, EventKind.deleted])
def test_an_ignored_path_is_dropped_before_any_disk_check(sync_session, folder, tmp_path, monkeypatch, rel, kind):
    """Noise (.git, .DS_Store, AppleDouble) and unsupported files are dropped
    first, whatever the event's kind and whether the file is there: the
    exact-spelling check (an open and F_GETPATH) is spent under the folder lock
    only on files the watcher indexes."""
    import harbor_clerk.watcher.events as ev

    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"noise")
    checked: list[str] = []
    real_check = ev.is_file_exact_case
    monkeypatch.setattr(ev, "is_file_exact_case", lambda *args: checked.append(args[0]) or real_check(*args))

    handle_event(sync_session, _ev(folder, tmp_path, kind, rel))
    path.unlink()
    handle_event(sync_session, _ev(folder, tmp_path, kind, rel))
    sync_session.commit()

    assert checked == []
    assert sync_session.query(WatchedFile).count() == 0
    assert sync_session.query(Document).count() == 0
