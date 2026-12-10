"""The CLI always verifies TLS (#665), against the OS trust store (truststore). --ca-cert adds a CA to it, and
with none the macOS gateway's root CA is added when it exists, for any host, so CLI shims installed before #665
keep working."""

import ssl
from pathlib import Path

import certifi
import httpx
import pytest

from harbor_clerk.cli import main as cli_main
from harbor_clerk.cli.client import McpHttpClient
from harbor_clerk.cli.config import CliConfig, resolve_config
from harbor_clerk.cli.tls import native_gateway_root_ca, os_trust, tls_verify

URLS = [  # loopback, LAN, Tailscale-style and public hosts alike
    "https://localhost:8443",
    "https://127.0.0.1:8443",
    "https://[::1]:8443",
    "https://hc.example.com",
    "https://192.168.1.10:8443",
    "https://localhost.example.com",
    "https://127.0.0.1.example.com",
    "https://[::2]",
    "https://0.0.0.0",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for name in ("HARBOR_CLERK_URL", "HARBOR_CLERK_INSECURE_SKIP_VERIFY", "HARBOR_CLERK_CA_CERT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HARBOR_CLERK_API_KEY", "hc_test")
    # A home of the test's own: the native gateway's root CA is looked up under it.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_the_cli_verifies_against_the_os_trust_store():
    """Review round 4: certifi alone never reads the macOS keychain, so an operator's mkcert or company CA trusted
    there failed. The CLI's base trust is the OS store, through truststore; a CA is added to it."""
    import truststore

    for ctx in (os_trust(), os_trust(ca_cert=certifi.where())):
        assert isinstance(ctx, truststore.SSLContext)
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_the_client_uses_the_os_trust_store(monkeypatch):
    import truststore

    from harbor_clerk.cli import client as cli_client

    built: list = []
    real = cli_client.os_trust

    def _spy(**kwargs):
        built.append(real(**kwargs))
        return built[-1]

    monkeypatch.setattr(cli_client, "os_trust", _spy)
    McpHttpClient(CliConfig(url="https://hc.example.com", api_key="hc_test"))
    assert len(built) == 1 and isinstance(built[0], truststore.SSLContext)


def test_a_ca_is_added_to_the_os_trust_store(two_cas, tmp_path):
    from tests.cli.tls_fixtures import handshake_ok, server_context

    _public, gateway = two_cas
    assert handshake_ok(os_trust(ca_cert=gateway.cert_path), server_context(gateway, tmp_path))
    assert not handshake_ok(os_trust(), server_context(gateway, tmp_path)), "the CA is what makes it verify"


def test_there_is_no_insecure_flag(capsys):
    with pytest.raises(SystemExit):
        cli_main.main(["search", "anything", "--url", "https://hc.example.com", "--insecure"])
    assert "unrecognized arguments: --insecure" in capsys.readouterr().err


def test_without_a_ca_the_default_trust_verifies():
    assert tls_verify() is True  # the acceptance suite's helper
    cfg = resolve_config(url="https://hc.example.com", api_key=None)
    assert cfg.ca_cert is None


def test_ca_cert_from_flag_and_env(monkeypatch):
    cfg = resolve_config(url="https://hc.example.com", api_key=None, ca_cert=certifi.where())
    assert cfg.ca_cert == certifi.where()
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", certifi.where())
    cfg = resolve_config(url="https://hc.example.com", api_key=None)
    ctx = tls_verify(ca_cert=cfg.ca_cert)
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_a_ca_cert_that_does_not_load_is_a_usage_error(tmp_path):
    with pytest.raises(ValueError, match="Cannot load the CA certificate"):
        resolve_config(url="https://hc.example.com", api_key=None, ca_cert=str(tmp_path / "x.pem"))


# ── the acceptance suite's helper: httpx's default trust plus the CA, additive (review round 1) ──


@pytest.fixture
def two_cas(tmp_path, monkeypatch):
    """A "public" CA the default trust holds (via SSL_CERT_FILE, which httpx honours) and the gateway's own CA."""
    from tests.cli.tls_fixtures import make_ca

    public = make_ca(tmp_path, "public root")
    gateway = make_ca(tmp_path, "gateway root")
    monkeypatch.setenv("SSL_CERT_FILE", str(public.cert_path))
    return public, gateway


def test_a_ca_adds_to_the_default_trust(two_cas, tmp_path):
    """A host with a publicly trusted certificate still verifies with the gateway CA set, and so does the gateway."""
    from tests.cli.tls_fixtures import handshake_ok, server_context

    public, gateway = two_cas
    ctx = tls_verify(ca_cert=gateway.cert_path)
    assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert handshake_ok(ctx, server_context(public, tmp_path)), "a publicly trusted host must still verify"
    assert handshake_ok(ctx, server_context(gateway, tmp_path)), "the gateway's own certificate verifies"


def test_without_a_ca_the_gateway_is_not_trusted(two_cas, tmp_path):
    """The control: the default trust alone does not accept the gateway, so the CA is what makes it verify."""
    from tests.cli.tls_fixtures import handshake_ok, server_context

    _public, gateway = two_cas
    assert not handshake_ok(httpx.create_ssl_context(), server_context(gateway, tmp_path))


def test_a_shim_ca_with_a_public_host_resolves(monkeypatch, two_cas):
    """The shim's CA, then HARBOR_CLERK_URL pointed at a host with a public certificate: no refusal."""
    _public, gateway = two_cas
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", str(gateway.cert_path))
    monkeypatch.setenv("HARBOR_CLERK_URL", "https://harbor.example.com")
    cfg = resolve_config(url=None, api_key=None)
    assert cfg.ca_cert == str(gateway.cert_path)


# ── back-compat: an old shim on a Mac sets insecure and no CA ──


def _install_native_root(gateway) -> Path:
    """Put the gateway's CA where the macOS app's Caddy keeps it, under the test's HOME."""
    root = native_gateway_root_ca()
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_bytes(gateway.cert_path.read_bytes())
    return root


def test_the_native_root_ca_path_follows_the_swift_side(tmp_path):
    expected = (
        tmp_path / "home/Library/Application Support/Harbor Clerk/caddy-data/caddy/pki/authorities/local/root.crt"
    )
    assert native_gateway_root_ca() == expected


@pytest.mark.parametrize("url", URLS)
def test_an_old_shim_verifies_against_the_native_root_for_any_host(monkeypatch, capsys, two_cas, tmp_path, url):
    """What an old shim exports (its gateway URL, loopback or a LAN/Tailscale name, the retired insecure switch,
    no CA): the CLI adds the gateway's root CA, the user's own local CA, and says the switch is ignored."""
    from tests.cli.tls_fixtures import handshake_ok, server_context

    _public, gateway = two_cas
    root = _install_native_root(gateway)
    monkeypatch.setenv("HARBOR_CLERK_URL", url)
    monkeypatch.setenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", "1")
    cfg = resolve_config(url=None, api_key=None)
    assert cfg.ca_cert == str(root)
    assert "no longer supported" in capsys.readouterr().err
    assert handshake_ok(os_trust(ca_cert=cfg.ca_cert), server_context(gateway, tmp_path))


def test_no_native_root_when_the_file_is_absent():
    assert not native_gateway_root_ca().exists()
    assert resolve_config(url="https://localhost:8443", api_key=None).ca_cert is None


def test_an_explicit_ca_wins_over_the_native_root(two_cas, monkeypatch):
    _public, gateway = two_cas
    _install_native_root(gateway)
    assert resolve_config(url="https://localhost:8443", api_key=None, ca_cert=certifi.where()).ca_cert == (
        certifi.where()
    )
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", certifi.where())
    assert resolve_config(url="https://mymac.tailnet.ts.net:8443", api_key=None).ca_cert == certifi.where()


@pytest.mark.parametrize("value", ["0", "false", "no", "", "off"])
def test_the_retired_switch_notes_only_when_true(monkeypatch, capsys, value):
    monkeypatch.setenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", value)
    resolve_config(url="https://hc.example.com", api_key=None)
    assert capsys.readouterr().err == ""


# ── what the operator is told when a certificate fails ──


def test_a_rejected_certificate_tells_the_operator_what_to_set():
    """A verification failure names --ca-cert and HARBOR_CLERK_CA_CERT, not just the OpenSSL error (#665)."""
    from harbor_clerk.cli.client import CERTIFICATE_HINT, McpClientError

    def _reject(request):
        cause = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed") from cause

    client = McpHttpClient(CliConfig(url="https://hc.example.com", api_key="hc_test"))
    client._http = httpx.Client(base_url="https://hc.example.com", transport=httpx.MockTransport(_reject))
    with pytest.raises(McpClientError) as info:
        client.call_tool("kb_search", {"query": "x"})
    assert info.value.kind == "connection"
    assert CERTIFICATE_HINT in info.value.message
    assert "--ca-cert" in info.value.message and "HARBOR_CLERK_CA_CERT" in info.value.message
    assert "INSECURE" not in info.value.message


def test_another_connection_error_gets_no_certificate_hint():
    from harbor_clerk.cli.client import CERTIFICATE_HINT, McpClientError

    def _refuse(request):
        raise httpx.ConnectError("[Errno 61] Connection refused")

    client = McpHttpClient(CliConfig(url="https://hc.example.com", api_key="hc_test"))
    client._http = httpx.Client(base_url="https://hc.example.com", transport=httpx.MockTransport(_refuse))
    with pytest.raises(McpClientError) as info:
        client.call_tool("kb_search", {"query": "x"})
    assert CERTIFICATE_HINT not in info.value.message
