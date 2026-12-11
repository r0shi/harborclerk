"""Extract stage — pull text from documents, spreadsheets, and images via Tika."""

import logging
import re
import uuid
from pathlib import Path

import httpx
from sqlalchemy import case, select

from harbor_clerk.config import get_settings
from harbor_clerk.db_sync import get_sync_session
from harbor_clerk.error_text import describe_error
from harbor_clerk.file_types import MARKDOWN_EXTENSIONS, PLAIN_TEXT_EXTENSIONS, guess_mime_type, sniff_mime
from harbor_clerk.ingest.metadata_extractors import run_all as run_metadata_extractors
from harbor_clerk.models import Document, DocumentHeading, DocumentLink, DocumentPage
from harbor_clerk.models.enums import JobStage
from harbor_clerk.watched_source import read_document_bytes
from harbor_clerk.worker.heading_parser import parse_headings_from_xhtml
from harbor_clerk.worker.markdown_extract import MarkdownExtractResult, extract_markdown
from harbor_clerk.worker.pipeline import mark_stage_done, mark_stage_running, stage_run_is_current
from harbor_clerk.worker.text_pagination import paginate_text

logger = logging.getLogger(__name__)

# MIME types that are images (OCR-only, no text extraction)
IMAGE_MIMES = {"image/jpeg", "image/png", "image/tiff"}

# Filename suffixes extracted as plain UTF-8 text. A tuple because str.endswith
# requires one; sorted for deterministic ordering.
_PLAIN_TEXT_SUFFIXES = tuple(sorted(PLAIN_TEXT_EXTENSIONS))

# Filename suffixes routed through the Markdown extraction pipeline.
_MARKDOWN_SUFFIXES = tuple(sorted(MARKDOWN_EXTENSIONS))


def is_plain_text_source(mime: str, obj_key: str) -> bool:
    """True if the file should be extracted as plain UTF-8 text (no Tika).

    Single source of truth for three decisions in ``run_extract``: the
    extraction dispatch, skipping Tika heading extraction, and skipping OCR.
    """
    return mime == "text/plain" or obj_key.endswith(_PLAIN_TEXT_SUFFIXES)


# Strip ANSI escape sequences and control characters (except tab/newline) from
# untrusted strings before they land in logs or the DB error column. Java
# exceptions surfaced by Tika derive from file content and could in principle
# contain ANSI CSI sequences or carriage returns crafted by a hostile upload.
_CONTROL_CHARS_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")


def _sanitize_external_string(s: str, max_chars: int = 300) -> str:
    """Strip ANSI/control chars and collapse whitespace; cap length.

    Used for any string that originates from external content (Tika exception
    messages, file metadata, etc.) before logging or persisting it.
    """
    if not s:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", s)
    # Collapse internal whitespace runs (incl. embedded newlines) to a single space
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_chars]


def _extract_txt(data: bytes) -> list[tuple[int, str]]:
    """Plain text, split into synthetic pages."""
    settings = get_settings()
    text = data.decode("utf-8", errors="replace")
    return paginate_text(text, settings.synthetic_page_chars)


def _extract_via_tika(data: bytes, mime_type: str, is_pdf: bool = False) -> list[tuple[int, str]]:
    """Extract text via Apache Tika. For PDFs, splits on form feed characters.

    On 422 (Unprocessable Entity), Tika has refused to parse the file but doesn't
    say why in the response body. Refetch via `/rmeta/text` to surface the
    underlying parser exception (POI/PDFBox bug, malformed file, etc.) in the
    raised error so it shows up in the doc's pipeline_status=error message.
    """
    settings = get_settings()
    if not settings.tika_url:
        raise RuntimeError(
            "Tika is required for extraction (TIKA_URL not set). Only plain text and images work without Tika."
        )
    resp = httpx.put(
        f"{settings.tika_url}/tika",
        content=data,
        headers={"Content-Type": mime_type, "Accept": "text/plain"},
        timeout=120,
    )
    if resp.status_code == 422:
        detail = _fetch_tika_exception_detail(data, mime_type)
        raise RuntimeError(f"Tika rejected file (422): {detail}")
    resp.raise_for_status()
    text = resp.text.strip()

    if is_pdf and "\f" in text:
        # Tika/PDFBox inserts form feed (\f) between pages
        raw_pages = text.split("\f")
        return [(i + 1, p.strip()) for i, p in enumerate(raw_pages) if p.strip()]

    return paginate_text(text, settings.synthetic_page_chars)


def _fetch_tika_exception_detail(data: bytes, mime_type: str) -> str:
    """Refetch via /rmeta/text to extract X-TIKA:EXCEPTION:container_exception.

    Best-effort diagnostic — failures here just produce a generic message.
    Truncates the stacktrace to the first line so the error column stays usable.

    The returned string passes through ``_sanitize_external_string`` so it's
    safe to log or write to the DB ``error`` column even if Tika echoes back
    crafted bytes from a hostile file (ANSI escapes, control chars, etc.).
    """
    settings = get_settings()
    try:
        resp = httpx.put(
            f"{settings.tika_url}/rmeta/text",
            content=data,
            headers={"Content-Type": mime_type, "Accept": "application/json"},
            timeout=60,
        )
        if resp.status_code != 200:
            return f"rmeta returned {resp.status_code}"
        meta_list = resp.json()
        if not isinstance(meta_list, list) or not meta_list:
            return "rmeta returned empty list"
        meta = meta_list[0]
        # Tika exposes container parser failures under this key. The value is
        # *typically* a string (exception class + message + Java stacktrace) but
        # rare exception classes can serialise as arrays or other JSON shapes —
        # treat anything non-string as missing.
        exc = meta.get("X-TIKA:EXCEPTION:container_exception", "")
        if not isinstance(exc, str) or not exc:
            return "no container_exception in rmeta response"
        # First line carries the exception type + message; rest is a Java stacktrace
        first_line = exc.split("\n", 1)[0]
        return _sanitize_external_string(first_line)
    except Exception as e:  # noqa: BLE001 — best-effort diagnostic
        return _sanitize_external_string(f"rmeta refetch failed: {describe_error(e)}")


def _alpha_ratio(text: str) -> float:
    """Fraction of alphabetic characters in text."""
    if not text:
        return 0.0
    alpha = sum(1 for c in text if c.isalpha())
    return alpha / len(text)


# MIME types where heading extraction from Tika XHTML makes no sense
# Note: `.md` / `text/markdown` appear here for completeness but are never
# reached for those files — the `markdown_result is not None` sentinel in
# `run_extract` short-circuits to the Markdown heading path before this
# gate runs. They remain to document the historical contract.
_SKIP_HEADINGS_MIMES = IMAGE_MIMES | {"text/plain", "text/csv", "text/markdown"}
# Partial/legacy extension list. For plain-text formats the authoritative gate
# is is_plain_text_source() — see the skip_headings / is_never_ocr expressions.
_SKIP_HEADINGS_EXTS = (".txt", ".md", ".csv", ".png", ".jpg", ".jpeg", ".tif", ".tiff")


def _extract_headings_via_tika(
    data: bytes,
    mime_type: str,
    pages: list[tuple[int, str]],
) -> list[dict]:
    """Fetch Tika XHTML and parse headings. Non-fatal — returns [] on failure.

    On 422 from the XHTML endpoint, log the actual ``container_exception`` (same
    diagnostic as the primary extract path) so the operator sees a real
    parser-error message instead of a generic "Heading extraction failed" line.
    """
    settings = get_settings()
    if not settings.tika_url:
        return []
    try:
        resp = httpx.put(
            f"{settings.tika_url}/tika",
            content=data,
            headers={"Content-Type": mime_type, "Accept": "text/html"},
            timeout=120,
        )
        if resp.status_code == 422:
            detail = _fetch_tika_exception_detail(data, mime_type)
            logger.warning(
                "Heading extraction: Tika rejected XHTML for mime=%s (422): %s; continuing without headings",
                mime_type,
                detail,
            )
            return []
        resp.raise_for_status()
        raw_headings = parse_headings_from_xhtml(resp.text)
        if not raw_headings:
            return []

        # Build cumulative char offsets per page for position→page mapping.
        # NOTE: Heading positions come from XHTML text nodes, page offsets
        # come from plain-text output. This is a heuristic mapping and may
        # be off near page boundaries.
        cum_offsets: list[tuple[int, int, int]] = []  # (start, end, page_num)
        offset = 0
        for page_num, text in pages:
            end = offset + len(text)
            cum_offsets.append((offset, end, page_num))
            offset = end

        result = []
        for h in raw_headings:
            page_num = None
            for _start, end, pnum in cum_offsets:
                if h.position < end:
                    page_num = pnum
                    break
            result.append(
                {
                    "level": h.level,
                    "title": h.title,
                    "page_num": page_num,
                    "position": h.position,
                }
            )
        return result
    except Exception:
        logger.warning(
            "Heading extraction failed for mime=%s, continuing without headings",
            mime_type,
            exc_info=True,
        )
        return []


def run_extract(doc_id: uuid.UUID, *, worker_seq: int | None = None) -> None:
    """Download file from storage, extract text, store pages."""
    if not mark_stage_running(doc_id, JobStage.extract, worker_seq=worker_seq):
        return

    session = get_sync_session()
    try:
        doc = session.execute(select(Document).where(Document.doc_id == doc_id)).scalar_one()
        if worker_seq is None:
            worker_seq = doc.pipeline_seq

        # From the watched file when the document is read in place (even with a stored
        # original, #859), else from the stored original (watched_source). A missing
        # watched file, a document with neither, or a failed lookup fails the stage.
        # The metadata extractors get the in-place path, so only when the body came
        # from it.
        data, in_place = read_document_bytes(session, doc)

        if in_place is not None:
            # The bytes are the file's, so is the type: never the stored original's
            # name or mime, which may describe an older upload (#859). Persisted
            # here so the OCR stage, which reads doc.mime_type, agrees.
            obj_key = in_place.lower()
            mime = doc.mime_type = guess_mime_type(in_place)
        else:
            mime = (doc.mime_type or "").lower()
            obj_key = (doc.original_object_key or doc.source_path or "").lower()

        # Sniff RTF content regardless of extension/MIME
        is_rtf = data[:5] == b"{\\rtf"
        is_pdf = mime == "application/pdf" or obj_key.endswith(".pdf")
        is_image = mime in IMAGE_MIMES

        # Dispatch by type
        # Extension-based image detection (covers image extensions when MIME is
        # absent — e.g. legacy rows with mime_type NULL). Mirror _IMAGE_EXTENSIONS.
        if not is_image and obj_key.endswith((".jpg", ".jpeg", ".png", ".tif", ".tiff")):
            is_image = True

        # Magic-bytes correction. A misnamed file — e.g. an Excel workbook saved
        # with a .pdf extension, or a scanned image renamed to .docx — declares
        # an extension/MIME that routes it to the wrong extractor, which then
        # fails (Tika 422, or a PDF parser choking on ZIP bytes). When the
        # leading bytes carry a recognized signature that contradicts the
        # declared routing, trust the bytes. Conservative: only fires for
        # recognized binary signatures, and only when they disagree with the
        # current decision. RTF is already content-sniffed above.
        #
        # When we reroute to image or PDF we MUST persist the corrected MIME on
        # the doc: the ocr stage re-derives image-vs-PDF from doc.mime_type
        # (not from this local routing), so without the write a JPEG-renamed-as-
        # .docx would be marked needs_ocr here but then fall through ocr's
        # dispatch and get silently dropped (empty page, no text).
        sniffed = sniff_mime(data)
        if sniffed is not None and sniffed != "text/rtf":
            sniffed_is_image = sniffed in IMAGE_MIMES
            if sniffed_is_image and not is_image:
                logger.warning(
                    "extract: doc %s declared %r but magic bytes are %s — routing as image",
                    doc_id,
                    mime or obj_key,
                    sniffed,
                )
                is_image, is_pdf = True, False
                mime = doc.mime_type = sniffed
            elif sniffed == "application/pdf" and not is_pdf and not is_image:
                logger.warning(
                    "extract: doc %s declared %r but magic bytes are PDF — routing as PDF",
                    doc_id,
                    mime or obj_key,
                )
                is_pdf = True
                mime = doc.mime_type = "application/pdf"
            elif (is_pdf and sniffed != "application/pdf") or (is_image and not sniffed_is_image):
                # Declared PDF/image but the bytes say otherwise (Office/ZIP/OLE
                # saved with the wrong extension). Hand it to Tika with
                # auto-detect — passing octet-stream makes Tika detect the
                # specific Office subtype from the full byte stream. Leave
                # doc.mime_type as declared: needs_ocr will be False (not image,
                # not PDF) so ocr is skipped, and we can't name the subtype yet.
                logger.warning(
                    "extract: doc %s declared %s but magic bytes are %s — routing to Tika auto-detect",
                    doc_id,
                    "PDF" if is_pdf else "image",
                    sniffed,
                )
                is_pdf, is_image = False, False
                mime = "application/octet-stream"

        # Sentinel that downstream code (heading-writing) checks to decide
        # whether to use Markdown-derived headings or fall back to Tika XHTML.
        markdown_result: MarkdownExtractResult | None = None

        if is_image:
            # Image — create empty page, OCR will fill it
            pages = [(1, "")]
        elif is_plain_text_source(mime, obj_key):
            if obj_key.endswith(_MARKDOWN_SUFFIXES):
                # Markdown — frontmatter + headings + normalization
                markdown_result = extract_markdown(data)
                pages = markdown_result.pages
                if markdown_result.title:
                    doc.title = markdown_result.title
            else:
                # Other plain-text formats — direct UTF-8 decode
                pages = _extract_txt(data)
        elif is_rtf or mime == "text/rtf" or obj_key.endswith(".rtf"):
            pages = _extract_via_tika(data, "text/rtf")
        elif is_pdf:
            pages = _extract_via_tika(data, "application/pdf", is_pdf=True)
        elif mime in (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/msword",
        ) or obj_key.endswith(".docx"):
            pages = _extract_via_tika(
                data,
                mime or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        else:
            # Unknown type — try Tika
            pages = _extract_via_tika(data, mime or "application/octet-stream")

        # Backfill the email_* columns from the raw bytes if this is an .eml
        # and the ingest path didn't populate them (pre-this-PR watched-folder
        # ingests left them NULL). Running `kb_reprocess` on those docs will
        # land here and populate the columns in the same extract pass, so the
        # preamble-injection block below also fires on the same run. This is
        # the operator's backfill path for the existing 10k+ watched-folder
        # .eml docs that pre-date the watcher fix in this PR.
        if (mime == "message/rfc822" or obj_key.endswith(".eml")) and doc.email_message_id is None:
            from harbor_clerk.mail.parser import parse_eml

            try:
                parsed = parse_eml(data)
            except Exception as exc:
                logger.warning("extract: parse_eml backfill failed for %s: %s", doc_id, exc)
            else:
                doc.email_message_id = parsed.message_id
                doc.email_thread_id = parsed.thread_id
                doc.email_from_address = parsed.from_address
                doc.email_from_name = parsed.from_name
                doc.email_subject = parsed.subject
                doc.email_to_addresses = parsed.to_addresses or None
                doc.email_cc_addresses = parsed.cc_addresses or None
                doc.email_date_sent = parsed.date_sent
                # Mirror the watcher's title-and-date semantics. Only adopt
                # parsed.subject when the existing title looks generic (== the
                # filename stem) so we don't clobber an operator-edited title.
                # `stem` truthiness check: if both source_path and
                # canonical_filename are NULL/empty (pathological legacy doc),
                # `Path("").stem` is "" — without the truthy guard we'd then
                # clobber any doc whose title happens to also be empty.
                stem = Path(doc.source_path or doc.canonical_filename or "").stem
                if stem and doc.title == stem and parsed.subject:
                    doc.title = parsed.subject
                if parsed.date_sent is not None:
                    doc.created_at = parsed.date_sent
                    # Only while the row is active, judged when the UPDATE runs:
                    # a deleted or hidden row's updated_at is when that happened
                    # (the purge reads it, #618), and a DELETE during this
                    # extract must not slide it back to the send date.
                    doc.updated_at = case((Document.status == "active", parsed.date_sent), else_=Document.updated_at)

        # Email preamble injection: for .eml documents, prepend a key:value
        # header block (From / To / Cc / Subject / Date) to the first page
        # so that those fields are searchable as plain text in chunks.
        # The Document.email_* columns are already populated by the ingest
        # stage (or the backfill block immediately above for legacy rows);
        # we build the preamble from them here rather than re-parsing the
        # raw bytes. Only page 0 (index 0 in the pages list) is modified.
        #
        # Guard: attachment Documents also carry email_message_id (it links
        # them back to the parent email). They must NOT get the preamble —
        # their content is a PDF, DOCX, etc. and injecting "(no subject)"
        # would pollute NER and FTS. email_parent_doc_id IS NULL is the
        # canonical "I am the email body, not an attachment" signal.
        if doc.email_message_id is not None and doc.email_parent_doc_id is None and pages:
            from harbor_clerk.mail.parser import _build_header_preamble

            preamble = _build_header_preamble(
                from_name=doc.email_from_name or "",
                from_address=doc.email_from_address or "",
                to_addresses=doc.email_to_addresses or [],
                cc_addresses=doc.email_cc_addresses or [],
                subject=doc.email_subject or "(no subject)",
                date_sent=doc.email_date_sent,
            )
            first_page_num, first_page_text = pages[0]
            pages[0] = (first_page_num, preamble + first_page_text)

        # Compute totals before the race check
        total_chars = sum(len(text) for _, text in pages)

        # Race check before rewriting the pages: the seq, a cancel, and a newer
        # claim of the row (cancel, Retry, re-claimed) all mean not ours to write.
        if not stage_run_is_current(session, doc_id, JobStage.extract, worker_seq):
            logger.info("extract: run for %s cancelled, re-enqueued or superseded, aborting write", doc_id)
            session.close()
            mark_stage_done(doc_id, JobStage.extract, worker_seq=worker_seq)  # declines likewise
            return

        # Delete existing pages for this doc (idempotency)
        existing_pages = session.execute(select(DocumentPage).where(DocumentPage.doc_id == doc_id)).scalars().all()
        for p in existing_pages:
            session.delete(p)
        session.flush()

        # Store pages
        for page_num, text in pages:
            page = DocumentPage(
                doc_id=doc_id,
                page_num=page_num,
                page_text=text,
                ocr_used=False,
            )
            session.add(page)

        # Heading source: Markdown's own parser when we ran the Markdown
        # extractor, otherwise Tika XHTML (skipped entirely for non-Markdown
        # plain text via the same predicate used for dispatch).
        if markdown_result is not None:
            headings = markdown_result.headings
        else:
            skip_headings = (
                is_image
                or mime in _SKIP_HEADINGS_MIMES
                or obj_key.endswith(_SKIP_HEADINGS_EXTS)
                or is_plain_text_source(mime, obj_key)
            )
            headings = (
                [] if skip_headings else _extract_headings_via_tika(data, mime or "application/octet-stream", pages)
            )

        # Delete existing headings (idempotency)
        existing_headings = (
            session.execute(select(DocumentHeading).where(DocumentHeading.doc_id == doc_id)).scalars().all()
        )
        for h in existing_headings:
            session.delete(h)
        session.flush()

        # Write headings (unified for Markdown and Tika sources).
        for hd in headings:
            session.add(
                DocumentHeading(
                    doc_id=doc_id,
                    level=hd["level"],
                    title=hd["title"],
                    page_num=hd["page_num"],
                    position=hd["position"],
                )
            )
        if headings:
            logger.info("Extracted %d headings for doc %s", len(headings), doc_id)

        # Wikilinks: only Markdown extraction produces these. Delete existing
        # rows for the doc (idempotent on reprocess), then write one
        # unresolved row per captured link. Resolution runs in finalize.
        if markdown_result is not None:
            existing_links = (
                session.execute(select(DocumentLink).where(DocumentLink.src_doc_id == doc_id)).scalars().all()
            )
            for link in existing_links:
                session.delete(link)
            session.flush()
            for w in markdown_result.wikilinks:
                session.add(
                    DocumentLink(
                        src_doc_id=doc_id,
                        link_text=w["link_text"],
                        target_title=w["target_title"],
                        anchor=w["anchor"],
                        alias=w["alias"],
                    )
                )
            if markdown_result.wikilinks:
                logger.info(
                    "Captured %d wikilinks for doc %s",
                    len(markdown_result.wikilinks),
                    doc_id,
                )

        # Determine if OCR is needed
        _NEVER_OCR_MIMES = {
            "text/plain",
            "text/rtf",
            "text/html",
            "text/csv",
            "text/markdown",
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "application/vnd.ms-excel",
            "application/vnd.ms-powerpoint",
            "application/vnd.oasis.opendocument.text",
            "application/vnd.oasis.opendocument.spreadsheet",
            "application/vnd.oasis.opendocument.presentation",
            "application/epub+zip",
            "message/rfc822",
        }
        # Partial/legacy extension list. For plain-text formats the authoritative gate
        # is is_plain_text_source() — see the skip_headings / is_never_ocr expressions.
        _NEVER_OCR_EXTS = (
            ".docx",
            ".doc",
            ".txt",
            ".rtf",
            ".md",
            ".csv",
            ".odt",
            ".pages",
            ".xlsx",
            ".xls",
            ".ods",
            ".numbers",
            ".pptx",
            ".ppt",
            ".odp",
            ".key",
            ".epub",
            ".html",
            ".htm",
            ".eml",
        )
        is_never_ocr = (
            is_rtf
            or mime in _NEVER_OCR_MIMES
            or obj_key.endswith(_NEVER_OCR_EXTS)
            or is_plain_text_source(mime, obj_key)
        )

        if is_image:
            doc.needs_ocr = True
            doc.has_text_layer = False
        elif is_pdf:
            all_text = " ".join(text for _, text in pages)
            ratio = _alpha_ratio(all_text)
            doc.has_text_layer = total_chars > 0
            doc.needs_ocr = total_chars < 500 or ratio < 0.2
        elif is_never_ocr:
            doc.needs_ocr = False
            doc.has_text_layer = True
        else:
            # Unknown type — don't OCR
            doc.needs_ocr = False
            doc.has_text_layer = total_chars > 0

        doc.extracted_chars = total_chars

        # Extract metadata (Tika headers, frontmatter, sidecar). Runs after body
        # extraction so raw_bytes are available and the document attributes
        # (mime_type, source_path) are fully resolved on the doc object.
        try:
            metadata = run_metadata_extractors(doc=doc, raw_bytes=data, in_place_path=in_place)
            doc.doc_metadata = metadata
        except Exception as exc:
            # Extractor framework swallows individual extractor failures already;
            # this catch is for catastrophic framework-level failures (import
            # errors, etc). Log and continue — metadata is additive.
            logger.warning("metadata extraction framework failed for doc %s: %s", doc_id, exc)

        session.commit()
        logger.info(
            "Extracted %d pages, %d chars for doc %s (needs_ocr=%s)",
            len(pages),
            total_chars,
            doc_id,
            doc.needs_ocr,
        )
    finally:
        session.close()

    mark_stage_done(doc_id, JobStage.extract, worker_seq=worker_seq)
