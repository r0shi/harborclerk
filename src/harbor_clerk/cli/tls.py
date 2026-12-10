"""How a client of Harbor Clerk verifies its TLS certificate (#665).

Skipping verification is allowed for a loopback host only: off loopback it hands
the API key and every answer to whoever is on the path. A self-signed instance
is reached by verifying against its own CA instead (``ca_cert``; for Caddy's
``tls internal``, the local root CA in its data directory). That CA is
**additive**: it is trusted on top of the default trust a plain client has, so
setting it never breaks a host with a publicly trusted certificate.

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


def trust_with_ca(ca_cert: str | Path) -> ssl.SSLContext:
    """The default trust httpx gives ``verify=True`` (certifi, or ``SSL_CERT_FILE``/``SSL_CERT_DIR``), plus
    ``ca_cert``. ``OSError`` (``ssl.SSLError`` included) if the file does not load."""
    context = httpx.create_ssl_context()
    context.load_verify_locations(cafile=str(ca_cert))
    return context


def tls_verify(
    url: str,
    *,
    insecure: bool = False,
    ca_cert: str | Path | None = None,
    insecure_name: str = "--insecure",
    ca_cert_name: str = "--ca-cert",
) -> bool | ssl.SSLContext:
    """The ``verify`` to give httpx for ``url``.

    ``insecure``: no verification, for a loopback host only (``InsecureTLSRefused``
    otherwise); it takes precedence over ``ca_cert``, which is then ignored (the
    caller says so: ``ignored_ca_note``). ``ca_cert``: the default trust plus that
    CA (``OSError`` if it does not load). Neither: the default trust. The
    ``*_name`` arguments are how the caller spells the two options, for the message.
    """
    if insecure:
        if not is_loopback_url(url):
            host = urlsplit(url).hostname or url
            raise InsecureTLSRefused(
                f"{insecure_name} is refused for {host!r}: skipping TLS verification is allowed for a loopback "
                f"host only ({LOOPBACK_HOSTS}). Verify against the server's CA certificate with {ca_cert_name} instead."
            )
        return False
    if ca_cert:
        return trust_with_ca(ca_cert)
    return True


def ignored_ca_note(insecure: bool, ca_cert: str | Path | None, *, insecure_name: str, ca_cert_name: str) -> str | None:
    """The one line to tell the user when both are set: verification is skipped, so the CA is not used."""
    if insecure and ca_cert:
        return f"note: {insecure_name} is set, so TLS is not verified and {ca_cert_name} ({ca_cert}) is ignored"
    return None
