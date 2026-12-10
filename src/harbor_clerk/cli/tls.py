"""How a client of Harbor Clerk verifies its TLS certificate (#665).

Skipping verification is allowed for a loopback host only: off loopback it hands
the API key and every answer to whoever is on the path. A self-signed instance
elsewhere is reached by verifying against its own CA instead (``ca_cert``; for
Caddy's ``tls internal``, the local root CA in its data directory).

Shared by the CLI and the acceptance suite (``acceptance/``, which runs in this
package's environment). The eval harness (``scripts/test_corpora``) is its own
project with its own copy in ``runner/client.py``.
"""

from __future__ import annotations

import ipaddress
import ssl
from pathlib import Path
from urllib.parse import urlsplit

LOOPBACK_HOSTS = "localhost, 127.0.0.0/8, ::1"


class InsecureTLSRefused(ValueError):
    """Skipping verification was asked for a host that is not loopback."""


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


def tls_verify(
    url: str,
    *,
    insecure: bool = False,
    ca_cert: str | Path | None = None,
    insecure_name: str = "--insecure",
    ca_cert_name: str = "--ca-cert",
) -> bool | ssl.SSLContext:
    """The ``verify`` to give httpx for ``url``.

    ``ca_cert``: verify against that CA bundle (``OSError`` if it does not load).
    ``insecure``: no verification, for a loopback host only (``InsecureTLSRefused``
    otherwise). Both: ``ValueError``. Neither: the system's trust store. The
    ``*_name`` arguments are how the caller spells the two options, for the message.
    """
    if insecure and ca_cert:
        raise ValueError(
            f"{insecure_name} and {ca_cert_name} are exclusive: {ca_cert_name} verifies, the other does not"
        )
    if ca_cert:
        return ssl.create_default_context(cafile=str(ca_cert))
    if insecure:
        if not is_loopback_url(url):
            host = urlsplit(url).hostname or url
            raise InsecureTLSRefused(
                f"{insecure_name} is refused for {host!r}: skipping TLS verification is allowed for a loopback "
                f"host only ({LOOPBACK_HOSTS}). Verify against the server's CA certificate with {ca_cert_name} instead."
            )
        return False
    return True
