import uuid
from datetime import UTC, datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Enum, ForeignKey, Integer, LargeBinary, Text, inspect, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, validates
from sqlalchemy.orm.base import NO_VALUE

from harbor_clerk.models.base import Base, created_at, updated_at, uuid_pk
from harbor_clerk.models.enums import PipelineStatus

# The statuses the purge clock counts from: a change into one moves updated_at (#618).
# Only ``deleted``: /system/purge-run hard-deletes a deleted row by updated_at, while a
# ``removed`` (hidden) row is reaped by WatchedFile.removed_at, so a hide must not re-date it
# (a hide then a restore, e.g. a sub-folder rename caught by move detection, would move it for good).
PURGE_CLOCK_STATUSES = frozenset({"deleted"})


class Document(Base):
    __tablename__ = "documents"

    doc_id: Mapped[uuid_pk]
    title: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    topic_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("corpus_topics.topic_id", ondelete="SET NULL"), nullable=True
    )

    # Per-content state (pulled up from former DocumentVersion in 0017 migration)
    sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    pipeline_status: Mapped[PipelineStatus] = mapped_column(
        Enum(PipelineStatus, name="pipeline_status", create_type=False),
        nullable=False,
    )
    pipeline_seq: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    doc_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    has_text_layer: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    needs_ocr: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    extracted_chars: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    original_bucket: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_object_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ISO 639-1 codes of the languages this doc was OCR'd with. NULL for
    # non-OCR'd docs and for legacy pre-language-packs docs (we can't
    # retroactively know what was used). Populated by worker/stages/ocr.py
    # after a successful OCR pass.
    ocr_languages_used: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text),
        nullable=True,
    )

    # Email-ingest metadata. Populated only for email and attachment Documents;
    # NULL for watched-folder and uploaded Documents. See spec
    # docs/superpowers/specs/2026-05-04-email-ingestion-design.md.
    email_message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_thread_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_parent_doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.doc_id", ondelete="SET NULL"),
        nullable=True,
    )
    email_from_address: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_from_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_to_addresses: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    email_cc_addresses: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    email_date_sent: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    email_label_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Pluggable metadata extracted at ingest time. Namespaced by source:
    # {"tika": {...}, "frontmatter": {...}, "sidecar": {...},
    #  "_source_provenance": {"tika": "2026-...", ...}}
    # The Python attribute is `doc_metadata` (not `metadata`) to avoid
    # shadowing SQLAlchemy's `Base.metadata`. The PostgreSQL column is
    # named `metadata` for natural querying.
    doc_metadata: Mapped[dict] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        server_default="{}",
    )

    created_at: Mapped[created_at]
    updated_at: Mapped[updated_at]

    @validates("status")
    def _status_change_moves_updated_at(self, _key: str, value: str) -> str:
        """A change of a stored row's ``status`` into ``deleted`` moves ``updated_at`` (#618).

        The 60-day purge (``/system/purge-run``) reads ``updated_at`` as the time
        of a soft delete, so a delete must restart it. A hide (``removed``: the
        watcher's reaper counts from ``WatchedFile.removed_at``) and a restore
        (back to ``active``: a mail relabel, a watched file returning) do not
        move it: the purge does not need it, and it would list long-unchanged
        documents as the newest. Every ORM write of
        ``status`` (DELETE route, mail label lifecycle, watcher hide/restore)
        passes through here, so none can skip it. Not a column
        ``onupdate``: that would also move it on every pipeline write and on
        topic assignment, and an email's ``updated_at`` is pinned to its send
        date until something happens to the row. A bulk ``update()`` or raw SQL
        write of ``status`` bypasses this and must set ``updated_at`` itself.

        Judged against the status as last flushed (attribute history, no SQL):
        a new object (constructor kwargs) is left alone, a write of the status
        the row already has is no change, and a status that was never loaded
        counts as changed. A change into ``deleted`` replaces any
        ``updated_at`` written earlier in the same unit of work.

        A later write in the same flush that is not itself a change into
        ``deleted`` (back to the old status, or on to ``active`` or ``removed``:
        ``removed``, ``deleted``, ``active`` is a restore) undoes this hook's own
        bump: ``updated_at`` returns to the value last loaded or
        flushed, not to one written by hand before the first status write (the
        bump already replaced it). One written by hand after the bump is kept.
        With ``updated_at`` not loaded (expired, or never read) there is nothing
        to return to, and the bump stays. A flush between the two writes (any
        query autoflushes, so in async code usually) keeps the bump: the write
        back is then a restore, which leaves ``updated_at`` alone, so it has
        moved though the status ends where it started.
        """
        state = inspect(self)
        if not state.has_identity:
            return value
        history = state.attrs.status.history
        committed = (history.deleted or history.unchanged or [NO_VALUE])[0]
        if (committed is NO_VALUE or committed != value) and value in PURGE_CLOCK_STATUSES:
            stamp = datetime.now(UTC)
            self.updated_at = stamp
            self._status_bump = stamp
        elif (stamp := getattr(self, "_status_bump", None)) is not None and self.__dict__.get("updated_at") is stamp:
            before = state.attrs.updated_at.history.deleted
            if before:
                self.updated_at = before[0]
            self._status_bump = None
        return value
