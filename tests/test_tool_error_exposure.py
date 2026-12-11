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
