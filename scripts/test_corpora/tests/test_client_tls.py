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


def test_insecure_and_ca_cert_are_exclusive():
    with pytest.raises(ValueError, match="exclusive"):
        tls_verify("https://localhost", insecure=True, ca_cert=certifi.where())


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
