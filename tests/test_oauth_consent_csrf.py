"""The OAuth consent form refuses a POST that does not carry the token its page issued to this browser.

The page is public and asks for the password, so without the token another site could post a deny (a
redirect from this origin) or try passwords. The token is an HMAC over a nonce held in a SameSite=Strict
cookie, the issue time and the authorize request; it lives CONSENT_CSRF_MAX_AGE_SECONDS.
"""

import html
import re
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge

from harbor_clerk.oauth import (
    CONSENT_CSRF_COOKIE,
    CONSENT_CSRF_MAX_AGE_SECONDS,
    consent_csrf_valid,
    issue_consent_csrf,
    register_client,
)

GOOD = "https://client.example/oauth/callback"
VERIFIER = "consent-csrf-test-verifier-0123456789-abcdefghijklmnop"
CHALLENGE = create_s256_code_challenge(VERIFIER)
FIELDS = ("cid", GOOD, "st", "mcp", CHALLENGE, "S256")


# ── the token itself ──


# Times that are not a short run of ASCII digits (review round 3): "²".isdigit() is True and int() refuses it, and
# a long digit string overflows the float subtraction or hits int()'s digit limit. Each was a 500 with a traceback.
UNPARSEABLE_TOKENS = ("².x", "9" * 400 + ".x", "9" * 5000 + ".x", "1234567890123.x")


def test_a_token_is_valid_for_its_cookie_and_request():
    nonce, token = issue_consent_csrf(FIELDS)
    assert consent_csrf_valid(nonce, token, FIELDS)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda n, t, f: (None, t, f),  # no cookie
        lambda n, t, f: ("", t, f),
        lambda n, t, f: (n, None, f),  # no token
        lambda n, t, f: (n, "", f),
        lambda n, t, f: (n + "x", t, f),  # another browser's cookie
        lambda n, t, f: (n, t[:-1] + ("0" if t[-1] != "0" else "1"), f),  # tampered MAC
        lambda n, t, f: (n, "notanumber." + t.partition(".")[2], f),
        lambda n, t, f: (n, t.partition(".")[0], f),  # no MAC
        lambda n, t, f: (n, t, (f[0], "https://other.example/cb", *f[2:])),  # another redirect target
        lambda n, t, f: (n, t, (*f[:2], "other-state", *f[3:])),
        lambda n, t, f: (n, t, (*f[:4], "other-challenge", f[5])),
        *(lambda n, t, f, bad=bad: (n, bad, f) for bad in UNPARSEABLE_TOKENS),
    ],
)
def test_anything_else_is_refused(mutate):
    nonce, token = issue_consent_csrf(FIELDS)
    assert not consent_csrf_valid(*mutate(nonce, token, FIELDS))


def test_a_token_expires():
    issued = float(int(time.time()))  # the token records whole seconds
    nonce, token = issue_consent_csrf(FIELDS, now=issued)
    assert consent_csrf_valid(nonce, token, FIELDS, now=issued + CONSENT_CSRF_MAX_AGE_SECONDS)
    assert not consent_csrf_valid(nonce, token, FIELDS, now=issued + CONSENT_CSRF_MAX_AGE_SECONDS + 1)
    assert not consent_csrf_valid(nonce, token, FIELDS, now=issued - 5)  # from the future


def test_a_token_signed_under_another_secret_is_refused(monkeypatch):
    from harbor_clerk.config import get_settings

    nonce, token = issue_consent_csrf(FIELDS)
    monkeypatch.setattr(get_settings(), "secret_key", "another-secret-for-this-test")
    assert not consent_csrf_valid(nonce, token, FIELDS)


# ── the routes ──


async def _client_id(db_session) -> str:
    registered, _secret = await register_client(db_session, redirect_uris=[GOOD], client_name="t")
    return str(registered.client_id)


async def _registered(db_session) -> tuple[str, str]:
    registered, secret = await register_client(db_session, redirect_uris=[GOOD], client_name="t")
    return str(registered.client_id), secret


def _query(client_id: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": GOOD,
        "state": "st",
        "code_challenge": CHALLENGE,
    }


def _form(client_id: str, action: str, **extra: str) -> dict[str, str]:
    form = {k: v for k, v in _query(client_id).items() if k != "response_type"}
    return {**form, "action": action, **extra}


async def _open_consent(client, client_id: str) -> str:
    resp = await client.get("/oauth/authorize", params=_query(client_id))
    assert resp.status_code == 200, resp.text
    cookie = resp.headers["set-cookie"].lower()
    assert CONSENT_CSRF_COOKIE in cookie and "httponly" in cookie and "samesite=strict" in cookie
    match = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    assert match
    return html.unescape(match.group(1))


def _admin_form(client_id, admin_user, action, **extra):
    return _form(client_id, action, email=admin_user.email, password="TestPassword123", **extra)


@pytest.mark.parametrize("action", ["deny", "authorize"])
async def test_a_post_without_the_token_is_refused(client, db_session, admin_user, action):
    client_id = await _client_id(db_session)
    await _open_consent(client, client_id)  # the cookie is there; the form field is not
    resp = await client.post("/oauth/authorize", data=_admin_form(client_id, admin_user, action))
    assert resp.status_code == 403
    assert "location" not in resp.headers


@pytest.mark.parametrize("action", ["deny", "authorize"])
async def test_a_post_with_an_invalid_token_is_refused(client, db_session, admin_user, action):
    client_id = await _client_id(db_session)
    token = await _open_consent(client, client_id)
    issued, _, mac = token.partition(".")
    bad = f"{issued}.{'0' * len(mac)}"
    resp = await client.post("/oauth/authorize", data=_admin_form(client_id, admin_user, action, csrf_token=bad))
    assert resp.status_code == 403
    assert "location" not in resp.headers


@pytest.mark.parametrize("action", ["deny", "authorize"])
async def test_a_cross_site_post_without_the_cookie_is_refused(client, db_session, admin_user, action):
    """The token alone is not enough: a page elsewhere can fetch one, but cannot send this browser's cookie."""
    client_id = await _client_id(db_session)
    token = await _open_consent(client, client_id)
    client.cookies.clear()
    resp = await client.post("/oauth/authorize", data=_admin_form(client_id, admin_user, action, csrf_token=token))
    assert resp.status_code == 403
    assert "location" not in resp.headers


async def test_a_token_for_another_request_is_refused(client, db_session, admin_user):
    client_id = await _client_id(db_session)
    token = await _open_consent(client, client_id)
    form = _admin_form(client_id, admin_user, "authorize", csrf_token=token)
    form["state"] = "another-state"
    resp = await client.post("/oauth/authorize", data=form)
    assert resp.status_code == 403


async def test_a_wrong_password_reissues_the_form_with_a_fresh_token(client, db_session, admin_user):
    client_id = await _client_id(db_session)
    token = await _open_consent(client, client_id)
    form = _form(client_id, "authorize", email=admin_user.email, password="wrong", csrf_token=token)
    resp = await client.post("/oauth/authorize", data=form)
    assert resp.status_code == 200 and "Invalid email or password" in resp.text
    fresh = html.unescape(re.search(r'name="csrf_token" value="([^"]+)"', resp.text).group(1))
    retry = await client.post(
        "/oauth/authorize", data=_admin_form(client_id, admin_user, "authorize", csrf_token=fresh)
    )
    assert retry.status_code == 302


async def test_the_whole_flow_still_works_and_spends_the_cookie(client, db_session, admin_user):
    """Consent page, authorize with the token, then exchange the code for tokens with PKCE."""
    client_id, secret = await _registered(db_session)
    token = await _open_consent(client, client_id)
    resp = await client.post("/oauth/authorize", data=_admin_form(client_id, admin_user, "authorize", csrf_token=token))
    assert resp.status_code == 302, resp.text
    assert CONSENT_CSRF_COOKIE in resp.headers.get("set-cookie", "")  # deleted with the redirect
    location = urlsplit(resp.headers["location"])
    query = parse_qs(location.query)
    assert query["state"] == ["st"]

    exchanged = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": GOOD,
            "code_verifier": VERIFIER,
            "client_id": client_id,
            "client_secret": secret,
        },
    )
    assert exchanged.status_code == 200, exchanged.text
    assert exchanged.json()["access_token"]

    # The cookie went with the redirect: the same token cannot be posted again from this browser.
    again = await client.post(
        "/oauth/authorize", data=_admin_form(client_id, admin_user, "authorize", csrf_token=token)
    )
    assert again.status_code == 403


async def test_a_deny_with_the_token_redirects(client, db_session):
    client_id = await _client_id(db_session)
    token = await _open_consent(client, client_id)
    resp = await client.post("/oauth/authorize", data=_form(client_id, "deny", csrf_token=token))
    assert resp.status_code == 302
    assert resp.headers["location"] == f"{GOOD}?error=access_denied&state=st"


async def test_two_interleaved_authorize_flows_both_complete(client, db_session, admin_user):
    """A second authorize tab must not overwrite the first tab's cookie (review round 1): one cookie per request."""
    client_id = await _client_id(db_session)
    first = _query(client_id) | {"state": "first"}
    second = _query(client_id) | {"state": "second"}

    async def _open(query):
        resp = await client.get("/oauth/authorize", params=query)
        assert resp.status_code == 200
        return html.unescape(re.search(r'name="csrf_token" value="([^"]+)"', resp.text).group(1))

    token_first = await _open(first)
    token_second = await _open(second)  # the second tab opens before the first is submitted
    names = [c for c in client.cookies if c.startswith(CONSENT_CSRF_COOKIE)]
    assert len(names) == 2, names

    for query, token in ((first, token_first), (second, token_second)):
        form = {k: v for k, v in query.items() if k != "response_type"}
        form |= {"action": "authorize", "email": admin_user.email, "password": "TestPassword123", "csrf_token": token}
        resp = await client.post("/oauth/authorize", data=form)
        assert resp.status_code == 302, resp.text
        assert parse_qs(urlsplit(resp.headers["location"]).query)["state"] == [query["state"]]
    # Each redirect deleted only its own cookie: after both, none is left.
    assert [c for c in client.cookies if c.startswith(CONSENT_CSRF_COOKIE)] == []


async def test_finishing_one_flow_leaves_the_other_flows_cookie(client, db_session):
    client_id = await _client_id(db_session)
    first = _query(client_id) | {"state": "first"}
    second = _query(client_id) | {"state": "second"}
    resp = await client.get("/oauth/authorize", params=first)
    token_first = html.unescape(re.search(r'name="csrf_token" value="([^"]+)"', resp.text).group(1))
    await client.get("/oauth/authorize", params=second)
    form = {k: v for k, v in first.items() if k != "response_type"} | {"action": "deny", "csrf_token": token_first}
    resp = await client.post("/oauth/authorize", data=form)
    assert resp.status_code == 302
    deleted = [h for h in resp.headers.get_list("set-cookie") if CONSENT_CSRF_COOKIE in h]
    assert len(deleted) == 1, deleted
    assert len([c for c in client.cookies if c.startswith(CONSENT_CSRF_COOKIE)]) == 1


@pytest.mark.parametrize("token", UNPARSEABLE_TOKENS)
@pytest.mark.parametrize("action", ["deny", "authorize"])
async def test_an_unparseable_token_is_a_403_not_a_500(client, db_session, admin_user, action, token):
    client_id = await _client_id(db_session)
    await _open_consent(client, client_id)
    resp = await client.post("/oauth/authorize", data=_admin_form(client_id, admin_user, action, csrf_token=token))
    assert resp.status_code == 403, resp.text
    assert "Traceback" not in resp.text and "location" not in resp.headers
