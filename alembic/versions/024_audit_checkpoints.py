"""Audit checkpoints: signed seals over audit chains in one instance-level sequence.

The audit hash chain lives in the database it protects, so a party with write
access can rewrite a run and recompute every hash. A checkpoint seals a chain
(event count + head hash) when a run ends, links to the previous checkpoint in
a single sequence, is optionally signed with an Ed25519 key that never touches
the database, and is copied to anchor sinks outside it. See
docs/design/049-audit-anchoring.md.

``run_id`` has no foreign key on purpose: deleting a run must not cascade into
or null out the evidence that it existed. New table only; no backfill (runs
sealed before this revision simply have no checkpoint).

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


def upgrade() -> None:
    op.create_table(
        "audit_checkpoints",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False, unique=True),
        sa.Column("scope", sa.String(64), nullable=False),
        sa.Column("run_id", sa.String(36), nullable=True),
        sa.Column("tenant_id", sa.String(255), nullable=True),
        sa.Column("reason", sa.String(100), nullable=False),
        sa.Column("event_count", sa.Integer(), nullable=False),
        sa.Column("head_hash", sa.String(64), nullable=False),
        sa.Column("prev_checkpoint_hash", sa.String(64), nullable=False),
        sa.Column("checkpoint_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("sealed_at", sa.String(40), nullable=False),
        sa.Column("signature_alg", sa.String(32), nullable=True),
        sa.Column("signature_key_id", sa.String(64), nullable=True),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("anchor_status", sa.String(20), nullable=False, server_default="none"),
        sa.Column(
            "anchors",
            sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
            nullable=True,
        ),
    )
    op.create_index("ix_audit_checkpoints_run_id", "audit_checkpoints", ["run_id"])
    op.create_index("ix_audit_checkpoints_scope", "audit_checkpoints", ["scope"])


def downgrade() -> None:
    op.drop_index("ix_audit_checkpoints_scope", table_name="audit_checkpoints")
    op.drop_index("ix_audit_checkpoints_run_id", table_name="audit_checkpoints")
    op.drop_table("audit_checkpoints")
