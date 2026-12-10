"""How a client of Harbor Clerk verifies its TLS certificate (#665).

Certificates are always verified: there is no switch that skips the check. A
self-signed instance is reached by verifying against its own CA (``ca_cert``;
for Caddy's ``tls internal``, the local root CA in its data directory). That CA
is **additive**: it is trusted on top of the default trust a plain client has,
so setting it never breaks a host with a publicly trusted certificate.

Shared by the CLI and the acceptance suite (``acceptance/``, which runs in this
package's environment). The eval harness (``scripts/test_corpora``) is its own
project with its own copy in ``runner/client.py``.
"""

from __future__ import annotations

import ipaddress
import ssl
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def is_loopback_url(url: str) -> bool:
    """Whether ``url``'s host is ``localhost`` or a loopback address (``127.0.0.0/8``, ``::1``)."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def native_gateway_root_ca() -> Path:
    """Where the macOS app's HTTPS gateway keeps the root CA it signs its certificate with (``tls internal``).

    The same path the Swift side builds: ``AppSettings.dataDir`` is ``~/Library/Application Support/Harbor
    Clerk``, ``GatewayService`` runs Caddy with ``XDG_DATA_HOME`` = ``<dataDir>/caddy-data``, and Caddy keeps
    its local CA under ``<XDG_DATA_HOME>/caddy/pki/authorities/local`` (``CliShimInstaller.gatewayRootCAPath``).
    """
    return (
        Path.home()
        / "Library"
        / "Application Support"
        / "Harbor Clerk"
        / "caddy-data"
        / "caddy"
        / "pki"
        / "authorities"
        / "local"
        / "root.crt"
    )


def trust_with_ca(ca_cert: str | Path) -> ssl.SSLContext:
    """The default trust httpx gives ``verify=True`` (certifi, or ``SSL_CERT_FILE``/``SSL_CERT_DIR``), plus
    ``ca_cert``. ``OSError`` (``ssl.SSLError`` included) if the file does not load."""
    context = httpx.create_ssl_context()
    context.load_verify_locations(cafile=str(ca_cert))
    return context


def tls_verify(*, ca_cert: str | Path | None = None) -> bool | ssl.SSLContext:
    """The ``verify`` to give httpx: the default trust, plus ``ca_cert`` when given. Never unverified."""
    if ca_cert:
        return trust_with_ca(ca_cert)
    return True
