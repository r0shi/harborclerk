"""Where the acceptance suite gets its target and its safety switches.

Everything comes from the environment so credentials never enter the tree;
the `acceptance` skill (PR 3 of the plan) will read them from Keychain. With no `HC_API_BASE` the
whole suite skips, which is why the report in `docs/reports/`, not a green
CI job, is the evidence that it ran.
"""

from __future__ import annotations

import os
import secrets
import ssl
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from harbor_clerk.cli.tls import ignored_ca_note, tls_verify

# Wipe mode is refused on any instance holding more documents than this, even
# with the disposable flag: a mistyped URL must not empty the wrong machine.
WIPE_MAX_DOCUMENTS = 500


@dataclass(frozen=True)
class AcceptanceConfig:
    api_base: str
    username: str
    password: str
    folder_root: Path
    folder_root_in_instance: str | None
    insecure: bool
    disposable: bool
    wipe: bool
    keep: bool
    config_json: Path | None  # the native app's config.json, only when the suite may flip enable_cli_access
    allow_model_swap: bool  # may activate a downloaded model when none is active (changes the instance)
    run_id: str
    ingest_timeout_s: int
    ask_timeout_s: int
    model_timeout_s: int  # bound on waiting for llama-server; "loading" can also mean crashed
    ca_cert: Path | None = None  # HC_CA_CERT: verify TLS against this CA (Caddy's local root)

    @property
    def verify(self) -> bool | ssl.SSLContext:
        """What every client the suite builds gives httpx as ``verify``."""
        return tls_verify(self.api_base, insecure=self.insecure, ca_cert=self.ca_cert, **TLS_NAMES)

    @property
    def folder_name(self) -> str:
        return f"hc-acceptance-{self.run_id}"

    @property
    def folder_path(self) -> Path:
        """Where this process writes the fixtures."""
        return self.folder_root / self.folder_name

    @property
    def folder_path_in_instance(self) -> str:
        """The same folder as the instance sees it: identical for the native
        app, the container-side bind-mount path on Compose."""
        return (
            str(Path(self.folder_root_in_instance) / self.folder_name)
            if self.folder_root_in_instance
            else str(self.folder_path)
        )


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


# How the suite spells its two TLS switches, for the refusal message.
TLS_NAMES = {"insecure_name": "HC_INSECURE", "ca_cert_name": "HC_CA_CERT"}


def _ca_cert_from_env() -> Path | None:
    value = os.environ.get("HC_CA_CERT", "").strip()
    return Path(value).expanduser() if value else None


def tls_verify_from_env(api_base: str) -> bool | ssl.SSLContext:
    """``verify`` for ``api_base`` from HC_INSECURE / HC_CA_CERT, for the tools outside a pytest session
    (``report.py``). HC_INSECURE is refused unless ``api_base`` is loopback, and the two are exclusive (#665)."""
    return tls_verify(api_base, insecure=_flag("HC_INSECURE"), ca_cert=_ca_cert_from_env(), **TLS_NAMES)


def load_config() -> AcceptanceConfig:
    """Build the config or skip the calling test with the reason a human needs."""
    api_base = os.environ.get("HC_API_BASE", "").strip().rstrip("/")
    if not api_base:
        pytest.skip("HC_API_BASE not set: acceptance tests need a running Harbor Clerk instance")
    username = os.environ.get("HC_USERNAME", "").strip()
    password = os.environ.get("HC_PASSWORD", "")
    if not username or not password:
        pytest.skip("HC_USERNAME / HC_PASSWORD not set: acceptance tests need an admin login")

    root = os.environ.get("HC_ACCEPTANCE_FOLDER_ROOT", "").strip()
    folder_root = Path(root).expanduser().resolve() if root else Path(tempfile.gettempdir()).resolve()
    if not folder_root.is_dir():
        pytest.skip(f"HC_ACCEPTANCE_FOLDER_ROOT={folder_root} is not a directory")

    root_in_instance = os.environ.get("HC_ACCEPTANCE_FOLDER_ROOT_IN_INSTANCE", "").strip() or None
    if root_in_instance:
        # On Compose the watcher discovers every top-level subdirectory of
        # WATCH_ROOT, and POST /api/watch/folders answers 409 there (#870), so
        # the suite cannot create its own folder. Discovery-based setup is not
        # written yet.
        pytest.skip(
            "Compose targets are not supported yet (POST /api/watch/folders returns 409 on Docker; "
            "folders under WATCH_ROOT are discovered automatically); see the spec"
        )

    wipe = _flag("HC_ACCEPTANCE_WIPE")
    disposable = _flag("HC_ACCEPTANCE_DISPOSABLE")
    if wipe and not disposable:
        pytest.fail("HC_ACCEPTANCE_WIPE=1 requires HC_ACCEPTANCE_DISPOSABLE=1; wipe mode empties the instance")
    if wipe and urlsplit(api_base).hostname not in ("localhost", "127.0.0.1", "::1"):
        pytest.fail(f"HC_ACCEPTANCE_WIPE=1 is only allowed against a loopback instance, not {api_base}")

    config_json_env = os.environ.get("HC_ACCEPTANCE_CONFIG_JSON", "").strip()
    config_json = Path(config_json_env).expanduser() if config_json_env else None
    if config_json is not None and not config_json.is_file():
        pytest.fail(f"HC_ACCEPTANCE_CONFIG_JSON={config_json} is not a file")
    if config_json is not None and urlsplit(api_base).hostname not in ("localhost", "127.0.0.1", "::1"):
        pytest.fail(
            f"HC_ACCEPTANCE_CONFIG_JSON only makes sense for a loopback instance; {api_base} cannot read this file"
        )

    insecure = _flag("HC_INSECURE")
    ca_cert = _ca_cert_from_env()
    try:
        tls_verify(api_base, insecure=insecure, ca_cert=ca_cert, **TLS_NAMES)
    except (OSError, ValueError) as exc:  # ValueError covers the loopback refusal; OSError a CA that will not load
        pytest.fail(f"TLS settings refused: {exc}")
    note = ignored_ca_note(insecure, ca_cert, **TLS_NAMES)
    if note:
        print(note, file=sys.stderr)

    return AcceptanceConfig(
        api_base=api_base,
        username=username,
        password=password,
        folder_root=folder_root,
        folder_root_in_instance=root_in_instance,
        insecure=insecure,
        disposable=disposable,
        wipe=wipe,
        keep=_flag("HC_ACCEPTANCE_KEEP"),
        config_json=config_json,
        allow_model_swap=disposable or _flag("HC_ACCEPTANCE_ALLOW_MODEL_SWAP"),
        run_id=os.environ.get("HC_ACCEPTANCE_RUN_ID", "").strip() or secrets.token_hex(4),
        ingest_timeout_s=int(os.environ.get("HC_ACCEPTANCE_INGEST_TIMEOUT", "900")),
        ask_timeout_s=int(os.environ.get("HC_ACCEPTANCE_ASK_TIMEOUT", "300")),
        model_timeout_s=int(os.environ.get("HC_ACCEPTANCE_MODEL_TIMEOUT", "120")),
        ca_cert=ca_cert,
    )
