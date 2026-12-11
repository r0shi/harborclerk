"""kb_verify_identifier + kb_documents_by_date — structured-lookup tools.

Both tools perform non-similarity lookups against the documents table and
the metadata JSONB column added in PR-F. verify_identifier returns
not_found / unique / ambiguous; documents_by_date returns docs sorted by
their effective date (per metadata_dates.effective_date priority chain).

This module exposes two public async functions used by mcp_server.py:
  - verify_identifier(session, identifier, doc_ids=None) -> dict
  - documents_by_date(session, ..., doc_ids=None) -> dict

Both take ``doc_ids``, a principal's visible set (None when unrestricted), and apply it inside the query:
before any cap, so a scoped caller neither resolves nor learns the existence of a document outside its scope.

Task 2 establishes the candidate-matching layer for verify_identifier.
"""

from __future__ import annotations

import re
import string
import unicodedata
import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import (
    Text,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    literal_column,
    null,
    or_,
    select,
    true,
    type_coerce,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP
from sqlalchemy.ext.asyncio import AsyncSession

from harbor_clerk.error_text import ToolInputError, message_or_type
from harbor_clerk.mcp_discriminator import _find_differing_metadata_fields, candidate_labels
from harbor_clerk.models import Chunk, Document
from harbor_clerk.passage_cap import ISO_DATE_PATTERN, refuse_filter_past_cap
from harbor_clerk.payload_bounds import SUGGESTION_MAX_CHARS, cap_values, escaped_len
from harbor_clerk.search import _apply_email_metadata_filter, _apply_jsonb_metadata_filter, websearch_tsquery
from harbor_clerk.sql_escape import escape_ilike

_VERIFY_CANDIDATE_CAP = 100

# Leaf-key names that count as identifiers when matching metadata.sidecar.**
# or metadata.frontmatter.**. Anything else is treated as a disambiguator
# (vendor, date, etc.), surfaced via discriminating_fields rather than
# matched against the input string.
_IDENTIFIER_KEY_RE = re.compile(r"^(id|contract_id|policy_id|case_id|order_id|invoice_id|message_id|.*_id)$")

# Metadata namespaces searched for identifier-like keys. metadata.tika.title
# is handled separately because the match target is the title VALUE, not
# any key under tika.
_ID_KEY_NAMESPACES = ("sidecar", "frontmatter")


def _normalize(s: str) -> str:
    """Lower-case, strip, and collapse internal whitespace."""
    return " ".join(s.lower().split())


# The ASCII characters str.split() treats as whitespace, which _normalize collapses: tab, LF, VT, FF, CR,
# the four separators 0x1C-0x1F, and space. Spelled out for SQL because [[:space:]] under the C locale
# (the Mac app's cluster is initdb --locale=C) leaves out 0x1C-0x1F.
_ASCII_WHITESPACE_RUN = "[" + "".join(ch for ch in map(chr, range(128)) if ch.isspace()) + "]+"
# A superset of _IDENTIFIER_KEY_RE for SQL: "id" or anything ending "_id", allowing the one trailing newline
# Python's `$` allows. Python re-checks every key with _IDENTIFIER_KEY_RE (whose `.` stops at a newline).
_IDENTIFIER_KEY_SQL_RE = r"(^id|_id)\n?$"


def _is_identifier_match(key: str, raw: Any, normalized: str, key_snippet_cap: int | None) -> bool:
    """The exact test on one metadata leaf: an identifier-like key, a string value, within the key's cap
    (#831: a value the key never sees whole is never confirmed), equal to the identifier once normalised."""
    if not _IDENTIFIER_KEY_RE.match(key) or not isinstance(raw, str):
        return False
    if key_snippet_cap is not None and len(raw) > max(0, key_snippet_cap):
        return False
    return _normalize(raw) == normalized


def _identifier_leaves(normalized: str, scope_clause: Any, key_snippet_cap: int | None) -> Any:
    """Every string leaf under an identifier-like key in metadata.sidecar.** or metadata.frontmatter.** of
    an active document that may equal ``normalized``, as rows (doc_id, title, key, value). No row limit:
    the rows are the identifier's possible matches, not a sample of the documents (#763).

    The walk is the Python one it replaces (a test holds the two together): objects are descended whatever
    their key; under an identifier-like key a string is a leaf, and so is each string element of an array;
    a namespace that is not an object, and non-string values, contribute nothing.

    The value test is a superset of `_normalize(value) == normalized`, and the caller confirms each row
    with `_is_identifier_match`. Postgres cannot apply `_normalize` itself: under the C locale `lower()`
    folds ASCII only, so a SQL equality would miss "ÉCO-1" for "éco-1". An all-ASCII value is therefore
    normalised exactly as `_normalize` does an ASCII string (A-Z folded by `translate`, runs of
    `_ASCII_WHITESPACE_RUN` collapsed, ends trimmed) and compared in SQL; a value with any non-ASCII
    character (more bytes than characters) is returned for Python to compare. Under a key's snippet cap
    only values within the cap are read, in characters, as Python's `len` counts them.
    """
    json_object = func.jsonb_typeof
    empty_object = cast(literal("{}"), JSONB)

    def _object_or_empty(expr: Any) -> Any:  # jsonb_each raises on anything but an object
        return case((json_object(expr) == "object", expr), else_=empty_object)

    namespaces = (
        func.jsonb_each(_object_or_empty(Document.doc_metadata))
        .table_valued(column("key", Text), column("value", JSONB))
        .lateral("ns")
    )
    roots = (
        select(Document.doc_id, namespaces.c.key, namespaces.c.value)
        .select_from(Document)
        .join(namespaces, true())
        .where(Document.status == "active", namespaces.c.key.in_(_ID_KEY_NAMESPACES))
    )
    if scope_clause is not None:
        roots = roots.where(scope_clause)
    nodes = roots.cte("id_nodes", recursive=True)
    children = (
        func.jsonb_each(_object_or_empty(nodes.c.value))
        .table_valued(column("key", Text), column("value", JSONB))
        .lateral("child")
    )
    nodes = nodes.union_all(
        select(nodes.c.doc_id, children.c.key, children.c.value).select_from(nodes).join(children, true())
    )

    # A string leaf is its own one-element array, so one lateral reads both shapes.
    elements = (
        func.jsonb_array_elements(
            case((json_object(nodes.c.value) == "array", nodes.c.value), else_=func.jsonb_build_array(nodes.c.value))
        )
        .table_valued(column("value", JSONB))
        .lateral("leaf")
    )
    value = type_coerce(elements.c.value.op("#>>")(literal_column("'{}'")), Text)
    ascii_normalized = func.btrim(
        func.regexp_replace(
            func.translate(value, string.ascii_uppercase, string.ascii_lowercase), _ASCII_WHITESPACE_RUN, " ", "g"
        ),
        " ",
    )
    stmt = (
        select(nodes.c.doc_id, Document.title, nodes.c.key, value.label("value"))
        .select_from(nodes)
        .join(Document, Document.doc_id == nodes.c.doc_id)
        .join(elements, true())
        .where(
            json_object(elements.c.value) == "string",
            nodes.c.key.op("~")(_IDENTIFIER_KEY_SQL_RE),
            or_(func.octet_length(value) != func.char_length(value), ascii_normalized == normalized),
        )
    )
    if key_snippet_cap is not None:
        stmt = stmt.where(func.char_length(value) <= max(0, key_snippet_cap))
    return stmt


async def _find_candidates(
    session: AsyncSession,
    identifier: str,
    doc_ids: Collection[uuid.UUID] | None = None,
    key_snippet_cap: int | None = None,
    limit: int = _VERIFY_CANDIDATE_CAP,
) -> list[Document]:
    """Return the set of active Documents matching `identifier` by any of:
      - title CONTAINS identifier (case-insensitive, whitespace-normalised)
      - canonical_filename CONTAINS identifier (same normalisation)
      - metadata.tika.title EQUALS identifier (case-insensitive)
      - any identifier-like-key leaf value in metadata.sidecar.** or
        metadata.frontmatter.** EQUALS identifier (case-insensitive)

    Deduplicated by doc_id, at most ``limit`` documents: the title and filename matches first, then the
    metadata matches, each ordered by title then doc_id, so which ones a cut keeps is stable.
    verify_identifier asks for one more than it shows and reports ``overflow`` when that one came back.

    Every limit here counts matches. The metadata pass once read an unordered hundred of the documents with
    any metadata and matched among those; Tika headers put nearly every PDF in that set, so the document
    carrying the identifier could be outside the hundred and the answer was not_found (#763). The leaves
    are now matched in SQL (`_identifier_leaves`) with no row limit.

    ``doc_ids`` (a scoped principal's visible set; None is unrestricted) restricts both passes in SQL, before
    any limit: filtering afterwards would let a hundred out-of-scope documents fill the cap and hide the one
    the caller may see (#724).

    ``key_snippet_cap`` is the calling key's snippet cap (#831). The ``tika.title`` and metadata-leaf
    equalities are tests on stored metadata text, so under a cap each matches only a stored value
    within the cap, one the key sees whole (a guessed value past the cap is never confirmed), and at
    a cap of 0 none. ``Document.title`` and filename matching are unchanged: titles are not capped.
    """
    normalized = _normalize(identifier)
    if not normalized:
        return []
    scope_clause = Document.doc_id.in_(list(doc_ids)) if doc_ids is not None else None

    # First pass: title / canonical_filename ILIKE (escape metacharacters
    # so an identifier like "50% off" or "___" doesn't act as a wildcard),
    # plus tika.title true equality via func.lower() (no wildcards needed).
    pattern = f"%{escape_ilike(normalized)}%"
    # JSONB ->> returns text; func.lower() gives true case-insensitive
    # equality without wildcard semantics (normalized is already lowercase).
    tika_title = Document.doc_metadata["tika"]["title"].astext
    tika_match = func.lower(tika_title) == normalized
    if key_snippet_cap is not None:
        # tika.title is a metadata string (bound_metadata caps it; Document.title is not set from it):
        # under a cap it matches only a stored value the key sees whole (#831).
        tika_match = and_(tika_match, func.length(tika_title) <= max(0, key_snippet_cap))
    stmt = (
        select(Document)
        .where(Document.status == "active")
        .where(
            or_(
                Document.title.op("ILIKE")(pattern),
                Document.canonical_filename.op("ILIKE")(pattern),
                tika_match,
            )
        )
    )
    if scope_clause is not None:
        stmt = stmt.where(scope_clause)
    sql_hits = list((await session.execute(stmt.order_by(Document.title, Document.doc_id).limit(limit))).scalars())
    if len(sql_hits) >= limit:
        return sql_hits
    sql_hit_ids = {d.doc_id for d in sql_hits}

    # Second pass: identifier-like metadata leaves, every possible match read from SQL and each confirmed
    # here with the exact test (key rule, cap rule, normalisation).
    matched: dict[uuid.UUID, str] = {}
    for row in (await session.execute(_identifier_leaves(normalized, scope_clause, key_snippet_cap))).all():
        if row.doc_id in sql_hit_ids or row.doc_id in matched:
            continue
        if _is_identifier_match(row.key, row.value, normalized, key_snippet_cap):
            matched[row.doc_id] = row.title or ""
    kept = sorted(matched, key=lambda did: (matched[did], str(did)))[: limit - len(sql_hits)]
    if not kept:
        return sql_hits
    by_id = {d.doc_id: d for d in (await session.execute(select(Document).where(Document.doc_id.in_(kept)))).scalars()}
    return sql_hits + [by_id[did] for did in kept if did in by_id]


# Words a person puts in a document's name that a filing name never carries.
_NAME_STOPWORDS = frozenset({"the", "a", "an", "of", "and", "its", "for", "to", "in", "on", "with", "by", "between"})
# One camel-case or digit run: "ArcaUsTreasuryFund" -> Arca, Us, Treasury, Fund; "CNSPharma" -> CNS, Pharma.
_CAMEL_RUN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
# Letters and digits in any script; underscore is punctuation here.
_WORD_RUN_RE = re.compile(r"[^\W_]+")
_POSSESSIVE_RE = re.compile(r"[\u2019']s\b")


def _strip_accents(text: str) -> str:
    """ "Société Générale" -> "Societe Generale": filing names lose their accents on the way through a
    filesystem more often than not, and a combining mark would otherwise split a word in two."""
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch))


def _fold(text: str) -> str:
    """Stripped of diacritics and case-folded, so the two spellings above are the same words."""
    return _strip_accents(text).casefold()


def _name_tokens(text: str) -> list[str]:
    """The words of a name as a person typed it: alphanumeric runs, folded, without the stopwords and
    without the possessive ("Fund's" -> fund). One-letter words stay ("T-Mobile" -> t, mobile), on both sides,
    so a fragment cannot widen a name into another company's title."""
    return [run for run in _WORD_RUN_RE.findall(_fold(_POSSESSIVE_RE.sub("", text))) if run not in _NAME_STOPWORDS]


def _title_tokens(text: str | None) -> set[str]:
    """The words of a title or filename, split on punctuation and on camel-case, folded. Each run is kept whole
    as well as split, so "PayPal" is pay, pal and paypal, and "K5" is k, 5 and k5: a name says such a run as
    one word."""
    tokens: set[str] = set()
    for run in _WORD_RUN_RE.findall(_strip_accents(text or "")):  # case kept: the camel split needs it
        tokens.add(run.casefold())
        tokens.update(m.casefold() for m in _CAMEL_RUN_RE.findall(run))
    return tokens


async def _find_candidates_by_words(
    session: AsyncSession,
    identifier: str,
    doc_ids: Collection[uuid.UUID] | None = None,
    limit: int = _VERIFY_CANDIDATE_CAP,
) -> list[Document]:
    """The loose pass, for when `_find_candidates` finds nothing: every word of the name must be a word of
    the title or the canonical filename, in any order. ``doc_ids`` (a scope's visible set; None is
    unrestricted) restricts the names read, so the cap is applied to what the caller may see. At most ``limit``
    documents, ordered by title then doc_id.

    People name a document by a display name and files carry a filing name: "the Arca US Treasury Fund
    development agreement" against ``ArcaUsTreasuryFund_20200207_N-2_EX-99.K5_11971930_EX-99.K5_Development
    Agreement``. No substring of the one is the other, but every word of the name is a word of the filing
    name once camel-case is split, and the conjunction is selective: on the 80-contract CUAD corpus each of
    14 such names resolves to exactly its document (#711).

    Words, not substrings: "Arca" is not "Arcadia" and "US" is not in "Industries". The first version
    matched substrings and returned unique for the wrong document on both, on a tool whose "unique" is what
    callers quote without checking. The second narrowed with an ILIKE prefilter, which dropped the true
    document behind a hundred decoys at its cap and behind an accent it could not see. So: one query for the
    titles and filenames of every active document (two short columns), the decision in Python by token
    equality, the cap applied to what passed. The exact pass scans the same table with ILIKE; this costs the
    same order. A single word is the exact pass's own substring match, so this pass asks for two or more; a
    name shared by several documents comes back ambiguous, as the exact pass would.
    """
    wanted = set(_name_tokens(identifier))
    if len(wanted) < 2:  # distinct words: "Acme Acme" is one word said twice
        return []
    names = select(Document.doc_id, Document.title, Document.canonical_filename).where(Document.status == "active")
    if doc_ids is not None:
        names = names.where(Document.doc_id.in_(list(doc_ids)))
    matched_ids = [
        row.doc_id
        for row in sorted((await session.execute(names)).all(), key=lambda r: (r.title or "", str(r.doc_id)))
        if wanted <= (_title_tokens(row.title) | _title_tokens(row.canonical_filename))
    ][:limit]
    if not matched_ids:
        return []
    docs = (await session.execute(select(Document).where(Document.doc_id.in_(matched_ids)))).scalars().all()
    by_id = {d.doc_id: d for d in docs}
    return [by_id[i] for i in matched_ids if i in by_id]


_WORDS_MATCH_INSTRUCTION = (
    "Matched by the words of the name, not exactly. Before quoting this document, confirm its title against "
    "the name the user gave; if it is not the document they meant, say so rather than quote it."
)


def _has_nested_metadata(metadata_by_doc: dict[str, dict]) -> bool:
    """Return True if any candidate document has a dict-valued leaf inside a
    known metadata namespace (e.g. ``sidecar.contract`` is itself a dict).

    This signals that the discriminating information may be nested deeper than
    the one-level projection used by ``_find_differing_metadata_fields``, so
    the ambiguous-match suggestion should guide the caller to inspect the raw
    document rather than implying the candidates are identical.
    """
    for meta in metadata_by_doc.values():
        for ns in _ID_KEY_NAMESPACES:
            ns_dict = meta.get(ns)
            if isinstance(ns_dict, dict):
                for value in ns_dict.values():
                    if isinstance(value, dict):
                        return True
    return False


async def verify_identifier(
    session: AsyncSession,
    identifier: str,
    doc_ids: Collection[uuid.UUID] | None = None,
    key_snippet_cap: int | None = None,
) -> dict:
    """Verify that an identifier resolves to a unique document, among those in ``doc_ids`` (a scoped
    principal's visible set; None is unrestricted).

    Returns one of three response shapes:
      - {"status": "not_found", "identifier": <input>}
      - {"status": "unique", "match": {doc_id, title, canonical_filename,
                                       discriminating_fields: {}}}
      - {"status": "ambiguous", "count": N, "candidates": [...],
         "suggestion": "...", "overflow"?: true}

    The exact pass (`_find_candidates`: substring of title or filename, equal to a metadata identifier) is
    tried first; when it finds nothing, the word pass (`_find_candidates_by_words`) is, and a unique or
    ambiguous result from it carries ``"matched_by": "words"`` and an ``instruction`` to confirm the title
    against the name the user gave, so a loose match is never quoted as an exact one.

    Empty / whitespace-only identifier returns {"error": "..."}.

    The scope is applied inside both passes, not to the result: a document outside it must not turn a
    unique match into an ambiguous one, and its title and filename must not come back in the candidates
    (#724).
    """
    if not identifier or not identifier.strip():
        return {"error": "identifier must be a non-empty string"}

    # One more than the cap: overflow is reported only when a candidate was actually left out.
    candidates = await _find_candidates(session, identifier, doc_ids, key_snippet_cap, _VERIFY_CANDIDATE_CAP + 1)
    matched_by_words = False
    if not candidates:
        candidates = await _find_candidates_by_words(session, identifier, doc_ids, _VERIFY_CANDIDATE_CAP + 1)
        matched_by_words = bool(candidates)
    overflow = len(candidates) > _VERIFY_CANDIDATE_CAP
    candidates = candidates[:_VERIFY_CANDIDATE_CAP]

    if not candidates:
        return {"status": "not_found", "identifier": identifier}

    if len(candidates) == 1:
        d = candidates[0]
        payload: dict = {
            "status": "unique",
            "match": {
                "doc_id": str(d.doc_id),
                "title": d.title,
                "canonical_filename": d.canonical_filename,
                "discriminating_fields": {},
            },
        }
        if matched_by_words:
            payload["matched_by"] = "words"
            payload["instruction"] = _WORDS_MATCH_INSTRUCTION
        return payload

    # Ambiguous — compute which metadata paths differ across candidates.
    titles = {str(d.doc_id): (d.title or str(d.doc_id)) for d in candidates}
    # Under a cap, values are compared and projected as the key sees them (#831): two values that share
    # their first `cap` characters are one value to it, and "candidates differ on X" would say otherwise.
    metadata_by_doc = {str(d.doc_id): cap_values(d.doc_metadata or {}, key_snippet_cap) for d in candidates}
    candidate_ids = [str(d.doc_id) for d in candidates]
    # Candidates sharing a title would overwrite each other in the per-title comparison; label them apart.
    differing = _find_differing_metadata_fields(candidate_ids, metadata_by_doc, candidate_labels(titles, candidate_ids))

    cand_payload: list[dict] = []
    for d in candidates:
        did = str(d.doc_id)
        # Project the per-candidate value at each differing path.
        per_cand: dict = {}
        for path in differing:
            ns, key = path.split(".", 1)
            value = metadata_by_doc[did].get(ns, {}).get(key)
            if value is not None:
                per_cand[path] = value
        cand_payload.append(
            {
                "doc_id": did,
                "title": d.title,
                "canonical_filename": d.canonical_filename,
                "discriminating_fields": per_cand,
            }
        )

    if overflow:
        suggestion = (
            "More than 100 candidates matched — refine the identifier with a more "
            "specific substring, or use kb_search(metadata_filter=...) to narrow."
        )
    elif differing:
        # Bounded like the discriminator's suggestion (#831): name fields while they fit, then a count.
        fields = list(differing.keys())

        def _differ_on(named: list[str], more: int) -> str:
            tail = f"{', ' if named else ''}and {more} more" if more else ""
            listed = f"{', '.join(named)}{tail}"
            return f"{len(candidates)} candidates differ on {listed} — pick the one matching your intent."

        named: list[str] = []
        for i, field in enumerate(fields):
            if escaped_len(_differ_on([*named, field], len(fields) - i - 1)) > SUGGESTION_MAX_CHARS:
                break
            named.append(field)
        suggestion = _differ_on(named, len(fields) - len(named))
    elif _has_nested_metadata(metadata_by_doc):
        suggestion = (
            "Multiple candidates matched, but their distinguishing metadata is nested — "
            "inspect with kb_get_document on each."
        )
    else:
        suggestion = (
            "Multiple candidates have identical discriminating metadata — try kb_get_document on each to inspect body."
        )

    payload = {
        "status": "ambiguous",
        "count": len(candidates),
        "candidates": cand_payload,
        "suggestion": suggestion,
    }
    if overflow:
        payload["overflow"] = True
    if matched_by_words:
        payload["matched_by"] = "words"
        payload["instruction"] = _WORDS_MATCH_INSTRUCTION
    return payload


# ---------------------------------------------------------------------------
# _query_documents_by_date — SQL query layer for kb_documents_by_date
# ---------------------------------------------------------------------------

_ALLOWED_DATE_FIELDS = frozenset({"tika.created_at", "frontmatter.date", "sidecar.date", "ingest"})

# ISO 8601 prefix: requires at minimum YYYY-MM-DD.  Matches date-only strings
# ("2024-01-15") as well as full datetimes ("2024-01-15T08:00:00Z").  Non-ISO
# strings emitted by Tika (e.g. "N/A", "", localized formats) won't match and
# produce NULL instead of raising invalid_datetime_format.
_ISO_DATE_PREFIX_RE = r"^\d{4}-\d{2}-\d{2}"


def _safe_timestamp_cast(text_expr: Any) -> Any:
    """Return a SQLAlchemy expression that casts *text_expr* to TIMESTAMPTZ
    when it starts with an ISO 8601 date prefix, or NULL otherwise.

    This prevents a single document with a malformed Tika date (e.g. "N/A")
    from raising ``invalid_datetime_format`` and aborting the entire query.
    """
    return case(
        (text_expr.op("~")(_ISO_DATE_PREFIX_RE), cast(text_expr, TIMESTAMP(timezone=True))),
        else_=null(),
    )


def _strict_timestamp_cast(text_expr: Any) -> Any:
    """Like ``_safe_timestamp_cast``, but only for a value ``passage_cap.is_structured_date`` accepts:
    the same strict pattern, anchored, and ``pg_input_is_valid`` for the calendar (Python's
    ``fromisoformat``). Used under a snippet cap (#831), so the date tool sorts, ranges and reports only
    on dates the key also sees whole; anything looser is text, capped on display, and ignored here."""
    return case(
        (
            and_(
                text_expr.op("~")(f"^(?:{ISO_DATE_PATTERN})$"),
                func.pg_input_is_valid(text_expr, "timestamptz"),
            ),
            cast(text_expr, TIMESTAMP(timezone=True)),
        ),
        else_=null(),
    )


def _date_components(strict: bool = False) -> list[tuple[str, Any]]:
    """Return (label, expr) tuples per priority slot.

    Expressions are built fresh per call — SQLAlchemy column elements are
    immutable but we avoid any cross-call binding state by constructing here.
    The priority order is: tika.created_at → frontmatter.date → sidecar.date → ingest.

    JSONB text slots use _safe_timestamp_cast so a malformed date value
    (e.g. Tika emitting "N/A") returns NULL and falls through to the next
    priority slot instead of raising an invalid_datetime_format error.
    """
    slot_cast = _strict_timestamp_cast if strict else _safe_timestamp_cast
    tika_expr = slot_cast(Document.doc_metadata["tika"]["created_at"].astext)
    fm_expr = slot_cast(Document.doc_metadata["frontmatter"]["date"].astext)
    sc_expr = slot_cast(Document.doc_metadata["sidecar"]["date"].astext)
    ingest_expr = Document.created_at
    return [
        ("tika.created_at", tika_expr),
        ("frontmatter.date", fm_expr),
        ("sidecar.date", sc_expr),
        ("ingest", ingest_expr),
    ]


def _parse_iso_date(value: str) -> datetime:
    """Parse an ISO 8601 date or datetime string into a UTC-aware datetime."""
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ToolInputError(f"not an ISO 8601 date or datetime: {value!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


async def _query_documents_by_date(
    session: AsyncSession,
    *,
    direction: Literal["earliest", "latest"] = "earliest",
    query: str | None = None,
    metadata_filter: dict | None = None,
    after: str | None = None,
    before: str | None = None,
    date_field: str | None = None,
    limit: int = 10,
    doc_ids: Collection[uuid.UUID] | None = None,
    strict_dates: bool = False,
) -> list[tuple[Document, datetime, str]]:
    """Run the SQL query for documents_by_date and return rows.

    ``doc_ids`` restricts the candidates before the sort and the limit: a folder-scoped principal's visible set.
    Filtering the ten returned rows afterwards would return nothing when the edge lies outside the scope.

    Each row is (Document, effective_date, date_source_label). Caller is
    responsible for shaping the response.

    Raises ``ToolInputError`` (a ValueError, written for the caller) on an invalid `direction` or
    `date_field`, an unparseable `after`/`before`, or invalid `metadata_filter` keys; ``documents_by_date``
    returns its message. Any other ValueError propagates.
    """
    if direction not in ("earliest", "latest"):
        raise ToolInputError(f"direction must be 'earliest' or 'latest'; got {direction!r}")

    # strict_dates: a capped key's date tool uses only strict ISO dates (``_strict_timestamp_cast``).
    components = _date_components(strict=strict_dates)

    # Build the effective-date expression + source-label CASE.
    if date_field is not None:
        if date_field not in _ALLOWED_DATE_FIELDS:
            raise ToolInputError(f"date_field must be one of: {sorted(_ALLOWED_DATE_FIELDS)}; got {date_field!r}")
        expr = next(e for label, e in components if label == date_field)
        source_label_expr = literal(date_field)
    else:
        # COALESCE in priority order; CASE picks the first non-null source label.
        # Both use the same guarded slot expressions from _date_components() so
        # they always agree on which slot "won" — if a JSONB cast returned NULL
        # (malformed date), the CASE won't label it as that slot either.
        slot_exprs = [e for _, e in components]  # already guarded by _safe_timestamp_cast
        slot_labels = [label for label, _ in components]

        expr = func.coalesce(*slot_exprs)

        # Build CASE using isnot(None) on the SAME guarded expressions that
        # COALESCE uses, so label and date always refer to the same source.
        # The final slot ("ingest") is Document.created_at which is never NULL.
        source_label_expr = case(
            *[(slot_exprs[i].isnot(None), literal(slot_labels[i])) for i in range(len(components) - 1)],
            else_=literal(slot_labels[-1]),
        )

    stmt = select(Document, expr.label("effective_date"), source_label_expr.label("date_source")).where(
        Document.status == "active"
    )

    # Optional FTS filter via chunks join.
    if query:
        fts_subq = (
            select(Chunk.doc_id.distinct())
            .where(
                Chunk.fts_en.op("@@")(websearch_tsquery("english", query))
                | Chunk.fts_fr.op("@@")(websearch_tsquery("french", query))
            )
            .scalar_subquery()
        )
        stmt = stmt.where(Document.doc_id.in_(fts_subq))

    # Optional metadata_filter — same validation and matching logic as
    # hybrid_search() in search.py.  Each "<namespace>.<key>": value pair
    # becomes:
    #   - email.* keys: translated to Document.email_* column predicates via
    #     _apply_email_metadata_filter() (shared with hybrid_search).
    #   - other keys: delegated to _apply_jsonb_metadata_filter() (shared
    #     with hybrid_search).
    doc_conditions: list = []
    if metadata_filter:
        metadata_filter = _apply_email_metadata_filter(metadata_filter, doc_conditions)

    if metadata_filter:
        _apply_jsonb_metadata_filter(metadata_filter, doc_conditions)

    for cond in doc_conditions:
        stmt = stmt.where(cond)

    if doc_ids is not None:
        stmt = stmt.where(Document.doc_id.in_(list(doc_ids)))

    # Optional after / before bounds on the effective date.
    if after:
        stmt = stmt.where(expr >= _parse_iso_date(after))
    if before:
        stmt = stmt.where(expr <= _parse_iso_date(before))

    # Sort: NULLs last for both ascending and descending.
    if direction == "earliest":
        stmt = stmt.order_by(expr.asc().nullslast())
    else:
        stmt = stmt.order_by(expr.desc().nullslast())

    stmt = stmt.limit(limit)

    result = await session.execute(stmt)
    return [(row.Document, row.effective_date, row.date_source) for row in result.all()]


async def documents_by_date(
    session: AsyncSession,
    *,
    direction: str = "earliest",
    query: str | None = None,
    metadata_filter: dict | None = None,
    after: str | None = None,
    before: str | None = None,
    date_field: str | None = None,
    limit: int = 10,
    doc_ids: Collection[uuid.UUID] | None = None,
    key_snippet_cap: int | None = None,
) -> dict:
    """Return documents sorted by their effective date. ``doc_ids`` (a scope's visible set) restricts the
    candidates before the sort; None is unrestricted. ``key_snippet_cap`` is the calling key's snippet
    cap: a ``metadata_filter`` string longer than it is refused (``passage_cap.refuse_filter_past_cap``).

    Response shape:
      {"direction": <input>, "count": N, "results": [
         {"doc_id": "...", "title": "...", "canonical_filename": "...",
          "date": "ISO-8601", "date_source": "tika.created_at" | ...},
         ...
      ]}

    Returns {"error": "..."} on invalid direction, date_field, after/before
    string, or metadata_filter.
    """
    try:
        refuse_filter_past_cap(metadata_filter, key_snippet_cap)
        rows = await _query_documents_by_date(
            session,
            direction=direction,
            query=query,
            metadata_filter=metadata_filter,
            after=after,
            before=before,
            date_field=date_field,
            limit=limit,
            doc_ids=doc_ids,
            strict_dates=key_snippet_cap is not None,
        )
    except ToolInputError as exc:
        # Authored refusals of the input only: any other ValueError is not written for the caller and goes to the
        # tool's handler, which logs it and returns a reference (CWE-209). Defence in depth: a database error
        # arrives as SQLAlchemy's DBAPIError, not a ValueError, so this guards a ValueError raised below the query.
        return {"error": message_or_type(exc)}

    results: list[dict] = []
    for doc, eff_date, src in rows:
        results.append(
            {
                "doc_id": str(doc.doc_id),
                "title": doc.title,
                "canonical_filename": doc.canonical_filename,
                "date": eff_date.isoformat() if eff_date else None,
                "date_source": src,
            }
        )

    return {"direction": direction, "count": len(results), "results": results}
