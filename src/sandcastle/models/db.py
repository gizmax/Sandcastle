"""SQLAlchemy 2.0 async models for runs, steps, and schedules."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncAttrs, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from sandcastle.config import settings

JSONB_PG = JSON().with_variant(postgresql.JSONB, "postgresql")


class Base(AsyncAttrs, DeclarativeBase):
    """Base class for all models."""


class RunStatus(str, enum.Enum):
    """Possible statuses for a workflow run."""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    BUDGET_EXCEEDED = "budget_exceeded"
    AWAITING_APPROVAL = "awaiting_approval"


class StepStatus(str, enum.Enum):
    """Possible statuses for a step within a run."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    AWAITING_APPROVAL = "awaiting_approval"


class ApprovalStatus(str, enum.Enum):
    """Possible statuses for an approval request."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    SKIPPED = "skipped"
    TIMED_OUT = "timed_out"


class Run(Base):
    """A single workflow execution."""

    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_runs_status", "status"),
        Index("ix_runs_created_at", "created_at"),
        Index("ix_runs_tenant_id", "tenant_id"),
        Index("ix_runs_workflow_name", "workflow_name"),
        Index("ix_runs_tenant_status_created", "tenant_id", "status", "created_at"),
        Index("ix_runs_parent_run_id", "parent_run_id"),
        Index("ix_runs_api_key_id", "api_key_id"),
        Index(
            "ix_runs_tenant_idempotency_key",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        CheckConstraint("total_cost_usd >= 0", name="ck_runs_total_cost_non_negative"),
        CheckConstraint("depth >= 0", name="ck_runs_depth_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[RunStatus] = mapped_column(
        Enum(RunStatus),
        nullable=False,
        default=RunStatus.QUEUED,
        server_default=RunStatus.QUEUED.name,
    )
    input_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    output_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    total_cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    callback_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    max_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    replay_from_step: Mapped[str | None] = mapped_column(String(255), nullable=True)
    fork_changes: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    # Head of the replay/fork lineage this run belongs to - the scope a step
    # effect is claimed in (engine/effects.py). Nullable with no backfill:
    # a pre-0.45 run reads as COALESCE(effect_scope_id, id), i.e. its own scope,
    # which is exactly right.
    effect_scope_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # How many times a worker has requeued this run after finding it stranded
    # in RUNNING (queue/worker.py: _recover_stuck_runs). Durable because the
    # thing it bounds is a run that crashes the worker counting it: a poison
    # run must exhaust its attempts, not reset them with every restart.
    recovery_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Stamped every settings.run_heartbeat_seconds by the worker executing the
    # run. A RUNNING run whose heartbeat went stale has no live worker, which
    # _recover_stuck_runs can act on long before 2 x the job timeout. NULL for
    # runs started by a pre-0.49 worker: those fall back to started_at.
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sub_workflow_of_step: Mapped[str | None] = mapped_column(String(255), nullable=True)
    workflow_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    depth: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    admin_trusted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    risk_level: Mapped[str | None] = mapped_column(
        String(50), nullable=True, default="minimal", server_default="minimal"
    )
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    # Public share token: when set, the run is viewable at /api/r/{share_token} with
    # secrets and PII scrubbed. None means private (the default).
    share_token: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )

    steps: Mapped[list[RunStep]] = relationship(
        back_populates="run", cascade="all, delete-orphan", foreign_keys="RunStep.run_id"
    )
    children: Mapped[list[Run]] = relationship(
        back_populates="parent", foreign_keys="Run.parent_run_id"
    )
    parent: Mapped[Run | None] = relationship(
        back_populates="children", remote_side="Run.id", foreign_keys="Run.parent_run_id"
    )


class RunStep(Base):
    """A single step execution within a run."""

    __tablename__ = "run_steps"
    __table_args__ = (
        Index("ix_run_steps_run_id", "run_id"),
        Index("ix_run_steps_run_step_parallel", "run_id", "step_id", "parallel_index"),
        Index("ix_run_steps_run_id_status", "run_id", "status"),
        Index("ix_run_steps_model", "model"),
        Index(
            "ix_run_steps_perf",
            "step_id",
            "cost_usd",
            "duration_seconds",
            postgresql_where=text("status = 'COMPLETED'"),
        ),
        CheckConstraint("cost_usd >= 0", name="ck_run_steps_cost_non_negative"),
        CheckConstraint("duration_seconds >= 0", name="ck_run_steps_duration_non_negative"),
        CheckConstraint("attempt >= 1", name="ck_run_steps_attempt_positive"),
        CheckConstraint("tokens_saved >= 0", name="ck_run_steps_tokens_saved_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    parallel_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[StepStatus] = mapped_column(
        Enum(StepStatus),
        nullable=False,
        default=StepStatus.PENDING,
        server_default=StepStatus.PENDING.name,
    )
    input_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    # Token accounting. Recorded when the provider reports usage; NULL means the
    # provider did not report it, which is why cost stays the load-bearing metric.
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Tokens removed by context compaction before the step ran (0 = nothing to do).
    tokens_saved: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Which compaction strategy ran, when one did.
    compaction_strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # True when this step returned a memoized effect instead of executing (the
    # effect ledger or a cassette). cost_usd is 0.0 in that case, so the budget
    # stays honest; original_cost_usd carries what the first execution paid, and
    # stays NULL for a step that never replayed - distinguishable from 0.0.
    replayed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    original_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    attempt: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    sub_run_ids: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    policy_violations_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    policy_actions: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped[Run] = relationship(back_populates="steps")


class Schedule(Base):
    """A scheduled workflow execution."""

    __tablename__ = "schedules"
    __table_args__ = (
        Index("ix_schedules_enabled", "enabled"),
        Index("ix_schedules_tenant_id", "tenant_id"),
        Index("ix_schedules_workflow_name", "workflow_name"),
        Index("ix_schedules_last_run_id", "last_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    cron_expression: Mapped[str] = mapped_column(String(255), nullable=False)
    input_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    notify: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )


class ApiKey(Base):
    """API key for multi-tenant authentication."""

    __tablename__ = "api_keys"
    __table_args__ = (
        Index("ix_api_keys_key_hash", "key_hash", unique=True),
        Index("ix_api_keys_tenant_id", "tenant_id"),
        Index("ix_api_keys_is_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    key_prefix: Mapped[str] = mapped_column(
        String(8), nullable=False, default="", server_default=text("''")
    )
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    max_cost_per_run_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_from_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    allowed_cidrs: Mapped[list | None] = mapped_column(JSONB_PG, nullable=True)
    allowed_workflows: Mapped[list | None] = mapped_column(JSONB_PG, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DeadLetterItem(Base):
    """Failed step stored in the dead letter queue for retry/resolution."""

    __tablename__ = "dead_letter_queue"
    __table_args__ = (
        Index("ix_dead_letter_queue_run_id", "run_id"),
        Index("ix_dead_letter_run_id", "run_id"),
        Index(
            "ix_dead_letter_queue_unresolved",
            "resolved_at",
            postgresql_where=text("resolved_at IS NULL"),
        ),
        Index("ix_dead_letter_resolved_at", "resolved_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    parallel_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(50), nullable=True)


class ExperimentStatus(str, enum.Enum):
    """Possible statuses for an AutoPilot experiment."""

    RUNNING = "running"
    DEPLOYING = "deploying"  # Progressive rollout in progress
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class AutoPilotExperiment(Base):
    """An AutoPilot A/B experiment for a workflow step."""

    __tablename__ = "autopilot_experiments"
    __table_args__ = (
        Index("ix_autopilot_experiments_active", "workflow_name", "step_id", "status"),
        Index("ix_autopilot_experiments_workflow_step", "workflow_name", "step_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[ExperimentStatus] = mapped_column(
        Enum(ExperimentStatus),
        nullable=False,
        default=ExperimentStatus.RUNNING,
        server_default=ExperimentStatus.RUNNING.name,
    )
    optimize_for: Mapped[str] = mapped_column(
        String(50), nullable=False, default="quality", server_default="quality"
    )
    config: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    deployed_variant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rollout_stage: Mapped[str | None] = mapped_column(String(20), nullable=True, default=None)
    # Stages: None -> "canary" (10%) -> "partial" (50%) -> "full" (100%)

    samples: Mapped[list[AutoPilotSample]] = relationship(
        back_populates="experiment", cascade="all, delete-orphan"
    )


class AutoPilotSample(Base):
    """A single sample from an AutoPilot experiment run."""

    __tablename__ = "autopilot_samples"
    __table_args__ = (
        Index("ix_autopilot_perf", "experiment_id", "variant_id", "quality_score", "cost_usd"),
        Index("ix_autopilot_samples_experiment", "experiment_id"),
        Index("ix_autopilot_samples_experiment_id", "experiment_id"),
        Index("ix_autopilot_samples_run_id", "run_id"),
        Index("ix_autopilot_samples_variant", "experiment_id", "variant_id"),
        CheckConstraint("cost_usd >= 0", name="ck_autopilot_samples_cost_non_negative"),
        CheckConstraint("duration_seconds >= 0", name="ck_autopilot_samples_duration_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("autopilot_experiments.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    variant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    variant_config: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    output_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    quality_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    experiment: Mapped[AutoPilotExperiment] = relationship(back_populates="samples")


class ApprovalRequest(Base):
    """Human approval gate for a workflow step."""

    __tablename__ = "approval_requests"
    __table_args__ = (
        Index("ix_approval_requests_run_id", "run_id"),
        Index("ix_approval_requests_status", "status"),
        Index("ix_approval_requests_status_timeout", "status", "timeout_at"),
        Index(
            "ix_approval_requests_timeout",
            "timeout_at",
            postgresql_where=text("status = 'PENDING' AND timeout_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[ApprovalStatus] = mapped_column(
        Enum(ApprovalStatus),
        nullable=False,
        default=ApprovalStatus.PENDING,
        server_default=ApprovalStatus.PENDING.name,
    )
    request_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    response_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    message: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    reviewer_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewer_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    timeout_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    on_timeout: Mapped[str] = mapped_column(
        String(50), nullable=False, default="abort", server_default="abort"
    )
    allow_edit: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped[Run] = relationship(foreign_keys=[run_id])


class RoutingDecision(Base):
    """Record of an optimizer routing decision."""

    __tablename__ = "routing_decisions"
    __table_args__ = (
        Index("ix_routing_decisions_run_id", "run_id"),
        Index("ix_routing_decisions_step_id", "step_id"),
        Index("ix_routing_decisions_created_at", "created_at"),
        Index("ix_routing_decisions_created_model", "created_at", "selected_model"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_routing_confidence_range"),
        CheckConstraint("budget_pressure >= 0", name="ck_routing_budget_pressure_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    selected_model: Mapped[str] = mapped_column(String(255), nullable=False)
    selected_variant_id: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    budget_pressure: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    confidence: Mapped[float] = mapped_column(Float, default=0.1, server_default="0.1")
    alternatives: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    slo: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    run: Mapped[Run] = relationship(foreign_keys=[run_id])


class PolicyViolation(Base):
    """Record of a policy violation during workflow execution."""

    __tablename__ = "policy_violations"
    __table_args__ = (
        Index("ix_policy_violations_run_id", "run_id"),
        Index("ix_policy_violations_created_at", "created_at"),
        Index("ix_policy_violations_severity", "severity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    policy_id: Mapped[str] = mapped_column(String(255), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(50), nullable=False, default="medium", server_default="medium"
    )
    trigger_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    action_taken: Mapped[str] = mapped_column(String(50), nullable=False)
    output_modified: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    run: Mapped[Run] = relationship(foreign_keys=[run_id])


class RunCheckpoint(Base):
    """Snapshot of run context after each completed stage for replay/fork."""

    __tablename__ = "run_checkpoints"
    __table_args__ = (
        Index("ix_run_checkpoints_run_id", "run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    stage_index: Mapped[int] = mapped_column(Integer, nullable=False)
    context_snapshot: Mapped[dict] = mapped_column(JSONB_PG, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )


class StepEffect(Base):
    """Durable claim + memo for one side effect within a replay lineage.

    Written before the network call (``in_flight``) and updated after it
    (``committed`` / ``failed``), so a replayed or resumed run can tell "this
    POST already landed" from "this POST never ran" from "we do not know".
    See engine/effects.py for the protocol.

    ``effect_scope_id`` and ``run_id`` are plain strings rather than FKs to
    ``runs``: the ledger is a lineage-scoped idempotency record that must
    outlive the run row that created it, and scopes also come from contexts
    with no run row at all (local CLI runs, mesh sub-executions). ``expires_at``
    plus ``prune_expired_effects`` bound the growth instead of a cascade.
    """

    __tablename__ = "run_step_effects"
    __table_args__ = (
        UniqueConstraint("effect_key", name="uq_run_step_effects_key"),
        Index("ix_run_step_effects_scope", "effect_scope_id"),
        Index("ix_run_step_effects_run_id", "run_id"),
        Index("ix_run_step_effects_expires_at", "expires_at"),
        Index("ix_run_step_effects_lease", "status", "lease_expires_at"),
        CheckConstraint("cost_usd >= 0", name="ck_run_step_effects_cost_non_negative"),
        CheckConstraint(
            "status IN ('in_flight', 'committed', 'failed')",
            name="ck_run_step_effects_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # The unique constraint IS the distributed lock: INSERT-or-lose works
    # identically on SQLite and PostgreSQL. tenant and scope are already folded
    # into the hash, so the key alone is unique - no composite needed.
    effect_key: Mapped[str] = mapped_column(String(64), nullable=False)
    effect_scope_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    parallel_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    iteration_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    step_type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="in_flight", server_default="in_flight"
    )
    # Wrapped as {"value": ...} so a scalar output (str, list, None) round-trips
    # through a JSON column that expects an object at the top level.
    output_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    attempt: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    committed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class StepJournal(Base):
    """The recorded result of one completed step, for deterministic crash-resume.

    The effect ledger memoizes steps that spend or write; it deliberately
    leaves *live* steps (an http GET, ``code``, ``classify``...) to re-execute.
    After a crash that re-execution can answer differently, which changes the
    fingerprint of every effect downstream and lets the ledger mistake a
    committed POST for a new one. This table records what each live leaf step
    returned, keyed by the run's *resume lineage* (the run id, not the effect
    scope - so user replay and fork, which mint a new run id, never read it),
    and the resumed execution returns the recorded result instead. See
    engine/resume_journal.py and docs/design/049-resume-determinism.md.

    Plain-string ids and a TTL for the same reasons as ``run_step_effects``.
    """

    __tablename__ = "run_step_journal"
    __table_args__ = (
        UniqueConstraint("journal_key", name="uq_run_step_journal_key"),
        Index("ix_run_step_journal_run_id", "run_id"),
        Index("ix_run_step_journal_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # sha256 over (journal id, tenant, step id, parallel/iteration index,
    # fingerprint, occurrence). First writer wins on the unique constraint.
    journal_key: Mapped[str] = mapped_column(String(64), nullable=False)
    journal_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    step_type: Mapped[str] = mapped_column(String(50), nullable=False)
    parallel_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    iteration_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occurrence: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # {"output", "policy_outputs", "cost_usd", "model"} - output is PII-scrubbed
    # exactly as the run_steps row is when a privacy router applies to outputs.
    result_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class StepCache(Base):
    """Cached step results to avoid redundant sandbox executions."""

    __tablename__ = "step_cache"
    __table_args__ = (
        Index("ix_step_cache_expires_at", "expires_at"),
        CheckConstraint("cost_usd >= 0", name="ck_step_cache_cost_non_negative"),
        CheckConstraint("hit_count >= 0", name="ck_step_cache_hit_count_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    cache_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    workflow_name: Mapped[str] = mapped_column(
        String(200), default="", server_default=text("''")
    )
    step_id: Mapped[str] = mapped_column(String(200), nullable=False)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    output_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    hit_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ToolConnection(Base):
    """Named connection instance for a tool (e.g. postgresql:analytics)."""

    __tablename__ = "tool_connections"
    __table_args__ = (
        UniqueConstraint("tool_name", "connection_name", name="uq_tool_connection"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    connection_name: Mapped[str] = mapped_column(String(100), nullable=False)
    credentials: Mapped[dict] = mapped_column(
        JSONB_PG, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class EvalRunStatus(str, enum.Enum):
    """Possible statuses for an eval run."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class EvalRun(Base):
    """A single evaluation suite execution."""

    __tablename__ = "eval_runs"
    __table_args__ = (
        Index("ix_eval_runs_status", "status"),
        Index("ix_eval_runs_created_at", "created_at"),
        Index("ix_eval_runs_workflow_name", "workflow_name"),
        Index("ix_eval_runs_tenant_id", "tenant_id"),
        CheckConstraint("total_cost_usd >= 0", name="ck_eval_runs_total_cost_non_negative"),
        CheckConstraint("total_duration_seconds >= 0", name="ck_eval_runs_duration_non_negative"),
        CheckConstraint("pass_rate >= 0 AND pass_rate <= 1", name="ck_eval_runs_pass_rate_range"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    suite_name: Mapped[str] = mapped_column(String(255), nullable=False)
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[EvalRunStatus] = mapped_column(
        Enum(EvalRunStatus),
        nullable=False,
        default=EvalRunStatus.RUNNING,
        server_default=EvalRunStatus.RUNNING.name,
    )
    total_cases: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    passed_cases: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failed_cases: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pass_rate: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    total_cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    total_duration_seconds: Mapped[float] = mapped_column(
        Float, default=0.0, server_default="0.0"
    )
    suite_yaml: Mapped[str | None] = mapped_column(Text, nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    case_results: Mapped[list[EvalCaseResult]] = relationship(
        back_populates="eval_run", cascade="all, delete-orphan"
    )


class EvalCaseResult(Base):
    """Result of a single eval case within a run."""

    __tablename__ = "eval_case_results"
    __table_args__ = (
        Index("ix_eval_case_results_eval_run_id", "eval_run_id"),
        Index("ix_eval_case_results_run_id", "run_id"),
        CheckConstraint("cost_usd >= 0", name="ck_eval_case_cost_non_negative"),
        CheckConstraint("duration_seconds >= 0", name="ck_eval_case_duration_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    eval_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("eval_runs.id", ondelete="CASCADE"), nullable=False
    )
    case_name: Mapped[str] = mapped_column(String(255), nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    duration_seconds: Mapped[float] = mapped_column(Float, default=0.0, server_default="0.0")
    assertions: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    output_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    eval_run: Mapped[EvalRun] = relationship(back_populates="case_results")


class GoldenDataset(Base):
    """Curated test dataset that gates workflow promotion.

    A dataset is a named, versioned collection of input/expected-output cases
    bound to a workflow. When a workflow promotion runs in strict mode, the
    active dataset for that workflow is replayed and the aggregate score must
    clear a threshold before the new version is published.
    """

    __tablename__ = "golden_datasets"
    __table_args__ = (
        Index("ix_golden_datasets_tenant_workflow", "tenant_id", "workflow_name"),
        Index("ix_golden_datasets_workflow_name", "workflow_name"),
        Index("ix_golden_datasets_is_active", "is_active"),
        UniqueConstraint(
            "tenant_id", "workflow_name", "name", "version",
            name="uq_golden_datasets_tenant_workflow_name_version",
        ),
        CheckConstraint("version >= 1", name="ck_golden_datasets_version_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    cases: Mapped[list[GoldenCase]] = relationship(
        back_populates="dataset", cascade="all, delete-orphan"
    )


class GoldenCase(Base):
    """A single golden input/expected pair belonging to a GoldenDataset."""

    __tablename__ = "golden_cases"
    __table_args__ = (
        Index("ix_golden_cases_dataset_id", "dataset_id"),
        CheckConstraint(
            "expected_score_min >= 0 AND expected_score_min <= 1",
            name="ck_golden_cases_expected_score_range",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("golden_datasets.id", ondelete="CASCADE"), nullable=False
    )
    case_label: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", server_default=text("''")
    )
    input_data: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    expected_output: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    expected_score_min: Mapped[float] = mapped_column(Float, default=0.7, server_default="0.7")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    dataset: Mapped[GoldenDataset] = relationship(back_populates="cases")


class Setting(Base):
    """Key-value configuration stored in the database."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class WorkflowVersionStatus(str, enum.Enum):
    """Possible statuses for a workflow version in the registry."""

    DRAFT = "draft"
    STAGING = "staging"
    PRODUCTION = "production"
    ARCHIVED = "archived"


class WorkflowVersion(Base):
    """A versioned workflow definition stored in the registry."""

    __tablename__ = "workflow_versions"
    __table_args__ = (
        UniqueConstraint("workflow_name", "version", name="uq_workflow_name_version"),
        Index("ix_workflow_versions_name_status", "workflow_name", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[WorkflowVersionStatus] = mapped_column(
        Enum(WorkflowVersionStatus),
        nullable=False,
        default=WorkflowVersionStatus.DRAFT,
        server_default=WorkflowVersionStatus.DRAFT.name,
    )
    yaml_content: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    steps_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    promoted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class AuditEvent(Base):
    """Audit log entry in a SHA-256 hash chain (what it proves: engine/audit.py)."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_run_id", "run_id"),
        Index("ix_audit_events_actor_id", "actor_id"),
        Index("ix_audit_events_event_type", "event_type"),
        Index("ix_audit_events_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4
    )
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_key_prefix: Mapped[str | None] = mapped_column(String(8), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    payload: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    prev_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    run: Mapped[Run | None] = relationship(foreign_keys=[run_id])


class AuditCheckpoint(Base):
    """A seal over an audit chain at a point in time (design 049).

    Every checkpoint links to the previous one through ``prev_checkpoint_hash``
    in a single instance-level sequence (``seq``), so removing a run's
    checkpoint - or the run itself - leaves a gap in the sequence. ``run_id``
    is deliberately a plain string without a foreign key: deleting a run must
    not cascade into, or null out, the evidence that it existed.
    ``sealed_at`` is stored as the exact ISO string that was hashed.
    """

    __tablename__ = "audit_checkpoints"
    __table_args__ = (
        Index("ix_audit_checkpoints_run_id", "run_id"),
        Index("ix_audit_checkpoints_scope", "scope"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    scope: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str] = mapped_column(String(100), nullable=False)
    event_count: Mapped[int] = mapped_column(Integer, nullable=False)
    head_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prev_checkpoint_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    checkpoint_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    sealed_at: Mapped[str] = mapped_column(String(40), nullable=False)
    signature_alg: Mapped[str | None] = mapped_column(String(32), nullable=True)
    signature_key_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "none" (no sink configured), "pending", "anchored", "unanchored"
    anchor_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="none", server_default="none"
    )
    anchors: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)


class HubSubmission(Base):
    """Community-submitted workflow template pending review."""

    __tablename__ = "hub_submissions"
    __table_args__ = (
        Index("ix_hub_submissions_status", "status"),
        Index("ix_hub_submissions_category", "category"),
        Index("ix_hub_submissions_author", "author"),
        Index("ix_hub_submissions_created_at", "created_at"),
        CheckConstraint("downloads >= 0", name="ck_hub_submissions_downloads_non_negative"),
        CheckConstraint(
            "rating IS NULL OR (rating >= 1.0 AND rating <= 5.0)",
            name="ck_hub_submissions_rating_range",
        ),
        CheckConstraint("step_count >= 0", name="ck_hub_submissions_step_count_non_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(500), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    yaml_content: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(
        String(100), nullable=False, default="general_ai", server_default="general_ai"
    )
    tags: Mapped[list] = mapped_column(
        JSONB_PG, nullable=False, default=list, server_default=text("'[]'")
    )
    author: Mapped[str] = mapped_column(String(255), nullable=False)
    # pending | approved | rejected
    status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="pending", server_default="pending"
    )
    models_used: Mapped[list] = mapped_column(
        JSONB_PG, nullable=False, default=list, server_default=text("'[]'")
    )
    tools_used: Mapped[list] = mapped_column(
        JSONB_PG, nullable=False, default=list, server_default=text("'[]'")
    )
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    downloads: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Running average rating (1-5); null until first rating is submitted
    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Number of ratings received (used for running average computation)
    rating_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )


class WorkflowEvolution(Base):
    """A workflow evolution experiment - iteratively improves a workflow via mutations."""

    __tablename__ = "workflow_evolutions"
    __table_args__ = (
        Index("ix_workflow_evolutions_workflow_name", "workflow_name"),
        Index("ix_workflow_evolutions_status", "status"),
        Index("ix_workflow_evolutions_tenant_id", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="running", server_default="running")
    # queued, running, completed, accepted, failed, cancelled
    strategy: Mapped[str] = mapped_column(
        String(50), default="autoresearch", server_default="autoresearch"
    )
    # autoresearch, manual
    optimize_for: Mapped[str] = mapped_column(String(50), default="quality", server_default="quality")
    # quality, cost, latency, balanced

    # Baseline metrics
    baseline_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    baseline_cost: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Best achieved
    best_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    best_variant_yaml: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Config
    eval_suite_yaml: Mapped[str | None] = mapped_column(Text, nullable=True)
    max_iterations: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    budget_limit_usd: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Progress
    current_iteration: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total_keeps: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    total_discards: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )
    # When the worker actually picked the job up, as opposed to when it was
    # queued. The stuck-job reaper needs this: keyed on created_at it failed
    # evolutions that were merely waiting in the queue, or running on another
    # worker, on every startup.
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tenant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    iterations: Mapped[list[EvolutionIteration]] = relationship(
        back_populates="evolution", cascade="all, delete-orphan"
    )


class EvolutionIteration(Base):
    """A single mutation iteration within a workflow evolution experiment."""

    __tablename__ = "evolution_iterations"
    __table_args__ = (
        Index("ix_evolution_iterations_evolution_id", "evolution_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    evolution_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("workflow_evolutions.id", ondelete="CASCADE"), nullable=False
    )
    iteration_number: Mapped[int] = mapped_column(Integer, nullable=False)

    # What was changed
    mutation_type: Mapped[str] = mapped_column(String(50), nullable=False)
    # prompt, model, tools, step_order, simplify
    mutation_description: Mapped[str] = mapped_column(String(500), nullable=False)
    mutation_diff: Mapped[dict | None] = mapped_column(JSONB_PG, nullable=True)
    # [{step_id, field, from, to}]

    # Results
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    eval_pass_rate: Mapped[float | None] = mapped_column(Float, nullable=True)

    status: Mapped[str] = mapped_column(String(50), default="pending", server_default="pending")
    # pending, keep, discard, crash
    variant_yaml: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    evolution: Mapped[WorkflowEvolution] = relationship(back_populates="iterations")


class HealAttempt(Base):
    """A self-healing attempt for a dead-letter failure.

    Records the LLM diagnosis, the proposed patched workflow version, and the
    lifecycle of the patch: proposed -> applied/auto_applied -> succeeded/regressed
    (or rejected when the patch did not parse).
    """

    __tablename__ = "heal_attempts"
    __table_args__ = (
        Index("ix_heal_attempts_dead_letter_id", "dead_letter_id"),
        Index("ix_heal_attempts_workflow_name", "workflow_name"),
        Index("ix_heal_attempts_status", "status"),
        Index("ix_heal_attempts_approval_id", "approval_id"),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name="ck_heal_attempts_confidence_range"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    dead_letter_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("dead_letter_queue.id", ondelete="CASCADE"), nullable=False
    )
    workflow_name: Mapped[str] = mapped_column(String(255), nullable=False)
    step_id: Mapped[str] = mapped_column(String(255), nullable=False)
    diagnosis: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=text("''")
    )
    confidence: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    diff: Mapped[str | None] = mapped_column(Text, nullable=True)
    from_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    to_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(50), nullable=False, default="proposed", server_default="proposed"
    )
    # proposed, applied, auto_applied, rejected, failed, succeeded, regressed
    approval_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("approval_requests.id", ondelete="SET NULL"), nullable=True
    )
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )

    dead_letter_item: Mapped[DeadLetterItem] = relationship(foreign_keys=[dead_letter_id])


class MeshNode(Base):
    """A registered Sandcastle Mesh node (remote machine that executes routed steps).

    Nodes self-register via ``POST /api/mesh/register`` and stay alive by
    heartbeating every ``mesh_heartbeat_seconds``. A node is considered dead
    after 3 missed heartbeats (computed at read time, not stored).
    """

    __tablename__ = "mesh_nodes"
    __table_args__ = (
        Index("ix_mesh_nodes_name", "name"),
        UniqueConstraint("base_url", name="uq_mesh_nodes_base_url"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    base_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # Capability manifest, e.g. ["gpu", "spark", "browser", "docker", "code"]
    capabilities: Mapped[list | None] = mapped_column(JSONB_PG, nullable=True)
    last_heartbeat: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # "alive" | "dead" - persisted snapshot; liveness is recomputed from
    # last_heartbeat on every read so a stale snapshot never lies.
    status: Mapped[str] = mapped_column(String(50), default="alive", server_default="alive")
    registered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), server_default=func.now()
    )


# Database engine and session factory

def _build_engine_url() -> str:
    """Build the database URL, defaulting to SQLite in local mode."""
    if settings.database_url:
        return settings.database_url
    # Local mode: SQLite in data_dir
    data_path = Path(settings.data_dir).resolve()
    data_path.mkdir(parents=True, exist_ok=True)
    # Restrict data directory permissions to owner-only (contains DB with secrets)
    try:
        data_path.chmod(0o700)
    except OSError:
        pass  # chmod may fail on some filesystems
    return f"sqlite+aiosqlite:///{data_path}/sandcastle.db"


def _is_in_memory_sqlite(url: str) -> bool:
    """Detect SQLite URLs that resolve to an in-memory database.

    Three shapes count as in-memory:
    - ``sqlite+aiosqlite://``      (no path - used by the test suite via
      DATABASE_URL env var)
    - ``sqlite+aiosqlite:///:memory:``
    - ``sqlite:///:memory:``
    """
    if not url.startswith("sqlite"):
        return False
    if ":memory:" in url:
        return True
    # "sqlite+aiosqlite://" with nothing after the scheme separator
    return url.rstrip("/").endswith(":")


def _build_engine_kwargs(url: str | None = None) -> dict:
    """Build engine kwargs based on database type."""
    if url is None:
        url = _build_engine_url()
    kwargs: dict = {"echo": False}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        if _is_in_memory_sqlite(url):
            # In-memory SQLite needs StaticPool: every session must share
            # the same connection, otherwise each new aiosqlite connection
            # sees an empty in-memory database. Without this, the test
            # suite hits "no such table" / "data not visible" race
            # conditions that masquerade as test pollution.
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
            # The one connection is shared by every session, so it must not
            # be reset when a session hands it back: SQLAlchemy 2.1 resets
            # (rolls back) StaticPool connections on return, which would
            # silently discard the uncommitted work of concurrent sessions.
            kwargs["pool_reset_on_return"] = None
    else:
        # PostgreSQL pool tuning for production multi-tenant workloads
        kwargs["pool_size"] = 20
        kwargs["max_overflow"] = 10
        kwargs["pool_pre_ping"] = True
        kwargs["pool_recycle"] = 3600
    return kwargs


def _sqlite_wal_mode(dbapi_conn, _connection_record):
    """Enable WAL mode for SQLite to allow concurrent reads during writes."""
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


_engine_url = _build_engine_url()
engine = create_async_engine(_engine_url, **_build_engine_kwargs(_engine_url))

# Enable WAL mode for SQLite connections
if _engine_url.startswith("sqlite"):
    from sqlalchemy import event

    event.listen(engine.sync_engine, "connect", _sqlite_wal_mode)
async_session = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    """Create all tables and add missing columns for SQLite local mode.

    ``create_all`` only creates new tables - it never alters existing ones.
    For SQLite (local mode) we inspect each table and add any columns that
    the ORM model defines but the on-disk schema is missing.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # Auto-add missing columns for SQLite (no Alembic in local mode)
        if _engine_url.startswith("sqlite"):
            await conn.run_sync(_add_missing_columns)


def _add_missing_columns(connection, **_kw) -> None:
    """Inspect SQLite tables and ALTER TABLE ADD COLUMN for any gaps.

    Includes DEFAULT clause for columns that have server_default or a
    Python-side default so that existing rows get a sensible value
    instead of NULL (which would violate NOT NULL constraints).
    """
    import logging

    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy import text

    log = logging.getLogger(__name__)
    inspector = sa_inspect(connection)

    for table in Base.metadata.sorted_tables:
        if table.name not in inspector.get_table_names():
            continue
        existing = {col["name"] for col in inspector.get_columns(table.name)}
        for col in table.columns:
            if col.name not in existing:
                col_type = col.type.compile(dialect=connection.dialect)
                # Build DEFAULT clause for migration safety.
                # server_default takes priority; fall back to Python default
                # for simple scalar values (int, float, bool, str).
                default_clause = ""
                if col.server_default is not None:
                    default_arg = col.server_default.arg
                    if isinstance(default_arg, str):
                        if isinstance(col.type, (String, Text, Enum, JSON)):
                            safe = default_arg.replace("'", "''")
                            default_clause = f" DEFAULT '{safe}'"
                        else:
                            default_clause = f" DEFAULT {default_arg}"
                    else:
                        default_clause = (
                            " DEFAULT "
                            f"{default_arg.compile(dialect=connection.dialect)}"
                        )
                elif col.default is not None and col.default.is_scalar:
                    val = col.default.arg
                    if isinstance(val, bool):
                        default_clause = f" DEFAULT {1 if val else 0}"
                    elif isinstance(val, (int, float)):
                        default_clause = f" DEFAULT {val}"
                    elif isinstance(val, str):
                        # Escape single quotes for SQL safety
                        safe = val.replace("'", "''")
                        default_clause = f" DEFAULT '{safe}'"
                stmt = (
                    f'ALTER TABLE "{table.name}" ADD COLUMN '
                    f'"{col.name}" {col_type}{default_clause}'
                )
                log.info("Auto-migrating: %s", stmt)
                connection.execute(text(stmt))


async def get_session():
    """Dependency for FastAPI - yields an async session."""
    async with async_session() as session:
        yield session
