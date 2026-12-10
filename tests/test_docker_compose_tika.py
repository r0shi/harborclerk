"""Compose runs the Tika the macOS app bundles.

`apache/tika:latest` moved to Tika 4 without a commit here; Tika 4's /tika answers 406 to
the XHTML request heading extraction makes (worker/stages/extract.py), so Docker documents
lost their headings while the Mac app, pinned to TIKA_VERSION, kept them. Found by the
2026-12 Docker smoke. The image tag is `<tika version>.<image revision>`.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]


def _compose_tika_image() -> str:
    return yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["tika"]["image"]


def _macos_tika_version() -> str:
    m = re.search(r'^TIKA_VERSION="([0-9.]+)"', (REPO / "macos/scripts/build-tika.sh").read_text(), re.M)
    assert m, "TIKA_VERSION not found in macos/scripts/build-tika.sh"
    return m.group(1)


def test_compose_tika_is_pinned_not_floating() -> None:
    repo, _, tag = _compose_tika_image().partition(":")
    assert repo == "apache/tika"
    assert re.fullmatch(r"[0-9]+(\.[0-9]+){3}", tag), f"tika image must name an exact release, got {tag!r}"


def test_compose_tika_matches_the_version_the_mac_app_bundles() -> None:
    tag = _compose_tika_image().partition(":")[2]
    tika_version = tag.rsplit(".", 1)[0]
    assert tika_version == _macos_tika_version(), (
        f"docker-compose.yml runs Tika {tika_version}, macOS bundles {_macos_tika_version()}: bump both together"
    )
