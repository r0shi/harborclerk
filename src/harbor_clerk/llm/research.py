"""Research engine — deterministic plan→search→read→extract→synthesize pipeline.

Replaces the previous smolagents-based agent loop with a structured workflow
where the LLM is used only for bounded tasks (query planning, note extraction,
synthesis) and all retrieval is driven by Python code with measurable coverage.
"""

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable
from contextlib import aclosing
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from harbor_clerk.api.scope import UserScope, apply_folder_scope, build_user_scope
from harbor_clerk.config import get_settings, refresh_llm_settings
from harbor_clerk.db import async_session_factory
from harbor_clerk.llm.health import report_llm_error, report_llm_success, server_unready_message
from harbor_clerk.llm.models import context_budget, get_model
from harbor_clerk.llm.research_prompts import (
    REVISION_SYSTEM,
    VERIFIER_SYSTEM,
    render_revision_user,
    render_verifier_user,
)
from harbor_clerk.llm.tools import execute_tool
from harbor_clerk.log_setup import log_safe
from harbor_clerk.models.chat_message import ChatMessage
from harbor_clerk.models.chunk import Chunk
from harbor_clerk.models.conversation import Conversation
from harbor_clerk.models.document import Document
from harbor_clerk.models.research_state import ResearchState
from harbor_clerk.search_types import SEMANTIC_UNAVAILABLE_NOTICE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_CHARS_PER_TOKEN = 3.5
_SYNTHESIS_TIMEOUT = 600.0
_LLM_TIMEOUT = 120.0
# Note extraction and gap analysis are one non-streaming call each, and their normal duration on a slow
# model is minutes, not seconds: gpt-oss-20b on the mini wrote 5,200-token notes at 16 tokens a second,
# over five minutes (#720). The timeout is sized for the largest cap at that rate (8,000 tokens is 500 s)
# plus prefill, not for the fast models, because a timeout that fires on a working call is a retry of a
# five-minute generation behind the same single slot. It is also what catches a hung server: while a call
# is in flight the stream keeps heartbeating and emitting events, so the reaper and the harness's silence
# watchdog cannot tell a hung model from a slow one, and this read timeout is the only detector left.
_SLOW_LLM_TIMEOUT = 600.0
# While an LLM call is in flight the stream refreshes the heartbeat and emits a progress event this often.
# The API's reaper marks a research task stale at five minutes without a heartbeat and the eval harness
# aborts at 325 s without an SSE event; a call that is working must look like it to both (#720, as #703
# did for the search fan-out, #700).
_LLM_KEEPALIVE_INTERVAL = 30.0
# Progress events carry the step of the phase they belong to: 1 planning, 2 searching, 3 reading,
# 4 analyzing, 5 gap analysis. Synthesis follows them and is the same step on a fresh run and on a
# resume, where the earlier steps did not run in this process.
_SYNTHESIS_STEP = 6

# Per-phase output caps. Without these, models like Gemma 26B routinely
# produce 5,000+ tokens for what should be a ~200-token JSON object, which
# wastes the entire research budget on a single call.
#
# Sized for big models that "think" before answering. llama-server's default
# `reasoning_format: deepseek` puts thinking in `reasoning_content` (separate
# from `content`), so the cap is consumed by thinking before the actual
# answer is emitted. Direct probe showed Gemma 26B used ~1500–2000 tokens of
# thinking just for planning, and similar for note extraction. Caps below
# the thinking budget reliably starve out the answer (content==""). All caps
# below are sized to comfortably accommodate thinking + the actual answer.
# Cost: more tokens generated per call. Mitigated by tighter prompt caps and
# the deadline guard around note extraction.
_MAX_TOKENS_PLANNING = 5000
_MAX_TOKENS_NOTES = 8000
_MAX_TOKENS_GAP = 5000
_MAX_TOKENS_SYNTHESIS = 10000

# Cap the prefill-heavy note-extraction prompt. 30K chars ≈ 8.5K tokens — keeps
# Gemma-26B-class prefill under ~45 s. Was 80K (≈22K tokens, ~110 s prefill).
_NOTE_PROMPT_CHAR_CAP = 30_000

_SYNTHESIS_SYSTEM = (
    "You are writing a research report for Harbor Clerk. Base your report ONLY "
    "on the research notes between <notes>...</notes> markers in the user "
    "message. Do not introduce facts that are not in those notes.\n\n"
    "## Citation rule\n"
    "- Every substantive claim must end with a citation in the form "
    "[Document Title, page X], copied exactly as the citation appears in the "
    "notes.\n"
    "- The cited passage must directly state or clearly entail the claim. "
    "Do not stretch a citation to cover a stronger claim than the passage "
    "actually supports.\n"
    "- Never invent a citation. If a fact does not appear in the notes with a "
    "citation, do not include the fact.\n\n"
    "## Specific-fact rule (numbers, dates, named entities)\n"
    "- Never invent specific numerical figures, dates, percentages, monetary "
    "amounts, or named entities. If a passage only gives an approximate or "
    "qualitative description (e.g. 'a substantial budget', 'in the third "
    "quarter'), use that approximate wording — do NOT invent a specific number "
    "or date that would 'fit'.\n"
    "- If two notes give different specific values for the same fact, cite both "
    "and surface the discrepancy explicitly. Do not pick one silently.\n\n"
    "## Coverage rule (especially for comparative questions)\n"
    "- For comparative questions, write a dedicated section per region, "
    "tradition, producer, or case that the notes discuss. Do not collapse "
    "multiple distinct subjects into a single sentence.\n"
    "- If the original question or planned queries mentioned a topic that the "
    "notes do not cover, briefly state that the corpus did not yield evidence "
    "for it (one short sentence). Do NOT substitute general knowledge for the "
    "missing material.\n\n"
    "## Confidence calibration\n"
    "- When a claim is supported by exactly one passage, frame it as "
    "'According to [Doc, p X], …' rather than asserting it as established fact "
    "of the corpus.\n"
    "- When the evidence is partial or thin, use hedge phrasing ('suggests', "
    "'indicates', 'appears to', 'in at least one document') rather than "
    "categorical statements.\n"
    "- If asked about a topic the notes do not address, say so explicitly: "
    "'The retrieved documents do not address X.' Do not paper over the gap.\n\n"
    "## Style\n"
    "- Group findings by theme, not by document.\n"
    "- Be thorough but concise — include all relevant findings, skip filler.\n"
    "- If the evidence is contradictory or incomplete, say so.\n"
    "- You may include one short paragraph of general-knowledge framing at the "
    "very start, only if it helps the reader interpret the findings — and mark "
    "it explicitly as background, not as a finding."
)

_QUERY_PLANNING_SYSTEM = (
    "You are a search query planner for a document knowledge base. "
    "Given a research question, generate diverse search queries that together "
    "cover all angles of the topic.\n\n"
    "Rules:\n"
    "- Generate the number of queries requested, covering the question from multiple angles\n"
    "- Vary phrasing: use synonyms, related terms, specific entities\n"
    "- Include both broad and narrow queries\n"
    "- For comparative questions, generate queries for each side\n"
    "- For questions about specific entities, include name variants\n"
    '- Return ONLY a JSON object: {"queries": ["query1", "query2", ...]}\n'
    "- No explanation, no preamble, no thinking aloud, no markdown fences — "
    "your response must START with `{` and END with `}` and contain nothing else.\n"
    '- Begin your response with `{"queries": [` immediately.'
)

_NOTE_EXTRACTION_SYSTEM = (
    "You are extracting research notes from search results. For each relevant "
    "finding, write a concise note with an exact citation.\n\n"
    "Rules:\n"
    "- Cite every finding as [Document Title, page X] — exactly as shown in the passages\n"
    "- Write one note per distinct finding\n"
    "- Skip irrelevant or redundant passages\n"
    "- Preserve factual details — names, numbers, dates\n"
    "- If a passage contradicts another, note both with their citations\n"
    "- Write in plain text with citations, not JSON\n"
    "- If the passages do NOT contain information relevant to the research "
    "question, return ONLY the line: `No relevant findings in this passage "
    "set.` Do not invent on-topic content from the passage titles or from "
    "general knowledge."
)

# Rules below are intentionally duplicated from _NOTE_EXTRACTION_SYSTEM — keep in sync.
_NOTE_EXTRACTION_SYSTEM_FORCEFUL = (
    "You are extracting research notes from search results. These passages "
    "are the TOP-RANKED retrieval matches for the research question and are "
    "very likely relevant — a prior extraction attempt wrongly dismissed "
    "them.\n\n"
    "Rules:\n"
    "- Cite every finding as [Document Title, page X] — exactly as shown in the passages\n"
    "- Write one note per distinct finding\n"
    "- Skip irrelevant or redundant passages\n"
    "- Preserve factual details — names, numbers, dates\n"
    "- If a passage contradicts another, note both with their citations\n"
    "- Write in plain text with citations, not JSON\n"
    "- Extract the relevant findings. Return `No relevant findings in this "
    "passage set.` ONLY if the passages genuinely contain nothing on-topic "
    "— do not use it as a shortcut. Do not invent content from titles or "
    "general knowledge."
)

_GAP_ANALYSIS_SYSTEM = (
    "You are checking research coverage. Given the original question and notes "
    "gathered so far, identify any obvious gaps.\n\n"
    "Rules:\n"
    '- If the notes adequately cover the question, return: {"gaps": []}\n'
    "- If there are clear gaps, return up to 5 additional queries: "
    '{"gaps": ["query1", "query2"]}\n'
    "- Only suggest queries for genuinely missing angles, not minor refinements\n"
    "- Return ONLY the JSON object, no explanation"
)

# Depth → query count and search parameters
_DEPTH_CONFIG = {
    "light": {"max_queries": 8, "k_per_query": 15, "max_passages": 40, "gap_round": False, "paginate": False},
    "standard": {"max_queries": 15, "k_per_query": 20, "max_passages": 60, "gap_round": True, "paginate": True},
    "thorough": {"max_queries": 25, "k_per_query": 30, "max_passages": 100, "gap_round": True, "paginate": True},
}

# When note extraction returns the "no relevant findings" sentinel, retry it
# forcefully only if retrieval actually found strong matches — i.e. the top
# coverage score clears this floor. Below it, the corpus genuinely lacks the
# information and the honest "no findings" answer is correct. Hybrid-retrieval
# scores in observed research runs ranged ~0.5-1.7; 1.0 separates a solid
# match from weak noise. Tunable.
_RETRIEVAL_RELEVANCE_FLOOR = 1.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN)


def _get_context_budget() -> int:
    """The context llama-server is running with on this machine (clamped to
    what fits, #556), which is what prompts are budgeted against."""
    settings = get_settings()
    model = get_model(settings.llm_model_id) if settings.llm_model_id else None
    return context_budget(model, settings.llm_yarn_enabled)


def _slow_call_timeout() -> httpx.Timeout:
    """The slow call's timeout: ten minutes to read the answer, ten seconds to connect. A bare float would
    make the connect timeout ten minutes too, and connecting is the one thing `_llm_complete` still retries."""
    return httpx.Timeout(_SLOW_LLM_TIMEOUT, connect=10.0)


async def _llm_complete(
    client: httpx.AsyncClient,
    url: str,
    messages: list[dict],
    *,
    timeout: float | httpx.Timeout = _LLM_TIMEOUT,
    max_tokens: int | None = None,
    phase: str = "unknown",
    json_mode: bool = False,
) -> str:
    """Non-streaming LLM call with retry. Returns content string.

    json_mode=True asks llama-server to constrain output to valid JSON via
    grammar-guided sampling. This is essential for verbose models (Gemma,
    DeepSeek-R1) that otherwise emit a long preamble before the JSON and
    blow the max_tokens budget without ever closing the object.
    """
    payload: dict = {
        "messages": messages,
        "temperature": 0.3,
        # Disable per-call "thinking" on chat templates that support it
        # (Gemma 4, Qwen3, etc.). Without this, big models burn most of
        # max_tokens on a `<|channel>thought` block before producing the
        # actual answer; with it, Gemma 26B produces clean direct output
        # in ~6× fewer tokens. Templates that don't recognise this kwarg
        # ignore it harmlessly.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    started = datetime.now(UTC)
    for attempt in range(2):
        try:
            resp = await client.post(url, json=payload, timeout=timeout)
            if resp.status_code >= 500 and attempt == 0:
                report_llm_error(resp.status_code)
                logger.warning("LLM returned %d in phase=%s, retrying in 2s", resp.status_code, phase)
                await asyncio.sleep(2)
                continue
            resp.raise_for_status()
            report_llm_success()
            data = resp.json()
            message = data["choices"][0]["message"]
            content = message.get("content", "") or ""
            # Fallback: if `content` is empty but `reasoning_content` has text,
            # the model exhausted max_tokens during its thinking channel before
            # producing the actual answer. Use the reasoning content rather
            # than returning "" — partial structured thought is more useful
            # than nothing for downstream synthesis or parsing.
            reasoning_content = message.get("reasoning_content") or ""
            if not content.strip() and reasoning_content.strip():
                # Confirmed via the cross-topic sweep that this is a
                # normal path on reasoning-tuned models (GPT-OSS 20B in
                # particular routes the entire response through the
                # reasoning channel even with enable_thinking=False).
                # Logged at INFO rather than WARNING so it doesn't show
                # up as an alert-worthy event in normal operation.
                logger.info(
                    "LLM phase=%s: content empty, falling back to reasoning_content (%d chars).",
                    phase,
                    len(reasoning_content),
                )
                content = reasoning_content
            usage = data.get("usage") or {}
            elapsed = (datetime.now(UTC) - started).total_seconds()
            logger.info(
                "LLM call phase=%s elapsed=%.1fs prompt_tokens=%s completion_tokens=%s max_tokens=%s",
                phase,
                elapsed,
                usage.get("prompt_tokens"),
                usage.get("completion_tokens"),
                max_tokens,
            )
            if (
                max_tokens is not None
                and isinstance(usage.get("completion_tokens"), int)
                and usage["completion_tokens"] >= max_tokens
            ):
                logger.warning(
                    "LLM phase=%s hit max_tokens cap (%d). Output may be truncated.",
                    phase,
                    max_tokens,
                )
            # Strip thinking tags from reasoning models
            if content.startswith("<think>") and "</think>" in content:
                content = content[content.index("</think>") + len("</think>") :].strip()
            return content
        except (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ConnectTimeout) as exc:
            # Retried once: a refused connection, a reset during a model swap (ReadError, RemoteProtocolError:
            # nothing was consumed from a call that never returned, #690) and a connect timeout. Not a read
            # timeout: that means the model was still generating when the deadline passed, and starting the same
            # generation again queues it behind the first on llama-server's single slot and doubles the wait
            # (#720). Same rule as the streaming call's; the caller decides what a timed-out phase falls back to.
            if attempt == 0:
                logger.warning("LLM %s in phase=%s, retrying in 2s", type(exc).__name__, phase)
                await asyncio.sleep(2)
                continue
            raise

    return ""


_RESPONSE_STARTED = "_harbor_clerk_response_started"


def _response_started(exc: BaseException) -> bool:
    """Whether ``_stream_llm_tokens`` marked this transport error as raised after the model server had begun its
    response (a line was read): swapped, crashed or stalled while writing (#758), not a server that never
    answered, whatever it had yielded (a reasoning model's tokens are buffered, not yielded)."""
    return bool(getattr(exc, _RESPONSE_STARTED, False))


async def _stream_llm_tokens(
    client: httpx.AsyncClient,
    url: str,
    messages: list[dict],
    *,
    timeout: float = _SYNTHESIS_TIMEOUT,
    max_tokens: int | None = None,
) -> AsyncGenerator[str, None]:
    """Stream LLM response tokens. Retries once on 5xx."""
    payload: dict = {
        "messages": messages,
        "stream": True,
        "temperature": 0.3,
        # Same rationale as in `_llm_complete`: suppress thinking so the
        # streamed `delta.content` carries the actual answer rather than
        # going silent while the model fills `delta.reasoning_content`.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    response_obj = None
    for _attempt in range(2):
        try:
            response_obj = await client.send(
                client.build_request(
                    "POST",
                    url,
                    json=payload,
                    extensions={"timeout": {"connect": 10.0, "read": timeout, "write": 10.0, "pool": 10.0}},
                ),
                stream=True,
            )
        except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            # Transient: llama-server briefly unreachable between requests
            # (observed once on cheese × Qwen3.6 35B-A3B during the
            # cross-topic sweep — succeeded on retry), or reset under the
            # open while it is being swapped (#690). Mirror the 5xx
            # branch's semantics: one extra attempt with 2s backoff. Read
            # and write timeouts are intentionally NOT retried — no
            # headers yet means the model stalled on the prompt, and
            # starting over would repeat the stall for no gain.
            if _attempt == 1:
                raise
            logger.warning("LLM %s in synthesis: %r, retrying in 2s", type(exc).__name__, exc)
            await asyncio.sleep(2)
            continue
        if response_obj.status_code < 500 or _attempt == 1:
            break
        await response_obj.aclose()
        report_llm_error(response_obj.status_code)
        logger.warning("LLM returned %d in synthesis, retrying in 2s", response_obj.status_code)
        await asyncio.sleep(2)

    content_emitted_chars = 0
    reasoning_buffer: list[str] = []
    started = False
    try:
        response_obj.raise_for_status()
        report_llm_success()
        async for line in response_obj.aiter_lines():
            started = True
            if not line.startswith("data: "):
                continue
            data = line[6:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            delta = chunk.get("choices", [{}])[0].get("delta", {})
            if delta.get("content"):
                content_emitted_chars += len(delta["content"])
                yield delta["content"]
            elif delta.get("reasoning_content"):
                # Some models (GPT-OSS, DeepSeek-R1) ignore the
                # enable_thinking template kwarg and route the entire
                # response through the reasoning channel. Buffer those
                # tokens so we can fall back to them if the stream ends
                # without ever producing content. Streaming them live
                # would mix raw thinking into the user-visible report.
                reasoning_buffer.append(delta["reasoning_content"])
        # Fallback: if no content was streamed but we collected reasoning,
        # emit it as the report. Better partial-thinking-as-report than
        # empty report.
        if content_emitted_chars == 0 and reasoning_buffer:
            joined = "".join(reasoning_buffer)
            # Same rationale as the fallback in `_llm_complete`: confirmed
            # to be a normal path on GPT-OSS / DeepSeek-R1 streaming;
            # logged at INFO so a normal run doesn't look alarming.
            logger.info(
                "Synthesis stream emitted no content tokens; falling back to %d chars of reasoning_content.",
                len(joined),
            )
            yield joined
    except httpx.TransportError as exc:
        if started:
            # Marked, not wrapped: the original's class (a ReadTimeout is a stall, a ReadError a reset) still says
            # how the server failed, to error_code and to the message.
            setattr(exc, _RESPONSE_STARTED, True)
        raise
    finally:
        await response_obj.aclose()


def _parse_json_from_llm(text: str) -> dict:
    """Extract JSON from LLM response, tolerating markdown fences and preamble."""
    # Strip markdown code fences
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    # Find first { ... } block
    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start >= 0 and brace_end > brace_start:
        try:
            return json.loads(text[brace_start : brace_end + 1])
        except json.JSONDecodeError:
            pass
    return {}


# Reject "queries" that are clearly tokens spilled out of a runaway generation.
# Models like Gemma 26B without max_tokens routinely produce 5000+ tokens of
# rambling continuation; the JSON extractor then pulls fragments like
# "one Please compare different wine" or "1 Please compare different wine"
# back into the queries list. These match the leading "Please compare" of the
# user question because the model is essentially echoing it with token-prefix
# variants. We filter on minimum length and on requiring at least one
# alphabetic word ≥ 4 chars that isn't part of the user-question prefix.
_RUNAWAY_PREFIX_RE = re.compile(
    r"^(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|first|second|third|fourth|fifth|sixth)\s+",
    re.IGNORECASE,
)


def _is_plausible_query(q: object) -> bool:
    if not isinstance(q, str):
        return False
    q = q.strip()
    if len(q) < 8:
        return False
    # Drop "1 Please compare ...", "one Please compare ..." etc. that are
    # symptomatic of runaway generation parsed back into the JSON.
    if _RUNAWAY_PREFIX_RE.match(q):
        return False
    # Require at least one substantive word (≥4 alpha chars).
    words = re.findall(r"[A-Za-zÀ-ÿ]{4,}", q)
    return len(words) >= 1


# How many document titles the sweep strategy's planning prompt lists, how long each may be, and how long the
# whole list may be. A title is data from the corpus, a mail subject among them (third-party text): bounded, so
# no title, nor the list, can crowd the question out of a small context (#921).
_SWEEP_DOC_LIST_LIMIT = 50
_SWEEP_TITLE_MAX_CHARS = 120
_SWEEP_DOC_LIST_MAX_CHARS = 3000


async def _fetch_document_list(user_scope: UserScope | None = None) -> list[dict]:
    """The titles the sweep strategy's planning prompt lists: distinct, non-blank titles of active documents that
    search can find (at least one chunk), within the folder scope.

    A document is ``active``, ``deleted`` (by the user, ``api/routes/documents.py``, or its mail label gone,
    ``mail/document_lifecycle.py``) or ``removed`` (its watched file gone, ``watcher/visibility.py``). This
    read ``"ready"``, which none ever is, so the list was always empty and the sweep planned from the topic
    summary alone (#921). Only documents with a chunk: search (``hybrid_search``) filters on ``status`` alone, so a
    document that failed after chunking (entities, embedding, finalize) is still found by keyword, while one still
    ingesting before its chunks, or failed before them, is found by nothing. A title listed once: every subject-less
    message is ``(no subject)``, which sorts first and filled the list. Blank titles are left out before the cap, so
    they take no slot of it."""
    async with async_session_factory() as session:
        query = (
            select(Document.title)
            .where(
                Document.status == "active",
                select(Chunk.chunk_id).where(Chunk.doc_id == Document.doc_id).exists(),
                func.trim(Document.title) != "",
            )
            .distinct()
            .order_by(Document.title)
            .limit(_SWEEP_DOC_LIST_LIMIT)
        )
        if user_scope and user_scope.folder_ids:
            query = apply_folder_scope(query, user_scope.folder_ids)
        result = await session.execute(query)
        return [{"title": title} for title in result.scalars().all()]


_COMPARATIVE_QUESTION_RE = re.compile(
    r"\b(compare|comparison|contrast|differences?|vs\.?|versus|across\s+\w+|"
    r"different\s+\w+\s+and|how\s+do(?:es)?\s+\w+\s+differ)\b",
    re.IGNORECASE,
)


def _is_comparative_question(question: str) -> bool:
    return bool(_COMPARATIVE_QUESTION_RE.search(question))


# Sections of the collected research notes that aid debugging but are not
# evidence — dropped first when the notes overflow the synthesis budget so
# the actual findings (especially the newest gap-round notes) survive.
_DIAGNOSTIC_NOTE_PREFIXES = ("## Planned queries", "## Search coverage")


def _fit_notes_to_budget(notes: str, collected_notes: list[str], max_notes_chars: int) -> str:
    """Fit the research notes within the synthesis context budget.

    Plain head-truncation cuts the tail first — which is where the newest,
    most-targeted gap-round findings live. So when over budget, first drop
    the diagnostic sections (planned queries, search coverage); only
    head-truncate if the evidence alone still overflows.
    """
    if len(notes) <= max_notes_chars:
        return notes
    if collected_notes:
        evidence = "\n\n".join(n for n in collected_notes if not n.startswith(_DIAGNOSTIC_NOTE_PREFIXES))
        if evidence:
            notes = evidence
    if len(notes) > max_notes_chars:
        notes = notes[:max_notes_chars] + f"\n... [truncated — {len(notes)} chars total]"
    return notes


def _build_synthesis_messages(user_question: str, notes: str) -> list[dict]:
    user_content = f"## Original question\n{user_question}\n\n"
    user_content += f"## Research notes\n<notes>\n{notes}\n</notes>\n\n"
    if _is_comparative_question(user_question):
        # Steer toward tabular structure for compare-style questions. GPT-OSS
        # uses tables natively and they read 2-3× better than paragraphs for
        # multi-region/producer comparisons; nudging the other models toward
        # them when the question shape calls for it makes the cross-model
        # output more uniformly useful.
        user_content += (
            "Format guidance: this is a comparative question. Where it fits, "
            "use markdown tables with one row per region/tradition/producer/case "
            "and a Source column with the citation. Use prose for the "
            "introduction and synthesis sections, tables for the substantive "
            "comparisons.\n\n"
        )
    user_content += "Write your final report with citations."
    return [
        {"role": "system", "content": _SYNTHESIS_SYSTEM},
        {"role": "user", "content": user_content},
    ]


# ---------------------------------------------------------------------------
# Pipeline phases
# ---------------------------------------------------------------------------


def _sweep_title_block(doc_list: list[dict]) -> str:
    """The planning prompt's list of titles: one line each, whitespace collapsed (a subject's line break would
    read as another entry), each once, each cut at ``_SWEEP_TITLE_MAX_CHARS``, and whole lines only up to
    ``_SWEEP_DOC_LIST_MAX_CHARS`` in all."""
    lines: list[str] = []
    seen: set[str] = set()
    total = 0
    for doc in doc_list[:_SWEEP_DOC_LIST_LIMIT]:
        title = " ".join(str(doc.get("title") or "").split())
        if not title or title in seen:
            continue
        seen.add(title)
        if len(title) > _SWEEP_TITLE_MAX_CHARS:
            title = title[: _SWEEP_TITLE_MAX_CHARS - 1].rstrip() + "…"
        line = f"- {title}"
        if total + len(line) + 1 > _SWEEP_DOC_LIST_MAX_CHARS:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


async def _plan_queries(
    client: httpx.AsyncClient,
    url: str,
    user_question: str,
    topic_hint: str | None,
    depth_config: dict,
    doc_list: list[dict] | None,
) -> list[str]:
    """Phase 1: LLM generates diverse search queries for the research run."""
    # LLM-planned queries
    user_content = f"Research question: {user_question}"
    if topic_hint:
        user_content += f"\n\nCorpus topics:\n{topic_hint}"
    if doc_list:
        doc_text = _sweep_title_block(doc_list)
        if doc_text:
            user_content += f"\n\nDocuments in corpus:\n{doc_text}"
    # The LLM is the sole query source now (corpus seeding removed); ask it
    # for the full budget — it is a far better generator than the deleted
    # entity-concatenation, and _is_plausible_query still filters junk.
    llm_target = depth_config["max_queries"]
    user_content += f"\n\nGenerate {llm_target} search queries."

    messages = [
        {"role": "system", "content": _QUERY_PLANNING_SYSTEM},
        {"role": "user", "content": user_content},
    ]

    content = await _llm_complete(
        client,
        url,
        messages,
        max_tokens=_MAX_TOKENS_PLANNING,
        phase="planning",
        json_mode=True,
    )
    parsed = _parse_json_from_llm(content)
    llm_queries = [q for q in parsed.get("queries", []) if _is_plausible_query(q)]

    if not llm_queries:
        logger.warning("Planning produced no plausible queries; falling back to question keywords")
        llm_queries = [user_question]
        words = user_question.split()
        if len(words) > 3:
            llm_queries.append(" ".join(words[: len(words) // 2]))
            llm_queries.append(" ".join(words[len(words) // 2 :]))

    # Dedupe (case-insensitive), preserving order.
    seen_lower: set[str] = set()
    merged: list[str] = []
    for q in llm_queries:
        q = q.strip()
        if q and q.lower() not in seen_lower:
            seen_lower.add(q.lower())
            merged.append(q)

    return merged[: depth_config["max_queries"]]


def _doc_family_key(title: str) -> str:
    """Group near-duplicate document drafts by leading-letter prefix.

    Strips digits, whitespace, punctuation, and version suffixes, then takes
    the first 6 letters. Examples (all return the same key):
    - "painaulevain4", "painaulevain5WY", "painaulevainrecipeAoE1"  → "painau"
    - "Yarra Valley 8WY", "Yarra-4-30", "YarraValley2KKedits"        → "yarrav"
    - "Christoffel-1", "christoffel-6-11", "Christoffel 9"           → "christ"
    """
    letters_only = "".join(c.lower() for c in title if c.isalpha())
    return letters_only[:6]


def _content_hash(snippet: str) -> str:
    """Hash the normalized leading content of a snippet, for near-duplicate
    detection. Lowercases, drops all non-alphanumerics (so whitespace and
    punctuation differences don't matter), takes the first 300 normalized
    chars. Sufficiently fuzzy to catch drafts of the same article that have
    minor copy edits, sharp enough not to false-collide unrelated text."""
    norm = re.sub(r"[^a-z0-9]+", "", snippet.lower())[:300]
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _dedup_near_duplicate_chunks(
    sorted_chunks: list[tuple[str, dict]],
) -> tuple[list[tuple[str, dict]], dict[str, list[str]]]:
    """Drop chunks that are near-duplicates of an already-selected chunk.

    Two chunks are near-duplicates when they share BOTH a doc-family-key
    (drafts of the same article) AND a content hash (same opening text).
    Input must be score-descending so the highest-scored chunk per group is
    the one kept.

    Returns (deduped_list, dups_by_kept_cid) where dups_by_kept_cid maps the
    kept chunk_id to the list of dropped doc titles that were merged into it.
    """
    seen: dict[tuple[str, str], str] = {}  # (family, content_hash) → kept cid
    dups_by_kept: dict[str, list[str]] = {}
    deduped: list[tuple[str, dict]] = []

    for cid, info in sorted_chunks:
        family = _doc_family_key(info.get("doc_title", ""))
        snippet = info.get("snippet", "")
        # If snippet is empty (unusual, but possible), don't risk false-collisions.
        if not snippet or not family:
            deduped.append((cid, info))
            continue
        chash = _content_hash(snippet)
        key = (family, chash)
        if key in seen:
            kept_cid = seen[key]
            dup_title = info.get("doc_title", "?")
            dups_by_kept.setdefault(kept_cid, []).append(dup_title)
            continue
        seen[key] = cid
        deduped.append((cid, info))

    return deduped, dups_by_kept


def _ingest_hits(coverage: dict[str, dict], hits: list[dict], query_text: str) -> None:
    """Merge search hits into the coverage dict, deduping by chunk_id."""
    for hit in hits:
        cid = hit.get("chunk_id", "")
        if not cid:
            continue
        if cid in coverage:
            coverage[cid]["score"] = max(coverage[cid]["score"], hit.get("score", 0))
            coverage[cid]["queries"].add(query_text)
        else:
            coverage[cid] = {
                "doc_id": hit.get("doc_id", ""),
                "doc_title": hit.get("doc_title", ""),
                "page": hit.get("pages"),
                "score": hit.get("score", 0),
                "snippet": hit.get("text", hit.get("snippet", ""))[:500],
                "section": hit.get("section", ""),
                "queries": {query_text},
            }


def _keyword_only_note(keyword_only_queries: list[str], total_queries: int) -> str:
    """A line for the coverage notes when some searches ran keyword-only, else "".

    In #685 a failing embedder turned every research search lexical-only and the
    run reported "0 unique passages" on a topic the corpus covered; three models
    then told the user the documents did not discuss it. The synthesis reads
    these notes, so it is told the coverage is incomplete, not just thin.
    """
    if not keyword_only_queries:
        return ""
    count = len(set(keyword_only_queries))
    return (
        f"Warning: semantic search was unavailable for {count} of {total_queries} searches, which ran as "
        f"keyword matches only. {SEMANTIC_UNAVAILABLE_NOTICE}\n"
    )


def _partial_coverage_note(partial_queries: list[str], total_queries: int) -> str:
    """A line for the coverage notes when some searches reported partial vector coverage, else "".

    "partial" is about the documents a search covers, not the passages it
    found: the vector leg ran, but under 90% of those documents (the corpus, or
    the filtered documents) is embedded yet, so part of them can be found only
    by an exact word. What is missing may be there under other wording.
    """
    if not partial_queries:
        return ""
    count = len(set(partial_queries))
    return (
        f"Note: for {count} of {total_queries} searches, some documents aren't searchable by meaning yet "
        "(part of the documents those searches cover is not embedded), so they could be found only by keyword. "
        "Passages that use different wording may be missing from this coverage.\n"
    )


def _collect_semantic_status(
    result: dict,
    query_text: str,
    keyword_only_queries: list[str] | None,
    partial_coverage_queries: list[str] | None,
) -> None:
    """File one search result (a batch query's or a pagination page's) under its semantic_status."""
    status = result.get("semantic_status")
    if keyword_only_queries is not None and status == "unavailable":
        keyword_only_queries.append(query_text)
    if partial_coverage_queries is not None and status == "partial":
        partial_coverage_queries.append(query_text)


async def _search_fan_out_steps(
    queries: list[str],
    user_id: uuid.UUID | None,
    k_per_query: int,
    *,
    paginate: bool = False,
    user_scope: UserScope | None = None,
    keyword_only_queries: list[str] | None = None,
    partial_coverage_queries: list[str] | None = None,
) -> AsyncGenerator[tuple, None]:
    """Phase 2: run all queries, dedupe by chunk_id, and say so after every search.

    ``keyword_only_queries``, when given, collects each query whose search ran
    without its vector leg (``semantic_status`` "unavailable", #685), so the
    caller can tell the model its coverage is keyword-only;
    ``partial_coverage_queries`` likewise collects each "partial" one.

    Yields ``("progress", searches_done, searches_planned)`` after each batch_search call (up to five
    queries, run one after another) and each pagination page, then ``("coverage", coverage)`` once, last.
    ``searches_planned`` starts at the most this fan-out could run (the batches, plus two pages for each of
    up to ten paginated queries) and only comes down, as queries turn out not to paginate or a page ends a
    query early: done over planned never goes backwards, so a consumer may draw it.

    The caller heartbeats and emits SSE on every progress step. At standard depth this phase is up to 35
    searches with a reranker call in each; measured at 3-4 s a search when the machine is well, and 8 to
    30 s when the GPU is paging (#698). Reported once per phase, the reaper's five-minute heartbeat and the
    harness's silence watchdog both killed research that was still working (#700).

    coverage is {chunk_id: {doc_id, doc_title, page, score, snippet, section, queries}}.
    When paginate=True, follows has_more on high-scoring queries for up to 2 extra pages.
    """
    coverage: dict[str, dict] = {}
    queries_with_more: list[tuple[str, int]] = []  # (query, next_offset)
    searches_done = 0
    pagination_budget = 2 * min(10, len(queries)) if paginate else 0
    searches_planned = -(-len(queries) // 5) + pagination_budget

    # Batch queries 5 at a time via kb_batch_search
    for i in range(0, len(queries), 5):
        batch = queries[i : i + 5]
        try:
            result_json = await execute_tool(
                "batch_search",
                {"queries": batch, "k": k_per_query},
                user_id,
                mode="research",
                user_scope=user_scope,
            )
            result = json.loads(result_json)

            for query_result in result.get("results", []):
                query_text = query_result.get("query", "")
                _ingest_hits(coverage, query_result.get("hits", []), query_text)
                _collect_semantic_status(query_result, query_text, keyword_only_queries, partial_coverage_queries)
                if paginate and query_result.get("has_more") and query_result.get("total_candidates", 0) > k_per_query:
                    queries_with_more.append((query_text, k_per_query))
        except Exception:
            logger.exception("batch_search failed for queries: %s", batch)
        searches_done += 1
        yield ("progress", searches_done, searches_planned)

    # Pagination pass: follow has_more for queries that had many candidates
    paginated = queries_with_more[:10]  # cap pagination effort; empty unless paginate
    if pagination_budget > 2 * len(paginated):
        # Fewer pages than budgeted. Say so now: with no pages to report on, the ratio would otherwise end the
        # phase at its pre-correction figure.
        searches_planned -= pagination_budget - 2 * len(paginated)
        yield ("progress", searches_done, searches_planned)
    if paginated:
        for query_text, offset in paginated:
            pages_left = 2
            for _page in range(2):  # up to 2 extra pages
                pages_left -= 1
                try:
                    page_json = await execute_tool(
                        "search_documents",
                        {"query": query_text, "k": k_per_query, "offset": offset},
                        user_id,
                        mode="research",
                        user_scope=user_scope,
                    )
                    page_result = json.loads(page_json)
                    hits = page_result.get("hits", [])
                    _ingest_hits(coverage, hits, query_text)
                    _collect_semantic_status(page_result, query_text, keyword_only_queries, partial_coverage_queries)
                    offset += len(hits)
                    has_more = bool(page_result.get("has_more"))
                except Exception:
                    logger.debug("Pagination failed for query: %s offset=%d", log_safe(query_text), offset)
                    has_more = False
                searches_done += 1
                if not has_more:
                    searches_planned -= pages_left
                yield ("progress", searches_done, searches_planned)
                if not has_more:
                    break

    # Convert sets to lists for JSON serialization
    for entry in coverage.values():
        entry["queries"] = list(entry["queries"])

    yield ("coverage", coverage)


def _searching_progress(
    step: int,
    searches_done: int,
    searches_planned: int,
    start_time: datetime,
    strategy: str | None,
    gap_round: int | None = None,
) -> str:
    """The SSE progress event for one step of a search fan-out. The gap round's events carry its ``round``, as
    the ``gap_analysis`` event before them does, so the UI's round counter does not read the step number."""
    event: dict = {
        "type": "progress",
        "step": step,
        "phase": "searching",
        "elapsed_seconds": int((datetime.now(UTC) - start_time).total_seconds()),
        "strategy": strategy,
        "searches_done": searches_done,
        "searches_planned": searches_planned,
    }
    if gap_round is not None:
        event["round"] = gap_round
    return _sse(event)


def _waiting_progress(
    step: int,
    phase: str,
    call: str,
    call_started: datetime,
    start_time: datetime,
    strategy: str | None,
    gap_round: int | None = None,
) -> str:
    """The SSE progress event the stream emits while an LLM call is in flight. ``llm_call`` names the call and
    ``llm_call_seconds`` how long the phase has been waiting on the model (across a retry of the call, as
    note extraction's forceful second attempt), so a client can show that the model is working."""
    now = datetime.now(UTC)
    event: dict = {
        "type": "progress",
        "step": step,
        "phase": phase,
        "elapsed_seconds": int((now - start_time).total_seconds()),
        "strategy": strategy,
        "llm_call": call,
        "llm_call_seconds": int((now - call_started).total_seconds()),
    }
    if gap_round is not None:
        event["round"] = gap_round
    return _sse(event)


async def _keepalive_tick(
    state: ResearchState,
    session: AsyncSession,
    step: int,
    phase: str,
    call: str,
    call_started: datetime,
    start_time: datetime,
    strategy: str | None,
    gap_round: int | None = None,
) -> str:
    """One keepalive of the stream while an LLM call runs: refresh the heartbeat the reaper reads, commit it,
    and return the progress event to send. One body for every call site, so one test guards them all; five
    copies of it had three that no test guarded."""
    state.heartbeat_at = datetime.now(UTC)
    await session.commit()
    return _waiting_progress(step, phase, call, call_started, start_time, strategy, gap_round=gap_round)


async def _with_keepalive(
    source: Awaitable | AsyncIterator,
    *,
    interval: float | None = None,
) -> AsyncGenerator[tuple[str, object], None]:
    """Drive ``source`` and yield ``("keepalive", None)`` for every ``interval`` seconds it produces nothing.

    An awaitable produces one ``("item", result)``; an async iterator produces ``("item", value)`` per value.
    An exception in the source is raised here, after the items before it, so the caller's handlers see it
    unchanged. Closing this generator early cancels the source, which closes its HTTP request; callers wrap
    it in ``aclosing`` so a consumer that stops (a disconnected SSE client) closes it at once rather than
    when the garbage collector finalizes it.

    The source runs in its own task because the research stream is itself an async generator: it can only
    send an SSE event or refresh the heartbeat between its own ``yield``s, and a plain ``await`` of a
    five-minute LLM call has none (#720).
    """
    if interval is None:
        interval = _LLM_KEEPALIVE_INTERVAL
    queue: asyncio.Queue[tuple[str, object]] = asyncio.Queue()

    async def pump() -> None:
        try:
            if isinstance(source, AsyncIterator):
                async for item in source:
                    await queue.put(("item", item))
            else:
                await queue.put(("item", await source))
        finally:
            # Wakes the consumer however the pump ended; the consumer reads the outcome from the task. If
            # the pump could end without this, the consumer would tick keepalives forever for a call that
            # is dead, which is the very failure this helper exists to prevent.
            queue.put_nowait(("end", None))

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                kind, value = await asyncio.wait_for(queue.get(), interval)
            except TimeoutError:
                yield ("keepalive", None)
                continue
            if kind == "end":
                if not task.done():
                    await asyncio.wait({task})
                exc = task.exception()
                if exc is not None:
                    raise exc
                return
            yield kind, value
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _read_evidence(
    coverage: dict[str, dict],
    user_id: uuid.UUID | None,
    max_passages: int,
    context_budget_chars: int,
    *,
    user_scope: UserScope | None = None,
) -> tuple[str, list[dict]]:
    """Phase 3: Read full passages for top-scoring chunks.

    Returns (passages_text, evidence_docs) where passages_text is the
    formatted passage text for note extraction (bounded by context budget)
    and evidence_docs is the list of distinct docs whose passages were
    read into passages_text (used to populate result.citations — Fix 3).
    """
    # Sort by score descending, pick diverse docs
    sorted_chunks_all = sorted(coverage.items(), key=lambda x: x[1]["score"], reverse=True)

    # Drop near-duplicate drafts (same doc-family + same opening content) so
    # we don't burn note-extraction budget summarizing the same fact from
    # `painaulevain4` and `painaulevain5WY` and `painaulevainrecipeAoE1`. The
    # kept representative carries an `also_in` list for citation transparency.
    sorted_chunks, dups_by_kept = _dedup_near_duplicate_chunks(sorted_chunks_all)
    if dups_by_kept:
        total_dropped = sum(len(v) for v in dups_by_kept.values())
        sample = next(iter(dups_by_kept.values()))[:3]
        logger.info(
            "Dropped %d near-duplicate draft passages (sample: %s)",
            total_dropped,
            sample,
        )

    # Prioritize: take top chunk per doc first, then fill
    seen_docs: set[str] = set()
    selected: list[str] = []
    remaining: list[str] = []

    for cid, info in sorted_chunks:
        if info["doc_id"] not in seen_docs:
            selected.append(cid)
            seen_docs.add(info["doc_id"])
        else:
            remaining.append(cid)

    selected.extend(remaining)
    selected = selected[:max_passages]

    if not selected:
        return "", []

    # Read in batches of 20
    passages_text = ""
    total_chars = 0
    evidence_docs: list[dict] = []
    seen_evidence_docs: set[str] = set()

    for i in range(0, len(selected), 20):
        batch_ids = selected[i : i + 20]
        try:
            result_json = await execute_tool(
                "read_passages",
                {"chunk_ids": batch_ids, "include_context": False},
                user_id,
                mode="research",
                user_scope=user_scope,
            )
            result = json.loads(result_json)

            for passage in result.get("passages", []):
                text = passage.get("text", "")
                doc_title = passage.get("doc_title", "Unknown")
                pages = passage.get("pages", "?")
                section = passage.get("section", "")
                cid = passage.get("chunk_id")

                entry = f"\n---\n**[{doc_title}, page {pages}]**"
                if section:
                    entry += f" — {section}"
                # Note other drafts that were merged into this representative
                # so the model knows the finding is corroborated across drafts
                # (and so a fact-checker can trace the dropped duplicates).
                also_in = dups_by_kept.get(cid, []) if cid else []
                if also_in:
                    truncated = also_in[:3]
                    extra = f"; also in: {', '.join(truncated)}" + (
                        f" (+{len(also_in) - 3} more)" if len(also_in) > 3 else ""
                    )
                    entry += extra
                entry += f"\n{text}\n"

                if total_chars + len(entry) > context_budget_chars:
                    break
                passages_text += entry
                total_chars += len(entry)
                # Record the doc behind this passage — the "informed the
                # answer" set used to populate result.citations (Fix 3).
                info = coverage.get(cid) if cid else None
                if info and info.get("doc_id") and info["doc_id"] not in seen_evidence_docs:
                    seen_evidence_docs.add(info["doc_id"])
                    evidence_docs.append(
                        {"doc_id": info["doc_id"], "doc_title": info.get("doc_title", ""), "page": passage.get("pages")}
                    )

        except Exception:
            logger.exception("read_passages failed for batch starting at %d", i)

        if total_chars >= context_budget_chars:
            break

    return passages_text, evidence_docs


# The exact sentinel _NOTE_EXTRACTION_SYSTEM tells the model to return when a
# passage set is off-topic. Distinct from _extract_notes's genuinely-empty
# return ("No relevant passages were found in the corpus.").
_NO_FINDINGS_SENTINEL_PREFIX = "no relevant findings"


def _is_no_findings_sentinel(notes_text: str) -> bool:
    """True if note extraction bailed with the 'no relevant findings'
    sentinel. Tolerant of case, surrounding whitespace, and a leading
    markdown bullet ('- ', '* ', '#') a weak model may prepend.

    The genuinely-empty return ("No relevant passages were found in the
    corpus.") deliberately does NOT match — 'passages' != 'findings'."""
    return notes_text.strip().lstrip("-*•# ").lower().startswith(_NO_FINDINGS_SENTINEL_PREFIX)


async def _extract_notes(
    client: httpx.AsyncClient,
    url: str,
    user_question: str,
    passages_text: str,
    *,
    forceful: bool = False,
) -> str:
    """Phase 4: LLM extracts cited notes from retrieved passages."""
    if not passages_text.strip():
        return "No relevant passages were found in the corpus."

    # Hard-cap the prompt to keep prefill bounded. The caller may have already
    # respected `passage_budget_chars`, but on small-context models that budget
    # can still be larger than what fits within a reasonable prefill time.
    if len(passages_text) > _NOTE_PROMPT_CHAR_CAP:
        truncated = passages_text[:_NOTE_PROMPT_CHAR_CAP]
        # Cut at the last passage boundary ("\n---\n") so we don't end mid-passage
        last_boundary = truncated.rfind("\n---\n")
        if last_boundary > _NOTE_PROMPT_CHAR_CAP // 2:
            truncated = truncated[:last_boundary]
        logger.info(
            "Capping note-extraction prompt: %d → %d chars",
            len(passages_text),
            len(truncated),
        )
        passages_text = truncated

    messages = [
        {"role": "system", "content": _NOTE_EXTRACTION_SYSTEM_FORCEFUL if forceful else _NOTE_EXTRACTION_SYSTEM},
        {
            "role": "user",
            "content": (
                f"## Research question\n{user_question}\n\n"
                f"## Retrieved passages\n{passages_text}\n\n"
                "Extract research notes with citations for each relevant finding."
            ),
        },
    ]

    return await _llm_complete(
        client,
        url,
        messages,
        timeout=_slow_call_timeout(),
        max_tokens=_MAX_TOKENS_NOTES,
        phase="notes",
    )


async def _extract_notes_with_retry(
    client: httpx.AsyncClient,
    url: str,
    user_question: str,
    passages_text: str,
    coverage: dict[str, dict],
    *,
    deadline: datetime | None = None,
) -> str:
    """Extract notes, but don't let a weak model's 'no relevant findings'
    verdict be terminal when retrieval clearly succeeded.

    If extraction returns the sentinel AND the top coverage score clears
    _RETRIEVAL_RELEVANCE_FLOOR, retry once with the forceful prompt; if the
    retry also bails, fall back to handing the raw passages to synthesis.
    Below the floor the sentinel is trusted — the corpus genuinely lacks
    the information.

    ``deadline`` is the moment the synthesis reserve begins. Each attempt may
    run for _SLOW_LLM_TIMEOUT, so the second is skipped (raw passages go to
    synthesis) once the deadline has passed; two back-to-back attempts with no
    check between them could otherwise take a 10-minute run past 35 minutes.
    """
    notes_text = await _extract_notes(client, url, user_question, passages_text)
    if not _is_no_findings_sentinel(notes_text):
        return notes_text

    top_score = max((c.get("score", 0) for c in coverage.values()), default=0)
    if top_score < _RETRIEVAL_RELEVANCE_FLOOR:
        logger.info("Note extraction returned no-findings; top score %.2f below floor — trusting it", top_score)
        return notes_text

    if deadline is not None and datetime.now(UTC) >= deadline:
        logger.warning(
            "Note extraction bailed despite top score %.2f, but the synthesis reserve has begun — "
            "passing raw passages to synthesis instead of retrying",
            top_score,
        )
        return f"## Raw passages\n{passages_text[:_NOTE_PROMPT_CHAR_CAP]}"

    logger.info("Note extraction bailed despite top score %.2f — retrying forcefully", top_score)
    notes_text = await _extract_notes(client, url, user_question, passages_text, forceful=True)
    if not _is_no_findings_sentinel(notes_text):
        return notes_text

    logger.warning("Forceful note extraction also bailed — passing raw passages to synthesis")
    return f"## Raw passages\n{passages_text[:_NOTE_PROMPT_CHAR_CAP]}"


async def _check_gaps(
    client: httpx.AsyncClient,
    url: str,
    user_question: str,
    notes: str,
    coverage_summary: str,
) -> list[str]:
    """Phase 5: LLM checks for gaps and suggests additional queries."""
    messages = [
        {"role": "system", "content": _GAP_ANALYSIS_SYSTEM},
        {
            "role": "user",
            "content": (
                f"## Research question\n{user_question}\n\n"
                f"## Coverage\n{coverage_summary}\n\n"
                f"## Notes so far\n{notes[:5000]}\n\n"
                "Are there obvious gaps? Return JSON."
            ),
        },
    ]

    content = await _llm_complete(
        client,
        url,
        messages,
        timeout=_slow_call_timeout(),
        max_tokens=_MAX_TOKENS_GAP,
        phase="gap_analysis",
        json_mode=True,
    )
    parsed = _parse_json_from_llm(content)
    gaps = [g for g in parsed.get("gaps", []) if _is_plausible_query(g)]
    return gaps[:5]


# ---------------------------------------------------------------------------
# Verifier loop — re-judges cited sources against the synthesized report.
# Stage 1: emit per-citation verdicts via SSE. Stage 2 (not in this file
# yet) will gate a revision pass on the verdicts. Spec:
# docs/superpowers/specs/2026-06-01-verifier-loop-design.md
# ---------------------------------------------------------------------------

_VERIFIER_TIMEOUT = 120.0
_VERIFIER_MAX_TOKENS = 200
_VERIFIER_REPORT_WINDOW = 400
_VERIFIER_SOURCE_WINDOW = 600
_VALID_VERDICTS = ("supported", "partial", "unsupported")


def _excerpt_around(text: str, needle: str, *, context_chars: int) -> str:
    """Return a window of `text` around the first occurrence of `needle`,
    or empty string if not found.

    Used by the verifier to locate the portion of a report or notes block
    that mentions a specific document title. The window is bounded so the
    verifier prompt stays cheap regardless of report length.
    """
    if not needle or not text:
        return ""
    idx = text.find(needle)
    if idx < 0:
        return ""
    start = max(0, idx - context_chars)
    end = min(len(text), idx + len(needle) + context_chars)
    return text[start:end]


async def _verify_citations(
    *,
    client: httpx.AsyncClient,
    llm_url: str,
    report_content: str,
    research_citations: list[dict],
    notes: str,
) -> AsyncGenerator[dict, None]:
    """Verify each cited source against the synthesized report.

    Yields one verdict dict per citation:

        {"doc_id", "doc_title", "page", "verdict", "reason", "index", "total"}

    Sequential per the spec (parallelization deferred to stage 2). Fails open
    on unparseable output or LLM error — a malformed verdict is logged and
    treated as 'supported' so a brittle verifier can't drop a real report.
    """
    total = len(research_citations)
    for i, cite in enumerate(research_citations):
        doc_title = (cite.get("doc_title") or "").strip()
        page = cite.get("page")
        doc_id = cite.get("doc_id") or ""

        report_excerpt = _excerpt_around(report_content, doc_title, context_chars=_VERIFIER_REPORT_WINDOW)
        source_excerpt = _excerpt_around(notes, doc_title, context_chars=_VERIFIER_SOURCE_WINDOW)

        if not report_excerpt:
            # Report doesn't mention this doc's title — the citation was
            # tracked as an evidence doc but the synthesizer chose not to
            # reference it. No claim to verify.
            yield {
                "doc_id": doc_id,
                "doc_title": doc_title,
                "page": page,
                "verdict": "skipped",
                "reason": "Source was retrieved but not referenced in the report",
                "index": i,
                "total": total,
            }
            continue

        if not source_excerpt:
            # Notes didn't capture this doc — likely a chunking quirk where
            # the cited title differs from how it appears in retrieved notes.
            # Can't verify without source text.
            yield {
                "doc_id": doc_id,
                "doc_title": doc_title,
                "page": page,
                "verdict": "skipped",
                "reason": "Source evidence text not located in the research notes",
                "index": i,
                "total": total,
            }
            continue

        user_content = render_verifier_user(
            report_excerpt=report_excerpt,
            doc_title=doc_title,
            page=page,
            source_excerpt=source_excerpt,
        )
        messages = [
            {"role": "system", "content": VERIFIER_SYSTEM},
            {"role": "user", "content": user_content},
        ]

        verdict = "supported"
        reason = ""
        try:
            raw = await _llm_complete(
                client,
                llm_url,
                messages,
                timeout=_VERIFIER_TIMEOUT,
                max_tokens=_VERIFIER_MAX_TOKENS,
                phase="verifier",
                json_mode=True,
            )
            parsed = _parse_json_from_llm(raw)
            if not parsed:
                # _parse_json_from_llm returns {} on unparseable input rather
                # than raising; treat that as a verifier-call failure so the
                # fail-open path lights up.
                raise ValueError("Empty JSON object from verifier")
            raw_verdict = parsed.get("verdict")
            if raw_verdict in _VALID_VERDICTS:
                verdict = raw_verdict
            reason = str(parsed.get("reason") or "").strip()[:300]
        except (httpx.HTTPError, json.JSONDecodeError, ValueError, KeyError) as exc:
            logger.warning("Verifier failed for citation %d (%s): %r", i, doc_title, exc)
            reason = f"Verifier call failed: {type(exc).__name__}"

        yield {
            "doc_id": doc_id,
            "doc_title": doc_title,
            "page": page,
            "verdict": verdict,
            "reason": reason,
            "index": i,
            "total": total,
        }


# Revision-pass tuning. Output budget mirrors synthesis so a long revised
# report doesn't get truncated mid-conclusion; the revision is rarely
# longer than the draft but the cap stays roomy.
_REVISION_TIMEOUT = 600.0
_REVISION_MAX_TOKENS = 4096
# Verdict values that warrant a revision pass. 'supported' stays out (no
# problem to fix) and 'skipped' stays out (the verifier couldn't judge).
_VERDICTS_NEEDING_REVISION = ("partial", "unsupported")


async def _revise_with_feedback(
    *,
    client: httpx.AsyncClient,
    llm_url: str,
    user_question: str,
    draft_report: str,
    notes: str,
    verdicts: list[dict],
) -> AsyncGenerator[str, None]:
    """Run the revision pass, streaming tokens.

    Filters `verdicts` to the partial/unsupported subset and asks the model
    to revise the draft based on that feedback. Yields the revised report
    one token at a time so the caller can stream them through SSE rather
    than buffering a multi-KB body into a single event. Single LLM call
    per the spec — caller does NOT loop on the result.

    The caller should gate on `_needs_revision(verdicts)` to skip when
    there is no feedback to act on.
    """
    feedback = [v for v in verdicts if v.get("verdict") in _VERDICTS_NEEDING_REVISION]
    user_content = render_revision_user(
        user_question=user_question,
        draft_report=draft_report,
        notes=notes,
        feedback_items=feedback,
    )
    messages = [
        {"role": "system", "content": REVISION_SYSTEM},
        {"role": "user", "content": user_content},
    ]
    async for token in _stream_llm_tokens(
        client,
        llm_url,
        messages,
        timeout=_REVISION_TIMEOUT,
        max_tokens=_REVISION_MAX_TOKENS,
    ):
        yield token


def _needs_revision(verdicts: list[dict]) -> bool:
    """True iff any verdict warrants a revision pass."""
    return any(v.get("verdict") in _VERDICTS_NEEDING_REVISION for v in verdicts)


# ---------------------------------------------------------------------------
# Main research engine
# ---------------------------------------------------------------------------


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


async def _first_user_question(session: AsyncSession, conversation_id: uuid.UUID) -> str | None:
    """The conversation's first user message, in insertion order: ``created_at`` is the transaction's start, so rows
    one transaction writes tie on it and ``seq`` breaks the tie (#809)."""
    result = await session.execute(
        select(ChatMessage.content)
        .where(ChatMessage.conversation_id == conversation_id, ChatMessage.role == "user")
        .order_by(ChatMessage.created_at, ChatMessage.seq)
        .limit(1)
    )
    return result.scalar_one_or_none()


def _synthesis_error(message: str) -> str:
    """`state.error` for a synthesis that could not reach the model: the phase prefix the schema documents
    (`ResearchStateResponse.error`), then the text the stream showed, so a reload says the same thing."""
    prefix = "Synthesis failed: "
    return message if message.startswith(prefix) else prefix + message


async def research_stream(
    conversation_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    resume: bool = False,
    depth: str = "standard",
) -> AsyncGenerator[str, None]:
    """Stream research progress as SSE events.

    Pipeline: plan queries → fan-out search → read passages → extract notes
    → (optional gap round) → synthesis.

    Each LLM call is bounded and context-managed. Search/read steps are
    pure Python with no LLM involvement.
    """
    # Pick up runtime-mutable settings (active model, verifier flag) from
    # config.json before the pipeline starts. Without this, a setting flipped
    # via the menubar Preferences (or the API) after process start would be
    # invisible to research_stream — see chat.py for the same call pattern.
    refresh_llm_settings()
    settings = get_settings()
    active_model_id = settings.llm_model_id or None
    llm_url = f"{settings.llama_server_url}/v1/chat/completions"
    depth_config = _DEPTH_CONFIG.get(depth, _DEPTH_CONFIG["standard"])

    async with async_session_factory() as session:
        # Load research state
        state = await session.get(ResearchState, conversation_id)
        if state is None:
            yield _sse({"type": "error", "message": "Research state not found"})
            return

        conv = await session.get(Conversation, conversation_id)
        if conv is None:
            yield _sse({"type": "error", "message": "Conversation not found"})
            return

        user_question = await _first_user_question(session, conversation_id)
        if not user_question:
            yield _sse({"type": "error", "message": "No user question found"})
            return

        user_scope = build_user_scope(state.scope)

        strategy = state.strategy
        resume_from_synthesis = resume and state.notes and len(state.notes) > 200

        state.status = "running"
        state.heartbeat_at = datetime.now(UTC)
        await session.commit()

        start_time = datetime.now(UTC)
        step_count = 0
        collected_notes: list[str] = []
        research_citations: list[dict] = []

        try:
            if resume_from_synthesis:
                # Preserve citations the interrupted run already persisted.
                research_citations = list(state.citations or [])
                logger.info(
                    "Resuming research %s from synthesis (notes len=%d)",
                    conversation_id,
                    len(state.notes or ""),
                )
            else:
                # Compute context budget for passage reading
                context_tokens = _get_context_budget()
                # Reserve 40% of context for passages in note extraction
                # (rest: system prompt, question, response)
                passage_budget_chars = int(context_tokens * 0.4 * _CHARS_PER_TOKEN)
                passage_budget_chars = min(passage_budget_chars, 80_000)

                async with httpx.AsyncClient(timeout=httpx.Timeout(_LLM_TIMEOUT)) as client:
                    # -------------------------------------------------------
                    # Phase 1: Query planning
                    # -------------------------------------------------------
                    yield _sse(
                        {"type": "progress", "step": 1, "phase": "planning", "elapsed_seconds": 0, "strategy": strategy}
                    )
                    yield _sse({"type": "notes", "content": "Planning search queries..."})

                    from harbor_clerk.topics import get_topic_summary

                    topic_hint = await get_topic_summary()
                    doc_list = await _fetch_document_list(user_scope=user_scope) if strategy == "sweep" else None

                    try:
                        call_started = datetime.now(UTC)
                        async with aclosing(
                            _with_keepalive(
                                _plan_queries(client, llm_url, user_question, topic_hint, depth_config, doc_list)
                            )
                        ) as steps:
                            async for kind, value in steps:
                                if kind == "keepalive":
                                    yield await _keepalive_tick(
                                        state, session, 1, "planning", "planning", call_started, start_time, strategy
                                    )
                                    continue
                                queries = value
                    except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                        logger.error("LLM error during query planning: %s", exc)
                        # Fallback: use question and keyword splits when the LLM is unreachable.
                        queries = [user_question]
                        words = user_question.split()
                        if len(words) > 3:
                            queries.append(" ".join(words[: len(words) // 2]))
                            queries.append(" ".join(words[len(words) // 2 :]))

                    step_count = 1
                    state.current_round = step_count
                    state.heartbeat_at = datetime.now(UTC)
                    await session.commit()

                    query_list_text = "\n".join(f"  {i + 1}. {q}" for i, q in enumerate(queries))
                    collected_notes.append(f"## Planned queries\n{query_list_text}")
                    yield _sse({"type": "notes", "content": f"Planned {len(queries)} queries:\n{query_list_text}"})

                    # -------------------------------------------------------
                    # Phase 2: Deterministic search fan-out
                    # -------------------------------------------------------
                    elapsed = int((datetime.now(UTC) - start_time).total_seconds())
                    yield _sse(
                        {
                            "type": "progress",
                            "step": 2,
                            "phase": "searching",
                            "elapsed_seconds": elapsed,
                            "strategy": strategy,
                        }
                    )
                    yield _sse({"type": "notes", "content": "Searching corpus..."})

                    # Emit tool_call events for frontend display
                    for i in range(0, len(queries), 5):
                        batch = queries[i : i + 5]
                        yield _sse(
                            {
                                "type": "tool_call",
                                "name": "batch_search",
                                "arguments": {"queries": batch, "k": depth_config["k_per_query"]},
                            }
                        )

                    # A heartbeat and a progress event per search, not per phase (#700): the reaper marks a
                    # task stale at five minutes of silence, and this phase has run longer than that while working.
                    coverage: dict[str, dict] = {}
                    keyword_only_queries: list[str] = []
                    partial_coverage_queries: list[str] = []
                    async for fan_out_step in _search_fan_out_steps(
                        queries,
                        user_id,
                        depth_config["k_per_query"],
                        paginate=depth_config.get("paginate", False),
                        user_scope=user_scope,
                        keyword_only_queries=keyword_only_queries,
                        partial_coverage_queries=partial_coverage_queries,
                    ):
                        if fan_out_step[0] == "coverage":
                            coverage = fan_out_step[1]
                            continue
                        state.heartbeat_at = datetime.now(UTC)
                        await session.commit()
                        yield _searching_progress(2, fan_out_step[1], fan_out_step[2], start_time, strategy)

                    # Build coverage summary
                    unique_docs = {}
                    for info in coverage.values():
                        did = info["doc_id"]
                        if did not in unique_docs:
                            unique_docs[did] = {"title": info["doc_title"], "chunks": 0, "best_score": 0}
                        unique_docs[did]["chunks"] += 1
                        unique_docs[did]["best_score"] = max(unique_docs[did]["best_score"], info["score"])

                    coverage_summary = f"Found {len(coverage)} unique passages across {len(unique_docs)} documents.\n"
                    for _did, dinfo in sorted(unique_docs.items(), key=lambda x: x[1]["best_score"], reverse=True):
                        coverage_summary += (
                            f"- {dinfo['title']}: {dinfo['chunks']} passages (best score: {dinfo['best_score']:.2f})\n"
                        )
                    coverage_summary += _keyword_only_note(keyword_only_queries, len(queries))
                    coverage_summary += _partial_coverage_note(partial_coverage_queries, len(queries))

                    collected_notes.append(f"## Search coverage\n{coverage_summary}")
                    yield _sse(
                        {
                            "type": "tool_result",
                            "name": "batch_search",
                            "summary": f"Found {len(coverage)} passages in {len(unique_docs)} documents",
                            "raw_result": coverage_summary,
                        }
                    )
                    yield _sse({"type": "notes", "content": coverage_summary})

                    step_count = 2
                    state.current_round = step_count
                    state.heartbeat_at = datetime.now(UTC)
                    await session.commit()

                    # -------------------------------------------------------
                    # Phase 3: Read evidence
                    # -------------------------------------------------------
                    elapsed = int((datetime.now(UTC) - start_time).total_seconds())
                    yield _sse(
                        {
                            "type": "progress",
                            "step": 3,
                            "phase": "reading",
                            "elapsed_seconds": elapsed,
                            "strategy": strategy,
                        }
                    )
                    yield _sse({"type": "notes", "content": "Reading top passages..."})

                    chunk_ids_to_read = sorted(
                        coverage.keys(),
                        key=lambda cid: coverage[cid]["score"],
                        reverse=True,
                    )[: depth_config["max_passages"]]

                    yield _sse(
                        {
                            "type": "tool_call",
                            "name": "read_passages",
                            "arguments": {"chunk_ids": chunk_ids_to_read[:10], "count": len(chunk_ids_to_read)},
                        }
                    )

                    passages_text, evidence_docs = await _read_evidence(
                        coverage,
                        user_id,
                        depth_config["max_passages"],
                        passage_budget_chars,
                        user_scope=user_scope,
                    )
                    research_citations = list(evidence_docs)

                    yield _sse(
                        {
                            "type": "tool_result",
                            "name": "read_passages",
                            "summary": f"Read {len(passages_text)} chars of evidence",
                            "raw_result": passages_text[:2000],
                        }
                    )

                    step_count = 3
                    state.current_round = step_count
                    state.heartbeat_at = datetime.now(UTC)
                    await session.commit()

                    # -------------------------------------------------------
                    # Phase 4: Extract notes
                    # -------------------------------------------------------
                    elapsed = int((datetime.now(UTC) - start_time).total_seconds())
                    yield _sse(
                        {
                            "type": "progress",
                            "step": 4,
                            "phase": "analyzing",
                            "elapsed_seconds": elapsed,
                            "strategy": strategy,
                        }
                    )
                    yield _sse({"type": "notes", "content": "Extracting findings from passages..."})

                    # Reserve time for synthesis; if we've already burned most
                    # of the budget on planning + reading, skip note extraction
                    # and pass raw passages through to synthesis.
                    time_limit_s = (state.time_limit_minutes or 30) * 60
                    synthesis_reserve_s = max(180, int(time_limit_s * 0.25))
                    if elapsed > time_limit_s - synthesis_reserve_s:
                        logger.warning(
                            "Skipping note extraction: elapsed=%ds, budget=%ds, reserving %ds for synthesis",
                            elapsed,
                            time_limit_s,
                            synthesis_reserve_s,
                        )
                        notes_text = f"## Raw passages\n{passages_text[:_NOTE_PROMPT_CHAR_CAP]}"
                        yield _sse(
                            {
                                "type": "notes",
                                "content": "Time-budget tight — skipping note extraction, going straight to synthesis.",
                            }
                        )
                    else:
                        try:
                            call_started = datetime.now(UTC)
                            async with aclosing(
                                _with_keepalive(
                                    _extract_notes_with_retry(
                                        client,
                                        llm_url,
                                        user_question,
                                        passages_text,
                                        coverage,
                                        deadline=start_time + timedelta(seconds=time_limit_s - synthesis_reserve_s),
                                    )
                                )
                            ) as steps:
                                async for kind, value in steps:
                                    if kind == "keepalive":
                                        yield await _keepalive_tick(
                                            state, session, 4, "analyzing", "notes", call_started, start_time, strategy
                                        )
                                        continue
                                    notes_text = value
                        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                            logger.error("LLM error during note extraction: %s", exc)
                            # Fallback: use raw passages as notes
                            notes_text = f"## Raw passages\n{passages_text[:_NOTE_PROMPT_CHAR_CAP]}"

                    collected_notes.append(f"## Research notes (round 1)\n{notes_text}")
                    yield _sse({"type": "notes", "content": notes_text[:3000]})

                    step_count = 4
                    state.current_round = step_count
                    state.heartbeat_at = datetime.now(UTC)
                    state.notes = "\n\n".join(collected_notes)
                    await session.commit()

                    # -------------------------------------------------------
                    # Phase 5: Gap analysis (optional, up to 2 rounds)
                    #
                    # Round 1 fires if the depth config enables gap rounds and
                    # we still have ≥30% of the time budget. Round 2 fires
                    # only if round 1 actually added new content AND we still
                    # have ≥50% of the time budget remaining — so it can't
                    # come at the expense of synthesis. Most standard runs
                    # finish well under budget, leaving room for a second
                    # round to push coverage further on the niche misses
                    # documented in the cross-topic analysis.
                    # -------------------------------------------------------
                    gap_round_max = 2 if depth_config["gap_round"] else 0
                    last_round_added_content = True  # bootstrap so round 1 can run
                    for gap_round_n in range(gap_round_max):
                        if not (len(coverage) > 0 and last_round_added_content):
                            break
                        elapsed = int((datetime.now(UTC) - start_time).total_seconds())
                        time_limit_s = (state.time_limit_minutes or 30) * 60
                        # First round needs ≤70% used (matches prior behavior);
                        # second round needs ≤50% used so synthesis still has
                        # plenty of headroom.
                        threshold = 0.7 if gap_round_n == 0 else 0.5
                        if elapsed >= time_limit_s * threshold:
                            break
                        round_label = "" if gap_round_n == 0 else f" (round {gap_round_n + 1})"
                        yield _sse(
                            {
                                "type": "progress",
                                "step": 5,
                                "phase": "gap_analysis",
                                "round": gap_round_n + 1,
                                "elapsed_seconds": elapsed,
                                "strategy": strategy,
                            }
                        )
                        yield _sse({"type": "notes", "content": f"Checking for gaps in coverage{round_label}..."})

                        # Pass the LATEST notes (including the previous gap
                        # round, if any) so the model doesn't re-suggest
                        # gaps the previous round already filled.
                        gap_input_notes = "\n\n".join(collected_notes)
                        try:
                            call_started = datetime.now(UTC)
                            async with aclosing(
                                _with_keepalive(
                                    _check_gaps(client, llm_url, user_question, gap_input_notes, coverage_summary)
                                )
                            ) as steps:
                                async for kind, value in steps:
                                    if kind == "keepalive":
                                        yield await _keepalive_tick(
                                            state,
                                            session,
                                            5,
                                            "gap_analysis",
                                            "gap_analysis",
                                            call_started,
                                            start_time,
                                            strategy,
                                            gap_round=gap_round_n + 1,
                                        )
                                        continue
                                    gap_queries = value
                        except Exception:
                            logger.exception("Gap analysis failed (round %d)", gap_round_n + 1)
                            gap_queries = []

                        if not gap_queries:
                            last_round_added_content = False
                            yield _sse({"type": "notes", "content": f"No further gaps identified{round_label}."})
                            continue

                        gap_list = ", ".join(gap_queries)
                        collected_notes.append(f"## Gap queries{round_label}\n{gap_list}")
                        yield _sse({"type": "notes", "content": f"Found gaps — searching: {gap_list}"})

                        # Run gap queries
                        gap_coverage: dict[str, dict] = {}
                        gap_keyword_only: list[str] = []
                        gap_partial: list[str] = []
                        async for fan_out_step in _search_fan_out_steps(
                            gap_queries,
                            user_id,
                            depth_config["k_per_query"],
                            user_scope=user_scope,
                            keyword_only_queries=gap_keyword_only,
                            partial_coverage_queries=gap_partial,
                        ):
                            if fan_out_step[0] == "coverage":
                                gap_coverage = fan_out_step[1]
                                continue
                            state.heartbeat_at = datetime.now(UTC)
                            await session.commit()
                            yield _searching_progress(
                                5, fan_out_step[1], fan_out_step[2], start_time, strategy, gap_round=gap_round_n + 1
                            )
                        # Filter out already-seen chunks
                        new_chunks = {k: v for k, v in gap_coverage.items() if k not in coverage}
                        gap_note = _keyword_only_note(gap_keyword_only, len(gap_queries)) + _partial_coverage_note(
                            gap_partial, len(gap_queries)
                        )
                        if gap_note:
                            collected_notes.append(f"## Gap search coverage{round_label}\n{gap_note}")

                        if not new_chunks:
                            last_round_added_content = False
                            yield _sse(
                                {
                                    "type": "notes",
                                    "content": f"No new material found in gap search{round_label}\n{gap_note}".rstrip(),
                                }
                            )
                            continue

                        yield _sse(
                            {
                                "type": "notes",
                                "content": f"Gap search found {len(new_chunks)} new passages{round_label}",
                            }
                        )
                        # Fold these into coverage so a subsequent round
                        # doesn't re-discover the same chunks.
                        coverage.update(new_chunks)

                        gap_passages, gap_evidence_docs = await _read_evidence(
                            new_chunks,
                            user_id,
                            20,
                            passage_budget_chars // 3,
                            user_scope=user_scope,
                        )
                        # The same reserve as phase 4's: the round was allowed to start at up to 70% of the
                        # budget, and its note-extraction call may run for _SLOW_LLM_TIMEOUT, so without
                        # this check the call could start with less time left than synthesis needs.
                        elapsed = int((datetime.now(UTC) - start_time).total_seconds())
                        if gap_passages.strip() and elapsed > time_limit_s - synthesis_reserve_s:
                            logger.warning(
                                "Skipping gap-round note extraction: elapsed=%ds, budget=%ds, reserving %ds",
                                elapsed,
                                time_limit_s,
                                synthesis_reserve_s,
                            )
                            yield _sse(
                                {
                                    "type": "notes",
                                    "content": f"Time-budget tight — skipping note extraction{round_label}.",
                                }
                            )
                            last_round_added_content = False
                        elif gap_passages.strip():
                            try:
                                call_started = datetime.now(UTC)
                                async with aclosing(
                                    _with_keepalive(_extract_notes(client, llm_url, user_question, gap_passages))
                                ) as steps:
                                    async for kind, value in steps:
                                        if kind == "keepalive":
                                            yield await _keepalive_tick(
                                                state,
                                                session,
                                                5,
                                                "gap_analysis",
                                                "notes",
                                                call_started,
                                                start_time,
                                                strategy,
                                                gap_round=gap_round_n + 1,
                                            )
                                            continue
                                        gap_notes = value
                                collected_notes.append(f"## Research notes (gap round {gap_round_n + 1})\n{gap_notes}")
                                yield _sse({"type": "notes", "content": gap_notes[:2000]})
                                # Cited only now: a document whose passages never reached notes or
                                # synthesis (extraction skipped or failed) must not appear as a source.
                                seen_cite_ids = {c["doc_id"] for c in research_citations}
                                research_citations.extend(
                                    d for d in gap_evidence_docs if d["doc_id"] not in seen_cite_ids
                                )
                                last_round_added_content = True
                            except Exception:
                                logger.exception("Gap note extraction failed (round %d)", gap_round_n + 1)
                                last_round_added_content = False
                        else:
                            last_round_added_content = False

                        step_count = 5
                        state.current_round = step_count
                        state.heartbeat_at = datetime.now(UTC)
                        state.notes = "\n\n".join(collected_notes)
                        await session.commit()

            # ---------------------------------------------------------------
            # Synthesis pass
            # ---------------------------------------------------------------
            if resume_from_synthesis:
                notes = state.notes or "No relevant findings were discovered during the research."
            else:
                notes = "\n\n".join(collected_notes)
                if not notes.strip():
                    notes = "No relevant findings were discovered during the research."

            # Cap notes to fit the model's context, reserving space for
            # system prompt (~300 tokens), question, and output (~35% of context).
            ctx_tokens = _get_context_budget()
            output_reserve = int(ctx_tokens * 0.35)
            overhead_tokens = 400 + _estimate_tokens(user_question)
            max_notes_tokens = ctx_tokens - output_reserve - overhead_tokens
            max_notes_chars = int(max(4000, max_notes_tokens * _CHARS_PER_TOKEN))
            if len(notes) > max_notes_chars:
                logger.info(
                    "Synthesis notes over budget (%d > %d chars) — trimming to fit",
                    len(notes),
                    max_notes_chars,
                )
            notes = _fit_notes_to_budget(notes, collected_notes, max_notes_chars)

            yield _sse({"type": "synthesis", "status": "started"})

            synthesis_messages = _build_synthesis_messages(user_question, notes)
            report_content = ""

            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(_SYNTHESIS_TIMEOUT)) as client:
                    # Tokens keep the SSE client alive but not the reaper, which reads heartbeat_at: a
                    # healthy content stream longer than five minutes was reaped mid-report. And on models
                    # that route the whole answer through the reasoning channel (gpt-oss) the tokens are
                    # buffered, not sent, so the stream is silent too. Both cases refresh on the interval.
                    call_started = datetime.now(UTC)
                    last_heartbeat = call_started
                    token_stream = _stream_llm_tokens(
                        client,
                        llm_url,
                        synthesis_messages,
                        timeout=_SYNTHESIS_TIMEOUT,
                        max_tokens=_MAX_TOKENS_SYNTHESIS,
                    )
                    async with aclosing(_with_keepalive(token_stream)) as steps:
                        async for kind, token in steps:
                            now = datetime.now(UTC)
                            if kind == "keepalive" or (now - last_heartbeat).total_seconds() >= _LLM_KEEPALIVE_INTERVAL:
                                last_heartbeat = now
                                yield await _keepalive_tick(
                                    state,
                                    session,
                                    _SYNTHESIS_STEP,
                                    "synthesis",
                                    "synthesis",
                                    call_started,
                                    start_time,
                                    strategy,
                                )
                            if kind == "keepalive":
                                continue
                            report_content += token
                            yield _sse({"type": "token", "content": token})
            except httpx.HTTPStatusError as exc:
                logger.error("LLM HTTP error during synthesis: %s", exc)
                if exc.response.status_code >= 500:
                    report_llm_error(exc.response.status_code)
                message = server_unready_message(
                    f"Synthesis failed: LLM error ({exc.response.status_code})", status_code=exc.response.status_code
                )
                state.status = "interrupted"
                state.error = _synthesis_error(message)  # the phase, then what the stream shows
                state.notes = notes
                await session.commit()
                yield _sse({"type": "error", "message": message})
                return
            except httpx.TransportError as exc:
                # A reset mid-stream (server swapped or crashed while writing) must land here too: escaping to the
                # outer handler called it an unexpected internal error and marked the task failed (#690).
                logger.error("LLM transport error during synthesis: %s: %r", type(exc).__name__, exc)
                if _response_started(exc):
                    # Lost mid-report (#758): the server had begun to answer (report text, or a reasoning model's
                    # buffered thinking), so it was running: not the advice to activate a model. The task is
                    # interrupted with its notes, as before, and a resume writes the report again.
                    if isinstance(exc, httpx.TimeoutException):
                        default = (
                            "The model server stopped responding while the report was being written (timed out); "
                            "resume the research to write it again."
                        )
                    else:
                        default = (
                            "The connection to the model server was lost while the report was being written; "
                            "resume the research to write it again."
                        )
                else:
                    default = "LLM server is not running. Select and activate a model in Settings."
                message = server_unready_message(default, exc=exc)
                state.status = "interrupted"
                state.error = _synthesis_error(message)  # the phase, then what the stream shows
                state.notes = notes
                await session.commit()
                yield _sse({"type": "error", "message": message})
                return

            # Verifier loop.
            # Stage 1 — verdict emission. Gated by `research_verifier_enabled`.
            # The 2026-06-01 A/B confirmed the verifier itself surfaces real
            # grounding problems; it's a usable transparency feature today.
            # Stage 2 — revision pass. Separately gated by
            # `research_verifier_revision_enabled`. The same A/B showed the
            # revision pass net-NEGATIVE on overall groundedness across the
            # top three models (qwen36 -0.93, gpt-oss -1.00, gemma +0.29).
            # Default off; opt-in via config.json for users who want to
            # experiment with it.
            verifier_verdicts: list[dict] = []
            original_draft = report_content
            revised = False
            if settings.research_verifier_enabled and report_content and research_citations:
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(_VERIFIER_TIMEOUT)) as v_client:
                        async for verdict in _verify_citations(
                            client=v_client,
                            llm_url=llm_url,
                            report_content=report_content,
                            research_citations=research_citations,
                            notes=notes,
                        ):
                            verifier_verdicts.append(verdict)
                            yield _sse({"type": "verifier_pass", **verdict})
                except Exception:
                    # Verifier is best-effort. A failure here must not abort
                    # a research run that already produced a report. Discard
                    # any partial verdicts: a half-collected set could
                    # spuriously contain a partial/unsupported entry and
                    # would trigger a revision against an incomplete picture
                    # — the opposite of the fail-open posture we want.
                    logger.exception("Verifier loop failed; proceeding with unverified report")
                    verifier_verdicts = []

                if settings.research_verifier_revision_enabled and _needs_revision(verifier_verdicts):
                    flagged_count = sum(1 for v in verifier_verdicts if v.get("verdict") in _VERDICTS_NEEDING_REVISION)
                    yield _sse({"type": "revision_started", "flagged_count": flagged_count})
                    revision_chunks: list[str] = []
                    try:
                        async with httpx.AsyncClient(timeout=httpx.Timeout(_REVISION_TIMEOUT)) as r_client:
                            async for token in _revise_with_feedback(
                                client=r_client,
                                llm_url=llm_url,
                                user_question=user_question,
                                draft_report=original_draft,
                                notes=notes,
                                verdicts=verifier_verdicts,
                            ):
                                revision_chunks.append(token)
                                yield _sse({"type": "revision_token", "content": token})
                        revised_content = "".join(revision_chunks)
                        if revised_content.strip():
                            report_content = revised_content
                            revised = True
                            # Sentinel only — no body. Listeners assemble the
                            # full revised report from the streamed
                            # `revision_token` events.
                            yield _sse({"type": "revision_complete", "flagged_count": flagged_count})
                        else:
                            # Empty revision — keep the original draft and log.
                            logger.warning("Revision pass returned empty content; keeping original draft")
                    except Exception:
                        # Revision is best-effort, same as verifier. A failed
                        # revision pass must not drop the original report.
                        logger.exception("Revision pass failed; keeping original draft")

            # Save report (revised if available, otherwise the original draft).
            session.add(
                ChatMessage(
                    conversation_id=conversation_id,
                    role="assistant",
                    content=report_content,
                    model_id=active_model_id,
                )
            )

            state.status = "completed"
            state.notes = notes
            state.citations = research_citations
            state.current_round = step_count
            state.completed_at = datetime.now(UTC)
            progress_blob: dict = {"step": step_count}
            if verifier_verdicts:
                # Persist the verdicts on the progress blob until ResearchState
                # gets a dedicated `verifier_verdicts` column (deferred). This
                # lets the eval harness read them back without an SSE replay.
                progress_blob["verifier_verdicts"] = verifier_verdicts
            if revised:
                # Keep the original draft alongside the revised version so a
                # reviewer can see what the verifier corrected. The on-disk
                # ChatMessage carries the revised content.
                progress_blob["original_draft"] = original_draft
                progress_blob["revised"] = True
            state.progress = progress_blob
            await session.commit()

            done_payload: dict = {"type": "done", "conversation_id": str(conversation_id)}
            if active_model_id:
                done_payload["model_id"] = active_model_id
            yield _sse(done_payload)

        except Exception:
            logger.exception("Unexpected error in research_stream (conversation=%s)", conversation_id)
            state.status = "failed"
            state.error = "Unexpected internal error"
            state.current_round = step_count
            try:
                await session.commit()
            except Exception:
                logger.exception("Failed to save error state")
            yield _sse({"type": "error", "message": "An unexpected error occurred during research."})

        finally:
            try:
                await session.refresh(state)
                if state.status == "running":
                    logger.info("Research stream disconnected, marking interrupted (conversation=%s)", conversation_id)
                    state.status = "interrupted"
                    state.current_round = step_count
                    # Default reason so the API surfaces *something* on the
                    # ``error`` field rather than ``null``. The other two
                    # interrupt paths (synthesis HTTP error, synthesis
                    # connect/timeout) already set a specific reason above.
                    if not state.error:
                        state.error = "Research stream disconnected before completion"
                    await session.commit()
            except Exception:
                logger.exception("Failed to mark research as interrupted on disconnect")
