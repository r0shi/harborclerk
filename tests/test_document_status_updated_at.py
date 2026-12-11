"""#618: a change of `documents.status` into `deleted` moves `updated_at`; a hide (`removed`) or a restore does not.

The watcher and mail lifecycle paths are covered beside their own tests
(`tests/watcher/test_events.py`, `tests/mail/test_document_lifecycle.py`).
"""

import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from harbor_clerk.models import Document
from harbor_clerk.models.enums import PipelineStatus
from tests.conftest import auth_header

LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)


async def _stored_document(db_session, *, status: str = "active") -> Document:
    doc = Document(
        title="t",
        canonical_filename="t.txt",
        status=status,
        sha256=hashlib.sha256(uuid.uuid4().bytes).digest(),
        pipeline_status=PipelineStatus.ready,
        mime_type="text/plain",
        updated_at=LONG_AGO,
    )
    db_session.add(doc)
    await db_session.commit()
    return doc


async def _reloaded(db_session, doc_id) -> Document:
    db_session.expire_all()
    return (await db_session.execute(select(Document).where(Document.doc_id == doc_id))).scalar_one()


async def test_a_new_document_keeps_the_updated_at_it_was_given(db_session):
    """The constructor's status kwarg is not a change: an email's pinned updated_at stays.

    updated_at is passed before status, so a bump on construction would overwrite it.
    """
    doc = Document(
        updated_at=LONG_AGO,
        status="active",
        title="t",
        canonical_filename="t.txt",
        sha256=hashlib.sha256(uuid.uuid4().bytes).digest(),
        pipeline_status=PipelineStatus.ready,
        mime_type="text/plain",
    )
    assert doc.updated_at == LONG_AGO
    db_session.add(doc)
    await db_session.commit()
    assert (await _reloaded(db_session, doc.doc_id)).updated_at == LONG_AGO


async def test_writing_the_status_a_document_already_has_leaves_updated_at(db_session):
    doc = await _stored_document(db_session)
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "active"
    await db_session.commit()
    assert (await _reloaded(db_session, doc.doc_id)).updated_at == LONG_AGO


async def test_a_status_write_on_an_expired_document_moves_updated_at(db_session):
    """A write whose old value was never loaded counts as a change."""
    doc = await _stored_document(db_session)
    db_session.expire(doc)
    doc.status = "deleted"
    await db_session.commit()
    after = await _reloaded(db_session, doc.doc_id)
    assert (after.status, after.updated_at > LONG_AGO) == ("deleted", True)


async def test_delete_route_moves_updated_at(client, db_session, admin_user, admin_token):
    doc = await _stored_document(db_session)

    resp = await client.delete(f"/api/docs/{doc.doc_id}", headers=auth_header(admin_token))
    assert resp.status_code in (200, 204), resp.text

    after = await _reloaded(db_session, doc.doc_id)
    assert after.status == "deleted"
    assert after.updated_at > LONG_AGO


async def test_purge_run_spares_a_document_deleted_today_whose_last_change_was_long_ago(
    client, db_session, admin_user, admin_token
):
    """The 60-day purge reads updated_at as the soft-delete time: a fresh delete is not purged."""
    doc = await _stored_document(db_session)
    resp = await client.delete(f"/api/docs/{doc.doc_id}", headers=auth_header(admin_token))
    assert resp.status_code in (200, 204), resp.text

    resp = await client.post("/api/system/purge-run", headers=auth_header(admin_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["purged"] == 0
    assert (await _reloaded(db_session, doc.doc_id)).status == "deleted"


async def test_a_round_trip_within_one_flush_leaves_updated_at(db_session):
    """deleted then active before anything is written: the row's status never changed."""
    doc = await _stored_document(db_session)
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "deleted"
    doc.status = "active"
    await db_session.commit()
    assert (await _reloaded(db_session, doc.doc_id)).updated_at == LONG_AGO


async def test_a_round_trip_keeps_an_updated_at_set_by_hand_in_between(db_session):
    """The undo reverts the hook's own bump only: a value written by hand after the bump is kept.
    (One written before the first status write was already replaced by the bump; see the hook.)"""
    doc = await _stored_document(db_session)
    doc = await _reloaded(db_session, doc.doc_id)
    pinned = datetime(2021, 6, 1, tzinfo=UTC)
    doc.status = "deleted"
    doc.updated_at = pinned
    doc.status = "active"
    await db_session.commit()
    assert (await _reloaded(db_session, doc.doc_id)).updated_at == pinned


@pytest.mark.parametrize("hidden", ["deleted", "removed"])
async def test_a_restore_keeps_updated_at(db_session, hidden):
    """Back to active from a delete or a hide: the purge does not need it, and "recent" lists would
    show long-unchanged documents as the newest."""
    doc = await _stored_document(db_session, status=hidden)
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "active"
    await db_session.commit()
    after = await _reloaded(db_session, doc.doc_id)
    assert (after.status, after.updated_at) == ("active", LONG_AGO)


async def test_a_hide_keeps_updated_at(db_session):
    """active to removed: a hidden row is reaped by WatchedFile.removed_at, not updated_at, and a hide
    that moved it would re-date the document for good when the file came back."""
    doc = await _stored_document(db_session)
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "removed"
    await db_session.commit()
    after = await _reloaded(db_session, doc.doc_id)
    assert (after.status, after.updated_at) == ("removed", LONG_AGO)


async def test_a_delete_then_a_restore_within_one_flush_is_a_restore(db_session):
    """removed, then deleted, then active before a flush: net, a hidden row came back, which
    leaves updated_at; the bump the delete took is undone."""
    doc = await _stored_document(db_session, status="removed")
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "deleted"
    doc.status = "active"
    await db_session.commit()
    after = await _reloaded(db_session, doc.doc_id)
    assert (after.status, after.updated_at) == ("active", LONG_AGO)


async def test_deleting_a_hidden_document_moves_updated_at(db_session):
    """removed to deleted is a change into a purge-clock status: the clock restarts at the delete."""
    doc = await _stored_document(db_session, status="removed")
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "deleted"
    await db_session.commit()
    after = await _reloaded(db_session, doc.doc_id)
    assert (after.status, after.updated_at > LONG_AGO) == ("deleted", True)


async def test_a_change_after_a_round_trip_still_moves_updated_at(db_session):
    doc = await _stored_document(db_session)
    doc = await _reloaded(db_session, doc.doc_id)
    doc.status = "removed"
    doc.status = "active"
    doc.status = "deleted"
    await db_session.commit()
    after = await _reloaded(db_session, doc.doc_id)
    assert (after.status, after.updated_at > LONG_AGO) == ("deleted", True)
