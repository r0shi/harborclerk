"""Resolve CLI configuration from env vars and CLI flags."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from harbor_clerk.cli.tls import is_loopback_url, native_gateway_root_ca, tls_verify

# Set by CLI shims installed before #665, and by older setup instructions. Verification can no longer be skipped.
RETIRED_INSECURE_ENV = "HARBOR_CLERK_INSECURE_SKIP_VERIFY"
RETIRED_INSECURE_NOTE = (
    f"note: {RETIRED_INSECURE_ENV} is no longer supported and is ignored: the certificate is always verified. "
    "Set HARBOR_CLERK_CA_CERT to the server's CA certificate, or reinstall the CLI from Harbor Clerk Server's "
    "Preferences."
)


@dataclass(frozen=True)
class CliConfig:
    url: str
    api_key: str
    ca_cert: str | None = None


def resolve_config(
    *,
    url: str | None,
    api_key: str | None,
    ca_cert: str | None = None,
) -> CliConfig:
    """Resolve config from flags first, then env vars, then defaults.

    TLS (#665): the certificate is always verified. ``--ca-cert`` / ``HARBOR_CLERK_CA_CERT`` adds
    that CA to the default trust; a file that does not load is a ``ValueError``, before any request.
    With neither, a loopback URL uses the macOS app's gateway root CA when that file exists: a CLI
    shim installed before #665 sets no CA (it skipped verification instead), and this keeps it
    working. ``HARBOR_CLERK_INSECURE_SKIP_VERIFY`` is ignored, with a note on stderr.
    """
    resolved_url = (url or os.environ.get("HARBOR_CLERK_URL") or "https://localhost").rstrip("/")
    resolved_api_key = api_key or os.environ.get("HARBOR_CLERK_API_KEY")
    if not resolved_api_key:
        raise ValueError(
            "Missing API key. Set HARBOR_CLERK_API_KEY or pass --api-key. Generate a key in System Settings → API Keys."
        )
    if os.environ.get("HARBOR_CLERK_INSECURE_SKIP_VERIFY", "").strip():  # RETIRED_INSECURE_ENV, spelled out
        sys.stderr.write(f"harbor-clerk: {RETIRED_INSECURE_NOTE}\n")
    resolved_ca_cert = ca_cert or os.environ.get("HARBOR_CLERK_CA_CERT", "").strip() or None
    if resolved_ca_cert is None and is_loopback_url(resolved_url):
        native_root = native_gateway_root_ca()
        if native_root.is_file():
            resolved_ca_cert = str(native_root)
    try:
        tls_verify(ca_cert=resolved_ca_cert)
    except OSError as exc:
        raise ValueError(f"Cannot load the CA certificate {resolved_ca_cert}: {exc}") from exc
    return CliConfig(url=resolved_url, api_key=resolved_api_key, ca_cert=resolved_ca_cert)
