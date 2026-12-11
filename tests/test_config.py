import pytest


def test_watch_root_default_empty():
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.watch_root == ""


def test_watch_root_from_env(monkeypatch):
    monkeypatch.setenv("WATCH_ROOT", "/data/watch")
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.watch_root == "/data/watch"


def test_embed_settings_have_granite_defaults(monkeypatch):
    """Defaults match the embedding-v2 spec: Granite-R2, 768-dim, no prefix."""
    monkeypatch.delenv("EMBED_MODEL", raising=False)
    monkeypatch.delenv("EMBED_DIM", raising=False)
    monkeypatch.delenv("EMBED_NEEDS_PREFIX", raising=False)

    from harbor_clerk.config import Settings

    s = Settings()
    assert s.embed_model == "ibm-granite/granite-embedding-311m-multilingual-r2"
    assert s.embed_dim == 768
    assert s.embed_needs_prefix is False


def test_embed_settings_override_via_env(monkeypatch):
    """Env vars override defaults — required for the e5-small rollback path."""
    monkeypatch.setenv("EMBED_MODEL", "intfloat/multilingual-e5-small")
    monkeypatch.setenv("EMBED_DIM", "384")
    monkeypatch.setenv("EMBED_NEEDS_PREFIX", "true")

    from harbor_clerk.config import Settings

    s = Settings()
    assert s.embed_model == "intfloat/multilingual-e5-small"
    assert s.embed_dim == 384
    assert s.embed_needs_prefix is True


def test_reranker_settings_have_defaults(monkeypatch):
    for var in (
        "RERANKER_ENABLED",
        "RERANKER_URL",
        "RERANKER_TOP_K_PAD",
        "RERANKER_POOL_SIZE",
        "RERANKER_STRICT",
        "RERANKER_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)

    from harbor_clerk.config import Settings

    s = Settings()
    assert s.reranker_enabled is True
    assert s.reranker_url == "http://reranker:8001"
    assert s.reranker_top_k_pad == 40
    assert s.reranker_pool_size == 50
    assert s.reranker_strict is False
    assert s.reranker_timeout_seconds == 30.0


def test_reranker_url_override_for_macos(monkeypatch):
    """macOS native sets RERANKER_URL to 127.0.0.1 with the per-instance port."""
    monkeypatch.setenv("RERANKER_URL", "http://127.0.0.1:8201")

    from harbor_clerk.config import Settings

    s = Settings()
    assert s.reranker_url == "http://127.0.0.1:8201"


def test_enable_cli_access_defaults_false(monkeypatch):
    monkeypatch.delenv("ENABLE_CLI_ACCESS", raising=False)
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.enable_cli_access is False


def test_enable_cli_access_reads_env(monkeypatch):
    monkeypatch.setenv("ENABLE_CLI_ACCESS", "true")
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.enable_cli_access is True


def test_local_mcp_url_defaults_empty(monkeypatch):
    monkeypatch.delenv("LOCAL_MCP_URL", raising=False)
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.gateway_port == 8443
    assert s.local_mcp_url == ""


def test_local_mcp_url_reads_env_and_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("GATEWAY_PORT", "9443")
    monkeypatch.setenv("LOCAL_MCP_URL", "https://localhost:9443/")
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.gateway_port == 9443
    assert s.local_mcp_url == "https://localhost:9443"


def test_refresh_cli_access_setting_no_native_config(monkeypatch):
    """refresh_cli_access_setting is a no-op when native_config_file is unset."""
    monkeypatch.delenv("ENABLE_CLI_ACCESS", raising=False)
    from harbor_clerk import config as _config

    monkeypatch.setattr(_config, "_settings", None)
    monkeypatch.setenv("NATIVE_CONFIG_FILE", "")

    from harbor_clerk.config import refresh_cli_access_setting

    # Should not raise, and enable_cli_access keeps its default False
    refresh_cli_access_setting()
    assert _config.get_settings().enable_cli_access is False


def test_cli_access_is_read_from_file_at_startup(monkeypatch, tmp_path):
    """config.json is applied when Settings is built, not only on refresh.

    This assertion used to run the other way round: it required
    `get_settings()` to return False *despite* config.json saying true, until
    something called `refresh_cli_access_setting()` by hand. That was the #592
    bug written down as a requirement — config.json was persisted generically
    and read back only by two hand-maintained lists, so anything not on a list
    reverted on restart. Startup now applies the file, so the setting is live
    without a refresher, and CLI access no longer depends on whether some
    request path happened to call one first.
    """
    config_file = tmp_path / "config.json"
    config_file.write_text('{"enable_cli_access": true}\n')

    monkeypatch.delenv("ENABLE_CLI_ACCESS", raising=False)
    monkeypatch.setenv("NATIVE_CONFIG_FILE", str(config_file))

    from harbor_clerk import config as _config

    monkeypatch.setattr(_config, "_settings", None)

    assert _config.get_settings().enable_cli_access is True

    # And the refresher remains idempotent on an already-applied value.
    _config.refresh_cli_access_setting()
    assert _config.get_settings().enable_cli_access is True


def test_refresh_cli_access_setting_disable_after_enable(monkeypatch, tmp_path):
    """Writing enable_cli_access=false to config.json disables access after refresh."""
    config_file = tmp_path / "config.json"
    config_file.write_text('{"enable_cli_access": true}\n')

    monkeypatch.delenv("ENABLE_CLI_ACCESS", raising=False)
    monkeypatch.setenv("NATIVE_CONFIG_FILE", str(config_file))

    from harbor_clerk import config as _config

    monkeypatch.setattr(_config, "_settings", None)

    from harbor_clerk.config import refresh_cli_access_setting

    refresh_cli_access_setting()
    assert _config.get_settings().enable_cli_access is True

    # Toggle off
    config_file.write_text('{"enable_cli_access": false}\n')
    refresh_cli_access_setting()
    assert _config.get_settings().enable_cli_access is False


def test_find_all_max_results_cap_default():
    from harbor_clerk.config import Settings

    s = Settings()
    assert s.find_all_max_results_cap == 500


def test_refresh_cli_access_setting_key_absent_leaves_unchanged(monkeypatch, tmp_path):
    """If enable_cli_access key is absent from config.json, existing value is kept."""
    config_file = tmp_path / "config.json"
    config_file.write_text('{"other_key": 123}\n')

    monkeypatch.setenv("ENABLE_CLI_ACCESS", "true")
    monkeypatch.setenv("NATIVE_CONFIG_FILE", str(config_file))

    from harbor_clerk import config as _config

    monkeypatch.setattr(_config, "_settings", None)

    from harbor_clerk.config import refresh_cli_access_setting

    # env set it to True; config.json lacks the key — should stay True
    assert _config.get_settings().enable_cli_access is True
    refresh_cli_access_setting()
    assert _config.get_settings().enable_cli_access is True


# --- chunk_overlap is under half of chunk_target_size (#916) ---
#
# Out-of-range values are clamped with a warning, never refused: like
# LLM_CONTEXT_TOKENS, a bad value in `.env` must not crash-loop every service.


def _chunk_settings(monkeypatch, **env):
    from harbor_clerk.config import Settings

    for name in ("CHUNK_TARGET_SIZE", "CHUNK_OVERLAP", "NATIVE_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, str(value))
    return Settings()


@pytest.mark.parametrize(
    ("target", "overlap"), [(1000, 499), (1000, 0), (1000, 150), (200, 99), (2, 0), (3, 0), (65, 31)]
)
def test_chunk_overlap_under_half_the_target_is_kept(monkeypatch, caplog, target, overlap):
    s = _chunk_settings(monkeypatch, CHUNK_TARGET_SIZE=target, CHUNK_OVERLAP=overlap)
    assert (s.chunk_target_size, s.chunk_overlap) == (target, overlap)
    assert "chunk_" not in caplog.text


@pytest.mark.parametrize(
    ("target", "overlap", "clamped"),
    [(1000, 500, 499), (1000, 900, 499), (1000, 5000, 499), (65, 32, 31), (2, 1, 0), (400, 200, 199)],
)
def test_chunk_overlap_of_half_the_target_or_more_is_clamped_with_a_warning(
    monkeypatch, caplog, target, overlap, clamped
):
    s = _chunk_settings(monkeypatch, CHUNK_TARGET_SIZE=target, CHUNK_OVERLAP=overlap)
    assert (s.chunk_target_size, s.chunk_overlap) == (target, clamped)
    assert f"chunk_overlap={overlap} is not under half of chunk_target_size={target}" in caplog.text
    assert f"using {clamped}" in caplog.text


def test_a_small_target_alone_clamps_the_default_overlap(monkeypatch, caplog):
    """CHUNK_TARGET_SIZE=300 alone, which main accepted, still starts: the default 150 becomes 149."""
    s = _chunk_settings(monkeypatch, CHUNK_TARGET_SIZE=300)
    assert (s.chunk_target_size, s.chunk_overlap) == (300, 149)
    assert "chunk_overlap=150 is not under half of chunk_target_size=300" in caplog.text


@pytest.mark.parametrize(
    ("env", "expected", "logged"),
    [
        ({"CHUNK_OVERLAP": -1}, (1000, 0), "chunk_overlap=-1 is negative; using 0"),
        ({"CHUNK_TARGET_SIZE": 1}, (1000, 150), "chunk_target_size=1 is under 2; using the default, 1000"),
        ({"CHUNK_TARGET_SIZE": 0}, (1000, 150), "chunk_target_size=0 is under 2; using the default, 1000"),
    ],
)
def test_a_negative_overlap_or_a_target_under_two_is_replaced_with_a_warning(
    monkeypatch, caplog, env, expected, logged
):
    s = _chunk_settings(monkeypatch, **env)
    assert (s.chunk_target_size, s.chunk_overlap) == expected
    assert logged in caplog.text


def test_split_at_the_clamped_settings_is_well_formed(monkeypatch):
    """What the clamp exists for: the settings it yields keep the splitter's properties."""
    from harbor_clerk.worker.stages.chunk import _split_text

    s = _chunk_settings(monkeypatch, CHUNK_TARGET_SIZE=1000, CHUNK_OVERLAP=900)
    text = " ".join(("a", "bb", "ccc", "dddd", "the.")[i % 5] for i in range(3000))
    ranges = _split_text(text, target=s.chunk_target_size, overlap=s.chunk_overlap)
    for i, (s1, e1) in enumerate(ranges):
        for j, (s2, e2) in enumerate(ranges):
            assert i == j or not (s2 <= s1 and e1 <= e2), f"chunk {i} lies inside chunk {j}"
    assert all(e1 - s2 == s.chunk_overlap for (_, e1), (s2, _) in zip(ranges, ranges[1:]))


def _overlay(monkeypatch, tmp_path, payload: dict, **env):
    import json

    from harbor_clerk.config import _apply_to

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(payload))
    s = _chunk_settings(monkeypatch, NATIVE_CONFIG_FILE=config_file, **env)
    _apply_to(s)
    return s


def test_config_json_clamps_an_overlap_of_half_the_target(monkeypatch, tmp_path, caplog):
    s = _overlay(monkeypatch, tmp_path, {"chunk_overlap": 500})
    assert (s.chunk_target_size, s.chunk_overlap) == (1000, 499)
    assert "chunk_overlap=500 is not under half of chunk_target_size=1000" in caplog.text


def test_config_json_clamps_the_overlap_against_a_smaller_target(monkeypatch, tmp_path, caplog):
    s = _overlay(monkeypatch, tmp_path, {"chunk_target_size": 300})
    assert (s.chunk_target_size, s.chunk_overlap) == (300, 149)
    assert "chunk_overlap=150 is not under half of chunk_target_size=300" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"chunk_target_size": 200, "chunk_overlap": 50},  # the target alone is too small for the old overlap
        {"chunk_overlap": 600, "chunk_target_size": 1600},  # the overlap alone is too big for the old target
    ],
)
def test_config_json_applies_a_pair_valid_together_in_either_order(monkeypatch, tmp_path, caplog, payload):
    s = _overlay(monkeypatch, tmp_path, payload)
    assert (s.chunk_target_size, s.chunk_overlap) == (payload["chunk_target_size"], payload["chunk_overlap"])
    assert "not under half" not in caplog.text


# The environment and config.json layer: the clamp judges the pair in effect after both.


def _effective(monkeypatch, tmp_path, payload: dict, **env):
    import json

    from harbor_clerk import config as _config

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(payload))
    for name in ("CHUNK_TARGET_SIZE", "CHUNK_OVERLAP"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("NATIVE_CONFIG_FILE", str(config_file))
    monkeypatch.setattr(_config, "_settings", None)
    s = _config.get_settings()
    return s.chunk_target_size, s.chunk_overlap


def test_an_env_overlap_that_the_config_json_target_makes_valid_is_kept(monkeypatch, tmp_path, caplog):
    assert _effective(monkeypatch, tmp_path, {"chunk_target_size": 1600}, CHUNK_OVERLAP=600) == (1600, 600)
    assert "not under half" not in caplog.text


def test_an_env_target_that_the_config_json_overlap_fits_is_kept(monkeypatch, tmp_path, caplog):
    assert _effective(monkeypatch, tmp_path, {"chunk_overlap": 50}, CHUNK_TARGET_SIZE=200) == (200, 50)
    assert "not under half" not in caplog.text


def test_a_config_json_target_too_small_for_the_env_overlap_clamps_naming_the_values_in_effect(
    monkeypatch, tmp_path, caplog
):
    got = _effective(monkeypatch, tmp_path, {"chunk_target_size": 1000}, CHUNK_TARGET_SIZE=1600, CHUNK_OVERLAP=600)
    assert got == (1000, 499)
    assert "chunk_overlap=600 is not under half of chunk_target_size=1000" in caplog.text
    assert "chunk_target_size=1600" not in caplog.text, "a warning about a target that is not in effect"


def test_get_settings_clamps_an_env_pair_when_there_is_no_config_json(monkeypatch, caplog):
    from harbor_clerk import config as _config

    for name in ("CHUNK_TARGET_SIZE", "NATIVE_CONFIG_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHUNK_OVERLAP", "900")
    monkeypatch.setattr(_config, "_settings", None)
    s = _config.get_settings()
    assert (s.chunk_target_size, s.chunk_overlap) == (1000, 499)
    assert "chunk_overlap=900 is not under half of chunk_target_size=1000" in caplog.text
