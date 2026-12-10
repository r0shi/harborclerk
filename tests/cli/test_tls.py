"""The CLI skips TLS verification for a loopback host only; --ca-cert verifies against a given CA (#665)."""

import ssl

import certifi
import pytest

from harbor_clerk.cli import main as cli_main
from harbor_clerk.cli.client import McpHttpClient
from harbor_clerk.cli.config import CliConfig, resolve_config
from harbor_clerk.cli.errors import EXIT_USAGE
from harbor_clerk.cli.tls import InsecureTLSRefused, is_loopback_url, tls_verify

LOOPBACK = [
    "https://localhost",
    "https://LOCALHOST:8443",
    "https://127.0.0.1",
    "https://127.0.0.2:443",
    "https://[::1]:8443",
]
NOT_LOOPBACK = [
    "https://hc.example.com",
    "https://192.168.1.10:8443",
    "https://localhost.example.com",
    "https://127.0.0.1.example.com",
    "https://[::2]",
    "https://0.0.0.0",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("HARBOR_CLERK_URL", "HARBOR_CLERK_INSECURE_SKIP_VERIFY", "HARBOR_CLERK_CA_CERT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HARBOR_CLERK_API_KEY", "hc_test")


@pytest.mark.parametrize("url", LOOPBACK)
def test_loopback(url):
    assert is_loopback_url(url)
    assert tls_verify(url, insecure=True) is False


@pytest.mark.parametrize("url", NOT_LOOPBACK)
def test_not_loopback_is_refused(url):
    assert not is_loopback_url(url)
    with pytest.raises(InsecureTLSRefused, match="loopback host only"):
        tls_verify(url, insecure=True)


@pytest.mark.parametrize("url", NOT_LOOPBACK)
def test_config_refuses_the_insecure_flag_off_loopback(url):
    with pytest.raises(InsecureTLSRefused, match="HARBOR_CLERK_CA_CERT"):
        resolve_config(url=url, api_key=None, insecure=True)


def test_config_refuses_the_insecure_env_off_loopback(monkeypatch):
    monkeypatch.setenv("HARBOR_CLERK_URL", "https://hc.example.com")
    monkeypatch.setenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", "1")
    with pytest.raises(InsecureTLSRefused):
        resolve_config(url=None, api_key=None, insecure=False)


def test_the_client_refuses_too():
    """A CliConfig built by hand gets the same answer: the client resolves TLS through the same helper."""
    with pytest.raises(InsecureTLSRefused):
        McpHttpClient(CliConfig(url="https://hc.example.com", api_key="hc_test", insecure=True))


def test_non_loopback_without_insecure_is_verified_as_before():
    cfg = resolve_config(url="https://hc.example.com", api_key=None, insecure=False)
    assert tls_verify(cfg.url, insecure=cfg.insecure, ca_cert=cfg.ca_cert) is True


def test_ca_cert_from_flag_and_env(monkeypatch):
    cfg = resolve_config(url="https://hc.example.com", api_key=None, insecure=False, ca_cert=certifi.where())
    assert cfg.ca_cert == certifi.where()
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", certifi.where())
    cfg = resolve_config(url="https://hc.example.com", api_key=None, insecure=False)
    ctx = tls_verify(cfg.url, ca_cert=cfg.ca_cert)
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


# ── the CA is additive; insecure on loopback wins over it (review round 1) ──
#
# The macOS shim sets HARBOR_CLERK_CA_CERT to the gateway's root CA for every hostname, so a CA must never
# break a host the default trust already accepts, nor a loopback --insecure the user asks for.


@pytest.fixture
def two_cas(tmp_path, monkeypatch):
    """A "public" CA the default trust holds (via SSL_CERT_FILE, which httpx honours) and the gateway's own CA."""
    from tests.cli.tls_fixtures import make_ca

    public = make_ca(tmp_path, "public root")
    gateway = make_ca(tmp_path, "gateway root")
    monkeypatch.setenv("SSL_CERT_FILE", str(public.cert_path))
    return public, gateway


def test_a_ca_adds_to_the_default_trust(two_cas, tmp_path):
    """Scenarios B and C: a host with a publicly trusted certificate still verifies with the gateway CA set,
    and the gateway itself verifies too."""
    from tests.cli.tls_fixtures import handshake_ok, server_context

    public, gateway = two_cas
    ctx = tls_verify("https://harbor.example.com", ca_cert=gateway.cert_path)
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert handshake_ok(ctx, server_context(public, tmp_path)), "a publicly trusted host must still verify"
    assert handshake_ok(ctx, server_context(gateway, tmp_path)), "the gateway's own certificate verifies"


def test_without_a_ca_the_gateway_is_not_trusted(two_cas, tmp_path):
    """The control: the default trust alone does not accept the gateway, so the CA is what makes it verify."""
    from tests.cli.tls_fixtures import handshake_ok, server_context

    _public, gateway = two_cas
    import httpx

    assert not handshake_ok(httpx.create_ssl_context(), server_context(gateway, tmp_path))


def test_scenario_b_a_shim_ca_with_a_public_host_resolves(monkeypatch, two_cas):
    """A loopback shim's CA, then HARBOR_CLERK_URL pointed at a host with a public certificate: no refusal."""
    _public, gateway = two_cas
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", str(gateway.cert_path))
    monkeypatch.setenv("HARBOR_CLERK_URL", "https://harbor.example.com")
    cfg = resolve_config(url=None, api_key=None, insecure=False)
    assert cfg.ca_cert == str(gateway.cert_path) and not cfg.insecure


def test_scenario_a_and_c_loopback_insecure_wins_over_a_ca_with_a_note(monkeypatch, capsys, two_cas):
    """The shim's CA plus a user's insecure for https://localhost:8443: it runs, unverified, and says so."""
    _public, gateway = two_cas
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", str(gateway.cert_path))
    monkeypatch.setenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", "1")
    cfg = resolve_config(url="https://localhost:8443", api_key=None, insecure=False)
    assert tls_verify(cfg.url, insecure=cfg.insecure, ca_cert=cfg.ca_cert) is False
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "is ignored" in err and "HARBOR_CLERK_CA_CERT" in err


def test_insecure_off_loopback_is_still_refused_with_a_ca_set(monkeypatch, two_cas):
    _public, gateway = two_cas
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", str(gateway.cert_path))
    with pytest.raises(InsecureTLSRefused):
        resolve_config(url="https://harbor.example.com", api_key=None, insecure=True)


def test_no_note_without_both(capsys):
    resolve_config(url="https://localhost:8443", api_key=None, insecure=True)
    resolve_config(url="https://hc.example.com", api_key=None, insecure=False, ca_cert=certifi.where())
    assert capsys.readouterr().err == ""


def test_a_ca_cert_that_does_not_load_is_a_usage_error(tmp_path):
    with pytest.raises(ValueError, match="Cannot load the CA certificate"):
        resolve_config(url="https://hc.example.com", api_key=None, insecure=False, ca_cert=str(tmp_path / "x.pem"))


def test_the_command_line_exits_with_a_usage_error_before_any_request(capsys):
    code = cli_main.main(["search", "anything", "--url", "https://hc.example.com", "--insecure"])
    assert code == EXIT_USAGE
    err = capsys.readouterr().err
    assert "loopback host only" in err and "--ca-cert" in err


def test_a_rejected_certificate_tells_the_operator_what_to_set():
    """A verification failure names HARBOR_CLERK_CA_CERT, not just the OpenSSL error (#665)."""
    import httpx

    from harbor_clerk.cli.client import CERTIFICATE_HINT, McpClientError

    def _reject(request):
        cause = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed") from cause

    client = McpHttpClient(CliConfig(url="https://hc.example.com", api_key="hc_test", insecure=False))
    client._http = httpx.Client(base_url="https://hc.example.com", transport=httpx.MockTransport(_reject))
    with pytest.raises(McpClientError) as info:
        client.call_tool("kb_search", {"query": "x"})
    assert info.value.kind == "connection"
    assert CERTIFICATE_HINT in info.value.message and "HARBOR_CLERK_CA_CERT" in info.value.message


def test_another_connection_error_gets_no_certificate_hint():
    import httpx

    from harbor_clerk.cli.client import CERTIFICATE_HINT, McpClientError

    def _refuse(request):
        raise httpx.ConnectError("[Errno 61] Connection refused")

    client = McpHttpClient(CliConfig(url="https://hc.example.com", api_key="hc_test", insecure=False))
    client._http = httpx.Client(base_url="https://hc.example.com", transport=httpx.MockTransport(_refuse))
    with pytest.raises(McpClientError) as info:
        client.call_tool("kb_search", {"query": "x"})
    assert CERTIFICATE_HINT not in info.value.message
