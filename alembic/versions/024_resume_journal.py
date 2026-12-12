"""Deterministic crash-resume: the resume journal and the run heartbeat.

``run_step_journal`` records the result of every completed live leaf step
(http GET, ``code``, ``classify``, ``parse``...) so a run requeued after a
crash replays those results instead of asking the world again - which is what
keeps the fingerprints of downstream effects, and so the ledger's memo, stable.
See engine/resume_journal.py and docs/design/049-resume-determinism.md.

``runs.heartbeat_at`` lets ``_recover_stuck_runs`` tell a dead worker from a
long run without waiting twice the job timeout. Nullable, no backfill: a NULL
heartbeat falls back to the 0.46 ``started_at`` rule.

**Deploy order**: apply before restarting workers. A 0.49 worker against a 023
schema logs a journal write failure per live step (the run still completes) and
a resumed run then behaves as it did in 0.48 - or, on a server where the ledger
is required, fails the live step rather than re-reading it.

Revision ID: 024
Revises: 023
Create Date: 2026-12-12
"""

from __future__ import annotations

from typing import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "024"
down_revision: str | None = "023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSONB = sa.JSON().with_variant(postgresql.JSONB, "postgresql")


def upgrade() -> None:
    op.create_table(
        "run_step_journal",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("journal_key", sa.String(length=64), nullable=False),
        sa.Column("journal_id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=255), nullable=True),
        sa.Column("step_id", sa.String(length=255), nullable=False),
        sa.Column("step_type", sa.String(length=50), nullable=False),
        sa.Column("parallel_index", sa.Integer(), nullable=True),
        sa.Column("iteration_index", sa.Integer(), nullable=True),
        sa.Column("occurrence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("result_data", _JSONB, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("journal_key", name="uq_run_step_journal_key"),
    )
    op.create_index("ix_run_step_journal_run_id", "run_step_journal", ["run_id"])
    op.create_index("ix_run_step_journal_expires_at", "run_step_journal", ["expires_at"])
    op.add_column("runs", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "heartbeat_at")
    op.drop_index("ix_run_step_journal_expires_at", table_name="run_step_journal")
    op.drop_index("ix_run_step_journal_run_id", table_name="run_step_journal")
    op.drop_table("run_step_journal")
