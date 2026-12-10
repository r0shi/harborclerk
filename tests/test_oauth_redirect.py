"""OAuth redirects go only to a registered, checked redirect URI (CWE-601).

An OAuth redirect URI is absolute (RFC 6749 §3.1.2), so the guard is an allowlist,
not a same-origin rule: registration refuses a URI that is relative, scheme-relative,
smuggles a backslash, or names a scheme a browser would run; authorize redirects
only to the stored entry the request names exactly, checked again.
"""

import html
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from harbor_clerk.oauth import redirect_uri_problem, redirect_with, register_client

GOOD = "https://client.example/oauth/callback"

ACCEPTED = [
    GOOD,
    "https://client.example/cb?tenant=a",
    "http://127.0.0.1:33418/callback",
    "http://localhost:6274/oauth/callback",
    "http://[::1]:8080/cb",
    "cursor://anysphere.cursor-retrieval/oauth/callback",  # a native app's private-use scheme (RFC 8252 §7.1)
]

# Plain http to the operator's own network: a self-hosted client that worked before the check (review round 2).
PRIVATE_HTTP = [
    "http://10.1.2.3/cb",
    "http://172.16.0.5:8080/cb",
    "http://172.31.255.254/cb",
    "http://192.168.1.20:8080/callback",
    "http://169.254.10.10/cb",  # link-local
    "http://100.101.102.103:3000/cb",  # CGNAT, as Tailscale assigns
    "http://[fd12:3456:789a::1]/cb",  # unique local
    "http://[fe80::1]/cb",  # link-local
    "http://nas.local/cb",
    "http://nas.lan:8080/cb",
    "http://svc.internal/cb",
    "http://router.home.arpa/cb",
    "http://mymac.tailnet-1234.ts.net:8080/cb",
    "http://nas/cb",  # a single label
    "http://NAS.LOCAL./cb",  # case and a trailing dot
    "http://3232235777/cb",  # one number a browser reads as 192.168.1.1
    "http://0xC0A80101/cb",  # the same in hex
    "http://2130706433/cb",  # 127.0.0.1
]

# Plain http to a public host stays refused.
PUBLIC_HTTP = [
    "http://other.example/cb",
    "http://harbor.example.com/cb",
    "http://93.184.216.34/cb",
    "http://172.32.0.1/cb",  # just past 172.16/12
    "http://100.128.0.1/cb",  # just past 100.64/10
    "http://[2001:db8::1]/cb",
    "http://local.example.com/cb",  # "local" as a label, not the suffix
    "http://evil.ts.net.example.com/cb",
    # A numeric single label is an IPv4 literal to a browser, not a name (review round 3).
    "http://134744072/cb",  # 8.8.8.8
    "http://0x08080808/cb",  # 8.8.8.8 in hex
    "http://0/cb",  # 0.0.0.0
    "http://08/cb",  # not a number a browser accepts (8 is not octal)
    "http://99999999999/cb",  # beyond 2**32
    "http://0x/cb",
]

REFUSED = [
    "/oauth/callback",  # a same-origin path: not absolute
    "//other.example/cb",  # scheme-relative
    "/\\other.example/cb",  # a backslash some parsers read as a slash
    "https:\\\\other.example\\cb",
    "https://other.example\\.client.example/cb",  # Python reads one host here, a browser another
    "javascript:void(0)",
    "JavaScript:void(0)",
    "data:text/html,hello",
    "file:///etc/hosts",
    *PUBLIC_HTTP,  # plain http to a public host
    # An encoded host a browser decodes to a public name or address (review round 4).
    "http://evil%2ecom/cb",
    "http://evil\u3002com/cb",  # ideographic full stop
    "http://evil\uff0ecom/cb",  # fullwidth full stop
    "http://%30x08080808/",
    "http://nas:%38%30/cb",  # a percent-escape in the port
    "https://client.example/cb#frag",
    "https://user@other.example/cb",
    "https:///cb",  # no host
    "https://client.example/c b",
    "https://client.example/cb\n",
    "",
]


@pytest.mark.parametrize("uri", ACCEPTED)
def test_registrable_redirect_uris(uri):
    assert redirect_uri_problem(uri) is None


@pytest.mark.parametrize("uri", PRIVATE_HTTP)
def test_plain_http_to_a_private_network_host_is_registrable(uri):
    assert redirect_uri_problem(uri) is None


@pytest.mark.parametrize("uri", PUBLIC_HTTP)
def test_plain_http_to_a_public_host_is_refused_with_why(uri):
    assert (
        redirect_uri_problem(uri)
        == "plain http is allowed to a loopback or private-network host only, not a public one"
    )


@pytest.mark.parametrize("uri", REFUSED)
def test_refused_redirect_uris(uri):
    assert redirect_uri_problem(uri) is not None


def test_a_non_string_is_refused():
    assert redirect_uri_problem(None) is not None
    assert redirect_uri_problem(["https://client.example/cb"]) is not None


def test_redirect_with_keeps_an_existing_query():
    assert redirect_with(GOOD, {"code": "c", "state": "s"}) == f"{GOOD}?code=c&state=s"
    assert redirect_with("https://client.example/cb?tenant=a", {"code": "c"}) == (
        "https://client.example/cb?tenant=a&code=c"
    )
    assert redirect_with("https://client.example/cb?", {"code": "c"}) == "https://client.example/cb?code=c"


def test_redirect_with_parameters_cannot_move_the_target():
    target = redirect_with(GOOD, {"state": "x@other.example/#/?"})
    parts = urlsplit(target)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "client.example", "/oauth/callback")
    assert parse_qs(parts.query)["state"] == ["x@other.example/#/?"]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("uri", REFUSED)
async def test_registration_refuses_a_bad_redirect_uri(client, uri):
    resp = await client.post("/oauth/register", json={"redirect_uris": [GOOD, uri], "client_name": "t"})
    assert resp.status_code == 400, resp.text
    assert "redirect_uris[1] is not allowed" in resp.json()["detail"]


async def test_registration_accepts_good_redirect_uris(client):
    resp = await client.post("/oauth/register", json={"redirect_uris": ACCEPTED, "client_name": "t"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["redirect_uris"] == ACCEPTED


async def _register(db_session, uris: list[str]) -> str:
    # Straight to the store, as a client registered before registration checked its URIs.
    registered, _secret = await register_client(db_session, redirect_uris=uris, client_name="t")
    return str(registered.client_id)


def _authorize_query(client_id: str, redirect_uri: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": "st",
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
    }


def _authorize_form(client_id: str, redirect_uri: str, action: str, **extra: str) -> dict[str, str]:
    form = _authorize_query(client_id, redirect_uri)
    del form["response_type"]
    return {**form, "action": action, **extra}


async def test_authorize_refuses_an_unregistered_absolute_url(client, db_session):
    client_id = await _register(db_session, [GOOD])
    for other in ("https://other.example/cb", "//other.example/cb", "/\\other.example/cb", "javascript:void(0)"):
        resp = await client.get("/oauth/authorize", params=_authorize_query(client_id, other))
        assert resp.status_code == 400, other
        resp = await client.post("/oauth/authorize", data=_authorize_form(client_id, other, "deny"))
        assert resp.status_code == 400, other
        assert "location" not in resp.headers


async def test_authorize_refuses_a_stored_uri_registration_would_refuse(client, db_session):
    """An exact match is not enough: the stored URI is checked again before any redirect."""
    for stored in ("javascript:void(0)", "//other.example/cb", "/oauth/callback", "http://other.example/cb"):
        client_id = await _register(db_session, [stored])
        resp = await client.get("/oauth/authorize", params=_authorize_query(client_id, stored))
        assert resp.status_code == 400, stored
        resp = await client.post("/oauth/authorize", data=_authorize_form(client_id, stored, "deny"))
        assert resp.status_code == 400, stored
        assert "location" not in resp.headers


async def _consent_token(client, client_id: str, redirect_uri: str) -> str:
    """Open the consent page as a browser does: it sets the CSRF cookie on ``client`` and returns the form token."""
    resp = await client.get("/oauth/authorize", params=_authorize_query(client_id, redirect_uri))
    assert resp.status_code == 200, resp.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    assert match, "the consent form carries a CSRF token"
    return html.unescape(match.group(1))


async def test_deny_redirects_to_the_registered_uri(client, db_session):
    with_query = "https://client.example/cb?tenant=a"
    client_id = await _register(db_session, [GOOD, with_query])
    token = await _consent_token(client, client_id, with_query)
    resp = await client.post("/oauth/authorize", data=_authorize_form(client_id, with_query, "deny", csrf_token=token))
    assert resp.status_code == 302
    assert resp.headers["location"] == f"{with_query}&error=access_denied&state=st"


async def test_approve_redirects_with_a_code_to_the_registered_uri(client, db_session, admin_user):
    client_id = await _register(db_session, [GOOD])
    token = await _consent_token(client, client_id, GOOD)
    form = _authorize_form(
        client_id, GOOD, "approve", email=admin_user.email, password="TestPassword123", csrf_token=token
    )
    resp = await client.post("/oauth/authorize", data=form)
    assert resp.status_code == 302, resp.text
    location = urlsplit(resp.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == GOOD
    query = parse_qs(location.query)
    assert query["state"] == ["st"] and query["code"][0]


async def test_a_registered_uri_the_rule_now_refuses_says_why(client, db_session):
    """A client registered before the check with http to a public host learns what changed (review round 1)."""
    lan = "http://harbor.example.com/cb"
    client_id = await _register(db_session, [lan])
    for resp in (
        await client.get("/oauth/authorize", params=_authorize_query(client_id, lan)),
        await client.post("/oauth/authorize", data=_authorize_form(client_id, lan, "deny")),
    ):
        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert "registered but no longer allowed" in detail and "private-network host only" in detail
        assert "Re-register" in detail and "https" in detail
        assert "location" not in resp.headers


async def test_an_unregistered_uri_still_reads_not_registered(client, db_session):
    client_id = await _register(db_session, [GOOD])
    resp = await client.get("/oauth/authorize", params=_authorize_query(client_id, "https://other.example/cb"))
    assert resp.status_code == 400 and resp.json()["detail"] == "redirect_uri not registered"


async def test_a_lan_client_registered_before_the_check_still_authorizes(client, db_session):
    """Review round 2: http to a private-network host keeps working for an existing client."""
    lan = "http://192.168.1.20:8080/callback"
    client_id = await _register(db_session, [lan])
    resp = await client.get("/oauth/authorize", params=_authorize_query(client_id, lan))
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    "uri", ["http://evil%2ecom/cb", "http://evil\u3002com/cb", "http://evil\uff0ecom/cb", "http://%30x08080808/"]
)
def test_an_encoded_host_is_refused_for_what_it_is(uri):
    assert redirect_uri_problem(uri) == "the host has a percent-escape or a non-ASCII character"
