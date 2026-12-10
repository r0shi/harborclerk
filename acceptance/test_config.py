"""The suite's safety switches, checked offline."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from acceptance import config
from acceptance.config import AcceptanceConfig


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in list(os.environ):
        if name.startswith("HC_"):
            monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_skips_without_an_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    with pytest.raises(pytest.skip.Exception, match="HC_API_BASE"):
        config.load_config()


def test_skips_without_admin_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, HC_API_BASE="http://localhost:8100")
    with pytest.raises(pytest.skip.Exception, match="HC_USERNAME"):
        config.load_config()


def test_wipe_requires_the_disposable_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run that would empty the instance fails loudly, it does not skip."""
    _env(monkeypatch, HC_API_BASE="http://localhost:8100", HC_USERNAME="a@b.c", HC_PASSWORD="x", HC_ACCEPTANCE_WIPE="1")
    with pytest.raises(pytest.fail.Exception, match="DISPOSABLE"):
        config.load_config()


def test_wipe_is_refused_against_a_non_loopback_instance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The disposable instance is local by definition; a remote wipe is a typo."""
    _env(
        monkeypatch,
        HC_API_BASE="https://mini.local:8443",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
        HC_ACCEPTANCE_WIPE="1",
        HC_ACCEPTANCE_DISPOSABLE="1",
    )
    with pytest.raises(pytest.fail.Exception, match="loopback"):
        config.load_config()


def test_wipe_is_allowed_on_loopback_with_both_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(
        monkeypatch,
        HC_API_BASE="http://127.0.0.1:8100",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
        HC_ACCEPTANCE_WIPE="1",
        HC_ACCEPTANCE_DISPOSABLE="1",
        HC_ACCEPTANCE_KEEP="1",
    )
    cfg = config.load_config()
    assert cfg.wipe and cfg.disposable and cfg.keep


def test_folder_root_must_exist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(
        monkeypatch,
        HC_API_BASE="http://localhost:8100",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path / "missing"),
    )
    with pytest.raises(pytest.skip.Exception, match="not a directory"):
        config.load_config()


def test_compose_target_is_skipped_with_the_reason(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(
        monkeypatch,
        HC_API_BASE="https://localhost",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
        HC_ACCEPTANCE_FOLDER_ROOT_IN_INSTANCE="/data/watch",
    )
    with pytest.raises(pytest.skip.Exception, match="Compose"):
        config.load_config()


def test_config_json_must_be_a_file_and_is_tilde_expanded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = dict(
        HC_API_BASE="http://localhost:8100",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
    )
    _env(monkeypatch, **base, HC_ACCEPTANCE_CONFIG_JSON=str(tmp_path / "missing.json"))
    with pytest.raises(pytest.fail.Exception, match="is not a file"):
        config.load_config()
    cfg_json = tmp_path / "config.json"
    cfg_json.write_text("{}")
    monkeypatch.setenv("HOME", str(tmp_path))
    _env(monkeypatch, **base, HC_ACCEPTANCE_CONFIG_JSON="~/config.json")
    assert config.load_config().config_json == cfg_json
    _env(monkeypatch, **base)
    assert config.load_config().config_json is None


def test_config_json_is_refused_for_a_non_loopback_instance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The file is local; a remote API never reads it, and the checks would fail with misleading messages."""
    cfg_json = tmp_path / "config.json"
    cfg_json.write_text("{}")
    _env(
        monkeypatch,
        HC_API_BASE="https://mini.local:8443",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
        HC_ACCEPTANCE_CONFIG_JSON=str(cfg_json),
    )
    with pytest.raises(pytest.fail.Exception, match="loopback"):
        config.load_config()


def test_allow_model_swap_follows_disposable_or_its_own_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = dict(
        HC_API_BASE="http://localhost:8100",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
    )
    _env(monkeypatch, **base)
    assert config.load_config().allow_model_swap is False
    _env(monkeypatch, **base, HC_ACCEPTANCE_DISPOSABLE="1")
    assert config.load_config().allow_model_swap is True
    _env(monkeypatch, **base, HC_ACCEPTANCE_ALLOW_MODEL_SWAP="true")
    assert config.load_config().allow_model_swap is True


def test_config_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _env(
        monkeypatch,
        HC_API_BASE="http://localhost:8100/",
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
        HC_ACCEPTANCE_RUN_ID="abc123",
    )
    cfg = config.load_config()
    assert cfg.api_base == "http://localhost:8100"  # trailing slash stripped
    assert cfg.folder_path == tmp_path.resolve() / "hc-acceptance-abc123"
    assert cfg.folder_path_in_instance == str(cfg.folder_path)
    assert not cfg.wipe and not cfg.disposable and not cfg.insecure and not cfg.keep
    assert cfg.ingest_timeout_s == 900 and cfg.ask_timeout_s == 300


def test_folder_path_in_instance_maps_to_the_container_side(tmp_path: Path) -> None:
    cfg = AcceptanceConfig(
        api_base="https://localhost",
        username="a@b.c",
        password="x",
        folder_root=tmp_path,
        folder_root_in_instance="/data/watch",
        insecure=True,
        disposable=False,
        wipe=False,
        keep=False,
        config_json=None,
        allow_model_swap=False,
        run_id="abc123",
        ingest_timeout_s=1,
        ask_timeout_s=1,
        model_timeout_s=1,
    )
    assert cfg.folder_path == tmp_path / "hc-acceptance-abc123"
    assert cfg.folder_path_in_instance == "/data/watch/hc-acceptance-abc123"


# ── TLS (#665): HC_INSECURE is for a loopback instance only; HC_CA_CERT verifies ──


def _tls_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, api_base: str, **values: str) -> None:
    _env(
        monkeypatch,
        HC_API_BASE=api_base,
        HC_USERNAME="a@b.c",
        HC_PASSWORD="x",
        HC_ACCEPTANCE_FOLDER_ROOT=str(tmp_path),
        **values,
    )


@pytest.mark.parametrize(
    "api_base", ["https://mini.local:8443", "https://192.168.1.10", "https://localhost.example.com"]
)
def test_insecure_is_refused_against_a_non_loopback_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, api_base: str
) -> None:
    _tls_env(monkeypatch, tmp_path, api_base, HC_INSECURE="1")
    with pytest.raises(pytest.fail.Exception, match="HC_INSECURE is refused.*loopback host only.*HC_CA_CERT"):
        config.load_config()


@pytest.mark.parametrize("api_base", ["https://localhost:8443", "https://127.0.0.1", "https://[::1]:8443"])
def test_insecure_is_allowed_on_loopback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, api_base: str) -> None:
    _tls_env(monkeypatch, tmp_path, api_base, HC_INSECURE="1")
    cfg = config.load_config()
    assert cfg.insecure and cfg.verify is False


def test_ca_cert_verifies_against_that_ca(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import ssl

    import certifi

    _tls_env(monkeypatch, tmp_path, "https://mini.local:8443", HC_CA_CERT=certifi.where())
    cfg = config.load_config()
    assert cfg.ca_cert == Path(certifi.where())
    assert isinstance(cfg.verify, ssl.SSLContext) and cfg.verify.verify_mode == ssl.CERT_REQUIRED


def test_loopback_insecure_wins_over_a_ca_with_a_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import certifi

    _tls_env(monkeypatch, tmp_path, "https://localhost:8443", HC_INSECURE="1", HC_CA_CERT=certifi.where())
    cfg = config.load_config()
    assert cfg.verify is False
    assert "HC_CA_CERT" in capsys.readouterr().err


def test_a_ca_adds_to_the_default_trust(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """HC_CA_CERT is trusted on top of the default trust, never instead of it."""
    import certifi
    import httpx

    one_root = tmp_path / "one-root.pem"  # a CA-only context would hold this one root and nothing else
    one_root.write_text(certifi.contents().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n")
    _tls_env(monkeypatch, tmp_path, "https://mini.local:8443", HC_CA_CERT=str(one_root))
    default = httpx.create_ssl_context().cert_store_stats()["x509_ca"]
    assert default > 1
    assert config.load_config().verify.cert_store_stats()["x509_ca"] == default


def test_mcp_sessions_get_the_suites_verify(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """HC_CA_CERT / HC_INSECURE reach the MCP connection, not only the REST clients."""
    import types

    import httpx

    from acceptance import conftest, hc_client
    from acceptance.hc_client import McpSession

    _tls_env(monkeypatch, tmp_path, "https://localhost:8443", HC_INSECURE="1")
    cfg = config.load_config()
    factory = conftest.mcp.__wrapped__(cfg)
    built: list[dict] = []

    def _recording_client(*args, **kwargs):
        built.append(kwargs)
        return httpx.AsyncClient(*args, **kwargs)

    monkeypatch.setattr(hc_client, "httpx", types.SimpleNamespace(AsyncClient=_recording_client, Timeout=httpx.Timeout))
    for session in (factory.bearer("hc_x"), factory.url_token("hc_x")):
        assert isinstance(session, McpSession)
        session._connect()  # the installed mcp takes the client this builds (streamable_http_client)
        assert built and built[-1]["verify"] is False, built
        built.clear()


def test_a_ca_cert_that_does_not_load_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _tls_env(monkeypatch, tmp_path, "https://mini.local:8443", HC_CA_CERT=str(tmp_path / "missing.pem"))
    with pytest.raises(pytest.fail.Exception, match="TLS settings refused"):
        config.load_config()


def test_non_loopback_without_insecure_verifies_as_before(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _tls_env(monkeypatch, tmp_path, "https://mini.local:8443")
    assert config.load_config().verify is True


def test_report_tools_refuse_insecure_off_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """report.py --probe / --verify-clean build their client from the same switches."""
    from harbor_clerk.cli.tls import InsecureTLSRefused

    _env(monkeypatch, HC_INSECURE="1")
    with pytest.raises(InsecureTLSRefused):
        config.tls_verify_from_env("https://mini.local:8443")
    assert config.tls_verify_from_env("https://localhost:8443") is False


def test_the_cli_subprocess_gets_the_ca_cert(tmp_path: Path) -> None:
    from acceptance import access

    env = access.cli_env("https://mini.local:8443", "hc_new", ca_cert=tmp_path / "root.crt")
    assert env["HARBOR_CLERK_CA_CERT"] == str(tmp_path / "root.crt")
    assert "HARBOR_CLERK_INSECURE_SKIP_VERIFY" not in env
