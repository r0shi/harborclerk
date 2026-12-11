"""An unexpected tool exception's text never reaches a response (CWE-209, CodeQL alert 1).

``execute_tool`` returned ``describe_error(e)`` as the tool result, which chat streams to the browser as the
``tool_result`` event's ``raw_result``, stores as the tool row and feeds to the model; the MCP server returned
FastMCP's ``Error executing tool <name>: <e>`` to an external agent. Both now carry ``"<code> (ref <id>)"`` and the
log carries the detail under that reference. Authored failures (a ``PermissionError``) keep their text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from unittest.mock import patch

import pytest

from harbor_clerk.api.deps import Principal
from tests.test_chat_time_budget import _chunk as _content_chunk
from tests.test_chat_time_budget import (  # noqa: F401 — fixtures, requested by name or autouse
    _Clock,
    _conversation,
    _isolated_chat_state,
    _mock_client,
    _pin_no_model,
    _tool_call_chunk,
    chat_session_factory,
)

SECRET = "/tmp/secret-path-for-test"
REF = re.compile(r"^failed \(ref ([0-9a-f]{8})\)$")


async def _raises_with_a_path(**_kwargs):
    raise FileNotFoundError(2, "No such file or directory", SECRET)


def _logged_under(caplog, ref: str) -> logging.LogRecord:
    """The log record carrying ``ref``: it must hold the detail and the traceback."""
    records = [r for r in caplog.records if f"[ref {ref}]" in r.getMessage()]
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    assert SECRET in records[0].getMessage() and records[0].exc_info is not None
    return records[0]


@pytest.mark.parametrize("mode", ["chat", "research"])
@pytest.mark.asyncio
async def test_a_tool_that_raises_returns_a_reference_not_the_exception_text(monkeypatch, caplog, mode):
    from harbor_clerk.llm.tools import execute_tool

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", _raises_with_a_path)
    with caplog.at_level(logging.ERROR, logger="harbor_clerk.llm.tools"):
        result = await execute_tool("search_documents", {"query": "x"}, uuid.uuid4(), mode=mode)

    assert SECRET not in result and "FileNotFoundError" not in result
    match = REF.match(json.loads(result)["error"])
    assert match, result
    _logged_under(caplog, match.group(1))


@pytest.mark.asyncio
async def test_chat_streams_and_stores_the_reference_not_the_exception_text(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
    caplog,
):
    """End to end through the chat stream: the tool_result event (summary and raw_result), the stored tool row and
    the prompt the model is sent next carry the reference; the log carries the path."""
    from sqlalchemy import select

    from harbor_clerk.config import get_settings
    from harbor_clerk.llm import chat as chat_module
    from harbor_clerk.models.chat_message import ChatMessage

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", _raises_with_a_path)
    monkeypatch.setattr(get_settings(), "chat_time_budget_seconds", 0.0)
    monkeypatch.setattr(chat_module, "_now", _Clock())
    _pin_no_model(monkeypatch)
    conv = await _conversation(db_session, admin_user)
    client, _ = _mock_client(
        [
            [_tool_call_chunk(name="search_documents"), "data: [DONE]"],
            [_content_chunk(content="Nothing to report."), "data: [DONE]"],
        ]
    )

    async def run():
        events = []
        with patch("httpx.AsyncClient", return_value=client):
            async for raw in chat_module.chat_stream(conv.conversation_id, "Where is it?", admin_user.user_id):
                if raw.startswith("data: "):
                    events.append(json.loads(raw[6:]))
        return events

    with caplog.at_level(logging.ERROR, logger="harbor_clerk.llm.tools"):
        events = await asyncio.wait_for(run(), timeout=30.0)

    results = [e for e in events if e.get("type") == "tool_result"]
    assert len(results) == 1
    assert SECRET not in json.dumps(events), "the exception text reached the stream"
    match = REF.match(json.loads(results[0]["raw_result"])["error"])
    assert match, results[0]
    assert results[0]["summary"] == f"Error: {match.group(0)}"
    _logged_under(caplog, match.group(1))

    rows = (
        (await db_session.execute(select(ChatMessage).where(ChatMessage.conversation_id == conv.conversation_id)))
        .scalars()
        .all()
    )
    tool_rows = [r for r in rows if r.role == "tool"]
    assert len(tool_rows) == 1 and match.group(0) in tool_rows[0].content
    assert all(SECRET not in (r.content or "") for r in rows)

    second_prompt = client.build_request.call_args_list[1].kwargs["json"]["messages"]
    assert SECRET not in json.dumps(second_prompt), "the exception text reached the model"


# --- MCP ---


@pytest.fixture
def raising_mcp_tool():
    """A tool registered for the test that fails with ``exc`` (set by the test), removed after."""
    from harbor_clerk.mcp_server import mcp

    name = "kb_test_raises"
    box: dict = {}

    async def kb_test_raises() -> str:
        raise box["exc"]

    mcp.add_tool(kb_test_raises, name=name)
    try:
        yield name, box
    finally:
        mcp.remove_tool(name)


@pytest.mark.parametrize("principal_type", ["user", "none"])
@pytest.mark.asyncio
async def test_an_mcp_tool_that_raises_returns_a_reference_not_the_exception_text(
    raising_mcp_tool, caplog, principal_type
):
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.mcp_server import _mcp_principal, mcp

    name, box = raising_mcp_tool
    box["exc"] = FileNotFoundError(2, "No such file or directory", SECRET)
    token = (
        _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin")) if principal_type == "user" else None
    )
    try:
        with caplog.at_level(logging.ERROR, logger="harbor_clerk.mcp_server"), pytest.raises(ToolError) as raised:
            await mcp.call_tool(name, {})
    finally:
        if token is not None:
            _mcp_principal.reset(token)

    text = str(raised.value)
    assert SECRET not in text and "FileNotFoundError" not in text
    match = re.fullmatch(rf"Error executing tool {name}: failed \(ref ([0-9a-f]{{8}})\)", text)
    assert match, text
    _logged_under(caplog, match.group(1))


@pytest.mark.asyncio
async def test_an_mcp_tool_keeps_an_authored_permission_error(raising_mcp_tool):
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.mcp_server import mcp

    name, box = raising_mcp_tool
    box["exc"] = PermissionError("Admin access required")
    with pytest.raises(ToolError, match="Admin access required"):
        await mcp.call_tool(name, {})


@pytest.mark.asyncio
async def test_an_api_key_call_that_raises_returns_and_logs_the_reference(
    db_session, _engine, raising_mcp_tool, caplog
):
    """The API-key path, which also writes the request log: the agent's error and the row's status_detail carry
    the reference, not the exception text."""
    from mcp.server.fastmcp.exceptions import ToolError
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from harbor_clerk.auth import generate_api_key, hash_api_key
    from harbor_clerk.mcp_server import _mcp_principal, mcp
    from harbor_clerk.models import ApiKey, ApiRequestLog

    name, box = raising_mcp_tool
    box["exc"] = FileNotFoundError(2, "No such file or directory", SECRET)
    api_key = ApiKey(name="test-raises", key_hash=hash_api_key(generate_api_key()))
    db_session.add(api_key)
    await db_session.commit()
    factory = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)

    token = _mcp_principal.set(Principal(type="api_key", id=api_key.key_id, role="user", key_scope=None))
    try:
        with (
            patch("harbor_clerk.mcp_server.async_session_factory", factory),
            caplog.at_level(logging.ERROR, logger="harbor_clerk.mcp_server"),
            pytest.raises(ToolError) as raised,
        ):
            await mcp.call_tool(name, {})
    finally:
        _mcp_principal.reset(token)

    text = str(raised.value)
    match = re.fullmatch(rf"Error executing tool {name}: failed \(ref ([0-9a-f]{{8}})\)", text)
    assert match, text
    _logged_under(caplog, match.group(1))
    async with factory() as fresh:
        row = (
            await fresh.execute(select(ApiRequestLog).where(ApiRequestLog.api_key_id == api_key.key_id))
        ).scalar_one()
    assert row.status == "error" and SECRET not in row.status_detail and match.group(1) in row.status_detail


# --- authored input errors keep their message (ToolInputError); other ValueErrors do not ---


class _DataErrorLike(ValueError):
    """A ``ValueError`` not written for the caller, whose text carries internal detail. Shaped like asyncpg's
    ``DataError`` (a ``ValueError``), though SQLAlchemy wraps that one in a ``DBAPIError`` before it reaches these
    handlers: the narrowing to ``ToolInputError`` is defence in depth against any such ``ValueError``."""


@pytest.fixture
def tool_session_factory(_engine, monkeypatch):
    """The MCP tools' sessions on the test engine."""
    from contextlib import asynccontextmanager

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    factory = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _factory():
        async with factory() as session:
            yield session

    monkeypatch.setattr("harbor_clerk.mcp_server.async_session_factory", _factory)


@pytest.mark.asyncio
async def test_an_authored_input_error_reaches_the_model_from_a_real_raise_site(
    db_session, tool_session_factory, caplog
):
    """``documents_by_date``'s direction check (a ToolInputError raise site) through ``execute_tool``: the model is
    told what to correct, not handed a reference."""
    from harbor_clerk.llm.tools import execute_tool

    result = await execute_tool("documents_by_date", {"direction": "sideways"}, uuid.uuid4())
    assert json.loads(result)["error"] == "direction must be 'earliest' or 'latest'; got 'sideways'"
    assert not [r for r in caplog.records if "[ref " in r.getMessage()]


@pytest.mark.asyncio
async def test_an_unparseable_date_is_an_authored_input_error(db_session, tool_session_factory):
    from harbor_clerk.llm.tools import execute_tool

    result = await execute_tool("documents_by_date", {"direction": "earliest", "after": "not-a-date"}, uuid.uuid4())
    assert json.loads(result)["error"] == "not an ISO 8601 date or datetime: 'not-a-date'"


@pytest.mark.asyncio
async def test_a_data_error_in_the_date_query_is_not_returned_as_its_text(
    db_session, tool_session_factory, monkeypatch, caplog
):
    """``documents_by_date`` caught every ValueError and returned its text, one not written for the caller too."""
    from harbor_clerk import mcp_lookup_tools
    from harbor_clerk.llm.tools import execute_tool

    async def data_error(*_a, **_k):
        raise _DataErrorLike(f"invalid input for query argument $1: {SECRET!r}")

    monkeypatch.setattr(mcp_lookup_tools, "_query_documents_by_date", data_error)
    with caplog.at_level(logging.ERROR, logger="harbor_clerk.llm.tools"):
        result = await execute_tool("documents_by_date", {"direction": "earliest"}, uuid.uuid4())
    assert SECRET not in result
    match = REF.match(json.loads(result)["error"])
    assert match, result
    _logged_under(caplog, match.group(1))


async def _input_error(**_kwargs):
    from harbor_clerk.error_text import ToolInputError

    raise ToolInputError("metadata_filter keys must be exactly 'namespace.key'; got 'x'")


@pytest.mark.parametrize(
    ("raiser", "kept"),
    [
        pytest.param(_input_error, True, id="authored"),
        pytest.param(_raises_with_a_path, False, id="os-error"),
    ],
)
@pytest.mark.asyncio
async def test_execute_tool_keeps_only_an_authored_input_errors_message(monkeypatch, caplog, raiser, kept):
    from harbor_clerk.llm.tools import execute_tool

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", raiser)
    result = json.loads(await execute_tool("search_documents", {"query": "x"}, uuid.uuid4()))["error"]
    if kept:
        assert result == "metadata_filter keys must be exactly 'namespace.key'; got 'x'"
    else:
        assert REF.match(result), result


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(ValueError(f"bad value {SECRET}"), id="plain-value-error"),
        pytest.param(_DataErrorLike(f"invalid input for query argument $1: {SECRET!r}"), id="data-error-like"),
    ],
)
@pytest.mark.asyncio
async def test_execute_tool_does_not_return_another_value_errors_text(monkeypatch, caplog, exc):
    from harbor_clerk.llm.tools import execute_tool

    async def raises(**_kwargs):
        raise exc

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", raises)
    with caplog.at_level(logging.ERROR, logger="harbor_clerk.llm.tools"):
        result = await execute_tool("search_documents", {"query": "x"}, uuid.uuid4())
    assert SECRET not in result
    match = REF.match(json.loads(result)["error"])
    assert match, result
    _logged_under(caplog, match.group(1))


@pytest.mark.asyncio
async def test_chat_streams_an_authored_input_error_and_sends_it_to_the_model(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
):
    """End to end: the tool_result event and the next prompt carry the authored message, so the model can correct
    its call."""
    from harbor_clerk.config import get_settings
    from harbor_clerk.llm import chat as chat_module

    message = "metadata_filter keys must be exactly 'namespace.key'; got 'x'"
    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", _input_error)
    monkeypatch.setattr(get_settings(), "chat_time_budget_seconds", 0.0)
    monkeypatch.setattr(chat_module, "_now", _Clock())
    _pin_no_model(monkeypatch)
    conv = await _conversation(db_session, admin_user)
    client, _ = _mock_client(
        [
            [_tool_call_chunk(name="search_documents"), "data: [DONE]"],
            [_content_chunk(content="Let me fix that."), "data: [DONE]"],
        ]
    )

    async def run():
        events = []
        with patch("httpx.AsyncClient", return_value=client):
            async for raw in chat_module.chat_stream(conv.conversation_id, "Where is it?", admin_user.user_id):
                if raw.startswith("data: "):
                    events.append(json.loads(raw[6:]))
        return events

    events = await asyncio.wait_for(run(), timeout=30.0)
    results = [e for e in events if e.get("type") == "tool_result"]
    assert len(results) == 1 and json.loads(results[0]["raw_result"])["error"] == message
    assert results[0]["summary"] == f"Error: {message}"
    second_prompt = client.build_request.call_args_list[1].kwargs["json"]["messages"]
    assert any(m.get("role") == "tool" and message in m.get("content", "") for m in second_prompt)


@pytest.mark.parametrize(
    ("exc", "kept"),
    [
        pytest.param("authored", True, id="authored"),
        pytest.param(ValueError(f"bad value {SECRET}"), False, id="plain-value-error"),
        pytest.param(_DataErrorLike(f"invalid input for query argument $1: {SECRET!r}"), False, id="data-error-like"),
    ],
)
@pytest.mark.asyncio
async def test_an_mcp_tool_keeps_only_an_authored_input_errors_message(raising_mcp_tool, caplog, exc, kept):
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.error_text import ToolInputError
    from harbor_clerk.mcp_server import _mcp_principal, mcp

    name, box = raising_mcp_tool
    box["exc"] = ToolInputError("sort_by must be one of ['relevance'], got 'x'") if exc == "authored" else exc
    token = _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        with caplog.at_level(logging.ERROR, logger="harbor_clerk.mcp_server"), pytest.raises(ToolError) as raised:
            await mcp.call_tool(name, {})
    finally:
        _mcp_principal.reset(token)
    text = str(raised.value)
    if kept:
        assert text == f"Error executing tool {name}: sort_by must be one of ['relevance'], got 'x'"
    else:
        assert SECRET not in text
        assert re.fullmatch(rf"Error executing tool {name}: failed \(ref [0-9a-f]{{8}}\)", text), text


@pytest.mark.asyncio
async def test_an_mcp_date_tool_returns_its_authored_input_error(db_session, tool_session_factory):
    """The real raise site over MCP: ``kb_documents_by_date`` answers with the message as its result."""
    from harbor_clerk.mcp_server import _mcp_principal, mcp

    token = _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        result = await mcp.call_tool("kb_documents_by_date", {"direction": "sideways"})
    finally:
        _mcp_principal.reset(token)
    assert "direction must be 'earliest' or 'latest'; got 'sideways'" in json.dumps(result, default=str)


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        pytest.param("authored", 422, id="authored"),
        pytest.param(_DataErrorLike(f"invalid input for query argument $1: {SECRET!r}"), None, id="data-error-like"),
    ],
)
@pytest.mark.asyncio
async def test_rest_search_answers_422_only_for_an_authored_input_error(monkeypatch, exc, status):
    """The REST search route turned every ValueError into a 422 carrying its text, one not written for the caller too."""
    from fastapi import HTTPException

    from harbor_clerk.api.routes import search as search_route
    from harbor_clerk.api.schemas.search import SearchRequest
    from harbor_clerk.error_text import ToolInputError

    async def fake_hybrid_search(*_a, **_k):
        raise ToolInputError("sort_by must be one of ['relevance'], got 'x'") if exc == "authored" else exc

    monkeypatch.setattr(search_route, "hybrid_search", fake_hybrid_search)
    request = SearchRequest(query="vendor contract")
    principal = Principal(type="user", id=uuid.uuid4(), role="admin")
    if status == 422:
        with pytest.raises(HTTPException) as raised:
            await search_route.search(request, principal=principal, session=object())
        assert raised.value.status_code == 422 and "sort_by must be one of" in raised.value.detail
    else:
        with pytest.raises(_DataErrorLike):
            await search_route.search(request, principal=principal, session=object())


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        pytest.param("authored", 422, id="authored"),
        pytest.param(_DataErrorLike(f"invalid input for query argument $1: {SECRET!r}"), None, id="data-error-like"),
    ],
)
@pytest.mark.asyncio
async def test_rest_find_all_answers_422_only_for_an_authored_input_error(monkeypatch, exc, status):
    from fastapi import HTTPException

    from harbor_clerk.api.routes import search as search_route
    from harbor_clerk.api.schemas.search import FindAllRequest
    from harbor_clerk.error_text import ToolInputError

    async def fake_find_all(*_a, **_k):
        raise ToolInputError("sort_by must be one of ['relevance'], got 'x'") if exc == "authored" else exc

    monkeypatch.setattr(search_route, "find_all", fake_find_all)
    request = FindAllRequest(query="vendor contract")
    principal = Principal(type="user", id=uuid.uuid4(), role="admin")
    if status == 422:
        with pytest.raises(HTTPException) as raised:
            await search_route.search_find_all(request, principal=principal, session=object())
        assert raised.value.status_code == 422 and "sort_by must be one of" in raised.value.detail
    else:
        with pytest.raises(_DataErrorLike):
            await search_route.search_find_all(request, principal=principal, session=object())


# --- review round: ids, arguments, pass-through, OS permission errors ---


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        pytest.param(
            "read_passages", {"chunk_ids": ["not-a-uuid"]}, "chunk_ids is not a valid id: 'not-a-uuid'", id="read"
        ),
        pytest.param("expand_context", {"chunk_id": "abc123"}, "chunk_id is not a valid id: 'abc123'", id="expand"),
        pytest.param(
            "search_documents",
            {"query": "x", "doc_id": "Lease agreement"},
            "doc_id is not a valid id: 'Lease agreement'",
            id="search",
        ),
        pytest.param(
            "get_document", {"doc_id": "Lease agreement"}, "doc_id is not a valid id: 'Lease agreement'", id="get"
        ),
        pytest.param(
            "read_passages",
            {"chunk_ids": "a single id"},
            "Invalid arguments for read_passages: chunk_ids: Input should be a valid list",
            id="not-a-list",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_id_reaches_the_model_as_a_correctable_message(caplog, tool, arguments, message):
    """A model passing a title or a cut chunk id is told which argument is not an id (it was a bare ``uuid.UUID``
    ValueError, which the tools now report only as a reference), and nothing is logged as a server fault."""
    from harbor_clerk.llm.tools import execute_tool

    with caplog.at_level(logging.ERROR):
        result = await execute_tool(tool, arguments, uuid.uuid4())
    assert json.loads(result)["error"] == message
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_a_long_malformed_id_is_quoted_cut():
    from harbor_clerk.llm.tools import execute_tool

    result = json.loads(await execute_tool("get_document", {"doc_id": "x" * 500}, uuid.uuid4()))["error"]
    assert result == "doc_id is not a valid id: '" + "x" * 60 + "…'"


@pytest.mark.asyncio
async def test_a_malformed_id_over_mcp_keeps_its_message():
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.mcp_server import _mcp_principal, mcp

    token = _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        with pytest.raises(ToolError) as raised:
            await mcp.call_tool("kb_read_passages", {"chunk_ids": ["nope"]})
    finally:
        _mcp_principal.reset(token)
    assert str(raised.value) == "Error executing tool kb_read_passages: chunk_ids is not a valid id: 'nope'"


@pytest.mark.asyncio
async def test_a_missing_required_argument_is_an_answer_not_a_dropped_stream():
    """The mappers read the model's arguments: ``read_passages`` without ``chunk_ids`` raised a KeyError outside the
    handler, out of the chat generator."""
    from harbor_clerk.llm.tools import execute_tool

    result = json.loads(await execute_tool("read_passages", {}, uuid.uuid4()))["error"]
    assert result == "Invalid arguments for read_passages: missing chunk_ids"


@pytest.mark.asyncio
async def test_arguments_the_tool_does_not_take_are_refused_before_the_call(monkeypatch):
    """A mapper that sets an argument the MCP tool has no field for is refused by name, before the call."""
    from harbor_clerk.llm import tools

    called = []

    async def kb_search(**kwargs):
        called.append(kwargs)
        return "{}"

    monkeypatch.setitem(tools._TOOL_DISPATCH, "search_documents", ("kb_search", lambda a: {**a, "bogus": 1}))
    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", kb_search)
    result = json.loads(await tools.execute_tool("search_documents", {"query": "x"}, uuid.uuid4()))["error"]
    assert result == "Invalid arguments for search_documents: not accepted: bogus" and not called


@pytest.mark.asyncio
async def test_a_type_error_inside_a_tool_is_still_unexpected(monkeypatch, caplog):
    """Valid arguments reach the tool; a TypeError its body raises is a server fault, reported by reference."""
    from harbor_clerk.llm.tools import execute_tool

    seen = []

    async def broken(chunk_id: str, n: int = 2) -> str:
        seen.append((chunk_id, n))
        raise TypeError(f"unsupported operand in {SECRET}")

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_expand_context", broken)
    chunk_id = str(uuid.uuid4())
    with caplog.at_level(logging.ERROR, logger="harbor_clerk.llm.tools"):
        result = await execute_tool("expand_context", {"chunk_id": chunk_id, "n": 3}, uuid.uuid4())
    assert seen == [(chunk_id, 3)]
    assert SECRET not in result
    match = REF.match(json.loads(result)["error"])
    assert match, result
    _logged_under(caplog, match.group(1))


@pytest.mark.parametrize(
    ("tool", "function", "arguments", "expected"),
    [
        pytest.param("expand_context", "kb_expand_context", {"chunk_id": "c", "n": "3"}, {"n": 3}, id="expand"),
        pytest.param("search_documents", "kb_search", {"query": "x", "k": "5"}, {"k": 5}, id="search-mapper"),
        pytest.param(
            "find_all_documents", "kb_find_all", {"query": "x", "max_results": "20"}, {"max_results": 20}, id="find"
        ),
        pytest.param(
            "read_document", "kb_read_document", {"doc_id": "d", "page_start": "3"}, {"page_start": 3}, id="read"
        ),
        pytest.param("read_passages", "kb_read_passages", {"chunk_ids": '["c"]'}, {"chunk_ids": ["c"]}, id="json-list"),
    ],
)
@pytest.mark.asyncio
async def test_a_number_sent_as_a_string_is_coerced_as_over_mcp(monkeypatch, tool, function, arguments, expected):
    """A small model often sends numbers as strings. FastMCP coerces them for an MCP caller; the chat path validates
    against the same argument model, so the tool gets the number (``min("3", 10)`` failed inside the tool)."""
    from harbor_clerk.llm.tools import execute_tool

    seen = []

    async def recording(**kwargs):
        seen.append(kwargs)
        return "{}"

    monkeypatch.setattr(f"harbor_clerk.mcp_server.{function}", recording)
    assert await execute_tool(tool, arguments, uuid.uuid4()) == "{}"
    assert seen and {k: seen[0][k] for k in expected} == expected


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        pytest.param(
            "expand_context",
            {"chunk_id": "c", "n": "three"},
            "Invalid arguments for expand_context: n: Input should be a valid integer, unable to parse string as an "
            "integer",
            id="in-the-tool",
        ),
        pytest.param(
            "documents_by_date",
            {"direction": "earliest", "after": 2024},
            "Invalid arguments for documents_by_date: after: Input should be a valid string",
            id="date-not-a-string",
        ),
        pytest.param(
            "search_documents",
            {"query": "x", "k": "five"},
            "Invalid arguments for search_documents: k: Input should be a valid integer, unable to parse string as "
            "an integer",
            id="in-the-mapper",
        ),
        pytest.param(
            "search_documents", {"k": 3}, "Invalid arguments for search_documents: missing query", id="missing"
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_wrongly_typed_argument_is_named_for_the_model(monkeypatch, caplog, tool, arguments, message):
    """A value the tool's type refuses is named, with the reason, before the call: in the tool (``n``), before
    ``.strip()`` on an int (``after``), or where the mapper computes with it (``min("five", k)``). None of these is
    logged as a server fault."""
    from harbor_clerk.llm.tools import execute_tool

    async def never(**_kwargs):
        raise AssertionError("the tool must not be called")

    for function in ("kb_expand_context", "kb_documents_by_date", "kb_search"):
        monkeypatch.setattr(f"harbor_clerk.mcp_server.{function}", never)
    with caplog.at_level(logging.ERROR):
        result = await execute_tool(tool, arguments, uuid.uuid4())
    assert json.loads(result)["error"] == message
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_an_mcp_argument_validation_error_keeps_its_message():
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.mcp_server import _mcp_principal, mcp

    token = _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        with pytest.raises(ToolError) as raised:
            await mcp.call_tool("kb_search", {"query": "x", "k": "abc"})
    finally:
        _mcp_principal.reset(token)
    assert "validation error for kb_searchArguments" in str(raised.value) and "(ref " not in str(raised.value)


@pytest.mark.asyncio
async def test_a_validation_error_inside_an_mcp_tool_is_a_reference(raising_mcp_tool, caplog):
    """Only FastMCP's validation of the caller's arguments keeps its text. A pydantic ValidationError the tool body
    raises (validating a row, say) quotes the values it refused, so it is a server fault reported by reference."""
    from mcp.server.fastmcp.exceptions import ToolError
    from pydantic import BaseModel, ValidationError

    from harbor_clerk.mcp_server import _mcp_principal, mcp

    class Row(BaseModel):
        page_count: int

    try:
        Row.model_validate({"page_count": SECRET})
    except ValidationError as exc:
        row_error = exc
    name, box = raising_mcp_tool
    box["exc"] = row_error
    token = _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        with caplog.at_level(logging.ERROR, logger="harbor_clerk.mcp_server"), pytest.raises(ToolError) as raised:
            await mcp.call_tool(name, {})
    finally:
        _mcp_principal.reset(token)
    text = str(raised.value)
    assert SECRET not in text
    match = re.fullmatch(rf"Error executing tool {name}: failed \(ref ([0-9a-f]{{8}})\)", text)
    assert match, text
    _logged_under(caplog, match.group(1))


@pytest.mark.asyncio
async def test_an_mcp_tool_keeps_a_tool_error_it_raised(raising_mcp_tool):
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.mcp_server import mcp

    name, box = raising_mcp_tool
    box["exc"] = ToolError("written for the agent")
    with pytest.raises(ToolError) as raised:
        await mcp.call_tool(name, {})
    assert str(raised.value) == f"Error executing tool {name}: written for the agent"


def test_an_unknown_job_stage_or_status_is_an_authored_input_error():
    from harbor_clerk.error_text import ToolInputError
    from harbor_clerk.search import _apply_document_state_filters

    with pytest.raises(ToolInputError, match="Invalid job_stage 'bogus'"):
        _apply_document_state_filters([], job_stage="bogus")
    with pytest.raises(ToolInputError, match="job_status 'bogus'"):
        _apply_document_state_filters([], job_status="bogus")


def _os_permission_error() -> PermissionError:
    return PermissionError(13, "Permission denied", SECRET)


@pytest.mark.asyncio
async def test_execute_tool_reports_an_os_permission_error_as_a_reference(monkeypatch, caplog):
    """A PermissionError with an errno is the OS refusing a file, and quotes its path: not an authored message."""
    from harbor_clerk.llm.tools import execute_tool

    async def refused(**_kwargs):
        raise _os_permission_error()

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", refused)
    with caplog.at_level(logging.ERROR, logger="harbor_clerk.llm.tools"):
        result = await execute_tool("search_documents", {"query": "x"}, uuid.uuid4())
    assert SECRET not in result
    match = REF.match(json.loads(result)["error"])
    assert match, result
    _logged_under(caplog, match.group(1))


@pytest.mark.asyncio
async def test_execute_tool_keeps_an_authored_permission_error(monkeypatch):
    from harbor_clerk.llm.tools import execute_tool

    async def refused(**_kwargs):
        raise PermissionError("Admin access required")

    monkeypatch.setattr("harbor_clerk.mcp_server.kb_search", refused)
    result = await execute_tool("search_documents", {"query": "x"}, uuid.uuid4())
    assert json.loads(result)["error"] == "Admin access required"


@pytest.mark.asyncio
async def test_an_mcp_tool_reports_an_os_permission_error_as_a_reference(raising_mcp_tool, caplog):
    from mcp.server.fastmcp.exceptions import ToolError

    from harbor_clerk.mcp_server import mcp

    name, box = raising_mcp_tool
    box["exc"] = _os_permission_error()
    with caplog.at_level(logging.ERROR, logger="harbor_clerk.mcp_server"), pytest.raises(ToolError) as raised:
        await mcp.call_tool(name, {})
    text = str(raised.value)
    assert SECRET not in text
    match = re.fullmatch(rf"Error executing tool {name}: failed \(ref ([0-9a-f]{{8}})\)", text)
    assert match, text
    _logged_under(caplog, match.group(1))


_BAD_ID_RESULTS = [
    pytest.param("kb_search", {"query": "x", "doc_ids": ["nope"]}, "doc_ids is not a valid id: 'nope'", id="search"),
    pytest.param(
        "kb_find_all", {"query": "x", "doc_ids": ["Lease"]}, "doc_ids is not a valid id: 'Lease'", id="find-all"
    ),
    pytest.param(
        "kb_batch_search", {"queries": ["x"], "doc_ids": ["nope"]}, "doc_ids is not a valid id: 'nope'", id="batch"
    ),
    pytest.param(
        "kb_batch_search", {"queries": ["x"], "doc_id": "Lease"}, "doc_id is not a valid id: 'Lease'", id="batch-id"
    ),
    pytest.param("kb_find_related", {"doc_id": "Lease"}, "Invalid doc_id: Lease", id="find-related"),
    pytest.param("kb_read_document", {"doc_id": "Lease"}, "Invalid doc_id: Lease", id="read-document"),
]


async def _mcp_result(function: str, arguments: dict) -> dict:
    """The tool's result over MCP, as a JSON object: it must not be an error raised (``isError``)."""
    from harbor_clerk.mcp_server import _mcp_principal, mcp

    token = _mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        async with asyncio.timeout(10):
            content, _structured = await mcp.call_tool(function, arguments)
    finally:
        _mcp_principal.reset(token)
    return json.loads(content[0].text)


@pytest.mark.parametrize(("function", "arguments", "message"), _BAD_ID_RESULTS)
@pytest.mark.asyncio
async def test_a_bad_id_where_a_tool_returned_an_error_result_still_does(function, arguments, message):
    """These tools answered a bad id with a ``{"error": ...}`` result on main, and the CLI and an API-key request log
    read that shape (a raised error is ``isError``: the CLI printed its repr and the log said status=error). The
    message is ``_parse_uuid``'s where the tool now uses it; the shape is unchanged."""
    assert await _mcp_result(function, arguments) == {"error": message}


@pytest.mark.parametrize(
    ("function", "arguments", "message"),
    [
        pytest.param("kb_search", {"query": "x", "doc_ids": [5]}, "doc_ids is not a valid id: '5'", id="search"),
        pytest.param(
            "kb_batch_search", {"queries": ["x"], "doc_ids": [None]}, "doc_ids is not a valid id: 'None'", id="batch"
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_non_string_element_of_doc_ids_is_named(function, arguments, message):
    """A non-string element (an int from a chat model) raised a TypeError or AttributeError past ``except
    ValueError``; it goes through ``_parse_uuid`` and is returned as the tool's error result."""
    import harbor_clerk.mcp_server as mcp_server

    token = mcp_server._mcp_principal.set(Principal(type="user", id=uuid.uuid4(), role="admin"))
    try:
        result = await asyncio.wait_for(getattr(mcp_server, function)(**arguments), 10)
    finally:
        mcp_server._mcp_principal.reset(token)
    assert json.loads(result) == {"error": message}


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.asyncio
async def test_the_cli_shows_a_bad_doc_ids_error_as_the_error(as_json, capsys):
    """``harbor-clerk search --doc-ids nope`` against the tool's real result: ``error: ...`` in text, the
    ``{"error": ...}`` object with ``--json`` (a script's ``jq -e '.error'``), not a repr of a string."""
    from unittest.mock import MagicMock

    from harbor_clerk.cli import main as cli_main

    payload = await _mcp_result("kb_search", {"query": "x", "doc_ids": ["nope"]})
    with (
        patch("harbor_clerk.cli.commands.search.McpHttpClient") as client_class,
        patch("harbor_clerk.cli.commands.search.resolve_config") as resolve,
    ):
        client = MagicMock()
        client.call_tool.return_value = payload
        client.__enter__.return_value = client
        client.__exit__.return_value = False
        client_class.return_value = client
        resolve.return_value = MagicMock(url="https://test", api_key="hc_t")
        cli_main.main(["search", "x", "--doc-ids", "nope", *(["--json"] if as_json else ["--format", "text"])])
    assert client.call_tool.call_args.args[1]["doc_ids"] == ["nope"]
    out = capsys.readouterr().out
    if as_json:
        assert json.loads(out) == {"error": "doc_ids is not a valid id: 'nope'"}
    else:
        assert out.strip() == "error: doc_ids is not a valid id: 'nope'"


@pytest.mark.parametrize(
    ("tool", "function", "arguments", "expected"),
    [
        pytest.param(
            "read_passages",
            "kb_read_passages",
            {"chunk_ids": ["c"], "include_context": None},
            {"include_context": False},
            id="read-include-context",
        ),
        pytest.param("expand_context", "kb_expand_context", {"chunk_id": "c", "n": None}, {"n": 2}, id="expand-n"),
        pytest.param(
            "search_documents", "kb_search", {"query": "x", "doc_id": None}, {"doc_id": None}, id="nullable-kept"
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_explicit_null_for_an_optional_argument_takes_the_default(
    monkeypatch, tool, function, arguments, expected
):
    """Small models send ``null`` for optional arguments. ``include_context: null`` worked on main (the tool read it
    as false); a null the field does not take is left out, so the default applies, and a nullable one is kept."""
    from harbor_clerk.llm.tools import execute_tool

    seen = []

    async def recording(**kwargs):
        seen.append(kwargs)
        return "{}"

    monkeypatch.setattr(f"harbor_clerk.mcp_server.{function}", recording)
    assert await execute_tool(tool, arguments, uuid.uuid4()) == "{}"
    assert seen and {k: seen[0][k] for k in expected} == expected


@pytest.mark.asyncio
async def test_a_null_required_argument_is_named_as_missing():
    from harbor_clerk.llm.tools import execute_tool

    result = json.loads(await execute_tool("search_documents", {"query": None}, uuid.uuid4()))["error"]
    assert result == "Invalid arguments for search_documents: missing query"
