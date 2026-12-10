"""--insecure is for a loopback host only; --ca-cert verifies against the server's own CA (#665)."""

import ssl

import certifi
import pytest

from scripts.test_corpora.runner.client import (
    HarborClerkClient,
    InsecureTLSRefused,
    is_loopback_url,
    tls_verify,
)

LOOPBACK = [
    "https://localhost",
    "https://LOCALHOST:8443",
    "https://127.0.0.1",
    "https://127.0.0.2:443",
    "https://[::1]",
]
NOT_LOOPBACK = [
    "https://hc.example.com",
    "https://192.168.1.10",
    "https://10.0.0.5:8443",
    "https://localhost.example.com",  # a name that starts like loopback is not loopback
    "https://127.0.0.1.example.com",
    "https://[::2]",
    "https://0.0.0.0",
]


@pytest.mark.parametrize("url", LOOPBACK)
def test_loopback_hosts(url):
    assert is_loopback_url(url)


@pytest.mark.parametrize("url", NOT_LOOPBACK)
def test_hosts_that_are_not_loopback(url):
    assert not is_loopback_url(url)


@pytest.mark.parametrize("url", LOOPBACK)
def test_insecure_is_allowed_on_loopback(url):
    assert tls_verify(url, insecure=True) is False


@pytest.mark.parametrize("url", NOT_LOOPBACK)
def test_insecure_is_refused_off_loopback(url):
    with pytest.raises(InsecureTLSRefused, match="loopback host only"):
        tls_verify(url, insecure=True)


@pytest.mark.parametrize("url", NOT_LOOPBACK)
def test_the_client_refuses_insecure_off_loopback(url):
    with pytest.raises(InsecureTLSRefused):
        HarborClerkClient(url, insecure=True)


def test_without_flags_the_certificate_is_verified():
    assert tls_verify("https://hc.example.com") is True
    assert tls_verify("https://localhost") is True


def test_ca_cert_verifies_against_that_bundle():
    ctx = tls_verify("https://hc.example.com", ca_cert=certifi.where())
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_ca_cert_that_does_not_exist_fails_loudly(tmp_path):
    with pytest.raises(OSError):
        tls_verify("https://hc.example.com", ca_cert=tmp_path / "missing.pem")


def test_loopback_insecure_wins_over_a_ca():
    assert tls_verify("https://localhost", insecure=True, ca_cert=certifi.where()) is False


def test_insecure_off_loopback_is_refused_even_with_a_ca():
    with pytest.raises(InsecureTLSRefused):
        tls_verify("https://hc.example.com", insecure=True, ca_cert=certifi.where())


def test_a_ca_adds_to_the_default_trust(tmp_path, monkeypatch):
    """--ca-cert is trusted on top of the default trust (what verify=True uses), never instead of it: a CA-only
    context would refuse every publicly trusted host."""
    import httpx

    one_root = tmp_path / "one-root.pem"
    first_pem = certifi.contents().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    one_root.write_text(first_pem)
    default = httpx.create_ssl_context().cert_store_stats()["x509_ca"]
    ctx = tls_verify("https://hc.example.com", ca_cert=one_root)
    assert default > 1
    assert ctx.cert_store_stats()["x509_ca"] == default, "the default roots are all still there"


def test_the_sweep_notes_that_insecure_ignores_the_ca(capsys):
    from scripts.test_corpora.runner import client, sweep

    parser = sweep.make_parser()
    argv = ["--run-id", "t", "--api-base", "https://127.0.0.1:8443", "--insecure", "--ca-cert", certifi.where()]
    client.check_tls_arguments(parser, parser.parse_args(argv))
    assert "is ignored" in capsys.readouterr().err


def test_mcp_sessions_get_the_clients_verify(monkeypatch):
    """The MCP connection checks the certificate the way the REST client does (--ca-cert, --insecure)."""
    import types

    import httpx

    from scripts.test_corpora.runner import client
    from scripts.test_corpora.runner.client import SyncMcpSession

    built: list[dict] = []

    def _recording_client(*args, **kwargs):
        built.append(kwargs)
        return httpx.AsyncClient(*args, **kwargs)

    marker = tls_verify("https://hc.example.com", ca_cert=certifi.where())
    monkeypatch.setattr(
        client, "httpx", types.SimpleNamespace(AsyncClient=_recording_client, Timeout=httpx.Timeout, Auth=httpx.Auth)
    )
    session = SyncMcpSession(url="https://hc.example.com/mcp/mcp", verify=marker)
    session._http_client_factory()(headers={"a": "b"}, timeout=httpx.Timeout(5.0))
    assert built[-1]["verify"] is marker
    session = SyncMcpSession(url="https://localhost/mcp/mcp", verify=False)
    session._http_client_factory()()
    assert built[-1]["verify"] is False
    # mcp's own factory follows redirects; ours must too, or a proxy's redirect surfaces as a bare 3xx.
    assert all(kwargs["follow_redirects"] is True for kwargs in built)


def test_the_rest_client_exposes_its_verify_for_the_mcp_session():
    hc = HarborClerkClient("https://localhost", insecure=True)
    assert hc.verify is False


# ── the command lines refuse before anything runs ──


def test_sweep_refuses_insecure_off_loopback(tmp_path, capsys):
    from scripts.test_corpora.runner import sweep

    argv = ["--run-id", "t", "--workdir", str(tmp_path), "--api-base", "https://hc.example.com", "--insecure"]
    with pytest.raises(SystemExit) as exit_info:
        sweep.main(argv)
    assert exit_info.value.code == 2
    assert "loopback host only" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [], "refused before it created a run directory"


def test_sweep_refuses_a_ca_cert_that_does_not_load(tmp_path, capsys):
    from scripts.test_corpora.runner import sweep

    missing = tmp_path / "missing.pem"
    argv = ["--run-id", "t", "--workdir", str(tmp_path), "--api-base", "https://hc.example.com"]
    with pytest.raises(SystemExit) as exit_info:
        sweep.main([*argv, "--ca-cert", str(missing)])
    assert exit_info.value.code == 2


def test_sweep_accepts_insecure_on_loopback():
    from scripts.test_corpora.runner import client, sweep

    parser = sweep.make_parser()
    args = parser.parse_args(["--run-id", "t", "--api-base", "https://127.0.0.1:8443", "--insecure"])
    client.check_tls_arguments(parser, args)  # does not exit


def test_rerun_pr_j_refuses_insecure_off_loopback(tmp_path, capsys):
    from scripts.test_corpora.runner import rerun_pr_j

    argv = ["--label", "t", "--workdir", str(tmp_path), "--api-base", "https://hc.example.com", "--insecure"]
    with pytest.raises(SystemExit) as exit_info:
        rerun_pr_j.main(argv)
    assert exit_info.value.code == 2
    assert "loopback host only" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_answer_eval_live_capture_refuses_insecure_off_loopback(monkeypatch):
    """--mode answer-eval goes through the sweep's parser; its client is the same gate besides."""
    from scripts.test_corpora.runner import answer_eval

    monkeypatch.setenv("HC_USERNAME", "u")
    monkeypatch.setenv("HC_PASSWORD", "p")
    with pytest.raises(InsecureTLSRefused):
        answer_eval._live_capture_fn(api_base="https://hc.example.com", corpus="cuad", model="qwen3-8b", insecure=True)


# ── HC_MCP_URL is a host of its own: --insecure is checked against it too (review round 3) ──


def test_the_sweep_refuses_insecure_for_a_non_loopback_mcp_url(tmp_path, capsys, monkeypatch):
    from scripts.test_corpora.runner import sweep

    monkeypatch.setenv("HC_MCP_URL", "https://mcp.example.com/mcp/mcp")
    argv = ["--run-id", "t", "--workdir", str(tmp_path), "--api-base", "https://127.0.0.1:8443", "--insecure"]
    with pytest.raises(SystemExit) as exit_info:
        sweep.main(argv)
    assert exit_info.value.code == 2
    assert "'mcp.example.com'" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_rerun_pr_j_resolves_the_mcp_sessions_verify_for_the_mcp_url(monkeypatch):
    from scripts.test_corpora.runner import rerun_pr_j

    monkeypatch.setenv("HC_MCP_URL", "https://mcp.example.com/mcp/mcp")
    monkeypatch.setenv("HC_API_KEY", "hc_test")
    with pytest.raises(InsecureTLSRefused, match="mcp.example.com"):
        rerun_pr_j._make_mcp_session(api_base="https://127.0.0.1:8443", insecure=True)


def test_answer_eval_resolves_the_mcp_sessions_verify_for_the_mcp_url(monkeypatch):
    from scripts.test_corpora.runner import answer_eval

    monkeypatch.setenv("HC_MCP_URL", "https://mcp.example.com/mcp/mcp")
    monkeypatch.setenv("HC_API_KEY", "hc_test")
    with pytest.raises(InsecureTLSRefused, match="mcp.example.com"):
        answer_eval._live_capture_fn(
            api_base="https://127.0.0.1:8443", corpus="cuad", model="claude-sonnet-4-6", insecure=True
        )


def test_a_loopback_mcp_url_with_insecure_gets_an_unverified_session(monkeypatch):
    from scripts.test_corpora.runner import rerun_pr_j

    monkeypatch.setenv("HC_MCP_URL", "https://localhost:8443/mcp/mcp")
    monkeypatch.setenv("HC_API_KEY", "hc_test")
    session = rerun_pr_j._make_mcp_session(api_base="https://127.0.0.1:8443", insecure=True)
    assert session._verify is False
