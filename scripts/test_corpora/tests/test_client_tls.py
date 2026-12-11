"""The harness always verifies TLS (#665): --ca-cert adds the server's own CA to the default trust, and there is
no switch that skips the check."""

import ssl

import certifi
import pytest

from scripts.test_corpora.runner.client import HarborClerkClient, tls_verify


def test_without_a_ca_the_certificate_is_verified():
    assert tls_verify() is True
    assert HarborClerkClient("https://localhost").verify is True


def test_ca_cert_verifies_against_that_bundle():
    ctx = tls_verify(ca_cert=certifi.where())
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_ca_cert_that_does_not_exist_fails_loudly(tmp_path):
    with pytest.raises(OSError):
        tls_verify(ca_cert=tmp_path / "missing.pem")


def test_a_ca_adds_to_the_default_trust(tmp_path):
    """--ca-cert is trusted on top of the default trust (what verify=True uses), never instead of it: a CA-only
    context would refuse every publicly trusted host."""
    import httpx

    one_root = tmp_path / "one-root.pem"
    first_pem = certifi.contents().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    one_root.write_text(first_pem)
    default = httpx.create_ssl_context().cert_store_stats()["x509_ca"]
    ctx = tls_verify(ca_cert=one_root)
    assert default > 1
    assert ctx.cert_store_stats()["x509_ca"] == default, "the default roots are all still there"


def test_mcp_sessions_get_the_clients_verify(monkeypatch):
    """The MCP connection checks the certificate the way the REST client does (--ca-cert)."""
    import types

    import httpx

    from scripts.test_corpora.runner import client
    from scripts.test_corpora.runner.client import SyncMcpSession

    built: list[dict] = []

    def _recording_client(*args, **kwargs):
        built.append(kwargs)
        return httpx.AsyncClient(*args, **kwargs)

    marker = tls_verify(ca_cert=certifi.where())
    monkeypatch.setattr(
        client, "httpx", types.SimpleNamespace(AsyncClient=_recording_client, Timeout=httpx.Timeout, Auth=httpx.Auth)
    )
    session = SyncMcpSession(url="https://hc.example.com/mcp/mcp", verify=marker)
    session._http_client_factory()(headers={"a": "b"}, timeout=httpx.Timeout(5.0))
    assert built[-1]["verify"] is marker
    SyncMcpSession(url="https://localhost/mcp/mcp")._http_client_factory()()
    assert built[-1]["verify"] is True, "the default is verified"
    # mcp's own factory follows redirects; ours must too, or a proxy's redirect surfaces as a bare 3xx.
    assert all(kwargs["follow_redirects"] is True for kwargs in built)


# ── the command lines: --ca-cert only ──


@pytest.mark.parametrize(
    "module, argv",
    [
        ("sweep", ["--run-id", "t", "--api-base", "https://127.0.0.1:8443", "--insecure"]),
        ("rerun_pr_j", ["--label", "t", "--api-base", "https://127.0.0.1:8443", "--insecure"]),
    ],
)
def test_there_is_no_insecure_flag(module, argv, tmp_path, capsys):
    import importlib

    runner = importlib.import_module(f"scripts.test_corpora.runner.{module}")
    with pytest.raises(SystemExit) as exit_info:
        runner.main([*argv, "--workdir", str(tmp_path)])
    assert exit_info.value.code == 2
    assert "unrecognized arguments: --insecure" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_sweep_refuses_a_ca_cert_that_does_not_load(tmp_path, capsys):
    from scripts.test_corpora.runner import sweep

    missing = tmp_path / "missing.pem"
    argv = ["--run-id", "t", "--workdir", str(tmp_path), "--api-base", "https://hc.example.com"]
    with pytest.raises(SystemExit) as exit_info:
        sweep.main([*argv, "--ca-cert", str(missing)])
    assert exit_info.value.code == 2
    assert "--ca-cert" in capsys.readouterr().err


def test_the_mcp_sessions_get_the_ca_for_any_mcp_url(monkeypatch):
    """HC_MCP_URL may name another host: its session is verified with the same --ca-cert, never unverified."""
    from scripts.test_corpora.runner import rerun_pr_j

    monkeypatch.setenv("HC_MCP_URL", "https://mcp.example.com/mcp/mcp")
    monkeypatch.setenv("HC_API_KEY", "hc_test")
    session = rerun_pr_j._make_mcp_session(api_base="https://127.0.0.1:8443", ca_cert=certifi.where())
    assert isinstance(session._verify, ssl.SSLContext)
    assert rerun_pr_j._make_mcp_session(api_base="https://127.0.0.1:8443")._verify is True
