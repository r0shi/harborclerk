"""Resolve CLI configuration from env vars and CLI flags."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from harbor_clerk.cli.tls import ignored_ca_note, tls_verify


def _truthy(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class CliConfig:
    url: str
    api_key: str
    insecure: bool
    ca_cert: str | None = None


def resolve_config(
    *,
    url: str | None,
    api_key: str | None,
    insecure: bool,
    ca_cert: str | None = None,
) -> CliConfig:
    """Resolve config from flags first, then env vars, then defaults.

    TLS (#665): skipping verification (``--insecure`` / ``HARBOR_CLERK_INSECURE_SKIP_VERIFY``)
    is refused unless the URL is a loopback host (``ValueError``, before any request).
    ``--ca-cert`` / ``HARBOR_CLERK_CA_CERT`` adds that CA to the default trust, so it can stay
    set for every host (the macOS shim sets it to the gateway's root CA); a file that does not
    load is a ``ValueError``. Insecure on loopback wins over a CA, with a note on stderr.
    """
    resolved_url = (url or os.environ.get("HARBOR_CLERK_URL") or "https://localhost").rstrip("/")
    resolved_api_key = api_key or os.environ.get("HARBOR_CLERK_API_KEY")
    if not resolved_api_key:
        raise ValueError(
            "Missing API key. Set HARBOR_CLERK_API_KEY or pass --api-key. Generate a key in System Settings → API Keys."
        )
    resolved_insecure = insecure or _truthy(os.environ.get("HARBOR_CLERK_INSECURE_SKIP_VERIFY"))
    resolved_ca_cert = ca_cert or os.environ.get("HARBOR_CLERK_CA_CERT", "").strip() or None
    note = ignored_ca_note(
        resolved_insecure,
        resolved_ca_cert,
        insecure_name="HARBOR_CLERK_INSECURE_SKIP_VERIFY",
        ca_cert_name="HARBOR_CLERK_CA_CERT",
    )
    try:
        tls_verify(
            resolved_url,
            insecure=resolved_insecure,
            ca_cert=resolved_ca_cert,
            insecure_name="--insecure (HARBOR_CLERK_INSECURE_SKIP_VERIFY)",
            ca_cert_name="--ca-cert (HARBOR_CLERK_CA_CERT)",
        )
    except OSError as exc:
        raise ValueError(f"Cannot load the CA certificate {resolved_ca_cert}: {exc}") from exc
    if note:
        sys.stderr.write(f"harbor-clerk: {note}\n")
    return CliConfig(
        url=resolved_url,
        api_key=resolved_api_key,
        insecure=resolved_insecure,
        ca_cert=resolved_ca_cert,
    )
