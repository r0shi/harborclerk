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


def test_ca_cert_and_insecure_are_exclusive(monkeypatch):
    with pytest.raises(ValueError, match="exclusive"):
        resolve_config(url="https://localhost", api_key=None, insecure=True, ca_cert=certifi.where())
    monkeypatch.setenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", "1")
    monkeypatch.setenv("HARBOR_CLERK_CA_CERT", certifi.where())
    with pytest.raises(ValueError, match="exclusive"):
        resolve_config(url="https://localhost", api_key=None, insecure=False)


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
