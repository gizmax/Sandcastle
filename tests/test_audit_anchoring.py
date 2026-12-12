"""Audit checkpoints, signatures and anchors (design 049).

The threat-model tests in test_audit_threat_model.py show what the bare hash
chain misses. These tests show what the checkpoint layer detects:

* T1 (rewrite + recompute) - with a file anchor, with a client-held receipt,
  and with signed checkpoints;
* T2 (delete a whole run) - through the instance-level checkpoint sequence;
* T3 (truncate the tail) - through the sealed event count;

plus signature verification with a wrong key, clean degradation without
``cryptography``, and the anchor-failure policy. No test contacts a real host:
the webhook sink runs against an httpx.MockTransport.
"""

from __future__ import annotations

import argparse
import json
import logging
import uuid

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from sandcastle.config import settings
from sandcastle.engine import audit_anchor
from sandcastle.engine.audit import append_audit_event
from sandcastle.engine.audit_anchor import (
    STATUS_ANCHORED,
    STATUS_MISMATCH,
    STATUS_UNANCHORED,
    anchor_checkpoint,
    canonical_bytes,
    checkpoint_body,
    compute_checkpoint_hash,
    drain_anchor_tasks,
    load_anchor_file,
    seal_audit_scope,
    verify_checkpoint_sequence,
    verify_run_audit,
)
from sandcastle.engine.signing import Ed25519Signer, SigningUnavailable, get_checkpoint_signer
from sandcastle.models.db import AuditCheckpoint, AuditEvent, Base
from tests.test_audit_threat_model import rewrite_and_rechain

cryptography = pytest.importorskip("cryptography")
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ed25519  # noqa: E402


def _new_key_pem() -> tuple[str, str]:
    key = ed25519.Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return private, public


@pytest.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "audit_checkpoints_enabled", True)
    monkeypatch.setattr(settings, "audit_signing_key", "")
    monkeypatch.setattr(settings, "audit_signing_key_file", "")
    monkeypatch.setattr(settings, "audit_anchor_sinks", "")
    monkeypatch.setattr(settings, "audit_anchor_file_path", "")
    monkeypatch.setattr(settings, "audit_anchor_webhook_url", "")
    monkeypatch.setattr(settings, "audit_anchor_failure_policy", "mark")
    monkeypatch.setattr(audit_anchor, "WEBHOOK_RETRY_DELAYS", (0.0, 0.0))


async def _record_run(factory, run_id: str, n_steps: int = 1) -> None:
    events = [("run.started", {"workflow": "payout"})]
    events += [("step.completed", {"step_id": f"s{i}"}) for i in range(n_steps)]
    events += [("step.accept", {"step_id": "review", "decision": "rejected"})]
    events += [("run.completed", {"workflow": "payout"})]
    for event_type, payload in events:
        async with factory() as session:
            await append_audit_event(session, event_type, run_id, "system", payload)
            await session.commit()


async def _sealed_run(factory, reason: str = "run.completed") -> tuple[str, dict]:
    run_id = str(uuid.uuid4())
    await _record_run(factory, run_id)
    receipt = await seal_audit_scope(run_id, reason, session_factory=factory)
    await drain_anchor_tasks()
    assert receipt is not None
    return run_id, receipt


async def _forge_checkpoints_unsigned(factory) -> None:
    """The DB-write attacker re-derives every checkpoint from the current chain.

    Without a signing key this is all it takes to make the database consistent
    again after a rewrite: recompute each sealed head from the (forged) events,
    recompute each checkpoint hash and re-link the sequence.
    """
    async with factory() as session:
        rows = (
            (await session.execute(select(AuditCheckpoint).order_by(AuditCheckpoint.seq)))
            .scalars()
            .all()
        )
        prev = "genesis"
        for i, row in enumerate(rows, start=1):
            run_uuid = uuid.UUID(row.run_id) if row.run_id else None
            hashes = (
                (
                    await session.execute(
                        select(AuditEvent.entry_hash)
                        .where(
                            AuditEvent.run_id == run_uuid
                            if run_uuid
                            else AuditEvent.run_id.is_(None)
                        )
                        .order_by(AuditEvent.created_at, AuditEvent.id)
                    )
                )
                .scalars()
                .all()
            )
            row.seq = i
            row.event_count = len(hashes)
            row.head_hash = hashes[-1]
            row.prev_checkpoint_hash = prev
            row.signature = row.signature_alg = row.signature_key_id = None
            row.checkpoint_hash = compute_checkpoint_hash(checkpoint_body(row))
            prev = row.checkpoint_hash
        await session.commit()


# ---------------------------------------------------------------------------
# Sealing
# ---------------------------------------------------------------------------


async def test_seal_writes_linked_checkpoints_and_is_idempotent(factory):
    run_a, cp_a = await _sealed_run(factory)
    run_b, cp_b = await _sealed_run(factory)

    assert cp_a["seq"] == 1 and cp_a["prev_checkpoint_hash"] == "genesis"
    assert cp_b["seq"] == 2 and cp_b["prev_checkpoint_hash"] == cp_a["checkpoint_hash"]
    assert cp_a["event_count"] == 4 and cp_a["scope"] == f"run:{run_a}"
    assert cp_a["checkpoint_hash"] == compute_checkpoint_hash(checkpoint_body(cp_a))
    assert cp_a["signature"] is None and cp_a["signed"] is False
    assert cp_a["anchor_status"] == "none"

    again = await seal_audit_scope(run_a, "run.completed", session_factory=factory)
    assert again["seq"] == 1  # unchanged chain -> no new checkpoint

    seq = await verify_checkpoint_sequence(session_factory=factory)
    assert seq.status == STATUS_UNANCHORED and seq.checkpoints == 2


async def test_new_events_after_a_seal_produce_a_new_checkpoint(factory):
    run_id, cp1 = await _sealed_run(factory, reason="step.accept")
    async with factory() as session:
        await append_audit_event(session, "run.cancelled", run_id, "admin", {})
        await session.commit()
    cp2 = await seal_audit_scope(run_id, "run.cancelled", session_factory=factory)
    assert cp2["seq"] == 2 and cp2["event_count"] == cp1["event_count"] + 1


async def test_disabled_checkpoints_seal_nothing(factory, monkeypatch):
    monkeypatch.setattr(settings, "audit_checkpoints_enabled", False)
    run_id = str(uuid.uuid4())
    await _record_run(factory, run_id)
    assert await seal_audit_scope(run_id, "run.completed", session_factory=factory) is None


async def test_unanchored_report_says_what_it_does_not_cover(factory):
    run_id, _ = await _sealed_run(factory)
    report = await verify_run_audit(run_id, session_factory=factory)
    assert report.status == STATUS_UNANCHORED
    text = " ".join(report.notes)
    assert "WITHOUT database write access" in text
    assert "unsigned" in report.signature


# ---------------------------------------------------------------------------
# T1: rewrite + recompute
# ---------------------------------------------------------------------------


async def test_t1_unsigned_unanchored_forgery_is_not_detected(factory):
    """Documented limit: unsigned checkpoints in the same DB add nothing against T1."""
    run_id, _ = await _sealed_run(factory)
    await rewrite_and_rechain(factory, run_id, 2, {"step_id": "review", "decision": "accepted"})
    await _forge_checkpoints_unsigned(factory)

    report = await verify_run_audit(run_id, session_factory=factory)
    assert report.status == STATUS_UNANCHORED


async def test_t1_detected_by_file_anchor(factory, tmp_path, monkeypatch):
    anchor = tmp_path / "anchors" / "audit.jsonl"
    monkeypatch.setattr(settings, "audit_anchor_sinks", "file")
    monkeypatch.setattr(settings, "audit_anchor_file_path", str(anchor))
    run_id, receipt = await _sealed_run(factory)

    records, problems = load_anchor_file(anchor)
    assert problems == [] and len(records) == 1
    assert records[0]["checkpoint_hash"] == receipt["checkpoint_hash"]
    clean = await verify_run_audit(run_id, session_factory=factory, anchor_records=records)
    assert clean.status == STATUS_ANCHORED

    await rewrite_and_rechain(factory, run_id, 2, {"step_id": "review", "decision": "accepted"})
    await _forge_checkpoints_unsigned(factory)

    report = await verify_run_audit(run_id, session_factory=factory, anchor_records=records)
    assert report.status == STATUS_MISMATCH
    kinds = {p["kind"] for p in report.problems}
    assert "head_mismatch" in kinds  # the anchored head no longer matches event #4
    assert "checkpoint_mismatch" in kinds  # and the DB checkpoint differs from the anchor
    head = next(p for p in report.problems if p["kind"] == "head_mismatch")
    assert head["event_index"] == 3 and head["source"] == "anchor"


async def test_t1_detected_by_client_held_receipt(factory):
    run_id, receipt = await _sealed_run(factory)  # no sinks: the receipt is the anchor
    kept = json.loads(json.dumps(receipt))

    await rewrite_and_rechain(factory, run_id, 1, {"step_id": "s0", "forged": True})
    await _forge_checkpoints_unsigned(factory)

    report = await verify_run_audit(run_id, session_factory=factory, receipts=[kept])
    assert report.status == STATUS_MISMATCH
    assert any(p["kind"] == "head_mismatch" and p["source"] == "receipt" for p in report.problems)

    # A receipt for an untouched run verifies as anchored.
    other, other_receipt = await _sealed_run(factory)
    ok = await verify_run_audit(other, session_factory=factory, receipts=[other_receipt])
    assert ok.status == STATUS_ANCHORED


async def test_t1_detected_by_signed_checkpoints_without_any_anchor(factory, monkeypatch):
    private, public = _new_key_pem()
    monkeypatch.setattr(settings, "audit_signing_key", private)
    run_id, receipt = await _sealed_run(factory)
    assert receipt["signed"] and receipt["signature"]["alg"] == "ed25519"
    await _sealed_run(factory)  # a later run: its signed checkpoint links to this one

    clean = await verify_run_audit(run_id, session_factory=factory, public_key=public)
    assert clean.status == STATUS_UNANCHORED and clean.signature.startswith("verified")

    # Rewrite the events only: the signed checkpoint still names the old head.
    await rewrite_and_rechain(factory, run_id, 2, {"step_id": "review", "decision": "accepted"})
    report = await verify_run_audit(run_id, session_factory=factory, public_key=public)
    assert report.status == STATUS_MISMATCH
    assert {p["kind"] for p in report.problems} == {"head_mismatch"}

    # Rewrite the checkpoint too: without the private key the signature breaks.
    async with factory() as session:
        row = (
            await session.execute(select(AuditCheckpoint).where(AuditCheckpoint.seq == 1))
        ).scalar_one()
        hashes = (
            (
                await session.execute(
                    select(AuditEvent.entry_hash)
                    .where(AuditEvent.run_id == uuid.UUID(run_id))
                    .order_by(AuditEvent.created_at, AuditEvent.id)
                )
            )
            .scalars()
            .all()
        )
        row.head_hash = hashes[-1]
        row.checkpoint_hash = compute_checkpoint_hash(checkpoint_body(row))
        await session.commit()
    report = await verify_run_audit(run_id, session_factory=factory, public_key=public)
    assert report.status == STATUS_MISMATCH
    kinds = {p["kind"] for p in report.problems}
    assert "signature_invalid" in kinds
    assert "sequence_link_broken" in kinds  # the next signed checkpoint links to the old hash

    # Stripping the signature instead still leaves the signed successor's link broken.
    async with factory() as session:
        row = (
            await session.execute(select(AuditCheckpoint).where(AuditCheckpoint.seq == 1))
        ).scalar_one()
        row.signature = row.signature_alg = row.signature_key_id = None
        await session.commit()
    report = await verify_run_audit(run_id, session_factory=factory, public_key=public)
    assert {p["kind"] for p in report.problems} == {"sequence_link_broken"}
    seq = await verify_checkpoint_sequence(session_factory=factory, public_key=public)
    assert seq.status == STATUS_MISMATCH
    assert {p["kind"] for p in seq.problems} == {"sequence_link_broken"}


async def test_signature_fails_with_a_wrong_key(factory, monkeypatch):
    private, _public = _new_key_pem()
    _other_private, other_public = _new_key_pem()
    monkeypatch.setattr(settings, "audit_signing_key", private)
    run_id, _ = await _sealed_run(factory)

    report = await verify_run_audit(run_id, session_factory=factory, public_key=other_public)
    assert report.status == STATUS_MISMATCH
    assert report.problems[0]["kind"] == "signature_invalid"

    seq = await verify_checkpoint_sequence(session_factory=factory, public_key=other_public)
    assert seq.status == STATUS_MISMATCH


def test_signer_accepts_hex_seed_and_exports_public_key():
    seed = bytes(range(32)).hex()
    signer = Ed25519Signer.from_private_material(seed)
    sig = signer.sign(b"checkpoint")
    verifier = Ed25519Signer.from_public_material(signer.public_key_pem())
    assert verifier.verify(b"checkpoint", sig)
    assert not verifier.verify(b"other", sig)
    assert verifier.key_id == signer.key_id and len(signer.key_id) == 16
    with pytest.raises(SigningUnavailable):
        verifier.sign(b"x")  # public key is verify-only


def test_signing_key_from_file(tmp_path, monkeypatch):
    private, _ = _new_key_pem()
    key_file = tmp_path / "audit.pem"
    key_file.write_text(private)
    monkeypatch.setattr(settings, "audit_signing_key_file", str(key_file))
    signer, status = get_checkpoint_signer()
    assert signer is not None and status == "signed"

    monkeypatch.setattr(settings, "audit_signing_key_file", str(tmp_path / "missing.pem"))
    signer, status = get_checkpoint_signer()
    assert signer is None and status.startswith("unsigned: cannot read")


# ---------------------------------------------------------------------------
# T2: delete a whole run
# ---------------------------------------------------------------------------


async def _delete_run(factory, run_id: str) -> None:
    async with factory() as session:
        await session.execute(delete(AuditEvent).where(AuditEvent.run_id == uuid.UUID(run_id)))
        await session.execute(delete(AuditCheckpoint).where(AuditCheckpoint.run_id == run_id))
        await session.commit()


async def test_t2_deleted_run_breaks_the_sequence(factory):
    await _sealed_run(factory)
    victim, _ = await _sealed_run(factory)
    await _sealed_run(factory)

    await _delete_run(factory, victim)

    seq = await verify_checkpoint_sequence(session_factory=factory)
    assert seq.status == STATUS_MISMATCH
    gap = next(p for p in seq.problems if p["kind"] == "sequence_gap")
    assert gap["seq"] == 3 and "expected seq 2" in gap["detail"]


async def test_t2_relinked_unsigned_sequence_is_caught_by_the_anchor(
    factory, tmp_path, monkeypatch
):
    anchor = tmp_path / "audit.jsonl"
    monkeypatch.setattr(settings, "audit_anchor_sinks", "file")
    monkeypatch.setattr(settings, "audit_anchor_file_path", str(anchor))
    await _sealed_run(factory)
    victim, _ = await _sealed_run(factory)
    await _sealed_run(factory)

    await _delete_run(factory, victim)
    await _forge_checkpoints_unsigned(factory)  # renumber + re-link: DB looks clean

    alone = await verify_checkpoint_sequence(session_factory=factory)
    assert alone.status == STATUS_UNANCHORED  # documented: unsigned + no anchor misses T2

    records, _ = load_anchor_file(anchor)
    seq = await verify_checkpoint_sequence(session_factory=factory, anchor_records=records)
    assert seq.status == STATUS_MISMATCH
    assert "checkpoint_mismatch" in {p["kind"] for p in seq.problems}

    report = await verify_run_audit(victim, session_factory=factory, anchor_records=records)
    assert report.status == STATUS_MISMATCH
    assert {"events_missing", "checkpoint_missing"} <= {p["kind"] for p in report.problems}


async def test_t2_removing_the_latest_checkpoint_needs_an_anchor(factory, tmp_path, monkeypatch):
    anchor = tmp_path / "audit.jsonl"
    monkeypatch.setattr(settings, "audit_anchor_sinks", "file")
    monkeypatch.setattr(settings, "audit_anchor_file_path", str(anchor))
    await _sealed_run(factory)
    last, _ = await _sealed_run(factory)
    await _delete_run(factory, last)

    assert (await verify_checkpoint_sequence(session_factory=factory)).status == STATUS_UNANCHORED
    records, _ = load_anchor_file(anchor)
    seq = await verify_checkpoint_sequence(session_factory=factory, anchor_records=records)
    assert seq.status == STATUS_MISMATCH
    assert any(p["kind"] == "checkpoint_missing" and p["seq"] == 2 for p in seq.problems)


# ---------------------------------------------------------------------------
# T3: truncate the tail
# ---------------------------------------------------------------------------


async def test_t3_truncated_tail_is_detected_from_the_checkpoint(factory):
    run_id, receipt = await _sealed_run(factory)
    async with factory() as session:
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

    report = await verify_run_audit(run_id, session_factory=factory)
    assert report.status == STATUS_MISMATCH
    problem = report.problems[0]
    assert problem["kind"] == "events_missing" and "sealed 4" in problem["detail"]

    # Even if the DB checkpoint is also deleted, the client's receipt still catches it.
    async with factory() as session:
        await session.execute(delete(AuditCheckpoint))
        await session.commit()
    report = await verify_run_audit(run_id, session_factory=factory, receipts=[receipt])
    assert report.status == STATUS_MISMATCH


async def test_malformed_external_records_are_a_mismatch_not_a_crash(factory, tmp_path):
    run_id, receipt = await _sealed_run(factory)
    bad = [{"seq": [1], "scope": receipt["scope"]}, "not a dict", dict(receipt, event_count="4")]
    report = await verify_run_audit(run_id, session_factory=factory, receipts=bad)
    assert report.status == STATUS_MISMATCH
    kinds = [p["kind"] for p in report.problems]
    assert kinds.count("anchor_record_corrupt") == 3

    anchor = tmp_path / "a.jsonl"
    anchor.write_text('{"seq": "x"}\nnot json\n')
    records, problems = load_anchor_file(anchor)
    assert len(problems) == 1 and problems[0]["kind"] == "anchor_record_corrupt"
    seq = await verify_checkpoint_sequence(session_factory=factory, anchor_records=records)
    assert seq.status == STATUS_MISMATCH


async def test_unsealed_tail_is_reported_not_protected(factory):
    run_id, _ = await _sealed_run(factory)
    async with factory() as session:
        await append_audit_event(session, "dlq.resolved", run_id, "admin", {})
        await session.commit()
    report = await verify_run_audit(run_id, session_factory=factory)
    assert report.to_dict()["unsealed_events"] == 1
    assert any("unsealed" in n for n in report.notes)


# ---------------------------------------------------------------------------
# Degradation without cryptography
# ---------------------------------------------------------------------------


async def test_without_cryptography_checkpoints_are_unsigned_and_say_so(factory, monkeypatch):
    from sandcastle.engine import signing

    def _missing():
        raise SigningUnavailable("Ed25519 signing needs the optional 'cryptography' package")

    monkeypatch.setattr(signing, "_load_cryptography_ed25519", _missing)
    monkeypatch.setattr(settings, "audit_signing_key", bytes(range(32)).hex())

    signer, status = get_checkpoint_signer()
    assert signer is None and "cryptography" in status

    run_id, receipt = await _sealed_run(factory)
    assert receipt["signed"] is False and receipt["signature"] is None

    report = await verify_run_audit(run_id, session_factory=factory)
    assert report.status == STATUS_UNANCHORED
    assert report.signature.startswith("unsigned")
    assert any("unsigned" in n.lower() for n in report.notes)


def test_core_modules_import_without_cryptography():
    """audit_anchor and signing must not import cryptography at module level."""
    import subprocess
    import sys

    code = (
        "import sys, builtins\n"
        "real = builtins.__import__\n"
        "def fake(name, *a, **k):\n"
        "    if name == 'cryptography' or name.startswith('cryptography.'):\n"
        "        raise ImportError('no cryptography')\n"
        "    return real(name, *a, **k)\n"
        "builtins.__import__ = fake\n"
        "import sandcastle.engine.audit_anchor, sandcastle.engine.signing as s\n"
        "print(s.get_checkpoint_signer()[1])\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env={"AUDIT_SIGNING_KEY": bytes(range(32)).hex(), "PATH": "/usr/bin:/bin"},
    )
    assert out.returncode == 0, out.stderr
    assert "unsigned" in out.stdout and "cryptography" in out.stdout


# ---------------------------------------------------------------------------
# Anchor sinks and failure policy
# ---------------------------------------------------------------------------


def _mock_webhook(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    async def _resolve(hostname, port):
        return "203.0.113.10"  # TEST-NET-3, never dialled: the transport is mocked

    from sandcastle.webhooks import dispatcher

    monkeypatch.setattr(dispatcher, "_resolve_and_check_ip", _resolve)
    monkeypatch.setattr(
        audit_anchor, "_webhook_transport", lambda host, ip: httpx.MockTransport(_record)
    )
    return seen


async def _receipt_row(factory, checkpoint_hash):
    async with factory() as session:
        return (
            await session.execute(
                select(AuditCheckpoint).where(AuditCheckpoint.checkpoint_hash == checkpoint_hash)
            )
        ).scalar_one()


async def test_webhook_sink_posts_signed_checkpoint(factory, monkeypatch):
    monkeypatch.setattr(settings, "audit_anchor_sinks", "webhook")
    monkeypatch.setattr(settings, "audit_anchor_webhook_url", "https://siem.example.test/in")
    monkeypatch.setattr(settings, "webhook_secret", "s3cret")
    seen = _mock_webhook(monkeypatch, lambda r: httpx.Response(202))

    _run_id, receipt = await _sealed_run(factory)

    assert len(seen) == 1
    body = json.loads(seen[0].content)
    assert body["event"] == "audit.checkpoint"
    assert body["checkpoint"]["checkpoint_hash"] == receipt["checkpoint_hash"]
    from sandcastle.webhooks.dispatcher import verify_signature

    assert verify_signature(
        seen[0].content.decode(), seen[0].headers["X-Sandcastle-Signature"], "s3cret"
    )
    row = await _receipt_row(factory, receipt["checkpoint_hash"])
    assert row.anchor_status == "anchored" and row.anchors["webhook"]["ok"] is True


async def test_webhook_sink_refuses_private_addresses(factory, monkeypatch):
    monkeypatch.setattr(settings, "audit_anchor_sinks", "webhook")
    monkeypatch.setattr(settings, "audit_anchor_webhook_url", "http://127.0.0.1:9/in")
    _run_id, receipt = await _sealed_run(factory)
    row = await _receipt_row(factory, receipt["checkpoint_hash"])
    assert row.anchor_status == "unanchored"
    assert "blocked network" in row.anchors["webhook"]["error"]


async def test_failed_anchor_marks_run_unanchored_by_default(factory, monkeypatch, caplog):
    monkeypatch.setattr(settings, "audit_anchor_sinks", "webhook")
    monkeypatch.setattr(settings, "audit_anchor_webhook_url", "https://siem.example.test/in")
    seen = _mock_webhook(monkeypatch, lambda r: httpx.Response(503))

    with caplog.at_level(logging.ERROR, logger="sandcastle.engine.audit_anchor"):
        run_id, receipt = await _sealed_run(factory)

    assert len(seen) == 3  # retried on 5xx
    row = await _receipt_row(factory, receipt["checkpoint_hash"])
    assert row.anchor_status == "unanchored"
    assert "UNANCHORED" in caplog.text
    latest = await audit_anchor.get_run_receipt(run_id, session_factory=factory)
    assert latest["anchor_status"] == "unanchored"  # surfaced to API callers


async def test_failed_anchor_with_log_policy_is_only_logged(factory, monkeypatch, caplog):
    monkeypatch.setattr(settings, "audit_anchor_sinks", "webhook")
    monkeypatch.setattr(settings, "audit_anchor_webhook_url", "https://siem.example.test/in")
    monkeypatch.setattr(settings, "audit_anchor_failure_policy", "log")
    _mock_webhook(monkeypatch, lambda r: httpx.Response(400))

    with caplog.at_level(logging.WARNING, logger="sandcastle.engine.audit_anchor"):
        _run_id, receipt = await _sealed_run(factory)

    row = await _receipt_row(factory, receipt["checkpoint_hash"])
    assert row.anchor_status == "pending"  # not marked, and never claimed anchored
    assert "policy=log" in caplog.text


async def test_unknown_policy_fails_closed_to_mark(factory, monkeypatch):
    monkeypatch.setattr(settings, "audit_anchor_failure_policy", "ignore")
    assert audit_anchor.failure_policy() == "mark"


async def test_rfc3161_sink_is_reported_as_not_implemented(factory, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "audit_anchor_sinks", "file,rfc3161")
    monkeypatch.setattr(settings, "audit_anchor_file_path", str(tmp_path / "a.jsonl"))
    _run_id, receipt = await _sealed_run(factory)
    row = await _receipt_row(factory, receipt["checkpoint_hash"])
    assert row.anchors["file"]["ok"] is True
    assert "not implemented" in row.anchors["rfc3161"]["error"]
    assert row.anchor_status == "unanchored"


async def test_anchoring_runs_in_the_background(factory, monkeypatch):
    """seal_audit_scope returns before the sink finishes (never blocks the run)."""
    import asyncio

    release = asyncio.Event()

    async def _slow_sink(record):
        await release.wait()
        return {}

    monkeypatch.setitem(audit_anchor._SINKS, "file", _slow_sink)
    monkeypatch.setattr(settings, "audit_anchor_sinks", "file")
    run_id = str(uuid.uuid4())
    await _record_run(factory, run_id)
    receipt = await asyncio.wait_for(
        seal_audit_scope(run_id, "run.completed", session_factory=factory), timeout=5
    )
    assert receipt["anchor_status"] == "pending"
    release.set()
    await drain_anchor_tasks()
    row = await _receipt_row(factory, receipt["checkpoint_hash"])
    assert row.anchor_status == "anchored"


async def test_anchor_checkpoint_with_no_sinks_is_none(factory):
    run_id, receipt = await _sealed_run(factory)
    outcome = await anchor_checkpoint(receipt, session_factory=factory)
    assert outcome["anchor_status"] == "none"


def test_signature_covers_every_body_field():
    signer = Ed25519Signer.from_private_material(bytes(range(32)).hex())
    body = {
        "v": 1,
        "seq": 1,
        "scope": "run:x",
        "run_id": "x",
        "tenant_id": "t1",
        "reason": "run.completed",
        "event_count": 3,
        "head_hash": "a" * 64,
        "sealed_at": "2026-12-12T00:00:00+00:00",
        "prev_checkpoint_hash": "genesis",
    }
    sig = signer.sign(canonical_bytes(body))
    for name in body:
        forged = dict(body, **{name: "tampered" if name != "seq" else 2})
        assert not signer.verify(canonical_bytes(forged), sig), name


# ---------------------------------------------------------------------------
# Integration: executor hook, API, webhook payload, CLI
# ---------------------------------------------------------------------------


async def _global_run(tenant_id: str | None = None) -> str:
    """A Run row in the suite's shared DB (audit_events.run_id is a foreign key)."""
    from sandcastle.models.db import Run, RunStatus, async_session

    run_id = str(uuid.uuid4())
    async with async_session() as session:
        session.add(
            Run(
                id=uuid.UUID(run_id),
                workflow_name="w",
                status=RunStatus.COMPLETED,
                tenant_id=tenant_id,
            )
        )
        await session.commit()
    return run_id


async def test_terminal_audit_event_seals_the_run():
    from sandcastle.engine.executor import _emit_audit_event

    run_id = await _global_run(tenant_id="acme")
    await _emit_audit_event("run.started", run_id, "system", {"workflow": "w"})
    assert await audit_anchor.get_run_receipt(run_id) is None
    await _emit_audit_event("run.completed", run_id, "system", {"workflow": "w"})
    receipt = await audit_anchor.get_run_receipt(run_id)
    assert receipt is not None and receipt["event_count"] == 2
    assert receipt["reason"] == "run.completed" and receipt["tenant_id"] == "acme"


async def test_completion_webhook_payload_carries_the_receipt(monkeypatch):
    from sandcastle.engine.executor import _emit_audit_event
    from sandcastle.webhooks import dispatcher

    run_id = await _global_run()
    await _emit_audit_event("run.completed", run_id, "system", {"workflow": "w"})
    seen: list[httpx.Request] = []

    async def _resolve(hostname, port):
        return "203.0.113.10"

    monkeypatch.setattr(dispatcher, "_resolve_and_check_ip", _resolve)
    monkeypatch.setattr(
        dispatcher,
        "build_pinned_transport",
        lambda mapping: httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)),
    )
    ok = await dispatcher.dispatch_webhook(
        "https://client.example.test/hook", "workflow.completed", run_id, "w", "completed"
    )
    assert ok
    payload = json.loads(seen[0].content)
    assert payload["audit_checkpoint"]["scope"] == f"run:{run_id}"
    assert len(payload["audit_checkpoint"]["head_hash"]) == 64


def test_get_run_and_verify_endpoints_expose_checkpoints(monkeypatch):
    import asyncio

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from sandcastle.api.routes import router
    from sandcastle.engine.executor import _emit_audit_event
    from sandcastle.models.db import Run, RunStatus, async_session

    run_id = str(uuid.uuid4())

    async def _setup():
        async with async_session() as session:
            session.add(Run(id=uuid.UUID(run_id), workflow_name="w", status=RunStatus.COMPLETED))
            await session.commit()
        await _emit_audit_event("run.started", run_id, "system", {})
        await _emit_audit_event("run.completed", run_id, "system", {})

    asyncio.run(_setup())
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    run = client.get(f"/runs/{run_id}").json()["data"]
    receipt = run["audit_checkpoint"]
    assert receipt["event_count"] == 2 and receipt["signed"] is False

    verify = client.get(f"/audit/verify/{run_id}").json()["data"]
    assert verify["valid"] is True and verify["status"] == STATUS_UNANCHORED

    with_receipt = client.post(f"/audit/verify/{run_id}", json={"receipts": [receipt]})
    assert with_receipt.json()["data"]["status"] == STATUS_ANCHORED

    forged = dict(receipt, head_hash="0" * 64)
    forged["checkpoint_hash"] = compute_checkpoint_hash(checkpoint_body(forged))
    bad = client.post(f"/audit/verify/{run_id}", json={"receipts": [forged]}).json()["data"]
    assert bad["status"] == STATUS_MISMATCH and bad["valid"] is False

    seq = client.get("/audit/checkpoints/verify")
    assert seq.status_code == 200 and "status" in seq.json()["data"]


class TestCli:
    def _args(self, target, **kw):
        base = dict(
            target=target,
            key=None,
            db=False,
            anchor_file=None,
            receipt=None,
            public_key=None,
            json=False,
        )
        base.update(kw)
        return argparse.Namespace(**base)

    async def _prepare(self, factory, monkeypatch):
        monkeypatch.setattr(audit_anchor, "_default_factory", lambda: factory)
        return await _sealed_run(factory)

    async def test_verify_exit_codes(self, factory, monkeypatch, tmp_path, capsys):
        import asyncio

        from sandcastle.__main__ import _cmd_audit_verify

        anchor = tmp_path / "audit.jsonl"
        monkeypatch.setattr(settings, "audit_anchor_sinks", "file")
        monkeypatch.setattr(settings, "audit_anchor_file_path", str(anchor))
        monkeypatch.setattr(settings, "data_dir", str(tmp_path))
        run_id, receipt = await self._prepare(factory, monkeypatch)
        receipt_file = tmp_path / "receipt.json"
        receipt_file.write_text(json.dumps({"data": {"audit_checkpoint": receipt}}))

        # The CLI calls asyncio.run(); run it off this test's event loop.
        async def _cli(args):
            try:
                await asyncio.to_thread(_cmd_audit_verify, args)
            except SystemExit as exc:
                return exc.code
            return 0

        assert await _cli(self._args(run_id)) == 0  # configured file sink = anchored
        assert "INTACT AND ANCHORED" in capsys.readouterr().out

        monkeypatch.setattr(settings, "audit_anchor_sinks", "")
        assert await _cli(self._args(run_id)) == 2
        out = capsys.readouterr().out
        assert "INTACT BUT UNANCHORED" in out and "WITHOUT database write access" in out

        assert await _cli(self._args(run_id, receipt=[str(receipt_file)])) == 0
        capsys.readouterr()

        await rewrite_and_rechain(factory, run_id, 1, {"forged": True})
        await _forge_checkpoints_unsigned(factory)
        assert await _cli(self._args(run_id, anchor_file=str(anchor), json=True)) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == STATUS_MISMATCH

    async def test_checkpoints_and_pubkey_commands(self, factory, monkeypatch, capsys):
        import asyncio

        from sandcastle.__main__ import _cmd_audit_checkpoints, _cmd_audit_pubkey

        private, public = _new_key_pem()
        monkeypatch.setattr(settings, "audit_signing_key", private)
        await self._prepare(factory, monkeypatch)

        async def _cli(fn, args):
            try:
                await asyncio.to_thread(fn, args)
            except SystemExit as exc:
                return exc.code
            return 0

        assert await _cli(_cmd_audit_pubkey, argparse.Namespace()) == 0
        assert capsys.readouterr().out.strip() == public.strip()

        args = argparse.Namespace(anchor_file=None, public_key=None, json=True)
        assert await _cli(_cmd_audit_checkpoints, args) == 2
        report = json.loads(capsys.readouterr().out)
        assert report["status"] == STATUS_UNANCHORED and report["signature"].startswith("verified")
