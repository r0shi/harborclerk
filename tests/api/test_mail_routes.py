"""Tests for /api/mail/* CRUD endpoints."""

import base64
import os
from uuid import UUID

import pytest
from sqlalchemy import select

from harbor_clerk.models import MailAccount
from tests.conftest import auth_header


@pytest.fixture(autouse=True)
def setup_master_key(monkeypatch):
    monkeypatch.setenv(
        "HARBOR_CLERK_MASTER_KEY",
        base64.b64encode(os.urandom(32)).decode(),
    )
    from harbor_clerk.secrets import _accessor

    _accessor.reset()
    yield
    _accessor.reset()


async def test_create_mail_account_admin(client, admin_user, admin_token, db_session):
    body = {
        "display_name": "My Gmail",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "alex@example.com",
        "app_password": "abcd-efgh-ijkl-mnop",
    }
    resp = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert "account_id" in data
    assert "app_password" not in data
    assert "app_password_ciphertext" not in data
    assert data["status"] == "active"
    assert data["imap_username"] == "alex@example.com"

    # Verify the row exists with encrypted password (not plaintext)
    account_id = UUID(data["account_id"])
    fetched = (await db_session.execute(select(MailAccount).where(MailAccount.account_id == account_id))).scalar_one()
    assert fetched.app_password_ciphertext != b"abcd-efgh-ijkl-mnop"
    assert len(fetched.key_fingerprint) == 8


async def test_create_mail_account_requires_admin(client, regular_user, user_token):
    body = {
        "display_name": "x",
        "provider": "gmail",
        "imap_host": "h",
        "imap_port": 993,
        "imap_username": "u",
        "app_password": "p",
    }
    resp = await client.post("/api/mail/accounts", json=body, headers=auth_header(user_token))
    assert resp.status_code == 403


async def test_create_mail_account_duplicate_returns_409(client, admin_user, admin_token):
    body = {
        "display_name": "first",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "dup@example.com",
        "app_password": "x",
    }
    r1 = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    assert r1.status_code == 201
    body["display_name"] = "second"
    r2 = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    assert r2.status_code == 409


async def test_list_mail_accounts(client, admin_user, admin_token, db_session):
    body = {
        "display_name": "list-test",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "list@example.com",
        "app_password": "x",
    }
    await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))

    resp = await client.get("/api/mail/accounts", headers=auth_header(admin_token))
    assert resp.status_code == 200
    items = resp.json()
    assert len(items) >= 1
    account = next(a for a in items if a["imap_username"] == "list@example.com")
    assert "app_password" not in account


async def test_delete_mail_account_cascades(client, admin_user, admin_token, db_session):
    body = {
        "display_name": "del-test",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "del@example.com",
        "app_password": "x",
    }
    create_resp = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create_resp.json()["account_id"]

    del_resp = await client.delete(f"/api/mail/accounts/{account_id}", headers=auth_header(admin_token))
    assert del_resp.status_code == 204

    # Verify gone
    list_resp = await client.get("/api/mail/accounts", headers=auth_header(admin_token))
    usernames = {a["imap_username"] for a in list_resp.json()}
    assert "del@example.com" not in usernames


async def test_test_connection_endpoint(client, admin_user, admin_token, monkeypatch):
    """Test connection endpoint: opens IMAP conn, runs LIST, returns folders."""
    from tests.mail.conftest import FakeIMAP

    FakeIMAP.set_login_response("OK", b"OK")
    FakeIMAP.set_list_response(
        "OK",
        [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "Clerk"',
            b"OK LIST completed",
        ],
    )
    monkeypatch.setattr("harbor_clerk.mail.imap_client.ReadOnlyIMAP4_SSL", FakeIMAP)

    body = {
        "display_name": "test-conn",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "tc@example.com",
        "app_password": "good",
    }
    create_resp = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create_resp.json()["account_id"]

    test_resp = await client.post(
        f"/api/mail/accounts/{account_id}/test",
        headers=auth_header(admin_token),
    )
    assert test_resp.status_code == 200
    data = test_resp.json()
    assert data["success"] is True
    paths = [f["path"] for f in data["folders"]]
    assert "INBOX" in paths
    assert "Clerk" in paths


async def test_test_connection_auth_error(client, admin_user, admin_token, monkeypatch):
    from tests.mail.conftest import FakeIMAP

    FakeIMAP.set_login_response("NO", b"AUTHENTICATIONFAILED Invalid credentials")
    monkeypatch.setattr("harbor_clerk.mail.imap_client.ReadOnlyIMAP4_SSL", FakeIMAP)

    body = {
        "display_name": "auth-fail",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "fail@example.com",
        "app_password": "wrong",
    }
    create_resp = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create_resp.json()["account_id"]

    test_resp = await client.post(
        f"/api/mail/accounts/{account_id}/test",
        headers=auth_header(admin_token),
    )
    assert test_resp.status_code == 200
    data = test_resp.json()
    assert data["success"] is False
    assert "AUTHENTICATIONFAILED" in data["error"]
    assert data["folders"] == []

    # Account status should now be 'auth_error'
    list_resp = await client.get("/api/mail/accounts", headers=auth_header(admin_token))
    a = next(x for x in list_resp.json() if x["imap_username"] == "fail@example.com")
    assert a["status"] == "auth_error"
    assert "AUTHENTICATIONFAILED" in a["last_error"]


async def test_create_watched_label(client, admin_user, admin_token):
    body = {
        "display_name": "label-test",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "labels@example.com",
        "app_password": "x",
    }
    create = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create.json()["account_id"]

    label_body = {"account_id": account_id, "label_path": "Clerk", "display_name": "Clerk"}
    resp = await client.post("/api/mail/labels", json=label_body, headers=auth_header(admin_token))
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["label_path"] == "Clerk"
    assert data["status"] == "active"
    assert data["last_uid_seen"] == 0
    assert data["uidvalidity"] is None  # not yet synced


async def test_create_watched_label_duplicate_returns_409(client, admin_user, admin_token):
    body = {
        "display_name": "dup-label",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "duplab@example.com",
        "app_password": "x",
    }
    create = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create.json()["account_id"]

    label_body = {"account_id": account_id, "label_path": "Same", "display_name": "Same"}
    r1 = await client.post("/api/mail/labels", json=label_body, headers=auth_header(admin_token))
    assert r1.status_code == 201
    r2 = await client.post("/api/mail/labels", json=label_body, headers=auth_header(admin_token))
    assert r2.status_code == 409


async def test_create_watched_label_unknown_account_404(client, admin_user, admin_token):
    label_body = {
        "account_id": "00000000-0000-0000-0000-000000000000",
        "label_path": "Clerk",
        "display_name": "Clerk",
    }
    resp = await client.post("/api/mail/labels", json=label_body, headers=auth_header(admin_token))
    assert resp.status_code == 404


async def test_list_watched_labels(client, admin_user, admin_token):
    body = {
        "display_name": "list-labels",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "lstlab@example.com",
        "app_password": "x",
    }
    create = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create.json()["account_id"]
    await client.post(
        "/api/mail/labels",
        json={"account_id": account_id, "label_path": "L1", "display_name": "L1"},
        headers=auth_header(admin_token),
    )
    await client.post(
        "/api/mail/labels",
        json={"account_id": account_id, "label_path": "L2", "display_name": "L2"},
        headers=auth_header(admin_token),
    )

    resp = await client.get("/api/mail/labels", headers=auth_header(admin_token))
    assert resp.status_code == 200
    items = resp.json()
    paths = [it["label_path"] for it in items if it["account_id"] == account_id]
    assert "L1" in paths
    assert "L2" in paths


async def test_delete_watched_label(client, admin_user, admin_token):
    body = {
        "display_name": "del-label",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "dellab@example.com",
        "app_password": "x",
    }
    create = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create.json()["account_id"]
    label_resp = await client.post(
        "/api/mail/labels",
        json={"account_id": account_id, "label_path": "ToDelete", "display_name": "ToDelete"},
        headers=auth_header(admin_token),
    )
    label_id = label_resp.json()["label_id"]

    resp = await client.delete(f"/api/mail/labels/{label_id}", headers=auth_header(admin_token))
    assert resp.status_code == 204

    list_resp = await client.get("/api/mail/labels", headers=auth_header(admin_token))
    assert not any(it["label_id"] == label_id for it in list_resp.json())


async def test_rescan_label_resets_cursor(client, admin_user, admin_token, db_session):
    from harbor_clerk.models import WatchedLabel

    body = {
        "display_name": "rescan",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "rescan@example.com",
        "app_password": "x",
    }
    create = await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))
    account_id = create.json()["account_id"]
    label_resp = await client.post(
        "/api/mail/labels",
        json={"account_id": account_id, "label_path": "Rescan", "display_name": "Rescan"},
        headers=auth_header(admin_token),
    )
    label_id = label_resp.json()["label_id"]

    # Manually set a cursor
    label = (await db_session.execute(select(WatchedLabel).where(WatchedLabel.label_id == label_id))).scalar_one()
    label.last_uid_seen = 100
    label.uidvalidity = 12345
    await db_session.commit()

    # Trigger rescan
    resp = await client.post(
        f"/api/mail/labels/{label_id}/rescan",
        headers=auth_header(admin_token),
    )
    assert resp.status_code == 202
    assert resp.json()["status"] == "rescan-queued"

    # Cursor should be reset
    await db_session.refresh(label)
    assert label.last_uid_seen == 0
    assert label.uidvalidity is None


async def test_test_connection_closes_the_socket_on_auth_failure(client, admin_user, admin_token, monkeypatch):
    """The same leak as the watcher's label task, at a more reachable site.

    `AuthError` comes from `login()`, after `connect()` completed the TLS
    handshake — so a live socket exists. An admin fixing a mistyped app password
    retries this endpoint, and each attempt would pin a connection for ~30 min
    against the provider's per-account cap, on the very account whose label
    tasks need those connections. The sibling `except Exception` branch already
    closed; this one did not.
    """
    from harbor_clerk.mail.imap_client import IMAPConnection
    from tests.mail.conftest import FakeIMAP

    FakeIMAP.set_login_response("NO", b"AUTHENTICATIONFAILED Invalid credentials")
    monkeypatch.setattr("harbor_clerk.mail.imap_client.ReadOnlyIMAP4_SSL", FakeIMAP)

    # This proves the route *calls* logout() on the auth-failure path — it
    # cannot prove the socket closes, because FakeIMAP has no protocol/transport
    # for the real logout() to reach. The close half of the contract is proven
    # by tests/mail/test_imap_client.py::
    # test_logout_closes_the_transport_even_when_login_never_succeeded; the two
    # compose.
    logouts = []
    real_logout = IMAPConnection.logout

    async def _tracked_logout(self):
        logouts.append(1)
        return await real_logout(self)

    monkeypatch.setattr(IMAPConnection, "logout", _tracked_logout)

    body = {
        "display_name": "leak-check",
        "provider": "gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "imap_username": "leak@example.com",
        "app_password": "wrong",
    }
    account_id = (await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))).json()[
        "account_id"
    ]

    resp = await client.post(f"/api/mail/accounts/{account_id}/test", headers=auth_header(admin_token))
    assert resp.status_code == 200
    assert resp.json()["success"] is False

    assert logouts, "auth failure returned without closing the connection it opened"


async def test_a_connection_failure_keeps_its_reason_without_the_path(client, admin_user, admin_token, monkeypatch):
    """The test-connection error is an admin diagnostic whose point is the reason, so it keeps describe_error
    (type and message, never a traceback), with any host path redacted (CWE-209, review round 1)."""
    from harbor_clerk.api.routes import mail

    class _FailingConnection:
        def __init__(self, **_kwargs):
            pass

        async def connect(self):
            raise FileNotFoundError(2, "No such file or directory", "/Users/someone/certs/imap-ca.pem")

        async def logout(self):
            return None

    body = {
        "display_name": "path-check",
        "provider": "generic",
        "imap_host": "imap.example.com",
        "imap_port": 993,
        "imap_username": "path@example.com",
        "app_password": "irrelevant",
    }
    account_id = (await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))).json()[
        "account_id"
    ]
    monkeypatch.setattr(mail, "IMAPConnection", _FailingConnection)

    resp = await client.post(f"/api/mail/accounts/{account_id}/test", headers=auth_header(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["success"] is False
    assert "Users/someone" not in resp.text and "Traceback" not in resp.text
    assert resp.json()["error"] == "connection failed: FileNotFoundError: [Errno 2] No such file or directory: [path]"


async def test_a_stored_connect_error_is_listed_without_the_path(client, admin_user, admin_token, db_session):
    """The mail observer stores describe_error of a failed connect in last_error; GET /api/mail/accounts
    returns the reason with any host path redacted (CWE-209, review round 3)."""
    body = {
        "display_name": "stored-error",
        "provider": "generic",
        "imap_host": "imap.example.com",
        "imap_port": 993,
        "imap_username": "stored@example.com",
        "app_password": "irrelevant",
    }
    account_id = (await client.post("/api/mail/accounts", json=body, headers=auth_header(admin_token))).json()[
        "account_id"
    ]
    account = (
        await db_session.execute(select(MailAccount).where(MailAccount.account_id == UUID(account_id)))
    ).scalar_one()
    # What mail_observer records for an IMAP connect that fails on a missing CA bundle.
    account.last_error = "FileNotFoundError: [Errno 2] No such file or directory: '/Users/someone/certs/imap-ca.pem'"
    await db_session.flush()

    listed = await client.get("/api/mail/accounts", headers=auth_header(admin_token))
    [row] = [a for a in listed.json() if a["account_id"] == account_id]
    assert "Users/someone" not in listed.text
    assert row["last_error"] == "FileNotFoundError: [Errno 2] No such file or directory: [path]"
