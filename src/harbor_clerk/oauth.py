"""OAuth 2.1 authorization server core — tokens, codes, PKCE, client registration."""

import hashlib
import hmac
import ipaddress
import re
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

from authlib.oauth2.rfc7636 import create_s256_code_challenge
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from harbor_clerk.config import get_settings
from harbor_clerk.models.oauth_client import OAuthClient
from harbor_clerk.models.oauth_code import OAuthCode
from harbor_clerk.models.oauth_token import OAuthToken

# ---------------------------------------------------------------------------
# Token / secret helpers
# ---------------------------------------------------------------------------


def generate_token() -> str:
    """Generate a 64-char hex token (32 random bytes)."""
    return secrets.token_hex(32)


def generate_client_secret() -> str:
    """Generate a URL-safe base64 client secret (48 random bytes)."""
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    """SHA-256 hex digest — same pattern as API key hashing in auth.py."""
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


def _verify_code_challenge(verifier: str, challenge: str, method: str) -> bool:
    """Verify a PKCE code challenge. Only S256 is supported (OAuth 2.1).

    Uses authlib's RFC 7636 implementation for the S256 computation.
    """
    if method != "S256":
        return False
    return secrets.compare_digest(create_s256_code_challenge(verifier), challenge)


# ---------------------------------------------------------------------------
# Redirect URIs
# ---------------------------------------------------------------------------

# Schemes a browser would run, read locally or render inline rather than hand to a client.
_FORBIDDEN_REDIRECT_SCHEMES = frozenset({"javascript", "vbscript", "data", "blob", "file", "filesystem", "about"})
_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*")
_REDIRECT_URI_MAX_CHARS = 2000


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# Where a self-hosted client may listen over plain http: private, link-local and CGNAT (Tailscale) ranges.
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "fc00::/7",
        "fe80::/10",
    )
)
_PRIVATE_NAME_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa", ".ts.net")


def _single_label_ipv4(label: str) -> ipaddress.IPv4Address | None:
    """The IPv4 address a browser reads a one-label host as (WHATWG URL: ``134744072``, ``0x08080808``,
    ``010`` octal, ``0``), or None when it is not a number a browser would accept."""
    if label[:2] == "0x":
        base, digits = 16, label[2:]
    elif len(label) > 1 and label.startswith("0"):
        base, digits = 8, label[1:]
    else:
        base, digits = 10, label
    if len(digits) > 32:  # far beyond 2**32 in any base: refuse before converting
        return None
    try:
        value = int(digits or "0", base)
    except ValueError:
        return None
    return ipaddress.IPv4Address(value) if value <= 0xFFFFFFFF else None


def _is_private_network_host(host: str) -> bool:
    """A host on the operator's own network: an IP in a private, link-local or CGNAT range, a name under a
    local-only suffix (``.local``, ``.lan``, ``.internal``, ``.home.arpa``) or the tailnet's ``.ts.net``, or a
    single-label name. A public DNS name or a public IP is not. A single label that is all digits or starts
    with ``0x`` is not a name: a browser reads it as an IPv4 address, so it is judged as one (or refused)."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        name = host.rstrip(".").lower()
        if not name:
            return False
        if "." not in name and ((name.isascii() and name.isdigit()) or name.startswith("0x")):
            numeric = _single_label_ipv4(name)
            return numeric is not None and (numeric.is_loopback or _in_private_network(numeric))
        return "." not in name or name.endswith(_PRIVATE_NAME_SUFFIXES)
    return _in_private_network(address)


def _in_private_network(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(address in network for network in _PRIVATE_NETWORKS if network.version == address.version)


def redirect_uri_problem(uri: object) -> str | None:
    """Why ``uri`` cannot be a registered redirect URI, or None when it can.

    An OAuth redirect URI is absolute (RFC 6749 §3.1.2), so a same-origin path
    is not one. Allowed: ``https`` to any host; ``http`` to a loopback host (RFC
    8252 §7.3) or a private-network one (``_is_private_network_host``: a
    self-hosted client on the LAN or a tailnet, which worked before this check;
    PKCE S256 is mandatory either way), never to a public host; and a native
    app's private-use scheme (RFC 8252 §7.1, e.g.
    ``cursor://``). Refused: anything relative or scheme-relative (``//host``),
    a backslash, whitespace or control character (parsers disagree on them), a
    fragment, credentials in the authority, and a scheme a browser would execute
    or read locally (``javascript:``, ``data:``, ``file:``...).
    """
    if not isinstance(uri, str) or not uri:
        return "not a string"
    if len(uri) > _REDIRECT_URI_MAX_CHARS:
        return "too long"
    if "\\" in uri or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uri):
        return "contains a backslash, whitespace or a control character"
    try:
        parts = urlsplit(uri)
        host = parts.hostname or ""
    except ValueError:
        return "not a URI"
    scheme = parts.scheme.lower()
    if not scheme or not _SCHEME_RE.fullmatch(scheme):
        return "not absolute"
    if scheme in _FORBIDDEN_REDIRECT_SCHEMES:
        return f"the {scheme}: scheme is not allowed"
    if "#" in uri:
        return "has a fragment"
    if "@" in parts.netloc:
        return "has credentials in it"
    # A browser decodes %2e and maps ideographic and fullwidth full stops to "." before resolving, so
    # "evil%2ecom" or "evil。com" is a public name to it while Python sees one private-looking label.
    if "%" in parts.netloc or not parts.netloc.isascii():
        return "the host has a percent-escape or a non-ASCII character"
    if scheme in ("http", "https"):
        if not host:
            return "has no host"
        if scheme == "http" and not (_is_loopback_host(host) or _is_private_network_host(host)):
            return "plain http is allowed to a loopback or private-network host only, not a public one"
    return None


def registered_redirect_uri(client: OAuthClient, requested: str) -> str | None:
    """The client's registered redirect URI that ``requested`` names exactly, or None.

    The value returned is the stored one, never the request's, and it is checked
    again here: a client registered before registration checked its URIs is held
    to the same rule at the point of redirecting.
    """
    for registered in client.redirect_uris or ():
        if registered == requested and redirect_uri_problem(registered) is None:
            return registered
    return None


def redirect_uri_refusal(client: OAuthClient, requested: str) -> str:
    """The 400's detail when ``registered_redirect_uri`` finds nothing: not registered, or registered before
    the rule and refused by it now. A client registered with ``http://<LAN host>/cb`` must learn why, not read
    "not registered" for a URI it did register."""
    for registered in client.redirect_uris or ():
        if registered == requested:
            problem = redirect_uri_problem(registered)
            if problem is not None:
                return (
                    f"redirect_uri is registered but no longer allowed: {problem}. Re-register the client with an "
                    "https redirect URI (plain http is allowed to a loopback or private-network host only)."
                )
    return "redirect_uri not registered"


def redirect_with(uri: str, params: dict[str, str]) -> str:
    """``uri`` with ``params`` added to its query, keeping a query it already has (RFC 6749 §4.1.2).

    ``uri`` is a registered one, so it has no fragment: a ``?`` in it starts its query.
    Appended, never parsed and rebuilt, so the parameters cannot change where it points.
    """
    if "?" not in uri:
        separator = "?"
    elif uri.endswith(("?", "&")):
        separator = ""
    else:
        separator = "&"
    return f"{uri}{separator}{urlencode(params)}"


# ---------------------------------------------------------------------------
# Consent form CSRF
# ---------------------------------------------------------------------------

# The consent page is public (it asks for the password), so a token that is only signed could be fetched by
# anyone and replayed from another site. The token is therefore bound to the browser too: rendering the page
# sets a random nonce in a SameSite=Strict, HttpOnly cookie, and the form's token is an HMAC over that nonce,
# the time and the authorize request it was issued for. A POST must carry both, within the lifetime.
CONSENT_CSRF_COOKIE = "hc_oauth_csrf"  # the prefix: each authorize request has its own cookie
CONSENT_CSRF_MAX_AGE_SECONDS = 600
_CONSENT_CSRF_TIME_DIGITS = 12  # a Unix time in seconds, with room to spare
_CONSENT_CSRF_DOMAIN = b"harbor-clerk oauth consent csrf v1\0"


def _consent_mac(nonce: str, issued_at: int, request_fields: tuple[str, ...]) -> str:
    key = hashlib.sha256(_CONSENT_CSRF_DOMAIN + get_settings().secret_key.encode()).digest()
    message = "\0".join((nonce, str(issued_at), *request_fields)).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def consent_csrf_cookie_name(request_fields: tuple[str, ...]) -> str:
    """The cookie for one authorize request: the prefix and a short digest of the request it is bound to.

    One fixed name let a second authorize tab overwrite the first tab's nonce, so the first form was refused.
    """
    digest = hashlib.sha256("\0".join(request_fields).encode()).hexdigest()[:16]
    return f"{CONSENT_CSRF_COOKIE}_{digest}"


def issue_consent_csrf(request_fields: tuple[str, ...], *, now: float | None = None) -> tuple[str, str]:
    """A fresh ``(cookie nonce, form token)`` pair for a consent page showing ``request_fields``."""
    nonce = secrets.token_urlsafe(32)
    issued_at = int(time.time() if now is None else now)
    return nonce, f"{issued_at}.{_consent_mac(nonce, issued_at, request_fields)}"


def consent_csrf_valid(
    cookie_nonce: str | None, token: str | None, request_fields: tuple[str, ...], *, now: float | None = None
) -> bool:
    """Whether ``token`` was issued to the browser holding ``cookie_nonce`` for exactly ``request_fields``,
    no more than ``CONSENT_CSRF_MAX_AGE_SECONDS`` ago."""
    if not cookie_nonce or not token:
        return False
    issued_text, _, mac = token.partition(".")
    # ASCII digits only ("²".isdigit() is True, and int() refuses it), and a Unix time's length: a long digit
    # string overflows the float subtraction or hits int()'s digit limit. Anything else is just invalid (403).
    if (
        not (issued_text.isascii() and issued_text.isdigit() and len(issued_text) <= _CONSENT_CSRF_TIME_DIGITS)
        or not mac
    ):
        return False
    issued_at = int(issued_text)
    age = (time.time() if now is None else now) - issued_at
    if not 0 <= age <= CONSENT_CSRF_MAX_AGE_SECONDS:
        return False
    return hmac.compare_digest(mac, _consent_mac(cookie_nonce, issued_at, request_fields))


# ---------------------------------------------------------------------------
# Client registration
# ---------------------------------------------------------------------------


async def register_client(
    db: AsyncSession,
    *,
    redirect_uris: list[str],
    client_name: str | None = None,
    client_uri: str | None = None,
    grant_types: list[str] | None = None,
    response_types: list[str] | None = None,
    scope: str = "mcp",
) -> tuple[OAuthClient, str]:
    """Create an OAuth client with a hashed secret.

    Returns (client, raw_secret) so the caller can display the secret once.
    """
    raw_secret = generate_client_secret()
    client = OAuthClient(
        client_id=uuid.uuid4(),
        client_secret_hash=hash_token(raw_secret),
        client_name=client_name,
        redirect_uris=redirect_uris,
        grant_types=grant_types or ["authorization_code", "refresh_token"],
        response_types=response_types or ["code"],
        scope=scope,
        client_uri=client_uri,
    )
    db.add(client)
    await db.flush()
    return client, raw_secret


# ---------------------------------------------------------------------------
# Authorization codes
# ---------------------------------------------------------------------------


async def create_authorization_code(
    db: AsyncSession,
    *,
    client_id: uuid.UUID,
    user_id: uuid.UUID,
    redirect_uri: str,
    scope: str,
    code_challenge: str,
    code_challenge_method: str = "S256",
) -> str:
    """Create an authorization code record (expires in 10 min).

    Returns the raw code string.
    """
    raw_code = generate_token()
    code = OAuthCode(
        code_hash=hash_token(raw_code),
        client_id=client_id,
        user_id=user_id,
        redirect_uri=redirect_uri,
        scope=scope,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db.add(code)
    await db.flush()
    return raw_code


async def validate_authorization_code(
    db: AsyncSession,
    *,
    code: str,
    client_id: uuid.UUID,
    redirect_uri: str,
    code_verifier: str,
) -> OAuthCode | None:
    """Validate an authorization code.

    Checks hash match, expiry, client_id, redirect_uri, PKCE, and marks used.
    Returns None on any failure.
    """
    code_hash = hash_token(code)
    result = await db.execute(select(OAuthCode).where(OAuthCode.code_hash == code_hash))
    record = result.scalar_one_or_none()
    if record is None:
        return None
    if record.used:
        return None
    if record.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        return None
    if record.client_id != client_id:
        return None
    if record.redirect_uri != redirect_uri:
        return None
    if not _verify_code_challenge(code_verifier, record.code_challenge, record.code_challenge_method):
        return None

    # Mark as used
    record.used = True
    await db.flush()
    return record


# ---------------------------------------------------------------------------
# Token issuance
# ---------------------------------------------------------------------------


async def issue_tokens(
    db: AsyncSession,
    *,
    client_id: uuid.UUID,
    user_id: uuid.UUID,
    scope: str,
) -> dict:
    """Issue an access + refresh token pair.

    Returns a dict matching the OAuth token response shape.
    """
    settings = get_settings()
    raw_access = generate_token()
    raw_refresh = generate_token()

    access_expires = datetime.now(UTC) + timedelta(minutes=settings.oauth_access_token_minutes)
    refresh_expires = datetime.now(UTC) + timedelta(days=settings.oauth_refresh_token_days)

    token = OAuthToken(
        access_token_hash=hash_token(raw_access),
        refresh_token_hash=hash_token(raw_refresh),
        client_id=client_id,
        user_id=user_id,
        scope=scope,
        access_token_expires_at=access_expires,
        refresh_token_expires_at=refresh_expires,
    )
    db.add(token)
    await db.flush()

    return {
        "access_token": raw_access,
        "token_type": "Bearer",
        "expires_in": settings.oauth_access_token_minutes * 60,
        "refresh_token": raw_refresh,
        "scope": scope,
    }


async def refresh_access_token(
    db: AsyncSession,
    *,
    refresh_token: str,
    client_id: uuid.UUID,
) -> dict | None:
    """Validate a refresh token and rotate: revoke old pair, issue new pair.

    Returns None on failure.
    """
    refresh_hash = hash_token(refresh_token)
    result = await db.execute(
        select(OAuthToken).where(
            OAuthToken.refresh_token_hash == refresh_hash,
            OAuthToken.client_id == client_id,
            OAuthToken.revoked.is_(False),
        )
    )
    record = result.scalar_one_or_none()
    if record is None:
        return None

    # Check refresh token expiry
    if record.refresh_token_expires_at is None:
        return None
    if record.refresh_token_expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        return None

    # Revoke old token pair (rotation)
    record.revoked = True
    await db.flush()

    # Issue new pair
    return await issue_tokens(
        db,
        client_id=record.client_id,
        user_id=record.user_id,
        scope=record.scope,
    )


# ---------------------------------------------------------------------------
# Token validation (for MCP middleware)
# ---------------------------------------------------------------------------


async def validate_access_token(
    db: AsyncSession,
    token: str,
) -> tuple[uuid.UUID, str] | None:
    """Look up an access token by hash, check expiry + not revoked.

    Updates last_used_at on success. Returns (user_id, role) or None.
    """
    from harbor_clerk.models.user import User

    access_hash = hash_token(token)
    result = await db.execute(
        select(OAuthToken, User.role)
        .join(User, OAuthToken.user_id == User.user_id)
        .where(
            OAuthToken.access_token_hash == access_hash,
            OAuthToken.revoked.is_(False),
        )
    )
    row = result.one_or_none()
    if row is None:
        return None

    oauth_token, role = row
    if oauth_token.access_token_expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
        return None

    # Update last_used_at
    await db.execute(
        update(OAuthToken).where(OAuthToken.token_id == oauth_token.token_id).values(last_used_at=datetime.now(UTC))
    )
    await db.flush()

    return oauth_token.user_id, role.value if hasattr(role, "value") else role


# ---------------------------------------------------------------------------
# Revocation
# ---------------------------------------------------------------------------


async def revoke_token(
    db: AsyncSession,
    *,
    token: str,
    token_type_hint: str | None = None,
) -> bool:
    """Revoke a token (access or refresh).

    Tries access hash first (unless hinted as refresh), then refresh hash.
    Returns True if found and revoked.
    """
    token_hash = hash_token(token)

    # Determine lookup order based on hint
    if token_type_hint == "refresh_token":
        lookups = [
            OAuthToken.refresh_token_hash == token_hash,
            OAuthToken.access_token_hash == token_hash,
        ]
    else:
        lookups = [
            OAuthToken.access_token_hash == token_hash,
            OAuthToken.refresh_token_hash == token_hash,
        ]

    for condition in lookups:
        result = await db.execute(select(OAuthToken).where(condition, OAuthToken.revoked.is_(False)))
        record = result.scalar_one_or_none()
        if record is not None:
            record.revoked = True
            await db.flush()
            return True

    return False


# ---------------------------------------------------------------------------
# Client lookup
# ---------------------------------------------------------------------------


async def get_client(
    db: AsyncSession,
    client_id: uuid.UUID,
) -> OAuthClient | None:
    """Look up an OAuth client by client_id."""
    result = await db.execute(select(OAuthClient).where(OAuthClient.client_id == client_id))
    return result.scalar_one_or_none()


def verify_client_secret(raw_secret: str, client: OAuthClient) -> bool:
    """Timing-safe comparison of hashed client secret."""
    if client.client_secret_hash is None:
        return False
    return secrets.compare_digest(hash_token(raw_secret), client.client_secret_hash)
