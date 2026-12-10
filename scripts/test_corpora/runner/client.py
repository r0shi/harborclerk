"""Harbor Clerk REST client used by the test sweep harness.

Targets the actual Harbor Clerk API surface. SSE streaming for the Ask flow
uses ``httpx``'s SSE-by-line iteration. Selected methods retry transient
failures via ``tenacity`` with exponential backoff.

Also provides :class:`SyncMcpSession` — a thin synchronous wrapper around the
async ``mcp`` SDK, used by the Phase 1 baseline generator.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

# Watchdog tunables for run_research. Two consecutive bad readings (~60s by
# default) force the SSE stream closed so we don't sit on a hung llama-server.
logger = logging.getLogger(__name__)

WATCHDOG_INTERVAL_SECONDS = 30
WATCHDOG_THRESHOLD = 2

# Maximum seconds of SSE-event silence before run_research's watchdog forces
# the stream closed. HC's research_stream emits events frequently during
# normal operation (round_started, search results, LLM call boundaries).
# Sustained silence — while ``model_status`` keeps reporting ``ready`` —
# means llama-server's HTTP server is alive but stuck mid-inference (the
# "zombie llama" failure mode). 5 minutes is long enough to ride out a
# slow search round on a Mac mini, short enough to bail on a truly stuck
# research in minutes.
SSE_EVENT_SILENCE_TIMEOUT_SECONDS = 5 * 60


def _stream_read_timeout_seconds() -> float:
    """The research stream's per-read timeout, derived from the silence threshold.

    A read that waits longer than ``SSE_EVENT_SILENCE_TIMEOUT_SECONDS`` is, by
    definition, the stall the watchdog exists to catch, so the read timeout
    follows that threshold rather than the research's ``time_limit_minutes``.
    At the defaults the watchdog fires first, when a tick completes within
    the two extra intervals; when it does not (a slow status call, a tick
    that started late), the ``ReadTimeout`` branch in ``run_research`` records
    the same ``sse_silent`` abort, so the outcome is the same either way.

    The same value also bounds the wait for the POST's response headers. That
    is fine: the research route only validates the request and writes the
    conversation and state rows before it returns the streaming response
    (``src/harbor_clerk/api/routes/research.py``), so the headers arrive well
    before any inference starts.

    It matters because closing the response from the watchdog thread does not
    unblock a read already in progress (#701): the server saw the close and
    cancelled the task, but ``iter_lines()`` returned only when httpx's read
    timeout expired — 1,980 s after the last byte at the default 30-minute
    limit, so every aborted attempt cost 33 minutes for a fault the watchdog
    knew at 325 s. With the read timeout tied to the silence threshold, the
    read gives up shortly after the watchdog does. A function rather than a
    constant so a test can shrink the two tunables it derives from.
    """
    return SSE_EVENT_SILENCE_TIMEOUT_SECONDS + WATCHDOG_INTERVAL_SECONDS * 2


@dataclass
class _WatchdogState:
    model_bad: int = 0
    research_bad: int = 0


class _JWTRefreshAuth(httpx.Auth):
    """``httpx.Auth`` that injects a Bearer token and re-logs in on 401.

    HC's JWT access token TTL defaults to 30 minutes
    (``settings.jwt_access_token_expire_minutes``). Phase 4 research cells
    regularly run longer than that, after which every request returns 401
    and the harness used to crash. This Auth catches 401, re-issues
    ``POST /api/auth/login`` with the saved credentials, and retries the
    original request with the fresh token.

    Lazy initial login: the first authenticated request triggers the
    initial login. So bad credentials surface on the first real call,
    not at ``HarborClerkClient.login`` time.
    """

    def __init__(self, email: str, password: str, login_path: str = "/api/auth/login") -> None:
        self._email = email
        self._password = password
        self._login_path = login_path
        self._token: str | None = None

    def auth_flow(self, request: httpx.Request):
        # Login itself MUST NOT trigger a 401-retry — that would loop forever
        # if credentials are wrong.
        if request.url.path == self._login_path:
            yield request
            return

        if self._token is None:
            yield from self._do_login(request)

        if self._token is not None:
            request.headers["Authorization"] = f"Bearer {self._token}"
        response = yield request

        if response.status_code == 401:
            # Read the body so the connection can be released back to the pool
            # before we issue another request through it.
            response.read()
            yield from self._do_login(request)
            if self._token is not None:
                request.headers["Authorization"] = f"Bearer {self._token}"
                yield request

    def _do_login(self, base_request: httpx.Request):
        login_url = base_request.url.copy_with(
            path=self._login_path,
            raw_path=self._login_path.encode(),
            query=b"",
        )
        login_req = httpx.Request(
            "POST",
            login_url,
            json={"email": self._email, "password": self._password},
        )
        login_resp = yield login_req
        login_resp.read()
        if login_resp.status_code == 200:
            self._token = login_resp.json().get("access_token")
        # If login failed (bad creds, server down), leave _token unchanged
        # and let the caller's original 401 surface to the user.


def _evaluate_health(
    model_state: str | None,
    research_status: str | None,
    state: _WatchdogState,
    silence_seconds: float = 0.0,
    threshold: int = WATCHDOG_THRESHOLD,
    silence_threshold_seconds: float = SSE_EVENT_SILENCE_TIMEOUT_SECONDS,
) -> tuple[str | None, str | None]:
    """Update consecutive-bad counters and decide whether to abort an in-flight research.

    Returns ``(abort_kind, abort_detail)`` — both ``None`` when no abort.

    Three independent abort conditions:

    - ``model_unhealthy``: model_status != "ready" for ``threshold`` consecutive
      readings (or the status call itself raised, surfaced as ``model_state=None``).
    - ``research_failed``: HC reports research status in {interrupted, failed, error}
      for ``threshold`` consecutive readings.
    - ``sse_silent``: ``silence_seconds`` since the last SSE event has met or
      exceeded ``silence_threshold_seconds``. Catches the "zombie llama" case
      where llama-server's HTTP server keeps answering /health 200 (so
      model_state stays "ready") but inference is wedged and no events flow.

    The two consecutive-bad checks fire only after ``threshold`` readings so
    one transient blip doesn't kill a long-running research. The silence
    check is single-shot — by definition it represents sustained inactivity.
    """
    if model_state == "ready":
        state.model_bad = 0
    else:
        state.model_bad += 1
    if state.model_bad >= threshold:
        return ("model_unhealthy", f"model state={model_state}")

    if research_status in ("interrupted", "failed", "error"):
        state.research_bad += 1
    else:
        state.research_bad = 0
    if state.research_bad >= threshold:
        return ("research_failed", f"research status={research_status}")

    if silence_seconds >= silence_threshold_seconds:
        return ("sse_silent", f"no SSE events for {silence_seconds:.0f}s")

    return (None, None)


def _is_unauthorized(exc: BaseException) -> bool:
    """True when ``exc`` is, or wraps, an HTTP 401.

    The streamable-HTTP transport of the pinned ``mcp`` package lets ``httpx.HTTPStatusError`` surface from a
    task group, so a refused call arrives as an ``ExceptionGroup`` holding one. A later ``mcp`` that maps a 401
    to an exception of its own would pass this test unseen and disable the re-login; the test that drives
    ``call_tool`` against a real 401 server is what would notice."""
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_unauthorized(e) for e in exc.exceptions)
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401


class SyncMcpSession:
    """Synchronous façade over ``mcp.ClientSession`` + streamable-HTTP transport.

    Opens the MCP connection once via :meth:`connect`, exposes ``list_tools()``
    and ``call_tool()`` as synchronous calls (each wraps a fresh ``asyncio.run``),
    and tears the session down via :meth:`close`.

    Use as a context manager::

        with SyncMcpSession(url="https://localhost/mcp", headers={...}) as sess:
            tools = sess.list_tools()
            result = sess.call_tool("kb_search", {"query": "..."})

    Design note: ``asyncio.run()`` per call is slightly wasteful (each call
    creates/destroys an event loop) but is safe and avoids the complexity of
    a background thread running a persistent event loop. For Phase 1 baselines
    — which are latency-insensitive — this is the simplest correct approach.
    """

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        *,
        bearer: Callable[[], str | None] | None = None,
        refresh_bearer: Callable[[], str | None] | None = None,
        verify: bool | ssl.SSLContext = True,
    ) -> None:
        """``headers`` are sent as given. ``bearer`` is asked for the token before every call, so a session that
        outlives an access token (30 minutes) sends the one the REST client holds now, not the one it held when
        the session was opened (#681). ``refresh_bearer`` is called once when a call is refused with 401, and the
        call is repeated with the token it returns; the MCP call is often the first request after an expiry, so
        the REST client's own re-login has not happened yet. ``verify`` is what the REST client was given
        (``tls_verify``): the MCP connection checks the certificate the same way, a ``--ca-cert`` included."""
        self._url = url
        self._verify = verify
        self._headers = headers or {}
        self._timeout = timeout
        self._bearer = bearer
        self._refresh_bearer = refresh_bearer

    def _headers_now(self) -> dict[str, str]:
        headers = dict(self._headers)
        if self._bearer is not None:
            token = self._bearer()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    # ── async internals ──

    def _http_client_factory(self) -> Callable[..., httpx.AsyncClient]:
        """The transport's ``httpx_client_factory``: mcp's own defaults (``create_mcp_http_client``: its
        timeouts, and following redirects), plus this session's ``verify``."""
        verify = self._verify

        def factory(
            headers: dict[str, str] | None = None,
            timeout: httpx.Timeout | None = None,
            auth: httpx.Auth | None = None,
        ) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                headers=headers,
                timeout=timeout if timeout is not None else httpx.Timeout(30.0, read=300.0),
                auth=auth,
                follow_redirects=True,
                verify=verify,
            )

        return factory

    async def _list_tools_async(self, headers: dict[str, str]) -> list[Any]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with (
            streamablehttp_client(
                self._url,
                headers=headers,
                timeout=self._timeout,
                httpx_client_factory=self._http_client_factory(),
            ) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            result = await session.list_tools()
            return result.tools

    async def _call_tool_async(self, headers: dict[str, str], name: str, args: dict) -> Any:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        async with (
            streamablehttp_client(
                self._url,
                headers=headers,
                timeout=self._timeout,
                httpx_client_factory=self._http_client_factory(),
            ) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return await session.call_tool(name, args)

    def _run(self, op: Callable[[dict[str, str]], Any]) -> Any:
        """Run one MCP operation with the current headers; on a 401, log in again once and repeat it."""
        try:
            return asyncio.run(op(self._headers_now()))
        except Exception as exc:
            if self._refresh_bearer is None or not _is_unauthorized(exc):
                raise
            logger.warning(
                "MCP call to %s refused with 401: the access token has expired; logging in again and retrying once",
                self._url,
            )
            if not self._refresh_bearer():
                raise
            return asyncio.run(op(self._headers_now()))

    # ── public synchronous API ──

    def list_tools(self) -> list[Any]:
        """Return a list of ``mcp.types.Tool`` objects."""
        return self._run(self._list_tools_async)

    def call_tool(self, name: str, args: dict) -> Any:
        """Execute one MCP tool call and return the ``CallToolResult``."""
        return self._run(lambda headers: self._call_tool_async(headers, name, args))

    # ── context manager ──

    def __enter__(self) -> SyncMcpSession:
        return self

    def __exit__(self, *_: Any) -> None:
        pass  # each call manages its own connection lifecycle


# ── TLS (#665) ──
#
# Compose's Caddy serves a certificate signed by its own local root CA. The way to talk to it is to verify against
# that root (--ca-cert). --insecure, which checks no certificate at all, is for a loopback host only: off loopback
# it would let anyone on the path read the login and the corpus.


class InsecureTLSRefused(ValueError):
    """``--insecure`` was asked for a host that is not loopback."""


def is_loopback_url(url: str) -> bool:
    """Whether ``url``'s host is ``localhost`` or a loopback address (``127.0.0.0/8``, ``::1``)."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def trust_with_ca(ca_cert: str | Path) -> ssl.SSLContext:
    """The default trust httpx gives ``verify=True`` (certifi, or ``SSL_CERT_FILE``/``SSL_CERT_DIR``), plus
    ``ca_cert``: the CA adds to it, so it never breaks a publicly trusted host. ``OSError`` if it does not load."""
    context = httpx.create_ssl_context()
    context.load_verify_locations(cafile=str(ca_cert))
    return context


def tls_verify(api_base: str, *, insecure: bool = False, ca_cert: str | Path | None = None) -> bool | ssl.SSLContext:
    """The ``verify`` the client gives httpx for ``api_base``.

    ``insecure``: no check, for a loopback host only (``InsecureTLSRefused`` otherwise); it wins over
    ``ca_cert``, which is then ignored (``check_tls_arguments`` says so). ``ca_cert``: the default trust plus
    that CA (Caddy's local root). Neither: the default trust.
    """
    if insecure:
        if not is_loopback_url(api_base):
            raise InsecureTLSRefused(
                f"--insecure is refused for {urlsplit(api_base).hostname or api_base!r}: it is allowed for a "
                "loopback host only (localhost, 127.0.0.1, ::1). Pass --ca-cert with the server's CA instead (#665)."
            )
        return False
    if ca_cert:
        return trust_with_ca(ca_cert)
    return True


def add_tls_arguments(parser: argparse.ArgumentParser) -> None:
    """``--ca-cert`` and ``--insecure`` for the command lines that talk to Harbor Clerk (sweep, retrieval-eval,
    rerun_pr_j; answer-eval through the sweep's parser). What they resolve to reaches both the REST client and
    the MCP sessions (``SyncMcpSession(verify=...)``)."""
    parser.add_argument(
        "--ca-cert",
        type=Path,
        default=None,
        metavar="PATH",
        help="verify the server against this CA certificate (PEM), e.g. Caddy's local root CA; the recommended "
        "way to reach a self-signed instance",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="skip TLS certificate verification; refused unless --api-base is a loopback host",
    )


def check_tls_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Refuse a bad TLS combination at the command line, before anything runs or spends."""
    # HC_MCP_URL, when set, is a second host the run talks to: --insecure must be loopback-only there too.
    hosts = [args.api_base, *([os.environ["HC_MCP_URL"]] if os.environ.get("HC_MCP_URL") else [])]
    try:
        for host in hosts:
            tls_verify(host, insecure=args.insecure, ca_cert=args.ca_cert)
    except (OSError, ValueError) as exc:  # ValueError covers InsecureTLSRefused; OSError a CA file that will not load
        parser.error(str(exc))
    if args.insecure and args.ca_cert:
        print(
            f"note: --insecure is set, so TLS is not verified and --ca-cert ({args.ca_cert}) is ignored",
            file=sys.stderr,
        )


class HarborClerkClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
        *,
        insecure: bool = False,
        ca_cert: str | Path | None = None,
        timeout_seconds: float = 30.0,
    ):
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        # What this client checks base_url's certificate with. An MCP session resolves its own for its URL
        # (HC_MCP_URL may name another host), with the same tls_verify.
        self.verify = tls_verify(base_url, insecure=insecure, ca_cert=ca_cert)
        self._client = httpx.Client(
            base_url=base_url,
            headers=headers,
            transport=transport,
            verify=self.verify,
            timeout=timeout_seconds,
        )

    # ── auth ──

    def login(self, email: str, password: str) -> None:
        """Install JWT auth that handles initial login + auto-refresh on 401.

        Credentials are saved on the auth object so that long-running
        sweeps don't crash when HC's 30-minute access token expires
        mid-research. The initial login is lazy — the first authenticated
        request triggers it, and bad credentials surface there as 401.
        """
        self._client.auth = _JWTRefreshAuth(email, password)

    def get_bearer_token(self) -> str | None:
        """Return the current Bearer token (without the ``Bearer `` prefix), or
        None if no auth is configured.

        Used by callers that need to forward auth to a separate httpx client
        managed outside ``HarborClerkClient`` — for example, the MCP session
        that the Phase 1 baseline generator opens against ``/mcp/mcp``.

        Triggers the lazy login if it hasn't fired yet. Without this, the
        first call to ``get_bearer_token()`` after ``login()`` would return
        an empty token because ``_JWTRefreshAuth`` only does the initial
        POST on the first authenticated request through the wrapped client.
        """
        auth = self._client.auth
        if isinstance(auth, _JWTRefreshAuth):
            if auth._token is None:
                # Force lazy login by making any authenticated request. health()
                # is the cheapest endpoint that goes through the auth flow.
                try:
                    self.health()
                except Exception as exc:
                    # HC down, or the password no longer accepted: the caller decides what a missing token
                    # means, but the reason is said here, because the caller's own error will not say it.
                    logger.warning("login to Harbor Clerk did not yield a token: %r", exc)
                    return None
            return auth._token
        # Legacy path: token may have been set directly on client headers.
        h = self._client.headers.get("Authorization", "")
        if h.startswith("Bearer "):
            return h[len("Bearer ") :]
        return None

    def refresh_bearer_token(self) -> str | None:
        """Log in again and return the new token, for a caller whose own request was refused with 401.

        ``_JWTRefreshAuth`` re-logs in only when a request *through this client* is refused; the MCP session
        has its own connection, so its 401 is not seen here (#681). Dropping the held token makes the next
        authenticated request log in first; ``health()`` is that request."""
        auth = self._client.auth
        if not isinstance(auth, _JWTRefreshAuth):
            return self.get_bearer_token()
        auth._token = None
        return self.get_bearer_token()

    # ── model management ──

    def activate_model(self, model_id: str) -> None:
        """PUT /api/chat/models/{model_id}/activate — async, model loads in the background."""
        r = self._client.put(f"/api/chat/models/{model_id}/activate")
        r.raise_for_status()

    def deactivate_model(self) -> None:
        """PUT /api/chat/models/deactivate — stop the active model."""
        r = self._client.put("/api/chat/models/deactivate")
        r.raise_for_status()

    def mail_accounts(self) -> list[dict[str, Any]]:
        """GET /api/mail/accounts — the connected mailboxes. A build from before mail ingest has no such route."""
        r = self._client.get("/api/mail/accounts")
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return r.json()

    def list_models(self) -> list[dict[str, Any]]:
        """GET /api/chat/models — every curated model with `downloaded`, `fits_here` and `max_context_here`."""
        r = self._client.get("/api/chat/models")
        r.raise_for_status()
        return r.json()

    def model_status(self) -> dict[str, Any]:
        """GET /api/chat/models/status — returns {state, model_id}."""
        r = self._client.get("/api/chat/models/status")
        r.raise_for_status()
        return r.json()

    def wait_for_model_ready(
        self,
        model_id: str,
        max_wait_seconds: int = 600,
        poll_seconds: int = 2,
        consecutive_ready_required: int = 3,
    ) -> bool:
        """Poll model_status() until state=='ready' and model_id matches for
        ``consecutive_ready_required`` consecutive polls.

        HC's ``/api/chat/models/status`` reports ``ready`` as soon as
        llama-server's ``/health`` returns 200 — but llama-server's HTTP
        server can come up slightly before the model is actually warm
        enough to generate, so a single ready reading sometimes leads to
        an immediate research failure on the first generation. Requiring
        3 consecutive readings (with default poll_seconds=2 → ~4-6s of
        stable ``ready``) closes that race without forcing a fixed
        post-load sleep.

        Returns True on success, False on timeout or persistent mismatch.
        When poll_seconds=0 (test mode) the sleep is skipped.
        """
        deadline = time.time() + max_wait_seconds
        consecutive = 0
        while time.time() < deadline:
            status = self.model_status()
            if status.get("state") == "ready" and status.get("model_id") == model_id:
                consecutive += 1
                if consecutive >= consecutive_ready_required:
                    return True
            else:
                consecutive = 0
            if poll_seconds > 0:
                time.sleep(poll_seconds)
        return False

    # ── research ──

    def active_research(self) -> dict[str, Any]:
        """GET /api/research/active — returns
        ``{"active": bool, "research_id": str | None}``. ``research_id`` is
        only set when ``active`` is True."""
        r = self._client.get("/api/research/active")
        r.raise_for_status()
        return r.json()

    def delete_research(self, conv_id: str) -> None:
        """DELETE /api/research/{conv_id}. Used to clean up orphaned
        research tasks left behind when a previous sweep was killed
        mid-Phase-4."""
        r = self._client.delete(f"/api/research/{conv_id}")
        r.raise_for_status()

    def cleanup_orphan_research(self) -> str | None:
        """If a research task is currently active, delete it. Returns the
        conv_id that was deleted (or None). Idempotent.

        HC's `/research/active` schema is ``{active, research_id}`` — NOT
        ``{conversation_id, status}``. An earlier version of this method
        read the wrong field, so cleanup silently no-op'd and the next
        ``POST /research`` 409'd until the user manually purged state.
        """
        active = self.active_research()
        conv_id = active.get("research_id") if active.get("active") else None
        if conv_id:
            self.delete_research(conv_id)
        return conv_id

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=1, max=15))
    def poll_research(self, conv_id: str) -> dict[str, Any]:
        """GET /api/research/{conv_id} — returns the JSON body."""
        r = self._client.get(f"/api/research/{conv_id}")
        r.raise_for_status()
        return r.json()

    def run_research(
        self,
        question: str,
        depth: str = "standard",
        time_limit_minutes: int = 30,
        strategy: str | None = None,
        scope: dict | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """POST /api/research and drain the SSE stream until the research
        finishes server-side. Returns ``(conv_id, ResearchDetail)``.

        Harbor Clerk's research handler runs as an SSE generator; if the
        client disconnects mid-stream, the handler's finally block marks
        the task ``interrupted``. So we MUST hold the connection open
        for the duration. Trying to "fire and poll" by closing the
        stream early — which an earlier version of this client did —
        ends every research at round 0 with ``status="interrupted"``.

        A watchdog thread polls model + research status every
        ``WATCHDOG_INTERVAL_SECONDS``. Two consecutive bad readings
        (model not ``ready``, or research already ``interrupted``/``failed``)
        or ``SSE_EVENT_SILENCE_TIMEOUT_SECONDS`` without an event forces the
        SSE stream closed so we don't sit on a hung llama-server. When that
        happens the returned dict carries ``harness_aborted=True`` plus
        ``harness_abort_reason``.

        The stream's per-read timeout is :func:`_stream_read_timeout_seconds`,
        not the research's time limit: closing the response from the watchdog
        does not unblock a read in progress (#701), so the read timeout is
        what actually ends the wait. A read timeout with no abort recorded is
        itself the silence the watchdog watches for, and is reported the same
        way (``sse_silent``) rather than raised. That is a change in kind: a
        ``ReadTimeout`` with no abort recorded used to escape as an exception
        (the sweep marked the unit ``ERROR`` with no retry and the circuit
        breaker did not count it); it is now a ``harness_aborted`` result, so
        the sweep retries it once and the breaker counts it like any other
        watchdog abort.

        This call is NOT retried by ``tenacity`` because partial SSE
        streams can't be safely re-opened against the same conv_id.
        """
        body: dict[str, Any] = {
            "question": question,
            "depth": depth,
            "time_limit_minutes": time_limit_minutes,
        }
        if strategy is not None:
            body["strategy"] = strategy
        if scope:
            body["scope"] = scope

        # Per-read, not per-research: the server keeps events flowing for the
        # whole time limit, so only a stall waits this long. See #701.
        timeout = httpx.Timeout(connect=30, read=_stream_read_timeout_seconds(), write=10, pool=10)

        # ``abort_reason`` is written by whichever side notices the failure first: the watchdog on a bad
        # verdict, the main loop on a read timeout. ``abort_lock`` makes each check-then-write atomic with
        # respect to the other, and covers the main loop's ``abort_event.set()`` and its final read, so a
        # tick in flight when the stream ends can neither relabel the result nor overwrite the reason.
        abort_event = threading.Event()
        abort_lock = threading.Lock()
        abort_reason: dict[str, str] = {}
        abort_snapshot: dict[str, str] = {}
        conv_id_holder: list[str | None] = [None]
        response_holder: list[Any] = [None]
        verifier_verdicts: list[dict[str, Any]] = []
        # Last-event timestamp; updated by the main loop on every parsed SSE
        # event. The watchdog reads it to detect the "zombie llama" case where
        # the model_status keeps reporting `ready` but no events flow.
        last_event_at: list[float] = [time.time()]

        def _close_stream() -> None:
            r = response_holder[0]
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass

        def _watchdog() -> None:
            wstate = _WatchdogState()
            while not abort_event.wait(WATCHDOG_INTERVAL_SECONDS):
                try:
                    ms_state = self.model_status().get("state")
                except Exception:
                    ms_state = None
                rs_status: str | None = None
                cid = conv_id_holder[0]
                if cid:
                    try:
                        rs_status = self.poll_research(cid).get("status")
                    except Exception:
                        rs_status = None
                silence = time.time() - last_event_at[0]
                kind, detail = _evaluate_health(ms_state, rs_status, wstate, silence_seconds=silence)
                if kind is not None:
                    # The main loop may have finished (``done``, ``error`` or its own read timeout) while
                    # this tick's status calls were in flight. Its verdict stands: never relabel a
                    # completed research as aborted, or a read-timeout reason as ``model_unhealthy``.
                    with abort_lock:
                        if abort_event.is_set():
                            return
                        abort_reason["kind"] = kind
                        abort_reason["detail"] = detail or kind
                        _close_stream()
                    return

        watchdog: threading.Thread | None = None
        with self._client.stream("POST", "/api/research", json=body, timeout=timeout) as r:
            r.raise_for_status()
            conv_id = r.headers.get("X-Research-Id")
            if not conv_id:
                raise RuntimeError("research start did not return X-Research-Id")
            conv_id_holder[0] = conv_id
            response_holder[0] = r

            watchdog = threading.Thread(target=_watchdog, daemon=True)
            watchdog.start()

            try:
                for line in r.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:]
                    if not payload.strip():
                        continue
                    try:
                        event = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    # Refresh silence timer on every successfully-parsed event,
                    # so the watchdog only fires when the server actually goes
                    # quiet (not just when we're slow to drain a buffer).
                    last_event_at[0] = time.time()
                    etype = event.get("type")
                    if etype == "verifier_pass":
                        verifier_verdicts.append(event)
                    if etype in ("done", "error"):
                        break
            except httpx.ReadTimeout:
                # The read outlived the silence threshold: that is the stall
                # the watchdog exists to catch, and the watchdog's close does
                # not unblock a read in progress (#701), so this is how a
                # stalled stream actually ends. If the watchdog already
                # recorded why, keep its reason; otherwise this is the reason.
                with abort_lock:
                    if not abort_reason:
                        silence = time.time() - last_event_at[0]
                        abort_reason["kind"] = "sse_silent"
                        abort_reason["detail"] = f"no SSE events for {silence:.0f}s (read timeout)"
            except Exception:
                # Watchdog forced the stream closed → expected. Anything else
                # is a real error worth surfacing.
                with abort_lock:
                    aborted = bool(abort_reason)
                if not aborted:
                    raise
            finally:
                # Setting the event and reading the reason under the lock is what makes the watchdog's
                # ``is_set()`` check binding: after this block no tick can write, and what was read here
                # is what the result reports.
                with abort_lock:
                    abort_event.set()
                    abort_snapshot.update(abort_reason)
                if watchdog is not None:
                    watchdog.join(timeout=5)

        # Fetch the final state (status, report, citations, messages).
        final = self.poll_research(conv_id)
        if verifier_verdicts:
            final["verifier_verdicts"] = verifier_verdicts
        if abort_snapshot:
            final = {
                **final,
                "harness_aborted": True,
                "harness_abort_reason": abort_snapshot.get("detail", "unknown"),
            }
        return conv_id, final

    def wait_for_research(self, conv_id: str, max_wait_seconds: int, poll_seconds: int = 5) -> dict[str, Any]:
        """[Deprecated] Poll until status is completed/failed/interrupted or deadline.

        Kept for backward-compat in tests but no longer used by the sweep —
        ``run_research`` now blocks on the SSE stream itself, which is the
        only safe way (closing the stream early triggers HC's
        interrupted-on-disconnect handler).

        When poll_seconds=0 the sleep is skipped (test mode).
        """
        deadline = time.time() + max_wait_seconds
        while time.time() < deadline:
            res = self.poll_research(conv_id)
            if res.get("status") in {"completed", "failed", "interrupted"}:
                return res
            if poll_seconds > 0:
                time.sleep(poll_seconds)
        return {"status": "timeout", "conv_id": conv_id}

    # ── ask (chat SSE) ──

    def create_conversation(
        self,
        title: str = "test-corpora",
        scope: dict | None = None,
    ) -> str:
        """POST /api/chat/conversations — returns conversation_id.

        HC's ``CreateConversationRequest`` schema is ``title: str`` (no longer
        optional), and there is no ``mode`` field. Earlier versions of the
        harness sent ``{"title": null, "mode": "chat"}`` which Pydantic
        rejects with 422 ("Input should be a valid string"). We now always
        pass a non-empty title and never send ``mode``.

        ``scope``: optional folder-scope spec (PR #415). When set, HC's chat
        engine restricts tool calls during the conversation to documents in
        the named folders. Pass e.g. ``{"folder_ids": ["<uuid>"]}``. Omitted
        and None both mean "no folder restriction" (the default).
        """
        body: dict[str, object] = {"title": title}
        if scope:
            body["scope"] = scope
        r = self._client.post("/api/chat/conversations", json=body)
        r.raise_for_status()
        return r.json()["conversation_id"]

    def stream_ask(self, conv_id: str, content: str) -> Iterator[dict]:
        """POST /api/chat/conversations/{conv_id}/messages — drain SSE, yield each event dict.

        NOT retried — a partial stream is not safely retryable.
        """
        with self._client.stream(
            "POST",
            f"/api/chat/conversations/{conv_id}/messages",
            json={"content": content},
            timeout=httpx.Timeout(connect=10, read=600, write=10, pool=10),
        ) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line.startswith("data: "):
                    continue
                payload = line[6:]
                if not payload.strip():
                    continue
                event = json.loads(payload)
                yield event
                if event.get("type") == "done":
                    return

    # ── pipeline / system ──

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=1, max=10))
    def pipeline_status(self) -> dict[str, Any]:
        """GET /api/jobs/snapshot."""
        r = self._client.get("/api/jobs/snapshot")
        r.raise_for_status()
        return r.json()

    # The one stage that does not gate a document being searchable: it runs after finalize on the llm queue,
    # and on a Mac with Apple Intelligence as the summarizer at about 20 documents a minute. Counting it, the
    # 10,576-email Enron corpus was "not drained" four hours after every document was ready (#717).
    BACKGROUND_STAGES = frozenset({"summarize"})
    # The most `wait_for_summaries` waits while the count keeps falling; the sweep names it in its warning.
    SUMMARY_WAIT_MAX_SECONDS = 12 * 3600

    def pipeline_quiet(self) -> bool:
        """No job queued or running in any stage that gates search. Summaries are a background stage: the
        snapshot's ``by_stage`` says what is where; a snapshot without it (older API) is judged by its queues."""
        s = self.pipeline_status()
        by_stage = s.get("by_stage")
        if isinstance(by_stage, dict) and by_stage:
            return all(
                st.get("queued", 0) == 0 and st.get("running", 0) == 0
                for name, st in by_stage.items()
                if name not in self.BACKGROUND_STAGES
            )
        q = s["queues"]
        return all(q[name]["queued"] == 0 and q[name]["running"] == 0 for name in q)

    def summarize_backlog(self) -> int:
        """Summaries still queued or running: background work that a quiet pipeline may still carry."""
        by_stage = self.pipeline_status().get("by_stage") or {}
        return sum(
            int(by_stage.get(s, {}).get("queued", 0)) + int(by_stage.get(s, {}).get("running", 0))
            for s in self.BACKGROUND_STAGES
        )

    def wait_for_summaries(
        self,
        max_stall_seconds: float = 1800,
        max_wait_seconds: float = SUMMARY_WAIT_MAX_SECONDS,
        poll_seconds: float = 30,
        log_every_seconds: float = 600,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> Literal["done", "stalled", "deadline"]:
        """Wait for the summarize backlog to reach zero. Bounded by progress, not by a clock: the summarizer's
        speed is the machine's (Apple Intelligence at about 20 documents a minute on the mini, the active model
        when one is active), so a flat cap is wrong for every corpus but one.

        "done" when it reached zero; "stalled" when the backlog has not fallen for ``max_stall_seconds`` (the
        summarizer is not working: an error); "deadline" when ``max_wait_seconds`` passed while the count was
        still falling (the summarizer is working, slowly: the caller decides). A progress line every
        ``log_every_seconds`` so the log does not read as a hang."""
        started = clock()
        deadline = started + max_wait_seconds
        last = self.summarize_backlog()
        last_fell_at = started
        last_logged_at = started
        while last > 0:
            now = clock()
            if now - last_fell_at >= max_stall_seconds:
                return "stalled"
            if now >= deadline:
                return "deadline"
            if now - last_logged_at >= log_every_seconds:
                logger.info("summaries still queued or running: %d (%.0f min so far)", last, (now - started) / 60)
                last_logged_at = now
            if poll_seconds > 0:
                sleep(poll_seconds)
            backlog = self.summarize_backlog()
            if backlog < last:
                last_fell_at = clock()
            last = backlog
        return "done"

    def wait_for_quiet_pipeline(self, max_wait_seconds: int = 7200, poll_seconds: int = 30) -> bool:
        deadline = time.time() + max_wait_seconds
        while time.time() < deadline:
            if self.pipeline_quiet():
                return True
            time.sleep(poll_seconds)
        return False

    def wait_for_pipeline_activity(self, max_wait_seconds: int = 120, poll_seconds: int = 2) -> bool:
        """Wait until the queue is *non*-empty (something has been enqueued).

        Used right after ``watch_folder_add`` to close the race where the
        watcher hasn't scanned the folder yet — without this, a quick
        ``wait_for_quiet_pipeline`` poll could see an empty queue, declare
        the corpus ingested, and start research on zero documents.
        """
        deadline = time.time() + max_wait_seconds
        while time.time() < deadline:
            if not self.pipeline_quiet():
                return True
            if poll_seconds > 0:
                time.sleep(poll_seconds)
        return False

    def document_count(self) -> int:
        """GET /api/docs?limit=0 — total active document count.

        Used to verify ingestion landed the expected number of documents.
        It counts everything HC's watcher decided to ingest; the sweep treats
        more than the manifest counts as a different corpus (#726).
        """
        r = self._client.get("/api/docs", params={"limit": 0})
        r.raise_for_status()
        return r.json().get("total", 0)

    def health(self) -> dict[str, Any]:
        """GET /api/system/health."""
        r = self._client.get("/api/system/health")
        r.raise_for_status()
        return r.json()

    # ── maintenance ──

    def delete_all_documents(self, confirm: bool = False) -> None:
        """POST /api/system/delete-all-documents with the required literal confirmation string."""
        if not confirm:
            raise RuntimeError("delete_all_documents requires confirm=True")
        r = self._client.post(
            "/api/system/delete-all-documents",
            json={"confirmation": "DELETE EVERYTHING"},
        )
        r.raise_for_status()

    def watch_folder_add(self, path: str, name: str | None = None) -> dict[str, Any]:
        """POST /api/watch/folders.

        ``name`` is accepted for caller convenience but the Watch API schema only
        has ``path`` and ``recursive``; ``display_name`` is silently ignored by
        the server.
        """
        r = self._client.post("/api/watch/folders", json={"path": path})
        r.raise_for_status()
        return r.json()

    def watch_folder_list(self) -> list[dict]:
        """GET /api/watch/folders — returns a list of registered watch-folder objects."""
        r = self._client.get("/api/watch/folders")
        r.raise_for_status()
        return r.json()

    def folder_id_for_corpus(self, corpus: str) -> str:
        """Resolve a corpus name (cuad / enron / synthetic / etc.) to its watch
        folder UUID. Used by scoped runs to scope chat/research to a single
        corpus on a multi-corpus HC instance.

        Matches by ``display_name`` first (set by the Folders page rename UI
        or assigned on auto-discovery), and falls back to the last path
        segment when display_name doesn't match — so a folder ingested at
        ``…/test-corpora/cuad/ingest`` resolves under either ``cuad`` (the
        display name) or the literal path basename.

        Raises ValueError when no folder matches — callers should fail loudly
        rather than silently fall back to an unscoped query that would pull
        cross-corpus contamination into the tool results.
        """
        folders = self.watch_folder_list()
        # Prefer display_name match
        for f in folders:
            if f.get("display_name") == corpus:
                return f["folder_id"]
        # Fall back to the parent directory of the ingest path
        # (e.g. .../cuad/ingest -> corpus=cuad)
        for f in folders:
            path = f.get("path", "")
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 2 and parts[-2] == corpus:
                return f["folder_id"]
        known = [f.get("display_name") for f in folders]
        raise ValueError(f"no watch folder matches corpus {corpus!r}; known display_names: {known}")

    def watch_folder_delete(self, folder_id: str) -> None:
        """DELETE /api/watch/folders/{folder_id}."""
        r = self._client.delete(f"/api/watch/folders/{folder_id}")
        r.raise_for_status()
