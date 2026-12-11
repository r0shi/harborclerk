"""Chat tool definitions and executor — delegates to MCP tool functions.

Chat tools are simplified versions of the full MCP tools, sized for the
current curated local-LLM range (4B–35B). Not all MCP tools are exposed
here:

  Omitted (MCP-only):
    - kb_batch_search: original rationale was that small models don't
      issue multi-query patterns. With 20B+ models now in the curated
      set this is worth revisiting; today's omission is inertia.
    - kb_reprocess / kb_system_health: admin-only, not useful in chat

  Simplified:
    - entity_cooccurrence: hardcodes scope="chunk" (no document scope)
    - search_documents: k and pagination controlled by retrieval settings
"""

import copy
import functools
import json
import logging
import uuid
from typing import TYPE_CHECKING, Annotated

from pydantic import TypeAdapter, ValidationError

from harbor_clerk.api.scope import UserScope
from harbor_clerk.error_text import ToolInputError, message_or_type, public_error
from harbor_clerk.log_setup import log_safe

if TYPE_CHECKING:
    from harbor_clerk.llm.models import ModelInfo

logger = logging.getLogger(__name__)

_BASE_CHAT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": "Search the knowledge base for passages matching a query. Uses hybrid keyword + semantic search. Returns ranked results with document titles, page numbers, scores, and section headings. This is your primary tool for finding information.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query text",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Number of results (default 5, max 10)",
                    },
                    "doc_id": {
                        "type": "string",
                        "description": "Restrict search to a specific document ID",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_passages",
            "description": "Read full text of specific passages by chunk IDs. Use after search_documents to fetch complete text of interesting results. Set include_context=true to also get surrounding text.",
            "parameters": {
                "type": "object",
                "properties": {
                    "chunk_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of chunk IDs to read",
                    },
                    "include_context": {
                        "type": "boolean",
                        "description": "Include surrounding text for each passage (default false)",
                    },
                },
                "required": ["chunk_ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "expand_context",
            "description": "Get more surrounding text around a specific passage.",
            "parameters": {
                "type": "object",
                "properties": {
                    "chunk_id": {
                        "type": "string",
                        "description": "Chunk ID to expand context around",
                    },
                    "n": {
                        "type": "integer",
                        "description": "Number of chunks before/after to include (default 2)",
                    },
                },
                "required": ["chunk_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_document",
            "description": "Get full metadata for a document: title, status, summary, MIME type, file size, and version history with pipeline status. Use to inspect a document after finding it via search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "Document ID",
                    },
                },
                "required": ["doc_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_documents",
            "description": "Browse documents ordered by most recently updated. Returns title, summary, status, version count, and update timestamp. Shows a paginated subset — check total_count and truncated in the response to know if more documents exist. NOT for finding documents by topic — use search_documents instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of documents to return (default 20, max 100)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "corpus_overview",
            "description": "Get collection statistics and document list: document count, languages, file types, date range, plus titles and summaries.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Max documents to list (default 20, max 50)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "document_outline",
            "description": "Get a document's heading hierarchy (h1-h6), page count, and chunk count. Use to understand document structure before reading specific sections with read_document.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "Document ID",
                    },
                },
                "required": ["doc_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_related",
            "description": "Find documents most similar to a given document by content similarity. Returns related documents with titles, summaries, and similarity scores. Use to discover related content or topic clusters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "Document ID to find related documents for",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Number of related documents (default 5)",
                    },
                },
                "required": ["doc_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "entity_search",
            "description": "Search for named entities (people, organizations, places, dates, etc.) by name. Returns entity mentions with document and chunk references. Filter by entity_type (PERSON, ORG, GPE, LOC, DATE) and/or doc_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Entity name or partial name to search for",
                    },
                    "entity_type": {
                        "type": "string",
                        "description": "Filter by type: PERSON, ORG, GPE, LOC, DATE, etc.",
                    },
                    "doc_id": {
                        "type": "string",
                        "description": "Restrict search to a specific document",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "entity_overview",
            "description": "Get entity statistics: type distribution (PERSON, ORG, GPE, etc.), total/unique counts, and top 20 most-mentioned entities. Omit doc_id for corpus-wide overview.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "Document ID (omit for corpus-wide overview)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "entity_cooccurrence",
            "description": "Find entities that appear alongside a given entity in the same text chunk. Reveals relationships (e.g., which people are mentioned with an organization). Filter co-occurring entities by type.",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_text": {
                        "type": "string",
                        "description": "Entity name or partial name to find co-occurrences for",
                    },
                    "entity_type": {
                        "type": "string",
                        "description": "Filter source entity by type: PERSON, ORG, GPE, LOC, DATE, etc.",
                    },
                    "cooccur_type": {
                        "type": "string",
                        "description": "Filter co-occurring entities by type",
                    },
                    "doc_id": {
                        "type": "string",
                        "description": "Restrict to a specific document",
                    },
                },
                "required": ["entity_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_document",
            "description": "Read a document's text by page range. CAUTION: full documents can be very large and exhaust context. Always prefer search_documents + read_passages for targeted retrieval. Only use this for specific page ranges after checking document_outline.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "Document ID",
                    },
                    "page_start": {
                        "type": "integer",
                        "description": "First page to read (default: first page)",
                    },
                    "page_end": {
                        "type": "integer",
                        "description": "Last page to read (default: last page)",
                    },
                },
                "required": ["doc_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ingest_status",
            "description": "Check ingestion pipeline progress for a document: shows each stage (extract→ocr→chunk→entities→embed→summarize→finalize) with status, progress counts, and errors.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {
                        "type": "string",
                        "description": "Document ID to check",
                    },
                },
                "required": ["doc_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "corpus_topics",
            "description": "List the main topics in the knowledge base with keywords and document counts. Use this to understand what the corpus covers before doing broad searches.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_all_documents",
            "description": (
                "Enumerate all documents matching a query. Use for 'list all' "
                "/ 'find every' / 'show me all' questions. Returns DOCUMENTS "
                "(not chunks) deduped by doc_id with server-side iteration — "
                "you get all matches in one call. Optional text_contains for "
                "literal-substring filtering ('emails containing X')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Relevance query (FTS + vector).",
                    },
                    "text_contains": {
                        "type": "string",
                        "description": (
                            "Optional case-insensitive literal substring. "
                            "Document is eligible iff at least one chunk "
                            "contains this phrase. Differences in whitespace "
                            "(line breaks, non-breaking spaces) are ignored. "
                            "En/em/figure dashes, Unicode hyphens, minus and "
                            "curly double quotes match a space; a soft hyphen "
                            "is ignored; the ASCII hyphen '-' is literal "
                            "('first-refusal' does not match 'first refusal'). "
                            "A typed apostrophe matches a curly one, but "
                            "straight double quotes do not match curly ones: "
                            "omit quotation marks. A literal of only such "
                            "punctuation matches everything. "
                            "Leading or trailing whitespace asks for a word "
                            "boundary on that side (' IP ' matches 'IP.' but "
                            "not 'ship'). "
                            "Special chars (% _) match literally."
                        ),
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Cap on documents returned (default 100).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Pagination offset (default 0).",
                    },
                    "sort_by": {
                        "type": "string",
                        "enum": ["relevance", "date_desc", "date_asc"],
                        "description": "Sort order. Default 'relevance'.",
                    },
                    "presentation": {
                        "type": "string",
                        "enum": ["brief", "full"],
                        "description": (
                            "'brief' (default): title + score per doc; rows may "
                            "carry a short snippet, for triage only: read_passages "
                            "the row's source.chunk_id and cite its citation before "
                            "quoting. 'full': top chunk text (max 30 docs)."
                        ),
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_identifier",
            "description": (
                "Resolve a document the user named (title, filename, or "
                "metadata identifier) to exactly one doc_id; a display name "
                "such as 'Arca US Treasury Fund development agreement' matches "
                "its filing name by words when no title contains it exactly, "
                "loosely: a matched_by='words' result "
                "must be confirmed against the name the user gave before you "
                "quote it. For a question about a document's "
                "content, call search_documents first; call this when the "
                "results show several similarly-named documents and you are "
                "about to quote one. Returns status='unique' with doc_id + "
                "title; status='ambiguous' with discriminating fields per "
                "candidate; or status='not_found' (no document carries the "
                "name — do not present a similar document as this one; a "
                "content question is still answered by search_documents)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "identifier": {
                        "type": "string",
                        "description": (
                            "The identifier to verify (full title, filename, or metadata identifier substring)."
                        ),
                    },
                },
                "required": ["identifier"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "documents_by_date",
            "description": (
                "Documents sorted by their date, earliest or latest first. Use for "
                "any question about the first, last, earliest, latest, oldest or "
                "most recent document matching something, or for what came "
                "before or after a date: search_documents ranks by similarity "
                "and will not find an edge reliably. Each result carries doc_id, "
                "title, the date and where it came from, not the text: to quote "
                "the document, follow with search_documents (query, doc_id) or "
                "read_document. Dates as YYYY-MM-DD."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["earliest", "latest"],
                        "description": "Which end to return first.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Restrict to documents matching this text (optional).",
                    },
                    "after": {
                        "type": "string",
                        "description": "YYYY-MM-DD (or an ISO datetime); only documents dated after it (optional).",
                    },
                    "before": {
                        "type": "string",
                        "description": "YYYY-MM-DD (or an ISO datetime); only documents dated before it (optional).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "How many to return (default 10, max 50).",
                    },
                },
                "required": ["direction"],
            },
        },
    },
]

# Tool defined separately because it's added to chat conditionally — only
# for mid-tier and heavier models. Small models tend to either ignore the
# multi-query affordance or saturate their per-slot context budget on the
# concatenated results.
_BATCH_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "batch_search",
        "description": (
            "Run several search_documents queries in parallel and get all "
            "hits back in one tool result. Cheaper than N sequential "
            "search_documents calls — use when the question maps to "
            'obviously distinct sub-queries ("compare X and Y", '
            '"every email about A or B").'
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "2-8 distinct queries. Each gets its own search; results are grouped by query in the response."
                    ),
                },
                "k": {
                    "type": "integer",
                    "description": "Hits per query (default 5).",
                },
            },
            "required": ["queries"],
        },
    },
}

# Models below this weight threshold do not get batch_search in their chat
# tool surface. The v3 sweep showed small models (4B/8B) struggle with the
# multi-query result aggregation; 8B+ comfortably drives 2-4 queries per
# batch. Threshold tracks the small-vs-mid tier boundary in models.py.
_BATCH_SEARCH_MIN_SIZE_BYTES = 5_000_000_000


# ---------------------------------------------------------------------------
# Dynamic tool builders — read settings at call time
# ---------------------------------------------------------------------------


def _apply_search_settings(tools: list[dict], *, paginated: bool, max_k: int, default_k: int) -> list[dict]:
    """Adjust search_documents schema for pagination and k limits."""
    tools = copy.deepcopy(tools)
    for tool in tools:
        fn = tool["function"]
        if fn["name"] != "search_documents":
            continue
        props = fn["parameters"]["properties"]
        props["k"]["description"] = f"Number of results (default {default_k}, max {max_k})"
        if paginated:
            props["offset"] = {
                "type": "integer",
                "description": "Skip first N results for pagination (default 0)",
            }
    return tools


def _apply_find_all_settings(tools: list[dict], *, model: "ModelInfo | None") -> None:
    """Set the find_all_documents.max_results default per active model.

    Mutates *tools* in place. If the model has no per-model override
    (find_all_default_max_results is None) or model is None, falls back to
    the tool's static default of 100.
    """
    default_max = 100
    if model is not None and model.find_all_default_max_results is not None:
        default_max = model.find_all_default_max_results

    for tool in tools:
        if tool["function"]["name"] != "find_all_documents":
            continue
        tool["function"]["parameters"]["properties"]["max_results"]["default"] = default_max


def get_chat_tools(*, model: "ModelInfo | None" = None) -> list[dict]:
    """Build chat tool schema, respecting current retrieval settings.

    model: optional active ModelInfo. Used to (a) set the find_all_documents
    max_results default from model.find_all_default_max_results (None → 100),
    and (b) gate batch_search — only included for models with size_bytes >=
    `_BATCH_SEARCH_MIN_SIZE_BYTES`.
    """
    from harbor_clerk.config import get_settings

    s = get_settings()
    if s.chat_search_paginated:
        tools = _apply_search_settings(_BASE_CHAT_TOOLS, paginated=True, max_k=50, default_k=5)
    else:
        tools = _apply_search_settings(_BASE_CHAT_TOOLS, paginated=False, max_k=s.chat_search_k, default_k=5)
    _apply_find_all_settings(tools, model=model)
    if model is not None and model.size_bytes >= _BATCH_SEARCH_MIN_SIZE_BYTES:
        tools.append(copy.deepcopy(_BATCH_SEARCH_TOOL))
    return tools


# Map chat tool names → (MCP function import path, arg mapper)
def _map_args_search(args: dict) -> dict:
    from harbor_clerk.config import get_settings

    s = get_settings()
    max_k = 50 if s.chat_search_paginated else s.chat_search_k
    mapped: dict = {
        "query": args["query"],
        "k": min(args.get("k", 5), max_k),
        "doc_id": args.get("doc_id"),
        "detail": "full",
    }
    if s.chat_search_paginated and args.get("offset"):
        mapped["offset"] = args["offset"]
    return mapped


def _map_args_read_passages(args: dict) -> dict:
    return {
        "chunk_ids": args["chunk_ids"],
        "include_context": args.get("include_context", False),
    }


def _map_args_expand_context(args: dict) -> dict:
    return {
        "chunk_id": args["chunk_id"],
        "n": args.get("n", 2),
    }


def _map_args_get_document(args: dict) -> dict:
    return {"doc_id": args["doc_id"]}


def _map_args_list_documents(args: dict) -> dict:
    return {"limit": args.get("limit", 20)}


def _map_args_corpus_overview(args: dict) -> dict:
    # Chat LLMs get a smaller default to avoid context overflow
    return {"limit": min(args.get("limit", 20), 50)}


def _map_args_document_outline(args: dict) -> dict:
    return {"doc_id": args["doc_id"]}


def _map_args_find_related(args: dict) -> dict:
    return {"doc_id": args["doc_id"], "k": args.get("k", 5)}


def _map_args_entity_search(args: dict) -> dict:
    mapped = {"query": args["query"]}
    if args.get("entity_type"):
        mapped["entity_type"] = args["entity_type"]
    if args.get("doc_id"):
        mapped["doc_id"] = args["doc_id"]
    return mapped


# What a model says for a direction, in the words of the question it is answering. An unknown word passes
# through so the tool's own error ("direction must be 'earliest' or 'latest'") comes back for the model to
# correct; silently swapping "last" for "earliest" gave it the first email with nothing to react to.
_DIRECTION_SYNONYMS = {
    "earliest": "earliest",
    "first": "earliest",
    "oldest": "earliest",
    "asc": "earliest",
    "ascending": "earliest",
    "latest": "latest",
    "last": "latest",
    "newest": "latest",
    "most recent": "latest",
    "most_recent": "latest",
    "recent": "latest",
    "desc": "latest",
    "descending": "latest",
}


def _map_args_documents_by_date(args: dict) -> dict:
    """The two Enron boundary questions all four local models got wrong (#722) had a direction and a subject;
    the MCP tool's metadata_filter and date_field stay MCP-only."""
    # Missing or unknown: passed through as given, so the tool's error ("direction must be 'earliest' or
    # 'latest'") comes back for the model to correct; a default would hand it the first document silently.
    direction = str(args.get("direction") or "").strip().lower()
    mapped: dict = {"direction": _DIRECTION_SYNONYMS.get(direction, direction)}
    for key in ("query", "after", "before"):
        if args.get(key):
            mapped[key] = args[key]
    limit = args.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
        mapped["limit"] = min(limit, 50)
    return mapped


def _map_args_entity_overview(args: dict) -> dict:
    mapped: dict = {}
    if args.get("doc_id"):
        mapped["doc_id"] = args["doc_id"]
    return mapped


def _map_args_entity_cooccurrence(args: dict) -> dict:
    mapped: dict = {"entity_text": args["entity_text"], "scope": "chunk"}
    if args.get("entity_type"):
        mapped["entity_type"] = args["entity_type"]
    if args.get("cooccur_type"):
        mapped["cooccur_type"] = args["cooccur_type"]
    if args.get("doc_id"):
        mapped["doc_id"] = args["doc_id"]
    return mapped


def _map_args_read_document(args: dict) -> dict:
    mapped: dict = {"doc_id": args["doc_id"]}
    if args.get("page_start") is not None:
        mapped["page_start"] = args["page_start"]
    if args.get("page_end") is not None:
        mapped["page_end"] = args["page_end"]
    return mapped


def _map_args_ingest_status(args: dict) -> dict:
    return {"doc_id": args["doc_id"]}


def _map_args_corpus_topics(args: dict) -> dict:
    return {}


def _map_args_verify_identifier(args: dict) -> dict:
    return {"identifier": args["identifier"]}


def _map_args_batch_search_chat(args: dict) -> dict:
    """Chat-mode batch_search mapper. Caps `queries` length so a confused
    model can't flood the search backend, and clamps `k` to the chat search
    setting the same way single search_documents does.
    """
    from harbor_clerk.config import get_settings

    s = get_settings()
    max_k = 50 if s.chat_search_paginated else s.chat_search_k
    queries = list(args.get("queries") or [])[:8]
    return {
        "queries": queries,
        "k": min(int(args.get("k", 5)), max_k),
        "detail": "full",
    }


def _map_args_find_all(args: dict) -> dict:
    """Map chat-tool args to find_all() kwargs. Drops unknown keys."""
    allowed = {
        "query",
        "text_contains",
        "max_results",
        "offset",
        "sort_by",
        "presentation",
    }
    return {k: v for k, v in args.items() if k in allowed}


_TOOL_DISPATCH: dict[str, tuple[str, callable]] = {
    "search_documents": ("kb_search", _map_args_search),
    "read_passages": ("kb_read_passages", _map_args_read_passages),
    "expand_context": ("kb_expand_context", _map_args_expand_context),
    "get_document": ("kb_get_document", _map_args_get_document),
    "list_documents": ("kb_list_recent", _map_args_list_documents),
    "corpus_overview": ("kb_corpus_overview", _map_args_corpus_overview),
    "document_outline": ("kb_document_outline", _map_args_document_outline),
    "find_related": ("kb_find_related", _map_args_find_related),
    "entity_search": ("kb_entity_search", _map_args_entity_search),
    "entity_overview": ("kb_entity_overview", _map_args_entity_overview),
    "entity_cooccurrence": ("kb_entity_cooccurrence", _map_args_entity_cooccurrence),
    "read_document": ("kb_read_document", _map_args_read_document),
    "ingest_status": ("kb_ingest_status", _map_args_ingest_status),
    "corpus_topics": ("kb_corpus_topics", _map_args_corpus_topics),
    "find_all_documents": ("kb_find_all", _map_args_find_all),
    "verify_identifier": ("kb_verify_identifier", _map_args_verify_identifier),
    "documents_by_date": ("kb_documents_by_date", _map_args_documents_by_date),
    "batch_search": ("kb_batch_search", _map_args_batch_search_chat),
}


# ---------------------------------------------------------------------------
# Research tools — same schema, different descriptions and higher limits
# ---------------------------------------------------------------------------

# Description overrides: tool_name → new description
_RESEARCH_DESCRIPTION_OVERRIDES: dict[str, str] = {
    "search_documents": (
        "Search the knowledge base for passages matching a query. Uses hybrid "
        "keyword + semantic search. Returns brief previews of matching passages "
        "with document titles, page numbers, scores, and section headings. "
        "Use many varied queries to cover different angles of the topic. "
        "After finding promising results, use read_passages with the chunk_ids "
        "to get full text for your notes."
    ),
    "list_documents": (
        "Browse documents ordered by most recently updated. Returns title, summary, "
        "status, version count, and update timestamp. Useful for surveying the "
        "corpus or finding documents by browsing."
    ),
    "read_document": (
        "Read a document's text by page range. Use after checking document_outline "
        "to target specific sections. Returns page-level text with OCR metadata."
    ),
}

# k limit override for research search
_RESEARCH_SEARCH_K_DESCRIPTION = "Number of results (default 10, max 50)"


def get_research_tools(*, model: "ModelInfo | None" = None) -> list[dict]:
    """Build research tool schema, respecting current retrieval settings.

    model: optional active ModelInfo — used to set the find_all_documents
    max_results default from model.find_all_default_max_results (None → 100).
    """
    from harbor_clerk.config import get_settings

    s = get_settings()
    if s.research_search_paginated:
        base = _apply_search_settings(_BASE_CHAT_TOOLS, paginated=True, max_k=100, default_k=10)
    else:
        base = _apply_search_settings(_BASE_CHAT_TOOLS, paginated=False, max_k=s.research_search_k, default_k=10)

    # Apply research-specific description overrides
    for tool in base:
        fn = tool["function"]
        name = fn["name"]
        if name in _RESEARCH_DESCRIPTION_OVERRIDES:
            fn["description"] = _RESEARCH_DESCRIPTION_OVERRIDES[name]
    _apply_find_all_settings(base, model=model)
    return base


def _map_args_search_research(args: dict) -> dict:
    """Search arg mapper for research — uses settings for k/offset, full detail."""
    from harbor_clerk.config import get_settings

    s = get_settings()
    max_k = 100 if s.research_search_paginated else s.research_search_k
    # Default k reflects the user's configured research_search_k so preferences
    # control result volume (matches how users expect the setting to behave).
    default_k = min(s.research_search_k, max_k) if not s.research_search_paginated else 10
    mapped: dict = {
        "query": args["query"],
        "k": min(args.get("k", default_k), max_k),
        "doc_id": args.get("doc_id"),
        "detail": "full",
    }
    if s.research_search_paginated and args.get("offset"):
        mapped["offset"] = args["offset"]
    return mapped


def _map_args_batch_search_research(args: dict) -> dict:
    """Batch search for research — clamps k and forces brief detail.

    Brief detail keeps multi-query output manageable; the agent can follow up
    with read_passages on interesting chunk_ids.
    """
    from harbor_clerk.config import get_settings

    s = get_settings()
    max_k = 100 if s.research_search_paginated else s.research_search_k
    queries = args.get("queries") or []
    if isinstance(queries, str):
        queries = [q.strip() for q in queries.split(",") if q.strip()]
    mapped: dict = {
        "queries": queries[:5],
        "k": min(args.get("k", 10), max_k),
        "detail": "brief",
    }
    if args.get("doc_id"):
        mapped["doc_id"] = args["doc_id"]
    return mapped


_RESEARCH_TOOL_DISPATCH: dict[str, tuple[str, callable]] = {
    **_TOOL_DISPATCH,
    "search_documents": ("kb_search", _map_args_search_research),
    "batch_search": ("kb_batch_search", _map_args_batch_search_research),
}


async def execute_tool(
    name: str,
    arguments: dict,
    user_id: uuid.UUID | None = None,
    *,
    mode: str = "chat",
    user_scope: UserScope | None = None,
) -> str:
    """Execute a tool by delegating to the corresponding MCP function.

    mode: "chat" (conservative limits) or "research" (permissive limits).
    user_scope: optional folder-level scope to apply to all retrievals in
        this tool call. Mirrors KeyScope.scope_folder_ids semantics.
    """
    from harbor_clerk.api.deps import Principal
    from harbor_clerk.mcp_server import _mcp_principal

    if name == "corpus_topics":
        from harbor_clerk.topics import get_topics_for_tool

        return await get_topics_for_tool()

    dispatch = _RESEARCH_TOOL_DISPATCH if mode == "research" else _TOOL_DISPATCH
    entry = dispatch.get(name)
    if entry is None:
        return json.dumps({"error": f"Unknown tool: {name}"})

    mcp_func_name, arg_mapper = entry
    try:
        mapped_args = _prepare_arguments(name, mcp_func_name, arg_mapper, arguments)
    except ToolInputError as e:
        # The model's arguments, refused before the call in words naming the argument, as an MCP caller is told:
        # the model reads it and can correct the call.
        logger.info("Tool arguments refused: %s - %s", name, log_safe(message_or_type(e)))
        return json.dumps({"error": message_or_type(e)})

    # Set MCP auth context so the tool function sees the chat user
    token = None
    if user_id is not None:
        principal = Principal(type="user", id=user_id, role="user", user_scope=user_scope)
        token = _mcp_principal.set(principal)

    try:
        # Import the MCP function by name
        import harbor_clerk.mcp_server as mcp_mod

        func = getattr(mcp_mod, mcp_func_name)
        # The arguments were validated above, so a TypeError raised inside a tool is an unexpected error, below.
        return await func(**mapped_args)
    except PermissionError as e:
        if e.errno is not None:
            # An OS permission error (EACCES) quotes the path it was refused: not authored, below.
            return json.dumps({"error": public_error(e, what=f"Tool {name}", log=logger, traceback=True)})
        logger.warning("Tool permission error: %s - %s", name, e)
        # Authored, user-facing strings ("Not authenticated", "Admin access
        # required"), so the class name is noise — the same distinction
        # error_text draws for AuthError and the validation ValueErrors. The
        # dedicated branch exists precisely because these differ from the
        # unexpected exceptions below.
        return json.dumps({"error": message_or_type(e)})
    except ToolInputError as e:
        # A refusal of the call's input, written for the caller (an unknown sort_by, a malformed metadata_filter
        # key): the model reads it and can correct the call. Any other ValueError is unexpected, below.
        logger.info("Tool input refused: %s - %s", name, log_safe(message_or_type(e)))
        return json.dumps({"error": message_or_type(e)})
    except Exception as e:
        # Exception text is for the log, not a response (CWE-209, CodeQL alert 1): this string is streamed to the
        # browser as the tool_result's raw_result, stored as the tool row and read by the model. A database error
        # carries its statement, an OSError its path. The result carries a stable code and the reference to the log
        # line with the detail and the traceback.
        return json.dumps({"error": public_error(e, what=f"Tool {name}", log=logger, traceback=True)})
    finally:
        if token is not None:
            _mcp_principal.reset(token)


def _arg_metadata(mcp_func_name: str):
    """The FastMCP metadata (argument model) of an MCP tool, or None for a function not registered as one."""
    from harbor_clerk.mcp_server import mcp

    tool = mcp._tool_manager.get_tool(mcp_func_name)
    return tool.fn_metadata if tool is not None else None


def _validation_problem(exc: ValidationError) -> str:
    """Each refused argument by name with pydantic's reason ("n: Input should be a valid integer"), as an MCP
    caller's validation error names them, without the input echo."""
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        where = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
        parts.append(f"{where}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts) or "the arguments do not match the tool's parameters"


def _coerce_raw(metadata, arguments: dict) -> tuple[dict, dict[str, str]]:
    """The model's arguments with each one the MCP tool also takes, under the same name, validated by that field's
    type: a number sent as a string ("3") becomes 3, as FastMCP coerces it for an MCP caller, before a mapper
    computes with it. A value the type refuses is left as sent (a mapper may accept it on purpose, such as research's
    comma-separated ``queries``) and its problem is returned for the case the mapper then fails on it. A null the
    field does not take is dropped, so the default applies."""
    if metadata is None:
        return arguments, {}
    fields = metadata.arg_model.model_fields
    known = {k: v for k, v in arguments.items() if k in fields}
    pre_parsed = metadata.pre_parse_json(known)
    coerced = dict(arguments)
    problems: dict[str, str] = {}
    for key, value in pre_parsed.items():
        try:
            coerced[key] = _field_adapter(metadata.arg_model, key).validate_python(value)
        except ValidationError as exc:
            if value is None:
                # An explicit null for an argument that takes none (small models send them for optional ones):
                # left out, so the mapper's or the tool's default applies, as it did before validation.
                del coerced[key]
                continue
            problems[key] = _validation_problem(exc).removeprefix("arguments: ")
    return coerced, problems


@functools.cache
def _field_adapter(arg_model, field: str) -> TypeAdapter:
    info = arg_model.model_fields[field]
    return TypeAdapter(Annotated[info.annotation, *info.metadata] if info.metadata else info.annotation)


def _prepare_arguments(name: str, mcp_func_name: str, arg_mapper, arguments) -> dict:
    """The keyword arguments for the MCP function: the model's arguments mapped and then validated against the
    tool's FastMCP argument model, so the chat and research path refuses or coerces a value as the MCP surface
    does. Raises ToolInputError naming the argument at fault."""
    if not isinstance(arguments, dict):
        raise ToolInputError(f"Invalid arguments for {name}: the arguments must be a JSON object")
    metadata = _arg_metadata(mcp_func_name)
    coerced, raw_problems = _coerce_raw(metadata, arguments)
    try:
        mapped = arg_mapper(coerced)
    except KeyError as exc:
        raise ToolInputError(f"Invalid arguments for {name}: missing {exc.args[0] if exc.args else 'an argument'}")
    except Exception:
        # The mappers read only the model's arguments, so a failure is the call's fault: named by the argument the
        # tool's own type refused when there is one. Raised out of here it dropped the chat stream.
        logger.info("Tool arguments not mappable: %s", name, exc_info=True)
        if raw_problems:
            problem = "; ".join(f"{k}: {v}" for k, v in raw_problems.items())
            raise ToolInputError(f"Invalid arguments for {name}: {problem}") from None
        raise ToolInputError(f"Invalid arguments for {name}: check its parameters and their types") from None
    if metadata is None:
        return mapped
    fields = metadata.arg_model.model_fields
    unexpected = [k for k in mapped if k not in fields]
    if unexpected:
        raise ToolInputError(f"Invalid arguments for {name}: not accepted: {', '.join(unexpected)}")
    try:
        validated = metadata.arg_model.model_validate(metadata.pre_parse_json(mapped))
    except ValidationError as exc:
        raise ToolInputError(f"Invalid arguments for {name}: {_validation_problem(exc)}") from None
    # Only the arguments the mapper set, so the function's own defaults apply to the rest.
    return {k: getattr(validated, k) for k in mapped}


_KEYWORD_ONLY_SUFFIX = " (keyword-only: semantic search unavailable)"
_PARTIAL_SUFFIX = " (some documents not searchable by meaning)"


def _semantic_statuses(data: dict) -> set[str]:
    """The semantic_status values a search payload carries, its own and any batch query's."""
    statuses = {data.get("semantic_status")}
    results = data.get("results")
    if isinstance(results, list):
        statuses.update(r.get("semantic_status") for r in results if isinstance(r, dict))
    return {s for s in statuses if isinstance(s, str)}


def _semantic_suffix(data: dict) -> str:
    """What the chip adds when the search was keyword-only (worst first) or what it covers is partly embedded."""
    statuses = _semantic_statuses(data)
    if "unavailable" in statuses:
        return _KEYWORD_ONLY_SUFFIX
    if "partial" in statuses:
        return _PARTIAL_SUFFIX
    return ""


def summarize_tool_result(result_str: str) -> str:
    """Create a short human-readable summary of a tool result."""
    try:
        data = json.loads(result_str)
        if "error" in data:
            return f"Error: {data['error']}"
        # The person watching the chip learns what the model is told in the
        # payload: these results are keyword-only (#685).
        degraded = _semantic_suffix(data)
        if "hits" in data:
            return f"Found {len(data['hits'])} results{degraded}"
        if "results" in data:
            return f"Found {data.get('count', len(data['results']))} results{degraded}"
        if "passages" in data:
            return f"Read {len(data['passages'])} passages"
        if "chunks" in data:
            return f"Read {len(data['chunks'])} chunks"
        if "documents" in data:
            return f"{len(data['documents'])} documents"
        if "document" in data:
            return f"Document: {data['document'].get('title', 'Untitled')}"
        if "headings" in data:
            return f"{len(data.get('headings', []))} headings"
        if "related" in data:
            return f"{len(data['related'])} related documents"
        if "entities" in data:
            return f"{len(data['entities'])} entities"
        if "stages" in data:
            return f"Status: {data.get('overall_status', 'unknown')}"
        if "total_documents" in data:
            return f"{data['total_documents']} documents in corpus"
    except (json.JSONDecodeError, TypeError, KeyError):
        pass
    return "Done"
