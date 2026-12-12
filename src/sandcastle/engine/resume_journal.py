"""Resume journal: a crash-resumed run sees what it saw before the crash.

0.46 made crash-resume a replay from the first step, with the effect ledger
suppressing every effect that had already committed. That is exact only while
the replay recomputes the same inputs. The ledger keys an effect on the
*resolved* request (``step_effect_fingerprint``), and a ``live`` step - an http
GET, a ``code`` step reading the clock, a ``classify`` asking a model - can
answer differently the second time. Then the POST after it resolves a
different body, gets a different key, and the ledger sees a new effect: the
order is placed twice. docs/design/049-resume-determinism.md has the repro.

The fix is to make the replay deterministic rather than to loosen the key.
Every live *leaf* step that completes writes its result here; a resumed
execution of the same run returns the recorded result through the ordinary
completion path (a real ``StepResult``, so a ``run_steps`` row and working
``{steps.X.*}`` references), and from there every downstream fingerprint is
identical and the ledger recognises its committed effects again. A step that
was in flight when the worker died has no record and runs again.

Keying - and why it is not the effect scope:

* **journal id** = the run id for a top-level run. User replay and fork mint a
  new run id inside the parent's effect scope, so they never read the parent's
  journal: a replayed GET is still fresh, as it always was. A child workflow
  (``sub_workflow``/``delegate``) gets a fresh run id on every launch, so its
  journal id is derived from the parent's journal id plus the child's derived
  effect scope plus a launch counter (``register_child``/``open_session``).
* **step id, parallel index, iteration index** - same reason as the ledger key:
  fan-out items and loop iterations of one step are distinct executions.
* **fingerprint** - the step's resolved inputs. If they differ on resume the
  step genuinely has different work to do and runs live.
* **occurrence** - the n-th execution of that exact (step, indices,
  fingerprint) within one execution of the run. An ``accept`` re-work round
  or a polling loop can run the same step on the same inputs several times;
  the counter maps the n-th execution after the crash to the n-th before it.

Reads happen only in an execution of a run that has been recovered at least
once (``recovery_attempts > 0``); a run that never crashed only writes.

Kill switches: off whenever ``EFFECT_LEDGER_ENABLED=0``,
``CRASH_RESUME_ENABLED=0`` or ``RESUME_JOURNAL_ENABLED=0``. An unreadable
journal during a resume follows the ledger's rule: fail the step where the
ledger is required (servers), warn and run live where it is not (``--local``).
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

# Never journaled. approval/accept: they pause or re-run other steps rather
# than just producing output, so a recorded return would swallow the act.
# condition: pure over its inputs, which the journal already makes identical.
# Composites (loop/sub_workflow/delegate) re-execute and their children replay
# individually, which keeps per-child records and per-child ledger claims.
_NEVER_JOURNALED = frozenset(
    {"approval", "accept", "condition", "loop", "sub_workflow", "delegate"}
)

# Exempt from the effect guard but journaled as a unit: their result is
# nondeterministic (a model verdict, a timing-dependent race winner) and they
# do not mutate the parent context beyond their output - except classify,
# whose branch selection the executor re-applies from the recorded category.
_JOURNALED_EXEMPT = frozenset({"classify", "gate", "race"})

# Extra configs folded into the journal fingerprint: the effect fingerprint
# leaves them out because those types are never ledger-guarded.
_EXTRA_CONFIG_ATTRS = ("classify_config", "gate_config", "race_config")

# Bound on the child-launch registry; entries are consumed on use, so this is
# only a guard against a leak if a launch dies between registering and running.
_CHILD_REGISTRY_MAX = 10_000


def journal_enabled(settings: Any) -> bool:
    """The journal is part of crash-resume and rides on the ledger's switches."""
    return bool(
        getattr(settings, "resume_journal_enabled", True)
        and settings.effect_ledger_enabled
        and settings.crash_resume_enabled
    )


def journaled_step(step: Any, *, is_hybrid: bool) -> bool:
    """Whether a step's completed result is recorded for resume.

    Everything the ledger does not already memoize, minus the steps listed in
    ``_NEVER_JOURNALED``. ``standard`` prompt steps are not hybrid, so the
    ledger never sees them; they are journaled.
    """
    from sandcastle.engine.effects import GUARD_EXEMPT_STEP_TYPES, effect_mode_for

    step_type = getattr(step, "type", "")
    if step_type in _NEVER_JOURNALED:
        return False
    if not is_hybrid:
        return True
    if step_type in GUARD_EXEMPT_STEP_TYPES:
        return step_type in _JOURNALED_EXEMPT
    return effect_mode_for(step) == "live"


def journal_fingerprint(step: Any, context: Any) -> str:
    """The effect fingerprint plus the configs only journaled types carry."""
    import dataclasses

    from sandcastle.engine.effects import _digest, _resolve_deep, step_effect_fingerprint

    extra: dict[str, Any] = {}
    for attr in _EXTRA_CONFIG_ATTRS:
        cfg = getattr(step, attr, None)
        if cfg is None:
            continue
        raw = dataclasses.asdict(cfg) if dataclasses.is_dataclass(cfg) else cfg
        extra[attr] = _resolve_deep(raw, context)
    return _digest({"fp": step_effect_fingerprint(step, context), "extra": extra})


def journal_key(
    *,
    journal_id: str,
    tenant_id: str | None,
    step_id: str,
    fingerprint: str,
    parallel_index: int | None,
    iteration_index: int | None,
    occurrence: int,
) -> str:
    from sandcastle.engine.effects import _digest

    return _digest(
        {
            "v": "sandcastle/resume-journal/v1",
            "journal": journal_id,
            "tenant": tenant_id if tenant_id else "_none_",
            "step": step_id,
            "pidx": parallel_index,
            "iidx": iteration_index,
            "fp": fingerprint,
            "occ": occurrence,
        }
    )


@dataclass
class JournalSession:
    """Per-execution journal state, shared by every context of one run.

    Carried on ``RunContext._resume_journal`` and copied by reference into
    fan-out, loop and race child contexts so the occurrence counters are
    shared across them.
    """

    journal_id: str
    run_id: str
    reads: bool
    counters: dict[str, int] = field(default_factory=dict)

    def next_occurrence(self, base: str) -> int:
        n = self.counters.get(base, 0)
        self.counters[base] = n + 1
        return n


# child effect scope -> list of (parent journal id, reads, launch number),
# filled by register_child() just before a child workflow is launched and
# consumed by open_session() when that child starts.
_CHILD_LAUNCHES: dict[str, list[tuple[str, bool, int]]] = {}


def register_child(parent: JournalSession | None, child_scope: str | None) -> None:
    """Note that *parent* is about to launch a child workflow in *child_scope*."""
    if parent is None or not child_scope:
        return
    if len(_CHILD_LAUNCHES) > _CHILD_REGISTRY_MAX:
        _CHILD_LAUNCHES.clear()
    launch = parent.next_occurrence(f"child:{child_scope}")
    _CHILD_LAUNCHES.setdefault(child_scope, []).append((parent.journal_id, parent.reads, launch))


def open_session(run_id: str, effect_scope_id: str | None, reads: bool | None) -> JournalSession:
    """Journal state for one execution of *run_id*.

    ``reads`` is passed explicitly by the worker for a top-level run. A child
    workflow passes nothing; if its scope was registered by a parent launch,
    it inherits the parent's lineage, otherwise it is a fresh lineage of its
    own (child scopes disabled, or a caller outside the worker).
    """
    if reads is None and effect_scope_id:
        pending = _CHILD_LAUNCHES.get(effect_scope_id)
        if pending:
            # Newest first: registration happens immediately before the launch,
            # and an entry left by a launch that never started (depth limit)
            # must not be picked up by a later one.
            parent_id, parent_reads, launch = pending.pop()
            if not pending:
                _CHILD_LAUNCHES.pop(effect_scope_id, None)
            from sandcastle.engine.effects import _canonical

            raw = bytearray(
                hashlib.sha256(
                    _canonical(
                        {
                            "v": "sandcastle/resume-journal-child/v1",
                            "parent": parent_id,
                            "scope": effect_scope_id,
                            "launch": launch,
                        }
                    ).encode()
                ).digest()[:16]
            )
            raw[6] = (raw[6] & 0x0F) | 0x80
            raw[8] = (raw[8] & 0x3F) | 0x80
            return JournalSession(
                journal_id=str(uuid.UUID(bytes=bytes(raw))),
                run_id=run_id,
                reads=parent_reads,
            )
    return JournalSession(journal_id=run_id, run_id=run_id, reads=bool(reads))


class JournalUnavailable(Exception):
    """The journal table could not be read (infrastructure, not state)."""


def _ttl_days(settings: Any) -> int:
    try:
        return int(getattr(settings, "effect_ledger_ttl_days", 30))
    except (TypeError, ValueError):
        return 30


class ResumeJournal:
    """Read/write access to ``run_step_journal``."""

    async def lookup(self, key: str) -> dict | None:
        """The recorded result for *key*, or None. Raises JournalUnavailable."""
        try:
            return await self._select(key)
        except Exception as exc:
            raise JournalUnavailable(str(exc)) from exc

    async def _select(self, key: str) -> dict | None:
        from sqlalchemy import select as sa_select

        from sandcastle.models.db import StepJournal, async_session

        async with async_session() as session:
            row = await session.scalar(
                sa_select(StepJournal.result_data).where(StepJournal.journal_key == key)
            )
        return row if isinstance(row, dict) else None

    async def record(
        self,
        *,
        key: str,
        session: JournalSession,
        tenant_id: str | None,
        step_id: str,
        step_type: str,
        parallel_index: int | None,
        iteration_index: int | None,
        occurrence: int,
        result_data: dict,
    ) -> None:
        """INSERT the record; the first writer wins, a failure only logs.

        A record that cannot be written costs determinism on a later resume
        (the step runs live again, the 0.48 behaviour), never the run itself.
        """
        from sqlalchemy.exc import IntegrityError

        from sandcastle.config import settings
        from sandcastle.engine.json_utils import json_safe
        from sandcastle.models.db import StepJournal, async_session

        now = datetime.now(timezone.utc)
        try:
            async with async_session() as db:
                db.add(
                    StepJournal(
                        id=uuid.uuid4(),
                        journal_key=key,
                        journal_id=session.journal_id[:64],
                        run_id=session.run_id[:64],
                        tenant_id=tenant_id,
                        step_id=step_id[:255],
                        step_type=(step_type or "")[:50],
                        parallel_index=parallel_index,
                        iteration_index=iteration_index,
                        occurrence=occurrence,
                        result_data=json_safe(result_data),
                        created_at=now,
                        expires_at=now + timedelta(days=_ttl_days(settings)),
                    )
                )
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
        except Exception as exc:  # noqa: BLE001 - see docstring
            logger.warning(
                "Resume journal write failed for step '%s' (a crash-resume would "
                "re-execute it live): %s",
                step_id,
                exc,
            )


async def prune_expired_journal(limit: int = 5000) -> int:
    """Delete journal rows past their TTL. Returns the number removed."""
    try:
        from sqlalchemy import delete as sa_delete
        from sqlalchemy import select as sa_select

        from sandcastle.models.db import StepJournal, async_session

        now = datetime.now(timezone.utc)
        async with async_session() as session:
            stale = await session.scalars(
                sa_select(StepJournal.id)
                .where(StepJournal.expires_at.is_not(None), StepJournal.expires_at < now)
                .limit(limit)
            )
            ids = list(stale)
            if not ids:
                return 0
            await session.execute(sa_delete(StepJournal).where(StepJournal.id.in_(ids)))
            await session.commit()
            logger.info("Pruned %d expired resume journal row(s)", len(ids))
            return len(ids)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Resume journal prune skipped: %s", exc)
        return 0
