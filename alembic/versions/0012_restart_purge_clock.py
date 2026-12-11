"""restart the purge clock of documents already deleted

Until #618 a change of ``documents.status`` left ``updated_at`` where it was, and the legacy ``.eml``
metadata backfill could set it to the message's send date. ``/system/purge-run`` hard-deletes a
``deleted`` document whose ``updated_at`` is more than 60 days old, reading ``updated_at`` as the
time of the delete; from #618 on, every change into ``deleted`` moves it. A row deleted before
the upgrade still carries whatever ``updated_at`` it had, often far in the past, so the first
purge run after the upgrade would hard-delete it at once, however recently it was deleted.

The time of those deletes was never recorded and cannot be recovered. This migration sets
``updated_at = now()`` on every ``deleted`` row, so each one gets the full 60 days from the
upgrade. Rows of any other status are untouched: a ``removed`` (hidden) row is reaped by its
``WatchedFile.removed_at``, not by ``updated_at``.

Data only, idempotent in effect (a second run restarts the clock again, from that run). The
downgrade is a no-op: the old values are gone, and the schema did not change.

Revision ID: 0012_restart_purge_clock
Revises: 0011_punctuation_fold
Create Date: 2026-12-11
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012_restart_purge_clock"
down_revision: str | None = "0011_punctuation_fold"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Read by alembic via attribute access rather than ordinary imports.
__all__ = ["revision", "down_revision", "branch_labels", "depends_on", "upgrade", "downgrade"]


def upgrade() -> None:
    op.execute("UPDATE documents SET updated_at = now() WHERE status = 'deleted'")


def downgrade() -> None:
    # The old updated_at values are not recoverable, and there is no schema to undo.
    pass
