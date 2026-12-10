"""OAuth 2.1 endpoints — registration, authorize, token, revoke, well-known metadata, management."""

import html
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from harbor_clerk.api.deps import Principal, require_admin
from harbor_clerk.api.routes.auth import _is_secure_request
from harbor_clerk.auth import verify_password
from harbor_clerk.config import get_settings, sync_native_config
from harbor_clerk.db import get_session
from harbor_clerk.models import OAuthClient, OAuthCode, OAuthToken
from harbor_clerk.models.user import User
from harbor_clerk.oauth import (
    CONSENT_CSRF_MAX_AGE_SECONDS,
    consent_csrf_cookie_name,
    consent_csrf_valid,
    create_authorization_code,
    get_client,
    issue_consent_csrf,
    issue_tokens,
    redirect_uri_problem,
    redirect_uri_refusal,
    redirect_with,
    refresh_access_token,
    register_client,
    registered_redirect_uri,
    revoke_token,
    verify_client_secret,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["oauth"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require_public_url() -> str:
    """Return settings.public_url or raise 503 if not configured."""
    settings = get_settings()
    if not settings.public_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="public_url is not configured",
        )
    return settings.public_url.rstrip("/")


def _consent_html(
    client_name: str,
    scope: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    code_challenge_method: str,
    csrf_token: str,
    error: str | None = None,
) -> str:
    """Render the server-side consent / login page."""
    # Escape all user-controlled values to prevent XSS
    e_client_name = html.escape(client_name or "Unknown application")
    e_scope = html.escape(scope)
    e_client_id = html.escape(client_id)
    e_redirect_uri = html.escape(redirect_uri)
    e_state = html.escape(state)
    e_code_challenge = html.escape(code_challenge)
    e_code_challenge_method = html.escape(code_challenge_method)
    e_csrf_token = html.escape(csrf_token)

    error_block = ""
    if error:
        error_block = f'<div class="error">{html.escape(error)}</div>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize — Harbor Clerk</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #f5f5f5; margin: 0; display: flex; justify-content: center; align-items: center;
         min-height: 100vh; }}
  .card {{ background: #fff; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,.1);
           padding: 2rem; max-width: 420px; width: 100%; }}
  h1 {{ font-size: 1.25rem; margin: 0 0 .25rem; color: #111; }}
  .subtitle {{ color: #666; font-size: .875rem; margin-bottom: 1.5rem; }}
  .client {{ background: #f0f4ff; border-radius: 8px; padding: .75rem 1rem; margin-bottom: 1.25rem; }}
  .client strong {{ color: #333; }}
  .scope {{ color: #555; font-size: .85rem; }}
  label {{ display: block; font-size: .875rem; color: #333; margin-bottom: .25rem; font-weight: 500; }}
  input[type=email], input[type=password] {{ width: 100%; padding: .5rem .75rem; border: 1px solid #ccc;
         border-radius: 6px; font-size: .95rem; margin-bottom: .75rem; box-sizing: border-box; }}
  .actions {{ display: flex; gap: .75rem; margin-top: 1rem; }}
  button {{ flex: 1; padding: .6rem; border: none; border-radius: 6px; font-size: .95rem;
           cursor: pointer; font-weight: 500; }}
  .btn-allow {{ background: #2563eb; color: #fff; }}
  .btn-allow:hover {{ background: #1d4ed8; }}
  .btn-deny {{ background: #e5e7eb; color: #333; }}
  .btn-deny:hover {{ background: #d1d5db; }}
  .error {{ background: #fef2f2; color: #b91c1c; border: 1px solid #fecaca; border-radius: 6px;
           padding: .5rem .75rem; margin-bottom: 1rem; font-size: .875rem; }}
</style>
</head>
<body>
<div class="card">
  <h1>Harbor Clerk</h1>
  <p class="subtitle">An application is requesting access to your account.</p>
  <div class="client">
    <strong>{e_client_name}</strong><br>
    <span class="scope">Permissions: {e_scope}</span>
  </div>
  {error_block}
  <form method="post" action="/oauth/authorize">
    <input type="hidden" name="client_id" value="{e_client_id}">
    <input type="hidden" name="redirect_uri" value="{e_redirect_uri}">
    <input type="hidden" name="state" value="{e_state}">
    <input type="hidden" name="scope" value="{e_scope}">
    <input type="hidden" name="code_challenge" value="{e_code_challenge}">
    <input type="hidden" name="code_challenge_method" value="{e_code_challenge_method}">
    <input type="hidden" name="csrf_token" value="{e_csrf_token}">
    <label for="email">Email</label>
    <input type="email" id="email" name="email" required autocomplete="email">
    <label for="password">Password</label>
    <input type="password" id="password" name="password" required autocomplete="current-password">
    <div class="actions">
      <button type="submit" name="action" value="deny" class="btn-deny">Deny</button>
      <button type="submit" name="action" value="authorize" class="btn-allow">Authorize</button>
    </div>
  </form>
</div>
</body>
</html>"""


def _consent_fields(
    client_id: str, redirect_uri: str, state: str, scope: str, code_challenge: str, code_challenge_method: str
) -> tuple[str, ...]:
    """What a consent token is bound to: everything the form posts back except the credentials and the action."""
    return (client_id, redirect_uri, state, scope, code_challenge, code_challenge_method)


def _consent_response(
    request: Request,
    *,
    client_name: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    scope: str,
    code_challenge: str,
    code_challenge_method: str,
    error: str | None = None,
) -> HTMLResponse:
    """The consent page with a fresh CSRF token, and the cookie it is bound to."""
    fields = _consent_fields(client_id, redirect_uri, state, scope, code_challenge, code_challenge_method)
    nonce, token = issue_consent_csrf(fields)
    response = HTMLResponse(
        _consent_html(
            client_name=client_name,
            scope=scope,
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            csrf_token=token,
            error=error,
        )
    )
    response.set_cookie(
        key=consent_csrf_cookie_name(fields),
        value=nonce,
        max_age=CONSENT_CSRF_MAX_AGE_SECONDS,
        path="/oauth",
        httponly=True,
        secure=_is_secure_request(request),
        samesite="strict",
    )
    return response


def _consent_redirect(request: Request, url: str, cookie_name: str) -> RedirectResponse:
    """The redirect that ends a consent: this form's cookie is spent with it, and only this form's."""
    response = RedirectResponse(url=url, status_code=302)
    response.delete_cookie(
        cookie_name, path="/oauth", secure=_is_secure_request(request), httponly=True, samesite="strict"
    )
    return response


# ---------------------------------------------------------------------------
# Well-known metadata
# ---------------------------------------------------------------------------


@router.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource():
    public_url = _require_public_url()
    return {"resource": public_url, "authorization_servers": [public_url]}


@router.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server():
    public_url = _require_public_url()
    return {
        "issuer": public_url,
        "authorization_endpoint": f"{public_url}/oauth/authorize",
        "token_endpoint": f"{public_url}/oauth/token",
        "registration_endpoint": f"{public_url}/oauth/register",
        "revocation_endpoint": f"{public_url}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["client_secret_post"],
        "scopes_supported": ["mcp"],
        "service_documentation": f"{public_url}/docs",
    }


# ---------------------------------------------------------------------------
# Dynamic client registration
# ---------------------------------------------------------------------------


# TODO: rate-limit registration (10/hr per IP)
@router.post("/oauth/register", status_code=status.HTTP_201_CREATED)
async def oauth_register(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    body = await request.json()
    redirect_uris = body.get("redirect_uris")
    if not redirect_uris or not isinstance(redirect_uris, list):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect_uris is required and must be a non-empty list",
        )
    for position, uri in enumerate(redirect_uris):
        problem = redirect_uri_problem(uri)
        if problem is not None:
            # The URI itself is not echoed back.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"redirect_uris[{position}] is not allowed: {problem}",
            )

    client, raw_secret = await register_client(
        session,
        redirect_uris=redirect_uris,
        client_name=body.get("client_name"),
        client_uri=body.get("client_uri"),
        grant_types=body.get("grant_types"),
        response_types=body.get("response_types"),
        scope=body.get("scope", "mcp"),
    )
    await session.commit()

    return JSONResponse(
        status_code=201,
        content={
            "client_id": str(client.client_id),
            "client_secret": raw_secret,
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": client.grant_types,
            "response_types": client.response_types,
            "scope": client.scope,
            "client_id_issued_at": int(client.created_at.timestamp()) if client.created_at else 0,
        },
    )


# ---------------------------------------------------------------------------
# Authorization endpoint
# ---------------------------------------------------------------------------


@router.get("/oauth/authorize", response_class=HTMLResponse)
async def oauth_authorize_get(
    request: Request,
    response_type: str = Query(...),
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    state: str = Query(""),
    scope: str = Query("mcp"),
    code_challenge: str = Query(...),
    code_challenge_method: str = Query("S256"),
    session: AsyncSession = Depends(get_session),
):
    # Validate client
    try:
        cid = uuid.UUID(client_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid client_id")

    client = await get_client(session, cid)
    if client is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown client_id")
    target = registered_redirect_uri(client, redirect_uri)
    if target is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=redirect_uri_refusal(client, redirect_uri))
    if response_type != "code":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported response_type")
    if code_challenge_method != "S256":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Only S256 code_challenge_method is supported"
        )

    return _consent_response(
        request,
        client_name=client.client_name or "",
        client_id=client_id,
        redirect_uri=target,
        state=state,
        scope=scope,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
    )


@router.post("/oauth/authorize")
async def oauth_authorize_post(
    request: Request,
    action: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    state: str = Form(""),
    scope: str = Form("mcp"),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form("S256"),
    email: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    # Validate client
    try:
        cid = uuid.UUID(client_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid client_id")

    client = await get_client(session, cid)
    if client is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown client_id")
    # Every redirect below goes to the stored, checked URI, never to the request's string.
    target = registered_redirect_uri(client, redirect_uri)
    if target is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=redirect_uri_refusal(client, redirect_uri))

    # Both answers need the token the consent page issued to this browser for this request: without it a
    # page on another site could post a deny (a redirect from here) or try passwords. No redirect on refusal.
    fields = _consent_fields(client_id, target, state, scope, code_challenge, code_challenge_method)
    cookie_name = consent_csrf_cookie_name(fields)
    if not consent_csrf_valid(request.cookies.get(cookie_name), csrf_token, fields):
        return HTMLResponse(
            "<!DOCTYPE html><title>Authorize — Harbor Clerk</title><p>This authorization form has expired or did "
            "not come from Harbor Clerk. Start again from the application that sent you here.</p>",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    # Deny → redirect with error
    if action == "deny":
        return _consent_redirect(
            request, redirect_with(target, {"error": "access_denied", "state": state}), cookie_name
        )

    def _again(error: str) -> HTMLResponse:
        return _consent_response(
            request,
            client_name=client.client_name or "",
            client_id=client_id,
            redirect_uri=target,
            state=state,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            error=error,
        )

    # Authorize → authenticate user
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user is None or not verify_password(password, user.password_hash):
        return _again("Invalid email or password")

    if user.role.value != "admin":
        return _again("Only admin users can authorize OAuth clients")

    # Create authorization code
    raw_code = await create_authorization_code(
        session,
        client_id=cid,
        user_id=user.user_id,
        redirect_uri=target,
        scope=scope,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
    )
    await session.commit()

    return _consent_redirect(request, redirect_with(target, {"code": raw_code, "state": state}), cookie_name)


# ---------------------------------------------------------------------------
# Token endpoint
# ---------------------------------------------------------------------------


@router.post("/oauth/token")
async def oauth_token(
    grant_type: str = Form(...),
    code: str | None = Form(None),
    redirect_uri: str | None = Form(None),
    code_verifier: str | None = Form(None),
    refresh_token: str | None = Form(None),
    client_id: str = Form(...),
    client_secret: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    # Authenticate client
    try:
        cid = uuid.UUID(client_id)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "invalid_client"})

    client = await get_client(session, cid)
    if client is None or not verify_client_secret(client_secret, client):
        return JSONResponse(status_code=401, content={"error": "invalid_client"})

    if grant_type == "authorization_code":
        if not code or not redirect_uri or not code_verifier:
            return JSONResponse(status_code=400, content={"error": "invalid_request"})

        from harbor_clerk.oauth import validate_authorization_code

        auth_code = await validate_authorization_code(
            session,
            code=code,
            client_id=cid,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
        if auth_code is None:
            return JSONResponse(status_code=400, content={"error": "invalid_grant"})

        tokens = await issue_tokens(
            session,
            client_id=cid,
            user_id=auth_code.user_id,
            scope=auth_code.scope,
        )
        await session.commit()
        return tokens

    elif grant_type == "refresh_token":
        if not refresh_token:
            return JSONResponse(status_code=400, content={"error": "invalid_request"})

        tokens = await refresh_access_token(
            session,
            refresh_token=refresh_token,
            client_id=cid,
        )
        if tokens is None:
            return JSONResponse(status_code=400, content={"error": "invalid_grant"})

        await session.commit()
        return tokens

    else:
        return JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})


# ---------------------------------------------------------------------------
# Revocation (RFC 7009)
# ---------------------------------------------------------------------------


@router.post("/oauth/revoke")
async def oauth_revoke(
    token: str = Form(...),
    token_type_hint: str | None = Form(None),
    session: AsyncSession = Depends(get_session),
):
    await revoke_token(session, token=token, token_type_hint=token_type_hint)
    await session.commit()
    # Always 200 per RFC 7009
    return JSONResponse(status_code=200, content={})


# ---------------------------------------------------------------------------
# Management API — admin-only, used by the Integrations frontend page
# ---------------------------------------------------------------------------


class OAuthSettingsUpdate(BaseModel):
    public_url: str | None = None
    oauth_refresh_token_days: int | None = None

    @field_validator("oauth_refresh_token_days")
    @classmethod
    def _valid_refresh_days(cls, v: int | None) -> int | None:
        if v is not None and v not in (30, 60, 90, 120, 365):
            raise ValueError("oauth_refresh_token_days must be one of 30, 60, 90, 120, 365")
        return v


@router.get("/api/integrations/connections")
async def list_connections(
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    """List active OAuth client connections with aggregated token info."""
    result = await session.execute(
        select(
            OAuthClient.client_id,
            OAuthClient.client_name,
            OAuthClient.client_uri,
            OAuthClient.created_at,
            func.max(OAuthToken.last_used_at).label("last_used_at"),
            func.bool_or(
                (OAuthToken.revoked.is_(False)) & (OAuthToken.refresh_token_expires_at > datetime.now(UTC))
            ).label("is_active"),
        )
        .outerjoin(OAuthToken, OAuthClient.client_id == OAuthToken.client_id)
        .group_by(OAuthClient.client_id)
        .order_by(OAuthClient.created_at.desc())
    )
    rows = result.all()

    connections = []
    for row in rows:
        connections.append(
            {
                "client_id": str(row.client_id),
                "client_name": row.client_name,
                "client_uri": row.client_uri,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
                "is_active": bool(row.is_active) if row.is_active is not None else False,
            }
        )

    return connections


@router.delete("/api/integrations/connections/{client_id}")
async def delete_connection(
    client_id: uuid.UUID,
    admin: Principal = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> dict[str, bool]:
    """Revoke all tokens for a client, delete codes, delete the client itself."""
    # Verify client exists
    client = await session.get(OAuthClient, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found")

    # Delete tokens, codes, then client
    await session.execute(delete(OAuthToken).where(OAuthToken.client_id == client_id))
    await session.execute(delete(OAuthCode).where(OAuthCode.client_id == client_id))
    await session.delete(client)
    await session.commit()

    logger.info("Deleted OAuth client and all associated tokens/codes")
    return {"ok": True}


@router.get("/api/integrations/settings")
async def get_integration_settings(
    admin: Principal = Depends(require_admin),
) -> dict[str, Any]:
    """Return current OAuth settings."""
    s = get_settings()
    return {
        "public_url": s.public_url,
        "oauth_refresh_token_days": s.oauth_refresh_token_days,
    }


@router.put("/api/integrations/settings")
async def update_integration_settings(
    body: OAuthSettingsUpdate,
    admin: Principal = Depends(require_admin),
) -> dict[str, bool]:
    """Update OAuth settings (mutates singleton, syncs native config)."""
    s = get_settings()

    if body.public_url is not None:
        s.public_url = body.public_url
        sync_native_config("public_url", body.public_url)

    if body.oauth_refresh_token_days is not None:
        s.oauth_refresh_token_days = body.oauth_refresh_token_days
        sync_native_config("oauth_refresh_token_days", body.oauth_refresh_token_days)

    return {"ok": True}
