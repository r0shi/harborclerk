"""Admin diagnostics keep their reason in the response, never a host path or a traceback (CWE-209).

A language-pack install failure exists to say *why*, so it is a deliberate exception to `public_error`; but
an OSError's text names a file, and that is redacted. The mail test-connection twin is in
tests/api/test_mail_routes.py.
"""

from harbor_clerk.lang_packs.manager import DownloadResult
from tests.conftest import auth_header

HOST_PATH = "/Users/someone/Library/Application Support/Harbor Clerk/lang_packs/fr/fra.traineddata"


async def test_a_language_install_failure_keeps_its_reason_without_the_path(client, admin_token, monkeypatch):
    from harbor_clerk.api.routes import languages

    def _failed(lang_code, tool):
        return DownloadResult(status="failed", error=f"PermissionError: [Errno 13] Permission denied: '{HOST_PATH}'")

    monkeypatch.setattr(languages, "download_artifact", _failed)
    resp = await client.post("/api/languages/fr/install", json={"tools": ["ocr"]}, headers=auth_header(admin_token))
    assert resp.status_code == 200, resp.text
    [result] = resp.json()["results"]
    assert result["status"] == "failed"
    assert "Users/someone" not in resp.text
    assert result["error"] == "PermissionError: [Errno 13] Permission denied: [path]"


async def test_a_language_install_reason_without_a_path_is_unchanged(client, admin_token, monkeypatch):
    from harbor_clerk.api.routes import languages

    reason = "ValueError: SHA256 mismatch for fr/ocr: expected ced0…, got 0000…"
    monkeypatch.setattr(languages, "download_artifact", lambda lang_code, tool: DownloadResult("failed", reason))
    resp = await client.post("/api/languages/fr/install", json={"tools": ["ocr"]}, headers=auth_header(admin_token))
    assert resp.json()["results"][0]["error"] == reason
