"""Chat and model management API routes."""

import asyncio
import contextlib
import json
import logging
import uuid

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

# Conversations and model inventory are the web app's surface: human-only, as the
# mutating routes already were. No MCP tool exposes either to API keys.
from harbor_clerk.api.deps import Principal, require_admin, require_human_user
from harbor_clerk.api.schemas.chat import (
    ChatMessageOut,
    ConversationDetail,
    ConversationSummary,
    CreateConversationRequest,
    ModelOut,
    SendMessageRequest,
)
from harbor_clerk.api.scope_validation import validate_scope_folders
from harbor_clerk.config import (
    compose_model_file,
    get_settings,
    is_compose,
    no_model_message,
    refresh_llm_settings,
    sync_native_config,
)
from harbor_clerk.db import get_session
from harbor_clerk.llm.chat import chat_stream
from harbor_clerk.llm.download import (
    delete_model,
    delete_orphaned,
    download_model,
    get_download_status,
    get_model_path,
    is_downloading,
    list_downloaded,
    list_orphaned,
)
from harbor_clerk.llm.models import (
    GIB,
    effective_context,
    get_model,
    list_models,
    max_context,
    memory_bytes,
    min_ram_gb,
    requested_context,
    system_ram_bytes,
)
from harbor_clerk.llm.tools import summarize_tool_result
from harbor_clerk.models.chat_message import ChatMessage
from harbor_clerk.models.conversation import Conversation

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])


def _enrich_tool_calls(tool_calls: list[dict], results: dict[str, tuple[str, str] | str]) -> list[dict]:
    """Add result summaries and raw results to tool calls.

    results values are either (summary, raw_content) tuples or plain summary strings
    for backwards compatibility.
    """
    enriched = []
    for tc in tool_calls:
        func = tc.get("function", {})
        name = func.get("name", tc.get("name", ""))
        raw_args = func.get("arguments", tc.get("arguments", {}))
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except (json.JSONDecodeError, TypeError):
                args = {}
        else:
            args = raw_args
        tc_id = tc.get("id", "")
        result_val = results.get(tc_id)
        if isinstance(result_val, tuple):
            summary, raw_result = result_val
        else:
            summary = result_val
            raw_result = None
        enriched.append(
            {
                "name": name,
                "arguments": args,
                "result": summary,
                "raw_result": raw_result,
            }
        )
    return enriched


# --- Conversations ---


@router.get("/chat/conversations", response_model=list[ConversationSummary])
async def list_conversations(
    principal: Principal = Depends(require_human_user),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(
        select(Conversation)
        .where(Conversation.user_id == principal.id, Conversation.mode == "chat")
        .order_by(Conversation.updated_at.desc())
    )
    return [
        ConversationSummary(
            conversation_id=str(c.conversation_id),
            title=c.title,
            created_at=c.created_at,
            updated_at=c.updated_at,
            scope=c.scope,
        )
        for c in result.scalars().all()
    ]


@router.post("/chat/conversations", response_model=ConversationSummary)
async def create_conversation(
    body: CreateConversationRequest,
    principal: Principal = Depends(require_human_user),
    session: AsyncSession = Depends(get_session),
):
    await validate_scope_folders(body.scope, session)
    scope_dict = body.scope.model_dump(mode="json", exclude_none=True) if body.scope else {}
    conv = Conversation(user_id=principal.id, title=body.title, scope=scope_dict)
    session.add(conv)
    await session.commit()
    await session.refresh(conv)
    return ConversationSummary(
        conversation_id=str(conv.conversation_id),
        title=conv.title,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        scope=conv.scope,
    )


@router.get("/chat/conversations/{conv_id}", response_model=ConversationDetail)
async def get_conversation(
    conv_id: uuid.UUID,
    principal: Principal = Depends(require_human_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await session.get(Conversation, conv_id)
    if conv is None or conv.user_id != principal.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    msgs_result = await session.execute(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conv_id)
        .order_by(ChatMessage.created_at, ChatMessage.seq)
    )
    all_msgs = msgs_result.scalars().all()

    # Build a lookup of tool_call_id → result summary for enrichment.
    # This uses the already-fetched message set (no extra query), and the
    # idx_messages_conv(conversation_id, created_at, seq) index covers the query.
    tool_results_by_id: dict[str, tuple[str, str]] = {}
    for m in all_msgs:
        if m.role == "tool" and m.tool_call_id and m.content:
            tool_results_by_id[m.tool_call_id] = (summarize_tool_result(m.content), m.content)

    messages = []
    for m in all_msgs:
        tc = m.tool_calls
        # Enrich tool_calls with result summaries so the frontend can
        # display them in disclosure triangles after page reload.
        if tc and isinstance(tc, list):
            tc = _enrich_tool_calls(tc, tool_results_by_id)
        messages.append(
            ChatMessageOut(
                message_id=str(m.message_id),
                role=m.role,
                content=m.content,
                tool_calls=tc,
                tool_call_id=m.tool_call_id,
                rag_context=m.rag_context,
                tokens_used=m.tokens_used,
                model_id=m.model_id,
                context_pct=m.context_pct,
                created_at=m.created_at,
            )
        )

    return ConversationDetail(
        conversation_id=str(conv.conversation_id),
        title=conv.title,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
        scope=conv.scope,
        messages=messages,
    )


@router.delete("/chat/conversations/{conv_id}", status_code=204)
async def delete_conversation(
    conv_id: uuid.UUID,
    principal: Principal = Depends(require_human_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await session.get(Conversation, conv_id)
    if conv is None or conv.user_id != principal.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    await session.delete(conv)
    await session.commit()


@router.get("/chat/conversations/{conv_id}/export")
async def export_conversation(
    conv_id: uuid.UUID,
    principal: Principal = Depends(require_human_user),
    session: AsyncSession = Depends(get_session),
):
    """Export conversation as a Markdown transcript."""
    conv = await session.get(Conversation, conv_id)
    if conv is None or conv.user_id != principal.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    msgs_result = await session.execute(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conv_id)
        .order_by(ChatMessage.created_at, ChatMessage.seq)
    )
    msgs = msgs_result.scalars().all()

    lines: list[str] = [f"# {conv.title}\n"]
    lines.append(f"*Exported {conv.created_at.strftime('%Y-%m-%d %H:%M')}*\n")
    lines.append("---\n")

    for m in msgs:
        if m.role == "tool":
            continue
        if m.role == "user":
            lines.append(f"**You:**\n\n{m.content}\n")
        elif m.role == "assistant":
            model_label = ""
            if m.model_id:
                model_info = get_model(m.model_id)
                model_label = f" *({model_info.name if model_info else m.model_id})*"
            # Strip <think> blocks for export
            content = m.content
            if content.startswith("<think>") and "</think>" in content:
                content = content[content.index("</think>") + len("</think>") :].strip()
            lines.append(f"**Assistant{model_label}:**\n\n{content}\n")

    transcript = "\n".join(lines)
    safe_title = "".join(c if c.isalnum() or c in " -_" else "" for c in conv.title).strip()[:60] or "conversation"
    filename = f"{safe_title}.md"

    from urllib.parse import quote

    encoded_filename = quote(filename)
    return Response(
        content=transcript,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"},
    )


@router.post("/chat/conversations/{conv_id}/messages")
async def send_message(
    conv_id: uuid.UUID,
    body: SendMessageRequest,
    principal: Principal = Depends(require_human_user),
    session: AsyncSession = Depends(get_session),
):
    conv = await session.get(Conversation, conv_id)
    if conv is None or conv.user_id != principal.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    # Block chat while research is running (single local LLM)
    from harbor_clerk.models.research_state import ResearchState

    research_result = await session.execute(select(ResearchState).where(ResearchState.status == "running"))
    if research_result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Research task in progress — chat unavailable until complete",
        )

    # Refresh from config.json so a menubar-side model change between the
    # user clicking Send and this handler running doesn't yield a 503 even
    # though a model is now configured.
    refresh_llm_settings()
    settings = get_settings()
    if not settings.llm_model_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=no_model_message(settings),
        )

    # Update conversation timestamp
    conv.updated_at = func.now()
    await session.commit()

    return StreamingResponse(
        chat_stream(conv_id, body.content, user_id=principal.id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# --- Models ---


@router.get("/chat/models", response_model=list[ModelOut])
async def list_available_models(
    principal: Principal = Depends(require_human_user),
):
    # Pick up changes that happened outside this process — most often
    # the menubar Preferences window writing config.json directly. Without
    # this, the in-memory settings stays at whatever the last activate/
    # deactivate handler set, and the web app's "active" badge sticks to
    # the previous model after a menubar-side switch.
    refresh_llm_settings()
    settings = get_settings()
    downloaded = set(list_downloaded())
    ram = system_ram_bytes()
    yarn = settings.llm_yarn_enabled
    compose = is_compose(settings)

    def here(m) -> tuple[int, bool]:
        # The context the model runs at here, and whether it fits. On a Mac, the launcher's arithmetic, at the
        # context it asks for (the YaRN-extended window when YaRN is on). Under Docker Compose nothing clamps:
        # the server runs at LLM_CONTEXT_TOKENS (#654), and whether that fits is the same arithmetic against the
        # memory this container sees, which is what llama-server can use (the page words it for Docker).
        if compose:
            context = effective_context(m, yarn)
            return context, ram <= 0 or max_context(m, ram, context) >= context
        wanted = requested_context(m, yarn)
        if ram <= 0:
            return wanted, True
        fits = max_context(m, ram, wanted)
        return fits, fits >= wanted

    return [
        ModelOut(
            memory_bytes=memory_bytes(m, here(m)[0] if compose else requested_context(m, yarn)),
            min_ram_gb=min_ram_gb(m, here(m)[0] if compose else requested_context(m, yarn)),
            max_context_here=here(m)[0],
            fits_here=here(m)[1],
            system_ram_gb=round(ram / GIB, 1),
            compose_model_file=settings.llm_model_file if compose else None,
            id=m.id,
            name=m.name,
            size_bytes=m.size_bytes,
            context_window=m.context_window,
            supports_tools=m.supports_tools,
            supports_research=m.supports_research,
            downloaded=m.id in downloaded,
            active=m.id == settings.llm_model_id,
            downloading=is_downloading(m.id),
            yarn_available=m.yarn is not None,
            yarn_extended_context=m.yarn.extended_context if m.yarn else None,
            superseded_by=m.superseded_by,
        )
        for m in list_models()
    ]


@router.post("/chat/models/{model_id}/download", status_code=202)
async def start_model_download(
    model_id: str,
    principal: Principal = Depends(require_admin),
):
    from harbor_clerk.llm.models import get_model

    info = get_model(model_id)
    if info is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown model")

    if get_model_path(model_id) is not None:
        return {"status": "already_downloaded"}

    if is_downloading(model_id):
        return {"status": "already_downloading"}

    # Run download in background thread to avoid blocking
    def _download_with_logging():
        # download_model logs a failed download itself, once, with its traceback, under the reference the
        # progress stream shows (public_error); the only errors it raises without logging are the unknown-model
        # and already-downloading refusals this route has just checked for.
        with contextlib.suppress(Exception):
            download_model(model_id)

    asyncio.get_running_loop().run_in_executor(None, _download_with_logging)

    return {"status": "downloading"}


def _refuse_model_switch_under_compose(model_id: str | None) -> bool:
    """Under Docker Compose, refuse a switch to any model but the one llama-server serves (#654).

    Compose starts llama-server once, with `-m /models/$LLM_MODEL_FILE`, and nothing in the app can restart
    it with another file (the macOS launcher is what does that on a Mac). The active model there is derived
    from LLM_MODEL_FILE on every refresh (`config._apply_model_file`), so an activation would show one model
    while another answered, until the next refresh put it back. Activating the served model is allowed and
    changes nothing. `model_id` None is a deactivation, allowed when no model is active (an empty
    LLM_MODEL_FILE, or its file not downloaded yet), which changes nothing either. Returns True for those
    no-ops, which the route answers without touching anything; False, having done nothing, under the
    macOS app or any run that is not Compose."""
    settings = get_settings()
    if not is_compose(settings):
        return False
    refresh_llm_settings()  # the active model follows the file, which may have arrived since
    model_file = compose_model_file(settings)
    model = get_model(model_id) if model_id else None
    if model is not None and model_file and model.filename == model_file:
        return True
    if model_id is None and not settings.llm_model_id:
        return True
    if model is not None:
        change = f"To use {model.name}, set LLM_MODEL_FILE={model.filename}"
    else:
        change = "To run no local model, set LLM_MODEL_FILE= (empty)"
    served = (
        f"the model is the one llama-server is started with, LLM_MODEL_FILE={model_file}"
        if model_file
        else "no local model is configured (LLM_MODEL_FILE is empty)"
    )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Under Docker Compose {served}. {change} in .env and run `docker compose up -d`.",
    )


def _refuse_deleting_the_served_file(filename: str) -> None:
    """Under Docker Compose, refuse to delete the file llama-server is serving (#654).

    llama-server has it mapped: unlinking frees neither the disk nor the memory while it runs, and the app
    would report no model while that model went on answering. Other models' files can be removed. Under
    the macOS app this does nothing: deleting the active model there clears it, and the launcher stops it."""
    model_file = compose_model_file(get_settings())
    if model_file and filename == model_file:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Under Docker Compose llama-server is serving {model_file} (LLM_MODEL_FILE). To remove it, set "
                "LLM_MODEL_FILE to another model's file, or empty for none, in .env, run `docker compose up -d`, "
                "then delete it."
            ),
        )


@router.put("/chat/models/{model_id}/activate", status_code=200)
async def activate_model(
    model_id: str,
    principal: Principal = Depends(require_admin),
):
    if get_model_path(model_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model not downloaded")
    if _refuse_model_switch_under_compose(model_id):
        # Already the served model: the server runs it, so the memory check (about a Mac) does not apply.
        return {"status": "activated"}
    # A model whose weights alone do not fit this Mac is refused: unified
    # memory would let llama-server allocate it, and the machine, not the
    # server, is what fails. There is no override, because the macOS launcher
    # applies the same arithmetic and would refuse to start it anyway. One
    # that fits at a smaller context than its own is allowed; the launcher
    # clamps the context. When memory cannot be read, nothing is refused.
    settings = get_settings()
    model = get_model(model_id)
    ram = system_ram_bytes()
    if model is not None and ram > 0 and max_context(model, ram) == 0:
        wanted = requested_context(model, settings.llm_yarn_enabled)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{model.name} needs about {min_ram_gb(model, wanted)} GB of memory; this Mac has {ram / GIB:.1f} GB.",
        )
    previous = settings.llm_model_id or ""
    settings.llm_model_id = model_id
    sync_native_config("llm_model_id", model_id)
    # The Swift host's config-watcher is unreliable at distinguishing a
    # llm_model_id change from other settings changes (see prior memory note
    # project_llm_restart_investigation), so a model switch can otherwise
    # leave llama-server still serving the previous model. Force the explicit
    # restart signal whenever the model actually changes.
    if previous != model_id:
        from harbor_clerk.llm.health import request_llm_restart

        request_llm_restart(f"model switch {previous!r} → {model_id!r}")
    return {"status": "activated"}


@router.put("/chat/models/deactivate", status_code=200)
async def deactivate_model(
    principal: Principal = Depends(require_admin),
):
    if _refuse_model_switch_under_compose(None):
        return {"status": "deactivated"}
    settings = get_settings()
    previous = settings.llm_model_id or ""
    settings.llm_model_id = ""
    sync_native_config("llm_model_id", "")
    if previous:
        from harbor_clerk.llm.health import request_llm_restart

        request_llm_restart(f"model deactivated (was {previous!r})")
    return {"status": "deactivated"}


@router.get("/chat/models/status")
async def llm_status(
    _principal: Principal = Depends(require_human_user),
):
    """Lightweight probe of llama-server's health + the summarize backend.

    Returns one of three states the UI uses to drive a "model is
    loading" banner across the model-switch transition:

      - `deactivated`: no model is configured (`settings.llm_model_id`
        is empty). Nothing to load.
      - `loading`: a model IS configured but llama-server isn't
        responding yet. Either it just started and is loading weights
        (~30-60s for a 22 GB model on M-series), or it crashed and
        the auto-restarter is bringing it back.
      - `ready`: llama-server's /health returned 200.

    Probe is bounded to 2s so this endpoint stays fast even when
    llama-server is wedged. The frontend polls it every second or
    two during a model switch.

    Also reports the **summarize** backend separately. The summarize
    pipeline stage can be configured (via the "Always use Apple
    Intelligence for summaries" toggle) to bypass the local LLM and
    use AFM directly — so the Observatory's per-stage label needs to
    reflect AFM, not the unrelated llama-server model that happens to
    be loaded. Three possible backends:
      - `apple-intelligence`: AFM is configured + available
      - `<llm_model_id>`: the active llama-server model
      - `extractive`: heuristic fallback (no LLM, no AFM)
    """
    # See list_available_models — refresh to catch menubar-side writes
    # to config.json that bypass this process.
    refresh_llm_settings()
    settings = get_settings()
    model_id = settings.llm_model_id or None
    info = get_model(model_id) if model_id else None
    model_name = info.name if info else None

    # Llama-server state (existing logic, hoisted out so we can reuse it
    # for the summarize sub-status when the LLM is the summarize backend).
    if not model_id:
        state = "deactivated"
    else:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"{settings.llama_server_url}/health")
                state = "ready" if r.status_code == 200 else "loading"
        except httpx.TransportError as exc:
            # A model swap kills the old server under an open connection: the probe connects, then the read is
            # reset or the response cut short (ReadError, RemoteProtocolError), not refused (#690). Every
            # transport failure means the same thing here, the server is not there yet, so the poller polls on.
            # At debug, because this is polled every second or two through a swap; the type is kept so a URL
            # that can never work (UnsupportedProtocol, ProxyError) is not a silent, permanent "loading".
            logger.debug("llama-server health probe: %s: %s", type(exc).__name__, exc)
            state = "loading"
        except Exception:
            # Anything else is a 500. uvicorn logs the traceback to stderr, which in the native app is the Swift
            # pipe, not the api.log file, so the 500 in #690 left no trace. Log it where the file handler is.
            logger.exception("llama-server health probe failed: %s/health", settings.llama_server_url)
            raise

    # Summarize backend resolution mirrors the precedence in
    # `harbor_clerk.llm.summarize.generate_summary`:
    #   force_afm=true → AFM (or extractive if AFM unavailable)
    #   else LLM model active → LLM
    #   else → AFM (or extractive)
    from harbor_clerk.llm.summarize import _find_apple_summarize_binary

    afm_available = _find_apple_summarize_binary() is not None
    if settings.summary_force_apple_intelligence:
        if afm_available:
            summarize = {"backend": "apple-intelligence", "name": "Apple Intelligence", "state": "ready"}
        else:
            summarize = {
                "backend": "apple-intelligence",
                "name": "Apple Intelligence unavailable",
                "state": "loading",
            }
    elif model_id:
        summarize = {"backend": model_id, "name": model_name, "state": state}
    elif afm_available:
        summarize = {"backend": "apple-intelligence", "name": "Apple Intelligence", "state": "ready"}
    else:
        summarize = {"backend": "extractive", "name": "Extractive", "state": "ready"}

    # Whether the launcher starts the active model on this Mac at all (#709): the Models page's arithmetic
    # (`max_context_here` is 0), so a "loading" that never ends can say why. A memory-budget change can leave
    # an installed app with an active model that no longer fits; the launcher refuses it, and this is how the
    # web app learns that. Only under the native app (`native_config_file` is set, as system.py reads it):
    # on Compose nothing refuses a model, llama-server runs at LLM_CONTEXT_TOKENS (docker-compose.yml), and a
    # host whose memory makes the arithmetic say 0 may still be loading. None there, and when nothing is
    # configured, the registry does not know the id, or memory cannot be read (nothing is refused then).
    does_not_fit_here = None
    ram = system_ram_bytes()
    if settings.native_config_file and info is not None and ram > 0:
        wanted = requested_context(info, settings.llm_yarn_enabled)
        if max_context(info, ram, wanted) == 0:
            does_not_fit_here = {"system_ram_gb": round(ram / GIB, 1), "min_ram_gb": min_ram_gb(info, wanted)}

    return {
        "state": state,
        "model_id": model_id,
        "model_name": model_name,
        "summarize": summarize,
        "does_not_fit_here": does_not_fit_here,
        # Under Compose, what to do when no model is active: download LLM_MODEL_FILE, not activate (#654).
        "setup_hint": no_model_message(settings) if not model_id and is_compose(settings) else None,
        # Under Compose, the LLM_MODEL_FILE value (possibly empty); null elsewhere. The Models page reads it to
        # hide Activate and YaRN, which do not apply there, and to say what chooses the model.
        "compose_model_file": settings.llm_model_file if is_compose(settings) else None,
    }


@router.put("/chat/models/yarn", status_code=200)
async def toggle_yarn(
    principal: Principal = Depends(require_admin),
    enabled: bool = True,
):
    settings = get_settings()
    settings.llm_yarn_enabled = enabled
    sync_native_config("llm_yarn_enabled", enabled)
    return {"status": "enabled" if enabled else "disabled", "yarn_enabled": enabled}


@router.get("/chat/models/yarn", status_code=200)
async def get_yarn_status(
    principal: Principal = Depends(require_human_user),
):
    refresh_llm_settings()
    settings = get_settings()
    return {"yarn_enabled": settings.llm_yarn_enabled}


@router.put("/chat/models/summary-afm", status_code=200)
async def toggle_summary_force_afm(
    principal: Principal = Depends(require_admin),
    enabled: bool = True,
):
    """Toggle "Always use Apple Intelligence for summaries". When enabled,
    the summarize pipeline stage skips the local LLM and goes straight to
    AFM (or extractive fallback if AFM unavailable). doc_type and chat
    still use the active LLM model."""
    settings = get_settings()
    settings.summary_force_apple_intelligence = enabled
    sync_native_config("summary_force_apple_intelligence", enabled)
    return {
        "status": "enabled" if enabled else "disabled",
        "summary_force_apple_intelligence": enabled,
    }


@router.get("/chat/models/summary-afm", status_code=200)
async def get_summary_force_afm(
    principal: Principal = Depends(require_human_user),
):
    refresh_llm_settings()
    settings = get_settings()
    return {"summary_force_apple_intelligence": settings.summary_force_apple_intelligence}


@router.delete("/chat/models/{model_id}", status_code=204)
async def remove_model(
    model_id: str,
    principal: Principal = Depends(require_admin),
):
    model = get_model(model_id)
    if model is not None:
        _refuse_deleting_the_served_file(model.filename)
    if not delete_model(model_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Model not found or not downloaded",
        )

    # If this was the active model, clear it
    settings = get_settings()
    if settings.llm_model_id == model_id:
        settings.llm_model_id = ""
        sync_native_config("llm_model_id", "")


@router.get("/chat/models/orphaned")
async def list_orphaned_models(
    principal: Principal = Depends(require_human_user),
):
    """List GGUF files on disk that aren't in the current model registry."""
    return list_orphaned()


@router.delete("/chat/models/orphaned/{filename}", status_code=204)
async def remove_orphaned_model(
    filename: str,
    principal: Principal = Depends(require_admin),
):
    _refuse_deleting_the_served_file(filename)
    if not delete_orphaned(filename):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Orphaned model not found",
        )


@router.get("/chat/models/download-progress")
async def download_progress_stream(
    principal: Principal = Depends(require_human_user),
):
    """SSE stream for model download progress via in-memory polling."""
    import json

    async def event_generator():
        prev_active: set[str] = set()
        errored: set[str] = set()
        try:
            while True:
                entries = get_download_status()
                current_active: set[str] = set()
                for entry in entries:
                    yield f"data: {json.dumps(entry)}\n\n"
                    if entry["status"] == "downloading":
                        current_active.add(entry["model_id"])
                    elif entry["status"] == "error":
                        errored.add(entry["model_id"])
                # Detect completions: was downloading, now gone (and not errored)
                for model_id in prev_active - current_active - errored:
                    yield f"data: {json.dumps({'model_id': model_id, 'status': 'complete', 'progress': 100})}\n\n"
                prev_active = current_active
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
