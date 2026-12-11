"""Under Docker Compose, Ask and Research say the local model is starting, not "activate a model" (#654).

The model counts as active as soon as its file is in the volume; llama-server starts a few seconds later and
then loads. A request in that gap is refused, or answered 503, and the advice the macOS app gives for that,
"LLM server is not running. Select and activate a model in Settings.", is wrong there: the model is active.
Only a refused connection or a 503 reads as starting: a read timeout or a connection cut mid-answer is
something else, and keeps the old text.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select

from harbor_clerk.config import get_settings
from harbor_clerk.llm import research as research_module
from harbor_clerk.llm.health import MODEL_STARTING_MESSAGE, MODEL_STOPPED_MESSAGE, server_unready_message
from tests.test_chat_time_budget import (  # noqa: F401 — the fixture, requested by name
    _Clock,
    _conversation,
    _drive,
    _mock_client,
    chat_session_factory,
)
from tests.test_research_engine_scope_threading import (  # noqa: F401 — fixtures
    _make_mock_httpx_client,
    _make_note_extraction_response,
    _make_planning_response,
    _make_synthesis_stream_response,
    mock_research_session_factory,
    unscoped_research_state,
)
from tests.test_research_fan_out_progress import _events, _fake_execute_tool

NOT_RUNNING = "LLM server is not running. Select and activate a model in Settings."
REQUEST = httpx.Request("POST", "http://llama-server:8080/v1/chat/completions")


def _loading() -> httpx.Response:
    return httpx.Response(503, text='{"error":{"message":"Loading model","code":503}}', request=REQUEST)


@pytest.fixture
def compose(monkeypatch):
    """This process is a Compose service: the marker docker-compose.yml sets, no native config."""
    monkeypatch.setattr(get_settings(), "hc_deployment", "compose")
    monkeypatch.setattr(get_settings(), "native_config_file", "")


async def _ask(db_session, admin_user, monkeypatch, send: AsyncMock) -> list[str]:
    """One chat turn against a llama-server that `send` answers; the stored assistant messages."""
    from harbor_clerk.models.chat_message import ChatMessage

    conv = await _conversation(db_session, admin_user)
    client, _ = _mock_client([["data: [DONE]"]])
    client.send = send
    _, done, _ = await _drive(conv.conversation_id, admin_user, client, _Clock(), monkeypatch, budget=0.0)
    assert done["type"] == "done"
    rows = await db_session.execute(
        select(ChatMessage).where(ChatMessage.conversation_id == conv.conversation_id, ChatMessage.role == "assistant")
    )
    return [m.content for m in rows.scalars().all()]


async def _research(conv, admin_user, send: AsyncMock) -> list[dict]:
    """One research run whose synthesis `send` answers; its error events."""
    mock_client = _make_mock_httpx_client(
        planning_resp=_make_planning_response(["termination notice period"]),
        note_resp=_make_note_extraction_response(),
        synthesis_lines=_make_synthesis_stream_response(),
    )
    mock_client.send = send  # synthesis streams through send
    with (
        patch.object(research_module, "execute_tool", side_effect=_fake_execute_tool()),
        patch("httpx.AsyncClient", return_value=mock_client),
    ):
        raw = [e async for e in research_module.research_stream(conv.conversation_id, user_id=admin_user.user_id)]
    return [e for e in _events(raw) if e.get("type") == "error"]


# --- Ask ---


@pytest.mark.asyncio
async def test_ask_says_the_model_is_starting_when_llama_server_refuses(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
    compose,
):
    send = AsyncMock(side_effect=httpx.ConnectError("refused"))
    assert await _ask(db_session, admin_user, monkeypatch, send) == [f"Error: {MODEL_STARTING_MESSAGE}"]


@pytest.mark.asyncio
async def test_ask_says_the_model_is_starting_when_llama_server_is_loading(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
    compose,
):
    send = AsyncMock(side_effect=lambda *a, **k: _loading())  # a 503 on the try and on its one retry
    stored = await _ask(db_session, admin_user, monkeypatch, send)
    assert len(stored) == 1 and stored[0].startswith(f"Error: {MODEL_STARTING_MESSAGE}"), stored


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(httpx.ReadTimeout("no answer in time"), id="read-timeout"),
        pytest.param(httpx.RemoteProtocolError("peer closed connection"), id="cut"),
    ],
)
@pytest.mark.asyncio
async def test_ask_says_the_model_stopped_answering_for_other_transport_errors(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
    compose,
    exc,
):
    # It accepted the request and stopped answering: not starting, and "activate a model" is refused here.
    stored = await _ask(db_session, admin_user, monkeypatch, AsyncMock(side_effect=exc))
    assert stored == [f"Error: {MODEL_STOPPED_MESSAGE}"]


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(httpx.ConnectError("refused"), id="refused"),
        pytest.param(httpx.ReadTimeout("no answer in time"), id="read-timeout"),
    ],
)
@pytest.mark.asyncio
async def test_outside_compose_ask_keeps_its_advice_for_any_transport_error(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
    exc,
):
    stored = await _ask(db_session, admin_user, monkeypatch, AsyncMock(side_effect=exc))
    assert stored == [f"Error: {NOT_RUNNING}"]


# --- Research ---


@pytest.mark.asyncio
async def test_research_says_the_model_is_starting_when_synthesis_is_refused(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    compose,
):
    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, AsyncMock(side_effect=httpx.ConnectError("refused")))
    assert errors and errors[-1]["message"] == MODEL_STARTING_MESSAGE, errors


@pytest.mark.asyncio
async def test_research_says_the_model_is_starting_when_synthesis_is_loading(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    compose,
):
    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, AsyncMock(side_effect=lambda *a, **k: _loading()))
    assert errors and errors[-1]["message"] == MODEL_STARTING_MESSAGE, errors


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(httpx.ReadTimeout("no answer in time"), id="read-timeout"),
        pytest.param(httpx.RemoteProtocolError("peer closed connection"), id="cut"),
    ],
)
@pytest.mark.asyncio
async def test_research_says_the_model_stopped_answering_for_other_transport_errors(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    compose,
    exc,
):
    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, AsyncMock(side_effect=exc))
    assert errors and errors[-1]["message"] == MODEL_STOPPED_MESSAGE, errors


@pytest.mark.asyncio
async def test_outside_compose_research_keeps_its_advice(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
):
    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, AsyncMock(side_effect=httpx.ReadTimeout("no answer in time")))
    assert errors and errors[-1]["message"] == NOT_RUNNING, errors


# --- the rule ---


def test_which_failure_reads_as_starting_and_which_as_stopped(compose) -> None:
    # Stopped covers a slow CPU prompt as well as memory: a 120 s read timeout is often just a long prompt.
    assert MODEL_STOPPED_MESSAGE == (
        "The local model stopped answering or took too long; check `docker compose logs llama-server` "
        "(it may be overloaded, or need more memory than the container has)."
    )
    assert server_unready_message("raw", exc=httpx.ConnectError("refused")) == MODEL_STARTING_MESSAGE
    assert server_unready_message("raw", exc=httpx.ConnectTimeout("nothing")) == MODEL_STARTING_MESSAGE
    assert server_unready_message("LLM error (503)", status_code=503) == MODEL_STARTING_MESSAGE
    assert server_unready_message("raw", exc=httpx.ReadTimeout("slow")) == MODEL_STOPPED_MESSAGE
    assert server_unready_message("raw", exc=httpx.RemoteProtocolError("cut")) == MODEL_STOPPED_MESSAGE
    assert server_unready_message("LLM error (500)", status_code=500) == "LLM error (500)"


def test_outside_compose_every_failure_keeps_its_text() -> None:
    assert server_unready_message("raw", exc=httpx.ConnectError("refused")) == "raw"
    assert server_unready_message("raw", exc=httpx.ReadTimeout("slow")) == "raw"
    assert server_unready_message("LLM error (503)", status_code=503) == "LLM error (503)"


@pytest.mark.parametrize(
    ("send", "expected"),
    [
        pytest.param(AsyncMock(side_effect=httpx.ConnectError("refused")), MODEL_STARTING_MESSAGE, id="refused"),
        pytest.param(AsyncMock(side_effect=httpx.ReadTimeout("slow")), MODEL_STOPPED_MESSAGE, id="read-timeout"),
        pytest.param(AsyncMock(side_effect=lambda *a, **k: _loading()), MODEL_STARTING_MESSAGE, id="loading"),
    ],
)
@pytest.mark.asyncio
async def test_research_stores_the_error_it_shows(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    compose,
    send,
    expected,
):
    # A reload reads state.error: it must say what the stream said, not an older internal wording.
    from harbor_clerk.models.research_state import ResearchState

    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, send)
    assert errors and errors[-1]["message"] == expected
    async with research_module.async_session_factory() as session:
        state = await session.get(ResearchState, conv.conversation_id)
    assert state.error == f"Synthesis failed: {expected}"  # the phase the schema documents, then the text


@pytest.mark.parametrize(
    ("send", "shown", "stored"),
    [
        pytest.param(
            AsyncMock(side_effect=httpx.ConnectError("refused")),
            NOT_RUNNING,
            f"Synthesis failed: {NOT_RUNNING}",
            id="refused",
        ),
        pytest.param(
            AsyncMock(side_effect=lambda *a, **k: httpx.Response(502, text="bad gateway", request=REQUEST)),
            "Synthesis failed: LLM error (502)",
            "Synthesis failed: LLM error (502)",
            id="http-502",
        ),
    ],
)
@pytest.mark.asyncio
async def test_outside_compose_research_stores_the_phase_and_the_text(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    send,
    shown,
    stored,
):
    # The stream keeps its live text; state.error carries the "Synthesis failed:" phase once, never twice.
    from harbor_clerk.models.research_state import ResearchState

    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, send)
    assert errors and errors[-1]["message"] == shown
    async with research_module.async_session_factory() as session:
        state = await session.get(ResearchState, conv.conversation_id)
    assert state.error == stored


# --- a server lost mid-answer (#758) ---

MID_REPORT = (
    "The connection to the model server was lost while the report was being written; "
    "resume the research to write it again."
)


def _cut_after_one_token(exc: Exception, delta: str = '{"content": "The report begins"}') -> AsyncMock:
    """A synthesis stream that sends one delta and then fails with ``exc``: the server lost while writing."""
    from unittest.mock import MagicMock

    def make(*_a, **_k):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()

        async def aiter_lines():
            yield 'data: {"choices": [{"delta": ' + delta + "}]}"
            raise exc

        resp.aiter_lines = aiter_lines
        resp.aclose = AsyncMock()
        return resp

    return AsyncMock(side_effect=make)


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(httpx.ReadError("Connection reset by peer"), id="read-reset"),
        pytest.param(httpx.RemoteProtocolError("peer closed connection"), id="cut"),
    ],
)
@pytest.mark.asyncio
async def test_outside_compose_research_lost_mid_report_says_so_not_activate_a_model(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    exc,
):
    """The report had begun: the server was running, so not "select and activate a model". The task is interrupted
    with its notes, as before, and the stream and state.error say the same thing."""
    from harbor_clerk.models.research_state import ResearchState

    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, _cut_after_one_token(exc))
    assert errors and errors[-1]["message"] == MID_REPORT, errors
    async with research_module.async_session_factory() as session:
        state = await session.get(ResearchState, conv.conversation_id)
    assert state.status == "interrupted" and state.error == f"Synthesis failed: {MID_REPORT}"


MID_REPORT_TIMED_OUT = (
    "The model server stopped responding while the report was being written (timed out); "
    "resume the research to write it again."
)


@pytest.mark.asyncio
async def test_research_stalled_mid_report_says_it_timed_out(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
):
    """A read timeout after the report began is a stall, not a lost connection: said so, as chat says it."""
    from harbor_clerk.models.research_state import ResearchState

    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, _cut_after_one_token(httpx.ReadTimeout("stalled")))
    assert errors and errors[-1]["message"] == MID_REPORT_TIMED_OUT, errors
    async with research_module.async_session_factory() as session:
        state = await session.get(ResearchState, conv.conversation_id)
    assert state.status == "interrupted" and state.error == f"Synthesis failed: {MID_REPORT_TIMED_OUT}"


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        pytest.param(httpx.ReadTimeout("stalled"), "timeout", id="timeout"),
        pytest.param(httpx.ReadError("reset"), "unreachable", id="reset"),
    ],
)
@pytest.mark.asyncio
async def test_a_transport_error_after_the_response_began_keeps_its_class(exc, code):
    """The stream raises the original exception, marked as after the response began, not a wrapper: its class
    still gives error_code and an isinstance check the kind of failure."""
    from unittest.mock import MagicMock

    from harbor_clerk.error_text import error_code

    client = MagicMock()
    client.send = _cut_after_one_token(exc)
    with pytest.raises(httpx.TransportError) as raised:
        async with asyncio.timeout(10):
            _ = [t async for t in research_module._stream_llm_tokens(client, "http://llm", [])]
    assert raised.value is exc and research_module._response_started(raised.value)
    assert error_code(raised.value) == code


@pytest.mark.asyncio
async def test_a_transport_error_before_the_response_began_is_not_marked():
    from unittest.mock import MagicMock

    def make(*_a, **_k):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()

        async def aiter_lines():
            raise httpx.ReadTimeout("no first line")
            yield  # an async generator

        resp.aiter_lines = aiter_lines
        resp.aclose = AsyncMock()
        return resp

    client = MagicMock()
    client.send = AsyncMock(side_effect=make)
    with pytest.raises(httpx.ReadTimeout) as raised:
        async with asyncio.timeout(10):
            _ = [t async for t in research_module._stream_llm_tokens(client, "http://llm", [])]
    assert not research_module._response_started(raised.value)


@pytest.mark.asyncio
async def test_ask_stalled_mid_answer_says_it_timed_out(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
):
    from tests.test_chat_time_budget import _chunk

    def stall(n, i):
        raise httpx.ReadTimeout("stalled")

    conv = await _conversation(db_session, admin_user)
    client, _ = _mock_client([[_chunk(content="The answer begins"), "data: [DONE]"]], on_line=stall)
    text, _, _ = await _drive(conv.conversation_id, admin_user, client, _Clock(), monkeypatch, budget=0.0)
    assert text.startswith(
        "The answer begins\n\n_The model server failed while the answer was being written (timed out)"
    )


@pytest.mark.asyncio
async def test_research_lost_mid_report_under_compose_says_the_model_stopped(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
    compose,
):
    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, _cut_after_one_token(httpx.ReadError("reset")))
    assert errors and errors[-1]["message"] == MODEL_STOPPED_MESSAGE, errors


@pytest.mark.parametrize("deployment", ["native", "compose"])
@pytest.mark.asyncio
async def test_ask_lost_mid_answer_keeps_the_text_with_the_deployments_advice(
    db_session,
    admin_user,
    chat_session_factory,  # noqa: F811
    monkeypatch,
    deployment,
):
    """The note after a cut answer gives the deployment's advice: try again natively, the logs under Compose."""
    from tests.test_chat_time_budget import _chunk

    if deployment == "compose":
        monkeypatch.setattr(get_settings(), "hc_deployment", "compose")
        monkeypatch.setattr(get_settings(), "native_config_file", "")

    def reset(n, i):
        raise httpx.ReadError("Connection reset by peer")

    conv = await _conversation(db_session, admin_user)
    client, _ = _mock_client([[_chunk(content="The answer begins"), "data: [DONE]"]], on_line=reset)
    text, _, _ = await _drive(conv.conversation_id, admin_user, client, _Clock(), monkeypatch, budget=0.0)
    assert text.startswith("The answer begins\n\n_The model server failed")
    if deployment == "compose":
        assert text.endswith(f"{MODEL_STOPPED_MESSAGE}_")
    else:
        assert text.endswith("Try again in a moment._") and NOT_RUNNING not in text


@pytest.mark.asyncio
async def test_research_lost_while_a_reasoning_model_thinks_says_so_not_activate_a_model(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
):
    """gpt-oss streams its report through the reasoning channel, which the reader buffers and does not yield: the
    report is empty when the server is lost, but the server had begun to answer, so it was running (#758)."""
    from harbor_clerk.models.research_state import ResearchState

    conv, _ = unscoped_research_state
    send = _cut_after_one_token(httpx.ReadError("reset"), delta='{"reasoning_content": "Thinking about leases"}')
    errors = await _research(conv, admin_user, send)
    assert errors and errors[-1]["message"] == MID_REPORT, errors
    async with research_module.async_session_factory() as session:
        state = await session.get(ResearchState, conv.conversation_id)
    assert state.status == "interrupted" and state.error == f"Synthesis failed: {MID_REPORT}"


@pytest.mark.asyncio
async def test_research_reset_before_the_response_began_keeps_its_advice(
    db_session,
    admin_user,
    unscoped_research_state,  # noqa: F811
    mock_research_session_factory,  # noqa: F811
):
    """No line read: the server never began to answer, and the advice stays as it was."""
    from unittest.mock import MagicMock

    def make(*_a, **_k):
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()

        async def aiter_lines():
            raise httpx.ReadError("reset")
            yield  # an async generator

        resp.aiter_lines = aiter_lines
        resp.aclose = AsyncMock()
        return resp

    conv, _ = unscoped_research_state
    errors = await _research(conv, admin_user, AsyncMock(side_effect=make))
    assert errors and errors[-1]["message"] == NOT_RUNNING, errors
