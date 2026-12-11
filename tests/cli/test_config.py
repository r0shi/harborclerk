import pytest

from harbor_clerk.cli.config import resolve_config


def test_url_defaults_to_localhost(monkeypatch):
    monkeypatch.delenv("HARBOR_CLERK_URL", raising=False)
    cfg = resolve_config(url=None, api_key="hc_test")
    assert cfg.url == "https://localhost"


def test_url_from_env(monkeypatch):
    monkeypatch.setenv("HARBOR_CLERK_URL", "https://example.test")
    cfg = resolve_config(url=None, api_key="hc_test")
    assert cfg.url == "https://example.test"


def test_flag_overrides_env(monkeypatch):
    monkeypatch.setenv("HARBOR_CLERK_URL", "https://env.test")
    cfg = resolve_config(url="https://flag.test", api_key="hc_test")
    assert cfg.url == "https://flag.test"


def test_missing_api_key_raises(monkeypatch):
    monkeypatch.delenv("HARBOR_CLERK_API_KEY", raising=False)
    with pytest.raises(ValueError) as exc:
        resolve_config(url=None, api_key=None)
    assert "HARBOR_CLERK_API_KEY" in str(exc.value)


def test_the_retired_insecure_switch_is_ignored_with_a_note(monkeypatch, capsys):
    """Old shims export HARBOR_CLERK_INSECURE_SKIP_VERIFY=1 (#665): it is read only to say it no longer does
    anything, and the config it gives is the verified one it would be without it."""
    monkeypatch.delenv("HARBOR_CLERK_URL", raising=False)
    monkeypatch.delenv("HARBOR_CLERK_CA_CERT", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent-home-for-this-test")
    monkeypatch.setenv("HARBOR_CLERK_API_KEY", "hc_test")
    monkeypatch.setenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", "true")
    cfg = resolve_config(url=None, api_key=None)
    assert not hasattr(cfg, "insecure") and cfg.ca_cert is None
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "no longer supported" in err and "HARBOR_CLERK_CA_CERT" in err


def test_no_note_without_the_retired_switch(monkeypatch, capsys):
    monkeypatch.delenv("HARBOR_CLERK_INSECURE_SKIP_VERIFY", raising=False)
    monkeypatch.setenv("HARBOR_CLERK_API_KEY", "hc_test")
    resolve_config(url="https://hc.example.com", api_key=None)
    assert capsys.readouterr().err == ""
