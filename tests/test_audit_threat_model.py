"""Threat-model regression tests for the per-run audit hash chain.

The audit chain (engine/audit.py) is an unkeyed SHA-256 chain stored in the
same database it protects. These tests document, on purpose, what that chain
alone does NOT detect: an insider with database write access can rewrite a
run's events and recompute every hash (T1), or delete a run's whole chain
(T2), and ``verify_audit_chain`` still reports the chain as valid.

They are kept as regression tests of the threat model: if one of them starts
failing, the chain's own guarantees changed and docs/design/049-audit-anchoring.md
must be revisited. Detection of these attacks lives in the checkpoint and
anchoring layer (engine/audit_anchor.py, tests/test_audit_anchoring.py).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sandcastle.engine.audit import append_audit_event, compute_audit_hash, verify_audit_chain
from sandcastle.models.db import AuditEvent, Base


@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _record_run(factory, run_id: str) -> None:
    for event_type, payload in (
        ("run.started", {"workflow": "payout"}),
        ("step.accept", {"step_id": "review", "decision": "rejected"}),
        ("run.completed", {"workflow": "payout"}),
    ):
        async with factory() as session:
            await append_audit_event(session, event_type, run_id, "system", payload)
            await session.commit()


async def rewrite_and_rechain(factory, run_id: str, index: int, new_payload: dict) -> None:
    """T1: change one event of a run and recompute every hash after it.

    This is exactly what an insider with write access to the database can do:
    the hash function is public and unkeyed, so the forged chain is
    indistinguishable from an honest one by the chain itself.
    """
    async with factory() as session:
        rows = (
            (
                await session.execute(
                    select(AuditEvent)
                    .where(AuditEvent.run_id == uuid.UUID(run_id))
                    .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            )
            .scalars()
            .all()
        )
        rows[index].payload = new_payload
        prev = "genesis"
        for row in rows:
            ts = row.created_at
            if ts.tzinfo is None:
                from datetime import timezone

                ts = ts.replace(tzinfo=timezone.utc)
            row.prev_hash = prev
            row.entry_hash = compute_audit_hash(
                row.event_type,
                str(row.run_id),
                row.actor_id,
                ts.isoformat(),
                row.payload or {},
                prev,
            )
            prev = row.entry_hash
        await session.commit()


async def test_t1_rewrite_with_recomputed_chain_is_not_detected_by_the_chain(session_factory):
    run_id = str(uuid.uuid4())
    await _record_run(session_factory, run_id)

    # The accept step rejected the payout; the insider makes it say "accepted".
    await rewrite_and_rechain(
        session_factory, run_id, 1, {"step_id": "review", "decision": "accepted"}
    )

    async with session_factory() as session:
        valid, length, broken = await verify_audit_chain(session, run_id)
        stored = (
            (
                await session.execute(
                    select(AuditEvent.payload)
                    .where(AuditEvent.run_id == uuid.UUID(run_id))
                    .order_by(AuditEvent.created_at.asc())
                )
            )
            .scalars()
            .all()
        )

    assert stored[1]["decision"] == "accepted"  # the forgery is in place
    assert (valid, length, broken) == (True, 3, None)  # ...and the chain says intact


async def test_t2_deleting_a_whole_run_chain_is_not_detected_by_the_chain(session_factory):
    run_id = str(uuid.uuid4())
    await _record_run(session_factory, run_id)

    async with session_factory() as session:
        await session.execute(delete(AuditEvent).where(AuditEvent.run_id == uuid.UUID(run_id)))
        await session.commit()

    async with session_factory() as session:
        assert await verify_audit_chain(session, run_id) == (True, 0, None)


async def test_t3_truncating_the_tail_is_not_detected_by_the_chain(session_factory):
    run_id = str(uuid.uuid4())
    await _record_run(session_factory, run_id)

    async with session_factory() as session:
        last = (
            await session.execute(
                select(AuditEvent)
                .where(AuditEvent.run_id == uuid.UUID(run_id))
                .order_by(AuditEvent.created_at.desc())
                .limit(1)
            )
        ).scalar_one()
        await session.delete(last)
        await session.commit()

    async with session_factory() as session:
        assert await verify_audit_chain(session, run_id) == (True, 2, None)
