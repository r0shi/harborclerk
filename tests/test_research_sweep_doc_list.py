"""The sweep strategy's document list holds the corpus's active documents that search can find, each title once
(#921).

``_fetch_document_list`` filtered on ``status == "ready"``, a status no document ever takes (they are ``active``,
``deleted`` or ``removed``), so the list was always empty and the sweep planned its queries from the topic summary
alone, never seeing a title.
"""

import json
from unittest.mock import patch

import pytest

from harbor_clerk.llm import research as research_module
from tests.test_research_engine_scope_threading import (  # noqa: F401 — fixtures, requested by name
    _make_mock_httpx_client,
    _make_note_extraction_response,
    _make_planning_response,
    _make_synthesis_stream_response,
    mock_research_session_factory,
    unscoped_research_state,
)
from tests.test_research_fan_out_progress import _fake_execute_tool


async def _chunk(db_session, doc_id) -> None:
    from harbor_clerk.models.chunk import Chunk

    db_session.add(Chunk(doc_id=doc_id, chunk_num=0, chunk_text="text", language="english"))


async def _documents(
    db_session, pipeline: dict | None = None, unchunked: tuple = (), **titles_by_status: list[str]
) -> None:
    """Documents by ``status``, each with ``pipeline_status`` ready unless ``pipeline`` maps its title to another, and
    one chunk unless its title is in ``unchunked``."""
    from harbor_clerk.models.document import Document
    from harbor_clerk.models.enums import PipelineStatus

    n = 100
    for status, titles in titles_by_status.items():
        for title in titles:
            n += 1
            stage = (pipeline or {}).get(title, PipelineStatus.ready)
            doc = Document(title=title, status=status, sha256=bytes([n % 256]) * 32, pipeline_status=stage)
            db_session.add(doc)
            await db_session.flush()
            if title not in unchunked:
                await _chunk(db_session, doc.doc_id)
    await db_session.commit()


@pytest.mark.asyncio
async def test_the_sweep_list_holds_the_active_documents_and_not_the_deleted_or_removed(
    db_session,
    mock_research_session_factory,  # noqa: F811
):
    await _documents(
        db_session,
        active=["Lease agreement", "Annual report"],
        deleted=["Deleted memo"],
        removed=["Removed invoice"],
    )
    listed = await research_module._fetch_document_list()
    assert [d["title"] for d in listed] == ["Annual report", "Lease agreement"]


@pytest.mark.asyncio
async def test_the_sweep_list_keeps_the_folder_scope(
    db_session,
    two_folder_corpus,
    mock_research_session_factory,  # noqa: F811
):
    from harbor_clerk.api.scope import UserScope
    from harbor_clerk.models.document import Document

    folder_a, _folder_b, docs_in_a, docs_in_b = two_folder_corpus
    for doc in [*docs_in_a, *docs_in_b]:
        await _chunk(db_session, doc.doc_id)
    # One of folder A's documents is deleted: in the folder still, not in the list.
    gone = await db_session.get(Document, docs_in_a[1].doc_id)
    gone.status = "deleted"
    await db_session.commit()

    listed = await research_module._fetch_document_list(user_scope=UserScope(folder_ids=[folder_a.folder_id]))
    assert [d["title"] for d in listed] == [docs_in_a[0].title]


@pytest.mark.asyncio
async def test_the_sweep_list_holds_each_searchable_title_once(
    db_session,
    mock_research_session_factory,  # noqa: F811
):
    """A mailbox's subject-less messages are all ``(no subject)`` and a thread repeats ``Re: X``: listed once each.
    Search finds a document by its chunks whatever its pipeline state: one that failed after chunking (entities) is
    listed, one still ingesting before its chunks, or failed before them, is not. A blank title is not a line."""
    from harbor_clerk.models.enums import PipelineStatus

    await _documents(
        db_session,
        pipeline={
            "Mail whose entities failed": PipelineStatus.error,
            "Draft still extracting": PipelineStatus.extracting,
            "Scan that failed in OCR": PipelineStatus.error,
        },
        unchunked=("Draft still extracting", "Scan that failed in OCR"),
        active=["(no subject)", "(no subject)", "(no subject)", "", "   ", "Re: Lease", "Re: Lease", "Lease"]
        + ["Mail whose entities failed", "Draft still extracting", "Scan that failed in OCR"],
    )
    listed = await research_module._fetch_document_list()
    assert [d["title"] for d in listed] == ["(no subject)", "Lease", "Mail whose entities failed", "Re: Lease"]


@pytest.mark.asyncio
async def test_the_sweep_list_is_capped_at_what_the_planning_prompt_shows(
    db_session,
    mock_research_session_factory,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(research_module, "_SWEEP_DOC_LIST_LIMIT", 2)
    # Blank titles and repeats take no slot of the cap.
    await _documents(db_session, active=["C report", "", " ", "A report", "A report", "B report"])
    listed = await research_module._fetch_document_list()
    assert [d["title"] for d in listed] == ["A report", "B report"]


@pytest.mark.asyncio
async def test_a_sweep_plans_from_the_active_titles(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
):
    """End to end: a research run on the sweep strategy sends the planning call the searchable active titles, each
    once, and nothing else."""
    from harbor_clerk.models.enums import PipelineStatus

    conv, state = unscoped_research_state
    state.strategy = "sweep"
    await db_session.commit()
    await _documents(
        db_session,
        pipeline={"Draft in progress": PipelineStatus.chunking},
        unchunked=("Draft in progress",),
        active=["Lease agreement", "(no subject)", "Annual report", "(no subject)", "Draft in progress"],
        deleted=["Deleted memo"],
        removed=["Removed invoice"],
    )

    mock_client = _make_mock_httpx_client(
        planning_resp=_make_planning_response(["termination notice period"]),
        note_resp=_make_note_extraction_response(),
        synthesis_lines=_make_synthesis_stream_response(),
    )
    with (
        patch.object(research_module, "execute_tool", side_effect=_fake_execute_tool()),
        patch("httpx.AsyncClient", return_value=mock_client),
    ):
        _ = [e async for e in research_module.research_stream(conv.conversation_id, user_id=admin_user.user_id)]

    planning_payload = mock_client.post.await_args_list[0].kwargs["json"]
    planning_prompt = json.dumps(planning_payload["messages"])
    assert _title_lines(planning_payload["messages"]) == ["- (no subject)", "- Annual report", "- Lease agreement"]
    assert "Draft in progress" not in planning_prompt
    assert "Deleted memo" not in planning_prompt and "Removed invoice" not in planning_prompt


async def _planning_prompt(monkeypatch, doc_list: list[dict], question: str = "What do the leases say about notice?"):
    """The messages ``_plan_queries`` sends, with the model call stubbed."""
    captured: dict = {}

    async def fake_complete(client, url, messages, **_k):
        captured["messages"] = messages
        return json.dumps({"queries": ["termination notice period"]})

    monkeypatch.setattr(research_module, "_llm_complete", fake_complete)
    depth = {"max_queries": 8}
    await research_module._plan_queries(None, "http://llm", question, None, depth, doc_list)
    return captured["messages"]


def _title_lines(messages: list[dict]) -> list[str]:
    user = messages[-1]["content"]
    block = user.split("Documents in corpus:\n", 1)[1].split("\n\nGenerate", 1)[0]
    return block.split("\n")


@pytest.mark.asyncio
async def test_the_planning_prompt_fits_a_small_context_with_fifty_long_titles(monkeypatch):
    """Fifty titles of a thousand characters, line breaks inside (a mail subject is third-party text): each is cut,
    the list is bounded, and the prompt plus the planning answer's budget fits an 8K context."""
    titles = [{"doc_id": str(i), "title": f"Re: subject {i}\n- injected line " + "x" * 1000} for i in range(50)]
    messages = await _planning_prompt(monkeypatch, titles)
    lines = _title_lines(messages)
    assert all(line.startswith("- Re: subject ") for line in lines), "a line break in a title made a new entry"
    assert all(len(line) <= research_module._SWEEP_TITLE_MAX_CHARS + 2 for line in lines)
    assert len("\n".join(lines)) <= research_module._SWEEP_DOC_LIST_MAX_CHARS
    prompt_tokens = sum(research_module._estimate_tokens(m["content"]) for m in messages)
    assert prompt_tokens + research_module._MAX_TOKENS_PLANNING <= 8192, prompt_tokens


@pytest.mark.asyncio
async def test_the_planning_prompt_keeps_the_fifty_title_cap(monkeypatch):
    titles = [{"doc_id": str(i), "title": f"Doc {i:02d}"} for i in range(60)]
    lines = _title_lines(await _planning_prompt(monkeypatch, titles))
    assert lines == [f"- Doc {i:02d}" for i in range(50)]


@pytest.mark.asyncio
async def test_the_planning_prompt_lists_a_title_once_whatever_its_spacing(monkeypatch):
    titles = [{"title": "Re:  Lease"}, {"title": "Re: Lease\n"}, {"title": "Re: Lease"}, {"title": "Annual report"}]
    assert _title_lines(await _planning_prompt(monkeypatch, titles)) == ["- Re: Lease", "- Annual report"]
