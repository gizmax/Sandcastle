"""Audit checkpoints and anchoring outside the database (design 049).

The audit hash chain (engine/audit.py) is unkeyed and stored in the database
it protects: anyone who can write that database can rewrite a run's events and
recompute every hash, delete a run's whole chain, or truncate its tail, and the
chain still verifies. This module adds what the chain cannot provide alone:

* **Checkpoints** - when a run reaches a terminal state (and after an accept
  step writes its evidence pack) its chain is *sealed*: event count, head hash,
  run/scope, tenant and time, linked by ``prev_checkpoint_hash`` into ONE
  instance-level sequence. Removing a checkpoint, or a run together with its
  checkpoint, leaves a gap in that sequence.
* **Signatures** - checkpoints are signed with Ed25519 when a private key is
  configured (environment or file, never the database). A party with database
  write access but without the key cannot forge or re-link signed checkpoints.
* **Anchors** - copies of each checkpoint outside the database: an append-only
  JSONL file, a webhook (e.g. a SIEM), and the receipt returned to the API
  caller with the run result. Anchoring runs at seal time in a background task,
  never per event, and never blocks or fails the run.

What none of this detects: an attacker who controls the application server,
the signing key and every anchor sink at the same time; changes to events that
were appended after the last checkpoint (the unsealed tail); and removal of the
most recent checkpoints when nothing outside the database recorded them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

CHECKPOINT_VERSION = 1
GENESIS = "genesis"

# Audit events after which the event's run chain is sealed. Terminal run
# states, plus the accept step: its evidence pack is the record most worth
# proving, and a run can wait a long time for approval after writing it.
SEAL_EVENTS = frozenset(
    {"run.completed", "run.failed", "run.cancelled", "run.budget_exceeded", "step.accept"}
)

# Lock scope serialising the instance-level checkpoint sequence.
_SEQUENCE_LOCK_SCOPE = "audit-checkpoints"

STATUS_ANCHORED = "intact_anchored"
STATUS_UNANCHORED = "intact_unanchored"
STATUS_MISMATCH = "mismatch"

UNANCHORED_NOTE = (
    "Intact as far as the database itself can tell. That only protects against "
    "parties WITHOUT database write access: someone who can write the database "
    "can rewrite events and recompute the chain and its checkpoints, unless the "
    "checkpoints are signed with a key they do not hold or are anchored outside "
    "the database."
)

SessionFactory = Callable[[], Any]


class AnchorError(RuntimeError):
    """An anchor sink could not record a checkpoint."""


# ---------------------------------------------------------------------------
# Canonical checkpoint form
# ---------------------------------------------------------------------------

_BODY_FIELDS = (
    "seq",
    "scope",
    "run_id",
    "tenant_id",
    "reason",
    "event_count",
    "head_hash",
    "sealed_at",
    "prev_checkpoint_hash",
)


def checkpoint_body(source: Mapping[str, Any] | Any) -> dict[str, Any]:
    """The signed, hashed fields of a checkpoint, from a row or a mapping."""
    get = source.get if isinstance(source, Mapping) else (lambda k: getattr(source, k, None))
    body: dict[str, Any] = {"v": CHECKPOINT_VERSION}
    for name in _BODY_FIELDS:
        body[name] = get(name)
    return body


def canonical_bytes(body: Mapping[str, Any]) -> bytes:
    return json.dumps(dict(body), sort_keys=True, separators=(",", ":")).encode()


def compute_checkpoint_hash(body: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(body)).hexdigest()


def anchor_record(row_or_receipt: Mapping[str, Any] | Any) -> dict[str, Any]:
    """The immutable part of a checkpoint as written to anchors and receipts."""
    if isinstance(row_or_receipt, Mapping):
        record = checkpoint_body(row_or_receipt)
        record["checkpoint_hash"] = row_or_receipt.get("checkpoint_hash")
        record["signature"] = row_or_receipt.get("signature")
        return record
    row = row_or_receipt
    record = checkpoint_body(row)
    record["checkpoint_hash"] = row.checkpoint_hash
    record["signature"] = (
        {"alg": row.signature_alg, "key_id": row.signature_key_id, "value": row.signature}
        if row.signature
        else None
    )
    return record


def checkpoint_receipt(row: Any) -> dict[str, Any]:
    """What the API hands to the caller: the anchor record plus live status."""
    receipt = anchor_record(row)
    receipt["signed"] = receipt["signature"] is not None
    receipt["anchor_status"] = row.anchor_status
    return receipt


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def configured_sinks() -> list[str]:
    from sandcastle.config import settings

    raw = getattr(settings, "audit_anchor_sinks", "") or ""
    return [s.strip().lower() for s in raw.split(",") if s.strip()]


def failure_policy() -> str:
    """Return "mark" unless explicitly "log"; unknown values fail closed to "mark"."""
    from sandcastle.config import settings

    value = (getattr(settings, "audit_anchor_failure_policy", "mark") or "").strip().lower()
    return "log" if value == "log" else "mark"


def _default_factory() -> SessionFactory:
    from sandcastle.models.db import async_session

    return async_session


def _parse_run_uuid(run_id: str | uuid.UUID | None) -> uuid.UUID | None:
    if run_id is None or isinstance(run_id, uuid.UUID):
        return run_id
    return uuid.UUID(str(run_id))


def _scope_filter(model, run_uuid: uuid.UUID | None):
    return model.run_id == run_uuid if run_uuid is not None else model.run_id.is_(None)


# ---------------------------------------------------------------------------
# Sealing
# ---------------------------------------------------------------------------


async def seal_audit_scope(
    run_id: str | uuid.UUID | None,
    reason: str,
    *,
    session_factory: SessionFactory | None = None,
    anchor: bool = True,
) -> dict[str, Any] | None:
    """Seal the audit chain of *run_id* (None = the global/system chain).

    Writes one checkpoint (skipped when the chain is empty or unchanged since
    the scope's last checkpoint), signs it when a key is configured, and
    schedules anchoring in the background. Returns the receipt, or None when
    checkpoints are disabled or there is nothing to seal. Never raises for
    ordinary failures - sealing must not break the run that triggered it.
    """
    from sandcastle.config import settings

    if not getattr(settings, "audit_checkpoints_enabled", True):
        return None
    try:
        run_uuid = _parse_run_uuid(run_id)
    except ValueError:
        return None
    factory = session_factory or _default_factory()
    try:
        receipt, created = await _write_checkpoint(factory, run_uuid, reason)
    except Exception as exc:
        logger.error("Could not seal audit chain for %s: %s", run_id or "global", exc)
        return None
    if receipt is not None and created and anchor and configured_sinks():
        schedule_anchoring(receipt, session_factory=factory)
    return receipt


async def _write_checkpoint(
    factory: SessionFactory, run_uuid: uuid.UUID | None, reason: str
) -> tuple[dict[str, Any] | None, bool]:
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from sandcastle.engine.audit import _audit_scope, _lock_audit_scope
    from sandcastle.engine.signing import get_checkpoint_signer
    from sandcastle.models.db import AuditCheckpoint, AuditEvent, Run

    scope = _audit_scope(run_uuid)
    signer, _sign_status = get_checkpoint_signer()
    sinks = configured_sinks()

    last_error: Exception | None = None
    for _attempt in range(3):
        try:
            async with factory() as session:
                await _lock_audit_scope(session, _SEQUENCE_LOCK_SCOPE)
                hashes = (
                    (
                        await session.execute(
                            select(AuditEvent.entry_hash)
                            .where(_scope_filter(AuditEvent, run_uuid))
                            .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                if not hashes:
                    return None, False

                latest_for_scope = (
                    await session.execute(
                        select(AuditCheckpoint)
                        .where(AuditCheckpoint.scope == scope)
                        .order_by(AuditCheckpoint.seq.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if (
                    latest_for_scope is not None
                    and latest_for_scope.event_count == len(hashes)
                    and latest_for_scope.head_hash == hashes[-1]
                ):
                    return checkpoint_receipt(latest_for_scope), False

                previous = (
                    await session.execute(
                        select(AuditCheckpoint).order_by(AuditCheckpoint.seq.desc()).limit(1)
                    )
                ).scalar_one_or_none()
                tenant_id = None
                if run_uuid is not None:
                    tenant_id = (
                        await session.execute(select(Run.tenant_id).where(Run.id == run_uuid))
                    ).scalar_one_or_none()

                body = {
                    "v": CHECKPOINT_VERSION,
                    "seq": (previous.seq + 1) if previous is not None else 1,
                    "scope": scope,
                    "run_id": str(run_uuid) if run_uuid is not None else None,
                    "tenant_id": tenant_id,
                    "reason": reason[:100],
                    "event_count": len(hashes),
                    "head_hash": hashes[-1],
                    "sealed_at": datetime.now(timezone.utc).isoformat(),
                    "prev_checkpoint_hash": (
                        previous.checkpoint_hash if previous is not None else GENESIS
                    ),
                }
                row = AuditCheckpoint(
                    seq=body["seq"],
                    scope=scope,
                    run_id=body["run_id"],
                    tenant_id=tenant_id,
                    reason=body["reason"],
                    event_count=body["event_count"],
                    head_hash=body["head_hash"],
                    prev_checkpoint_hash=body["prev_checkpoint_hash"],
                    checkpoint_hash=compute_checkpoint_hash(body),
                    sealed_at=body["sealed_at"],
                    anchor_status="pending" if sinks else "none",
                )
                if signer is not None:
                    row.signature_alg = signer.alg
                    row.signature_key_id = signer.key_id
                    row.signature = signer.sign(canonical_bytes(body))
                session.add(row)
                await session.commit()
                return checkpoint_receipt(row), True
        except IntegrityError as exc:
            # Another process took the same seq first; re-read and retry.
            last_error = exc
            continue
    raise RuntimeError(f"checkpoint sequence contention: {last_error}")


async def seal_after_event(event_type: str, run_id: str | None) -> dict[str, Any] | None:
    """Seal *run_id*'s chain if *event_type* is a sealing event. Never raises."""
    if event_type not in SEAL_EVENTS or not run_id:
        return None
    try:
        return await seal_audit_scope(run_id, event_type)
    except Exception as exc:  # pragma: no cover - seal_audit_scope already guards
        logger.error("Audit seal after %s failed: %s", event_type, exc)
        return None


async def get_run_receipt(
    run_id: str, *, session_factory: SessionFactory | None = None
) -> dict[str, Any] | None:
    """The latest checkpoint receipt for a run, or None."""
    from sqlalchemy import select

    from sandcastle.engine.audit import _audit_scope
    from sandcastle.models.db import AuditCheckpoint

    try:
        scope = _audit_scope(_parse_run_uuid(run_id))
    except ValueError:
        return None
    factory = session_factory or _default_factory()
    async with factory() as session:
        row = (
            await session.execute(
                select(AuditCheckpoint)
                .where(AuditCheckpoint.scope == scope)
                .order_by(AuditCheckpoint.seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    return checkpoint_receipt(row) if row is not None else None


# ---------------------------------------------------------------------------
# Anchoring
# ---------------------------------------------------------------------------

_anchor_tasks: set[asyncio.Task] = set()

# Delays between webhook attempts (seconds); a module constant so tests can
# shorten it.
WEBHOOK_RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0)


def schedule_anchoring(
    receipt: Mapping[str, Any], *, session_factory: SessionFactory | None = None
) -> asyncio.Task | None:
    """Anchor a checkpoint in the background; the caller never waits for it."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(anchor_checkpoint(receipt, session_factory=session_factory))
    _anchor_tasks.add(task)
    task.add_done_callback(_anchor_tasks.discard)
    return task


async def drain_anchor_tasks() -> None:
    """Wait for every in-flight anchoring task (CLI exit, tests)."""
    while _anchor_tasks:
        await asyncio.gather(*list(_anchor_tasks), return_exceptions=True)


async def _file_sink(record: dict[str, Any]) -> dict[str, Any]:
    from sandcastle.config import settings

    raw = getattr(settings, "audit_anchor_file_path", "") or ""
    if not raw:
        raise AnchorError("audit_anchor_file_path is not set")
    path = Path(raw).expanduser()
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    await asyncio.to_thread(_append_line, path, line)
    return {"path": str(path)}


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def _webhook_transport(hostname: str, pinned_ip: str) -> Any:
    """The pinned transport for the anchor webhook (seam for tests)."""
    from sandcastle.engine.http_transport import build_pinned_transport

    return build_pinned_transport({hostname: pinned_ip})


async def _webhook_sink(record: dict[str, Any]) -> dict[str, Any]:
    """POST the checkpoint through the same SSRF guards as run webhooks.

    The hostname is resolved at delivery time and every address must be
    public (dispatcher._resolve_and_check_ip); the connection is pinned to the
    validated address; redirects are never followed. The body is HMAC-signed
    with ``webhook_secret`` when one is configured.
    """
    import httpx

    from sandcastle.config import settings
    from sandcastle.webhooks import dispatcher

    url = getattr(settings, "audit_anchor_webhook_url", "") or ""
    if not url:
        raise AnchorError("audit_anchor_webhook_url is not set")
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise AnchorError("audit_anchor_webhook_url must be an http(s) URL with a host")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        pinned_ip = await dispatcher._resolve_and_check_ip(parsed.hostname, port)
    except ValueError as exc:
        raise AnchorError(f"anchor webhook refused: {exc}") from exc

    body = json.dumps(
        {"event": "audit.checkpoint", "checkpoint": record}, sort_keys=True, separators=(",", ":")
    )
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Sandcastle-Audit-Anchor/1.0",
        "X-Sandcastle-Event": "audit.checkpoint",
    }
    if settings.webhook_secret:
        headers["X-Sandcastle-Signature"] = dispatcher._sign_payload(body, settings.webhook_secret)

    attempts = len(WEBHOOK_RETRY_DELAYS) + 1
    last = "no attempt made"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, connect=5.0),
        follow_redirects=False,
        transport=_webhook_transport(parsed.hostname, pinned_ip),
    ) as client:
        for attempt in range(attempts):
            try:
                response = await client.post(url, content=body, headers=headers)
            except httpx.HTTPError as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if response.status_code < 300:
                    return {"status_code": response.status_code}
                if response.status_code < 500:
                    raise AnchorError(
                        f"anchor webhook answered {response.status_code} (not retried)"
                    )
                last = f"HTTP {response.status_code}"
            if attempt < attempts - 1:
                await asyncio.sleep(WEBHOOK_RETRY_DELAYS[attempt])
    raise AnchorError(f"anchor webhook failed after {attempts} attempts: {last}")


# Implemented sinks. "rfc3161" is deliberately absent: a correct client needs
# ASN.1/CMS parsing and TSA signature + chain verification, which the current
# dependencies do not provide (cryptography has no CMS verify). Configuring it
# is reported as a failed anchor instead of a token nobody can check.
_SINKS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "file": _file_sink,
    "webhook": _webhook_sink,
}


async def anchor_checkpoint(
    receipt: Mapping[str, Any], *, session_factory: SessionFactory | None = None
) -> dict[str, Any]:
    """Send one checkpoint to every configured sink and record the outcome.

    Failures follow ``audit_anchor_failure_policy``: "mark" sets the
    checkpoint's anchor_status to "unanchored" (surfaced in run responses and
    verify output) and logs an error; "log" only logs a warning and leaves the
    status "pending" - it never claims the checkpoint is anchored.
    """
    record = anchor_record(receipt)
    results: dict[str, dict[str, Any]] = {}
    for name in configured_sinks():
        sink = _SINKS.get(name)
        try:
            if sink is None:
                raise AnchorError(f"anchor sink '{name}' is not implemented")
            detail = await sink(record)
            results[name] = {"ok": True, **(detail or {})}
        except Exception as exc:
            results[name] = {"ok": False, "error": str(exc)[:500]}

    failed = sorted(n for n, r in results.items() if not r["ok"])
    if not results:
        status = "none"
    elif not failed:
        status = "anchored"
    elif failure_policy() == "mark":
        status = "unanchored"
        logger.error(
            "Audit checkpoint seq=%s (%s) is UNANCHORED: sink(s) %s failed",
            record.get("seq"),
            record.get("scope"),
            ", ".join(failed),
        )
    else:
        status = "pending"
        logger.warning(
            "Audit checkpoint seq=%s (%s): anchor sink(s) %s failed (policy=log)",
            record.get("seq"),
            record.get("scope"),
            ", ".join(failed),
        )

    try:
        await _store_anchor_outcome(
            session_factory or _default_factory(), record["checkpoint_hash"], status, results
        )
    except Exception as exc:
        logger.error("Could not record anchor outcome for %s: %s", record.get("seq"), exc)
    return {"anchor_status": status, "anchors": results}


async def _store_anchor_outcome(
    factory: SessionFactory, checkpoint_hash: str, status: str, results: dict
) -> None:
    from sqlalchemy import select

    from sandcastle.models.db import AuditCheckpoint

    async with factory() as session:
        row = (
            await session.execute(
                select(AuditCheckpoint).where(AuditCheckpoint.checkpoint_hash == checkpoint_hash)
            )
        ).scalar_one_or_none()
        if row is None:
            return
        row.anchor_status = status
        row.anchors = results
        await session.commit()


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


@dataclass
class AuditReport:
    """Outcome of verifying a run chain or the checkpoint sequence."""

    status: str
    scope: str
    run_id: str | None = None
    chain_length: int = 0
    head_hash: str | None = None
    checkpoints: int = 0
    sealed_events: int = 0
    signature: str = "unsigned"
    anchors_checked: list[str] = field(default_factory=list)
    anchored_checkpoints: int = 0
    problems: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status != STATUS_MISMATCH

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "scope": self.scope,
            "run_id": self.run_id,
            "chain_length": self.chain_length,
            "head_hash": self.head_hash,
            "checkpoints": self.checkpoints,
            "sealed_events": self.sealed_events,
            "unsealed_events": max(self.chain_length - self.sealed_events, 0),
            "signature": self.signature,
            "anchors_checked": self.anchors_checked,
            "anchored_checkpoints": self.anchored_checkpoints,
            "problems": self.problems,
            "notes": self.notes,
        }


def load_anchor_file(path: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse a JSONL anchor file into (records, problems). Blocking IO."""
    records: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    p = Path(path).expanduser()
    try:
        text = p.read_text()
    except FileNotFoundError:
        problems.append({"kind": "anchor_missing", "detail": f"{p} does not exist"})
        return records, problems
    except OSError as exc:
        problems.append({"kind": "anchor_unreadable", "detail": f"{p}: {exc.strerror}"})
        return records, problems
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            problems.append(
                {"kind": "anchor_record_corrupt", "detail": f"{p} line {lineno}: {exc}"}
            )
            continue
        records.append(record)
    return records, problems


def _resolve_verifier(public_key: Any) -> tuple[Any, str | None]:
    """Return (verifier, reason-if-none). Accepts a signer, PEM/raw text, or None."""
    from sandcastle.engine.signing import (
        Ed25519Signer,
        SigningUnavailable,
        get_checkpoint_signer,
    )

    if isinstance(public_key, Ed25519Signer):
        return public_key, None
    if public_key:
        try:
            return Ed25519Signer.from_public_material(public_key), None
        except SigningUnavailable as exc:
            return None, str(exc)
    signer, status = get_checkpoint_signer()
    if signer is not None:
        return signer, None
    return None, status.removeprefix("unsigned: ")


class _SignatureTally:
    def __init__(self, verifier: Any, reason: str | None) -> None:
        self.verifier = verifier
        self.reason = reason
        self.signed = 0
        self.unsigned = 0
        self.verified = 0

    def check(
        self, record: Mapping[str, Any], where: dict[str, Any], count: bool = True
    ) -> dict[str, Any] | None:
        sig = record.get("signature")
        if not isinstance(sig, Mapping) or not sig.get("value"):
            self.unsigned += count
            return None
        self.signed += count
        if self.verifier is None:
            return None
        if sig.get("alg") != "ed25519":
            return {**where, "kind": "signature_invalid", "detail": f"unknown alg {sig.get('alg')}"}
        if sig.get("key_id") != self.verifier.key_id or not self.verifier.verify(
            canonical_bytes(checkpoint_body(record)), sig["value"]
        ):
            return {
                **where,
                "kind": "signature_invalid",
                "detail": "signature does not verify with the given public key",
            }
        self.verified += count
        return None

    def summary(self) -> str:
        if self.signed == 0:
            return "unsigned: checkpoints carry no signature"
        if self.verifier is None:
            return f"not checked: {self.reason or 'no public key available'}"
        if self.unsigned:
            return f"mixed: {self.verified} verified, {self.unsigned} unsigned"
        return f"verified ({self.verified})"


def _well_formed(record: Any) -> bool:
    """Minimal shape check for external (untrusted) checkpoint records."""
    if not isinstance(record, Mapping):
        return False
    seq = record.get("seq")
    return (
        isinstance(seq, int)
        and not isinstance(seq, bool)
        and isinstance(record.get("scope"), str)
        and isinstance(record.get("checkpoint_hash"), str)
    )


def _record_problems(
    record: Mapping[str, Any], entry_hashes: list[str], where: dict[str, Any]
) -> list[dict[str, Any]]:
    """Check one checkpoint (DB row or anchor) against the chain it seals."""
    problems = []
    if compute_checkpoint_hash(checkpoint_body(record)) != record.get("checkpoint_hash"):
        problems.append(
            {**where, "kind": "checkpoint_hash_mismatch", "detail": "fields do not match its hash"}
        )
    count = record.get("event_count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 1:
        problems.append({**where, "kind": "anchor_record_corrupt", "detail": "bad event_count"})
    elif count > len(entry_hashes):
        problems.append(
            {
                **where,
                "kind": "events_missing",
                "detail": f"sealed {count} events, the database holds {len(entry_hashes)}",
            }
        )
    elif count and entry_hashes[count - 1] != record.get("head_hash"):
        problems.append(
            {
                **where,
                "kind": "head_mismatch",
                "event_index": count - 1,
                "detail": "the event at the sealed position no longer has the sealed hash",
            }
        )
    return problems


async def _load_chain(session, run_uuid: uuid.UUID | None):
    from sqlalchemy import select

    from sandcastle.engine.audit import _event_to_dict, compute_audit_hash
    from sandcastle.models.db import AuditEvent

    events = (
        (
            await session.execute(
                select(AuditEvent)
                .where(_scope_filter(AuditEvent, run_uuid))
                .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
            )
        )
        .scalars()
        .all()
    )
    hashes: list[str] = []
    broken: dict[str, Any] | None = None
    expected_prev = GENESIS
    for idx, ev in enumerate(events):
        ts = ev.created_at
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        computed = compute_audit_hash(
            ev.event_type,
            str(ev.run_id) if ev.run_id else None,
            ev.actor_id,
            ts.isoformat() if ts is not None else "",
            ev.payload or {},
            ev.prev_hash,
        )
        if broken is None and (ev.prev_hash != expected_prev or computed != ev.entry_hash):
            broken = {
                "kind": "chain_broken",
                "event_index": idx,
                "event": _event_to_dict(ev),
                "detail": "event hash or link does not recompute",
            }
        hashes.append(ev.entry_hash)
        expected_prev = ev.entry_hash
    return hashes, broken


async def verify_run_audit(
    run_id: str | None,
    *,
    session_factory: SessionFactory | None = None,
    anchor_records: Iterable[Mapping[str, Any]] | None = None,
    receipts: Iterable[Mapping[str, Any]] | None = None,
    public_key: Any = None,
    anchor_sources: Iterable[str] = (),
) -> AuditReport:
    """Verify a run's chain against its checkpoints and any external anchors.

    *anchor_records* are checkpoint records from an anchor (e.g. the JSONL
    file); *receipts* are checkpoints a client kept from run responses. Both
    are filtered to this run's scope. The result is ``intact_anchored`` only
    when at least one external record for this scope matched; without one it
    is ``intact_unanchored`` and the report says what that does not cover.
    """
    from sqlalchemy import select

    from sandcastle.engine.audit import _audit_scope
    from sandcastle.models.db import AuditCheckpoint

    try:
        run_uuid = _parse_run_uuid(run_id)
    except ValueError:
        return AuditReport(
            status=STATUS_MISMATCH,
            scope="?",
            run_id=run_id,
            problems=[{"kind": "invalid_run_id", "detail": str(run_id)}],
        )
    scope = _audit_scope(run_uuid)
    report = AuditReport(status=STATUS_UNANCHORED, scope=scope, run_id=run_id)
    verifier, reason = _resolve_verifier(public_key)
    tally = _SignatureTally(verifier, reason)

    factory = session_factory or _default_factory()
    async with factory() as session:
        hashes, broken = await _load_chain(session, run_uuid)
        db_checkpoints = (
            (
                await session.execute(
                    select(AuditCheckpoint)
                    .where(AuditCheckpoint.scope == scope)
                    .order_by(AuditCheckpoint.seq.asc())
                )
            )
            .scalars()
            .all()
        )
        # Neighbours in the instance sequence: a rewritten checkpoint of this
        # run breaks the link from the next (possibly signed) checkpoint.
        neighbour_seqs = {s for r in db_checkpoints for s in (r.seq - 1, r.seq + 1)}
        neighbours = (
            {
                r.seq: r
                for r in (
                    await session.execute(
                        select(AuditCheckpoint).where(AuditCheckpoint.seq.in_(neighbour_seqs))
                    )
                )
                .scalars()
                .all()
            }
            if neighbour_seqs
            else {}
        )

    report.chain_length = len(hashes)
    report.head_hash = hashes[-1] if hashes else None
    report.checkpoints = len(db_checkpoints)
    if broken:
        report.problems.append(broken)

    db_by_seq: dict[int, dict[str, Any]] = {}
    seen_signed = False
    for row in db_checkpoints:
        record = anchor_record(row)
        db_by_seq[row.seq] = record
        where = {"source": "database", "seq": row.seq}
        report.problems.extend(_record_problems(record, hashes, where))
        sig_problem = tally.check(record, where)
        if sig_problem:
            report.problems.append(sig_problem)
        predecessor = neighbours.get(row.seq - 1)
        successor = neighbours.get(row.seq + 1)
        if record["signature"]:
            seen_signed = True
        elif verifier is not None and (
            seen_signed or (predecessor is not None and predecessor.signature)
        ):
            report.problems.append(
                {
                    **where,
                    "kind": "signature_missing",
                    "detail": "unsigned after a signed checkpoint",
                }
            )
        if row.seq > 1 and predecessor is None:
            report.problems.append(
                {
                    **where,
                    "kind": "sequence_gap",
                    "detail": f"checkpoint seq {row.seq - 1} is missing",
                }
            )
        elif predecessor is not None and row.prev_checkpoint_hash != predecessor.checkpoint_hash:
            report.problems.append(
                {
                    **where,
                    "kind": "sequence_link_broken",
                    "detail": "does not link to the previous checkpoint",
                }
            )
        if successor is not None and successor.prev_checkpoint_hash != row.checkpoint_hash:
            report.problems.append(
                {
                    **where,
                    "kind": "sequence_link_broken",
                    "detail": "the next checkpoint links to a different hash",
                }
            )
        if row.seq == 1 and row.prev_checkpoint_hash != GENESIS:
            report.problems.append(
                {
                    **where,
                    "kind": "sequence_link_broken",
                    "detail": "first checkpoint does not start at genesis",
                }
            )
        report.sealed_events = max(report.sealed_events, row.event_count)

    external = [("anchor", r) for r in (anchor_records or ())]
    external += [("receipt", r) for r in (receipts or ())]
    report.anchors_checked = list(anchor_sources) + (["receipt"] if receipts else [])
    matched = 0
    for source, rec in external:
        if not _well_formed(rec):
            report.problems.append(
                {"source": source, "kind": "anchor_record_corrupt", "detail": "malformed record"}
            )
            continue
        if rec.get("scope") != scope:
            continue
        where = {"source": source, "seq": rec.get("seq")}
        problems = _record_problems(rec, hashes, where)
        sig_problem = tally.check(rec, where, count=False)
        if sig_problem:
            problems.append(sig_problem)
        db_rec = db_by_seq.get(rec.get("seq"))
        if db_rec is None:
            problems.append(
                {
                    **where,
                    "kind": "checkpoint_missing",
                    "detail": "anchored checkpoint is not in the database",
                }
            )
        elif db_rec["checkpoint_hash"] != rec.get("checkpoint_hash"):
            problems.append(
                {
                    **where,
                    "kind": "checkpoint_mismatch",
                    "detail": "database checkpoint differs from the anchor",
                }
            )
        report.problems.extend(problems)
        if not problems:
            matched += 1
    report.anchored_checkpoints = matched
    report.signature = tally.summary()

    if report.problems:
        report.status = STATUS_MISMATCH
    elif matched:
        report.status = STATUS_ANCHORED
        anchored_max = max(
            (r.get("event_count") or 0) for _s, r in external if r.get("scope") == scope
        )
        if report.chain_length > anchored_max:
            report.notes.append(
                f"{report.chain_length - anchored_max} event(s) after the last anchored "
                "checkpoint are not covered by any anchor."
            )
    else:
        report.status = STATUS_UNANCHORED
        report.notes.append(UNANCHORED_NOTE)
        if not db_checkpoints and hashes:
            report.notes.append("This chain has never been sealed (no checkpoint).")
    if report.status != STATUS_MISMATCH and report.chain_length > report.sealed_events:
        report.notes.append(
            f"{report.chain_length - report.sealed_events} event(s) after the last "
            "checkpoint are unsealed: changes to them are not detectable."
        )
    if tally.signed == 0 and db_checkpoints:
        report.notes.append(
            "Checkpoints are unsigned: anyone with database write access can rewrite "
            "them consistently; only an external anchor detects that."
        )
    return report


async def verify_checkpoint_sequence(
    *,
    session_factory: SessionFactory | None = None,
    anchor_records: Iterable[Mapping[str, Any]] | None = None,
    public_key: Any = None,
    anchor_sources: Iterable[str] = (),
) -> AuditReport:
    """Verify the instance-level checkpoint sequence (T2: deleted runs).

    Checks that sequence numbers are contiguous from 1, that every checkpoint
    links to the previous one's hash, that each hash recomputes, signatures
    (when a public key is available), and that every anchored checkpoint is
    still present and identical - including ones newer than the database's
    latest, which is how removing the most recent checkpoints shows up.
    """
    from sqlalchemy import select

    from sandcastle.models.db import AuditCheckpoint

    verifier, reason = _resolve_verifier(public_key)
    tally = _SignatureTally(verifier, reason)
    report = AuditReport(status=STATUS_UNANCHORED, scope="sequence")

    factory = session_factory or _default_factory()
    async with factory() as session:
        rows = (
            (await session.execute(select(AuditCheckpoint).order_by(AuditCheckpoint.seq.asc())))
            .scalars()
            .all()
        )

    report.checkpoints = len(rows)
    expected_seq = 1
    expected_prev = GENESIS
    seen_signed = False
    db_by_seq: dict[int, dict[str, Any]] = {}
    for row in rows:
        record = anchor_record(row)
        db_by_seq[row.seq] = record
        where = {"source": "database", "seq": row.seq}
        if row.seq != expected_seq:
            report.problems.append(
                {
                    **where,
                    "kind": "sequence_gap",
                    "detail": f"expected seq {expected_seq}, found {row.seq}",
                }
            )
        if row.prev_checkpoint_hash != expected_prev:
            report.problems.append(
                {
                    **where,
                    "kind": "sequence_link_broken",
                    "detail": "prev_checkpoint_hash does not match",
                }
            )
        if compute_checkpoint_hash(checkpoint_body(record)) != row.checkpoint_hash:
            report.problems.append(
                {
                    **where,
                    "kind": "checkpoint_hash_mismatch",
                    "detail": "fields do not match its hash",
                }
            )
        sig_problem = tally.check(record, where)
        if sig_problem:
            report.problems.append(sig_problem)
        if record["signature"]:
            seen_signed = True
        elif seen_signed and verifier is not None:
            report.problems.append(
                {
                    **where,
                    "kind": "signature_missing",
                    "detail": "unsigned after a signed checkpoint",
                }
            )
        expected_seq = row.seq + 1
        expected_prev = row.checkpoint_hash

    report.head_hash = rows[-1].checkpoint_hash if rows else None
    records = list(anchor_records or ())
    report.anchors_checked = list(anchor_sources)
    malformed = [r for r in records if not _well_formed(r)]
    if malformed:
        report.problems.append(
            {
                "source": "anchor",
                "kind": "anchor_record_corrupt",
                "detail": f"{len(malformed)} malformed record(s)",
            }
        )
    records = [r for r in records if _well_formed(r)]
    matched = 0
    for rec in records:
        where = {"source": "anchor", "seq": rec.get("seq")}
        problems = []
        if compute_checkpoint_hash(checkpoint_body(rec)) != rec.get("checkpoint_hash"):
            problems.append(
                {**where, "kind": "anchor_record_corrupt", "detail": "hash does not recompute"}
            )
        db_rec = db_by_seq.get(rec.get("seq"))
        if db_rec is None:
            problems.append(
                {
                    **where,
                    "kind": "checkpoint_missing",
                    "detail": "anchored checkpoint is not in the database",
                }
            )
        elif db_rec["checkpoint_hash"] != rec.get("checkpoint_hash"):
            problems.append(
                {
                    **where,
                    "kind": "checkpoint_mismatch",
                    "detail": "database checkpoint differs from the anchor",
                }
            )
        report.problems.extend(problems)
        if not problems:
            matched += 1
    report.anchored_checkpoints = matched
    report.signature = tally.summary()

    if report.problems:
        report.status = STATUS_MISMATCH
    elif matched:
        report.status = STATUS_ANCHORED
        anchored_max = max((r.get("seq") or 0) for r in records)
        if rows and rows[-1].seq > anchored_max:
            report.notes.append(
                f"{rows[-1].seq - anchored_max} checkpoint(s) after seq {anchored_max} are "
                "not in the anchor; removing them would not be detected."
            )
    else:
        report.status = STATUS_UNANCHORED
        report.notes.append(UNANCHORED_NOTE)
        if rows:
            report.notes.append(
                "Without an anchor, removing the most recent checkpoint(s) leaves no gap "
                "and is not detected."
            )
    return report


def configured_anchor_file() -> str | None:
    """The JSONL anchor path when the file sink is enabled, else None."""
    from sandcastle.config import settings

    path = getattr(settings, "audit_anchor_file_path", "") or ""
    return path if path and "file" in configured_sinks() else None


async def load_configured_anchor() -> tuple[list[dict[str, Any]], list[str], list[dict], list[str]]:
    """Read the configured file anchor off the event loop.

    Returns (records, sources, problems, notes). A missing file is a note, not
    a mismatch: nothing has been anchored yet, or the file was removed - in
    both cases the result can at best be "intact_unanchored", which is true.
    A corrupt or unreadable file is a problem.
    """
    path = configured_anchor_file()
    if not path:
        return [], [], [], []
    records, problems = await asyncio.to_thread(load_anchor_file, path)
    notes = [p["detail"] for p in problems if p["kind"] == "anchor_missing"]
    problems = [p for p in problems if p["kind"] != "anchor_missing"]
    if notes:
        notes = [f"Anchor file not found: {notes[0]}"]
    return records, ["file"], problems, notes


def merge_anchor_findings(report: AuditReport, problems: list[dict], notes: list[str]) -> None:
    """Fold anchor-loading problems and notes into a report."""
    report.notes.extend(notes)
    if problems:
        report.problems.extend(problems)
        report.status = STATUS_MISMATCH
