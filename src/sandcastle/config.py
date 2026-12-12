"""Application configuration loaded from environment variables."""

import logging
import os
from pathlib import Path

from pydantic import AliasChoices, Field, computed_field, field_validator
from pydantic_settings import BaseSettings

from sandcastle.engine.spark import get_spark_info

_logger = logging.getLogger(__name__)

_VALID_SANDBOX_BACKENDS = frozenset({"e2b", "docker", "local", "cloudflare"})
_VALID_STORAGE_BACKENDS = frozenset({"local", "s3"})
_VALID_MEMORY_BACKENDS = frozenset({"local", "cloud", "filesystem"})
_VALID_LOG_LEVELS = frozenset({"debug", "info", "warning", "error", "critical"})
_VALID_UPDATE_CHANNELS = frozenset({"stable", "beta", "pin"})
_VALID_OPENAI_API_MODES = frozenset({"auto", "responses", "chat"})
# Mirrors engine/docparse.py OCR_BACKENDS / PADDLEOCR_VL_SERVER_BACKENDS (config must not
# import the engine package at import time).
_VALID_OCR_BACKENDS = frozenset({"paddleocr-vl", "chandra", "glm-ocr", "none"})
_VALID_OCR_SERVER_BACKENDS = frozenset(
    {"vllm-server", "sglang-server", "fastdeploy-server", "mlx-vlm-server", "llama-cpp-server"}
)

_DEFAULT_DATA_DIR = str(Path.home() / ".sandcastle" / "data")
_DEFAULT_WORKFLOWS_DIR = str(Path.home() / ".sandcastle" / "workflows")


class Settings(BaseSettings):
    """Sandcastle configuration."""

    # Runtime connection
    anthropic_api_key: str = ""
    e2b_api_key: str = ""

    # Multi-model provider keys (optional)
    minimax_api_key: str = ""
    mistral_api_key: str = ""
    openai_api_key: str = ""
    openrouter_api_key: str = ""

    # oMLX server URL (OpenAI-compatible local inference on Apple Silicon)
    omlx_base_url: str = "http://localhost:8080"

    # Ollama server URL (for GLM-OCR and other local models)
    ollama_host: str = "http://localhost:11434"

    # OCR for scanned PDFs (parse steps, engine/docparse.py). OCR_BACKEND is the
    # engine `ocr_engine: auto` falls back to when a PDF has no text layer:
    # "paddleocr-vl" (PaddleOCR-VL-1.8, Apache-2.0, default), "chandra" (optional,
    # restrictive weights licence), "glm-ocr" (via Ollama) or "none".
    ocr_backend: str = "paddleocr-vl"
    # Directory holding pre-downloaded model folders (PP-DocLayoutV4/ and
    # PaddleOCR-VL-1.8/, as in ~/.paddlex/official_models). Set it for air-gapped
    # installs; empty = PaddleX's cache, downloading from Hugging Face on first use.
    ocr_model_dir: str = ""
    # PaddlePaddle device for local OCR, e.g. "cpu" or "gpu:0". Empty = PaddleX default.
    ocr_device: str = ""
    # OpenAI-compatible server that serves the OCR recognizer (e.g. vLLM on a GPU
    # box, "http://gpu-box:8118/v1"). Empty = run the model in-process.
    ocr_server_url: str = ""
    # PaddleOCR client flavour for that server: vllm-server | sglang-server |
    # fastdeploy-server | mlx-vlm-server | llama-cpp-server.
    ocr_server_backend: str = "vllm-server"
    # Served model name on that server. Empty = the engine's documented default
    # ("PaddleOCR-VL-1.8-0.9B" for paddleocr-vl, "chandra" for chandra).
    ocr_server_model: str = ""
    ocr_server_api_key: str = ""

    # NVIDIA NIM server URL (OpenAI-compatible inference microservice, e.g. on a
    # DGX Spark / NVIDIA GPU). nim_api_key is optional (local NIMs need none;
    # NGC-hosted NIMs do). Used by the nim/* provider in engine/providers.py.
    nim_base_url: str = "http://localhost:8000"
    nim_api_key: str = ""

    # Wire API of the OpenAI runner (runner-openai.mjs). "auto" uses the
    # Responses API for OpenAI's own host (api.openai.com) and Chat Completions
    # for every OpenAI-compatible endpoint; "responses" / "chat" force one path
    # for every non-Claude model. Passed to the runner as MODEL_API_MODE.
    openai_api_mode: str = "auto"

    # Sampling temperature for LLM/standard steps. Workflow steps do structured,
    # deterministic work, so a LOW default is essential: some OpenAI-compatible
    # endpoints (e.g. NVIDIA-hosted models) default to temperature 1.0, which
    # produces garbled/hallucinated output. Pin a low value; override per step
    # via the step's llm_config.temperature.
    step_temperature: float = 0.2

    # Spark Mode: on a detected DGX Spark, auto-route default-model LLM steps to the
    # local NIM when it is reachable ($0, on-box). Opt out with SANDCASTLE_SPARK_NIM_-
    # AUTOROUTE=false. nim_probe_timeout_ms bounds the reachability probe.
    spark_nim_autoroute: bool = True
    nim_probe_timeout_ms: int = 2000
    # Model the autoroute sends bare default steps to. Must be a model id the local
    # OpenAI-compatible server actually serves - e.g. "nim/ornith" for a vLLM started
    # with --served-model-name ornith. The reachability probe only checks /v1/models
    # answers, not that this model exists on it.
    spark_nim_default_model: str = "nim/llama-3.1-70b"

    # Global default model for workflow steps that don't set an explicit `model:`.
    # Empty = the built-in default ("sonnet", plus Spark autoroute when applicable).
    # Settable at runtime via PATCH /api/settings (validated against resolve_model)
    # and picked in the onboarding wizard from detected local providers.
    workflow_default_model: str = ""

    # Overnight Self-Tune: the evolution loop may add a LoRA fine-tune mutation that
    # trains a local adapter on a workflow's own eval data and A/B-promotes it. Off by
    # default; the trainer is a deterministic mock unless trainer_backend="gpu" (real
    # SFT - needs the [training] extras + a CUDA GPU, e.g. a DGX Spark). See
    # engine/training/ and docs/overnight-self-tune-spark.md.
    evolution_job_timeout: int = Field(default=3600, ge=60, le=86400)
    evolution_auto_finetune: bool = False
    evolution_finetune_min_samples: int = 10
    trainer_backend: str = "mock"  # "mock" | "gpu"
    lora_r: int = 8
    lora_alpha: int = 16
    lora_lr: float = 1e-4
    lora_epochs: int = 3
    lora_dropout: float = 0.05
    lora_max_steps: int = 0  # 0 = no step cap (epochs decide)
    lora_seed: int = 42
    lora_batch_size: int = 1
    lora_grad_accum: int = 8
    lora_max_seq_len: int = 2048
    # HF model the GPU trainer actually fine-tunes (the adapter must be served over the
    # same base by vLLM/NIM). Default is small enough for bf16 LoRA on a 128 GB Spark;
    # for 70B-class bases set lora_quantize="4bit"/"8bit" (needs bitsandbytes with
    # CUDA aarch64 wheels - not guaranteed on DGX OS, hence opt-in).
    lora_base_model_id: str = "Qwen/Qwen2.5-7B-Instruct"
    lora_quantize: str = "none"  # "none" | "8bit" | "4bit"
    lora_output_dir: str = ""  # empty = the adapter registry dir (~/.sandcastle/adapters)

    # Self-Healing Workflows: a nightly pass scans unresolved dead-letter items,
    # asks the advisor LLM for a minimal patch, files it as a draft workflow version
    # behind an approval request. healer_auto_apply publishes high-confidence patches
    # (>= healer_confidence_threshold) directly. Off by default; opt in explicitly.
    healer_enabled: bool = False
    healer_auto_apply: bool = False
    healer_confidence_threshold: float = 0.8
    healer_max_attempts: int = 2
    healer_lookback_hours: int = 168  # how far back to scan for unresolved failures

    # E2B custom template (pre-built sandbox with SDK installed)
    e2b_template: str = ""  # e.g. "sandcastle-runner"

    # Sandbox backend: "e2b" | "docker" | "local" | "cloudflare"
    sandbox_backend: str = "e2b"

    # Docker backend settings
    docker_image: str = "sandcastle-runner:latest"
    docker_url: str = ""  # empty = local Docker socket

    # Cloudflare backend settings
    cloudflare_worker_url: str = ""  # e.g. "https://sandbox.your-domain.workers.dev"

    # Max concurrent sandboxes (prevents rate limiting)
    max_concurrent_sandboxes: int = 5

    # Allow non-admin tenants to run in-process "code" steps. Off by default so
    # multi-tenant deployments stay safe; single-tenant self-hosted operators who
    # intentionally use code steps can opt in via CODE_STEPS_ALLOW_UNTRUSTED=true.
    code_steps_allow_untrusted: bool = False

    # Run "code" steps in a separate Python subprocess (out-of-process isolation)
    # so a sandbox escape cannot reach the parent process memory (settings, DB
    # session factory, other tenants' data). On by default. Operators can fall
    # back to the legacy in-process path via CODE_STEPS_OUT_OF_PROCESS=false if
    # the subprocess path misbehaves in their environment.
    code_steps_out_of_process: bool = True

    # Fail closed when the subprocess isolation path is unavailable. Operators
    # may explicitly opt into the legacy in-process fallback for a controlled,
    # single-tenant environment.
    code_steps_allow_inprocess_fallback: bool = False

    # Directories a `type: acp` step may point an external agent harness at.
    # Empty = the step type is disabled, which is the default: an acp step
    # spawns somebody else's agent with read/write access to a working
    # directory, and "any directory on this box" is not a defensible default.
    # Set e.g. SANDCASTLE_ACP_ALLOWED_ROOTS='["/srv/checkouts"]'.
    acp_allowed_roots: list[str] = Field(default_factory=list)

    # x402 payments on `type: http` steps (engine/payments.py). Four
    # independent defaults keep this off, any one of which alone restores
    # today's behaviour: the master switch is False, the host allowlist is
    # empty, the step must opt in, and no wallet key is set. See
    # docs/design/048-x402.md.
    payments_enabled: bool = False
    # Hosts a payment may be sent to. Empty = payments are disabled regardless
    # of wallet, which is the default: "any host that answers 402" is not a
    # defensible place to point a wallet. Matched against the host of the URL
    # the step actually requested, never against the `resource` field of the
    # requirements (a hostile server controls that).
    payment_allowed_hosts: list[str] = Field(default_factory=list)
    # Per-payment ceiling, in USD. None = no default ceiling; a step may still
    # set its own via http_config.payment.max_payment_usd.
    payment_max_usd: float | None = None
    # Per-workflow wallet ceiling, in USD. Applied on top of the per-payment
    # cap, so a low per-payment cap cannot be used to drain a wallet.
    payment_wallet_cap_usd: float | None = None
    # Payments above this go to a human through the approval machinery. None =
    # no human step (the caps are then the only ceiling).
    payment_approval_above_usd: float | None = None
    # Name of the env var holding the wallet private key. The key itself is
    # read from the environment at signing time and never appears in YAML, in
    # a step output, in the effect ledger or in an error message.
    payment_private_key_env: str = "SANDCASTLE_PAYMENT_PRIVATE_KEY"

    # Database (empty = local SQLite mode)
    database_url: str = ""

    # Redis (empty = in-process queue)
    redis_url: str = ""

    # Storage
    storage_backend: str = "local"  # "s3" or "local"
    storage_bucket: str = "sandcastle-data"
    storage_endpoint: str = "http://localhost:9000"
    aws_access_key_id: str = "minioadmin"
    aws_secret_access_key: str = "minioadmin"

    # Local mode data directory (default: ~/.sandcastle/data)
    data_dir: str = _DEFAULT_DATA_DIR

    # Sandbox root for filesystem operations (browse, csv_output).
    # Empty = no restriction (current behavior). Set to e.g. "./data" to restrict.
    sandbox_root: str = ""

    # Webhooks
    webhook_secret: str = ""

    # Auth
    auth_required: bool = False  # Set to True to enforce API key auth
    allow_insecure_bind: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "SANDCASTLE_ALLOW_INSECURE_BIND", "ALLOW_INSECURE_BIND", "allow_insecure_bind"
        ),
    )
    dashboard_origin: str = "http://localhost:5173"

    # Budget
    default_max_cost_usd: float = 0.0  # 0 = no limit (must be >= 0)

    # The Architect - autonomous generate->run->evaluate->refine loop
    architect_max_iterations: int = 3  # loop bound per session
    architect_budget_usd: float = 1.0  # total live-run spend cap per session
    architect_score_threshold: float = 0.7  # minimum LLM-judge score to accept

    # Workflows directory (default: ~/.sandcastle/workflows)
    workflows_dir: str = _DEFAULT_WORKFLOWS_DIR

    # Step effect ledger (engine/effects.py): claim a side effect before it
    # fires so a replay, fork or approval resume memoizes it instead of
    # re-POSTing / re-spending. EFFECT_LEDGER_ENABLED=0 is the kill switch.
    effect_ledger_enabled: bool = True
    # How long a claim stays valid before an unfinished effect counts as
    # abandoned (and therefore uncertain). Longer than the longest step.
    effect_lease_seconds: int = 900
    # Ledger rows are deleted this many days after they settle.
    effect_ledger_ttl_days: int = 30
    # How long to wait for another worker's in-flight claim to settle before
    # declaring the effect uncertain.
    effect_claim_wait_seconds: float = 5.0
    # What to do when the ledger itself is unreachable (no DB, missing table).
    # None means "decide from the deployment": local mode executes live with a
    # warning so `sandcastle run --local` keeps working without a database,
    # while a server deployment fails the step - there, an unreachable ledger
    # means something is wrong, and re-sending a POST is the exact bug the
    # ledger exists to prevent. Set True/False to override either way.
    effect_ledger_required: bool | None = None
    # Deterministic child effect scopes (engine/effects.py:
    # derive_child_scope_id). A sub_workflow / delegate child runs in a scope
    # derived from the parent's lineage plus the step's fan-out position, so a
    # resumed or replayed parent memoizes a completed child's side effects
    # instead of re-firing them. CHILD_EFFECT_SCOPES_ENABLED=0 restores the
    # pre-0.48 behaviour - a fresh scope per child run, i.e. the child always
    # re-executes. An off switch exists because the failure mode of a wrong
    # derivation is a *missing* send, which is worse than a duplicate one for
    # some workloads.
    child_effect_scopes_enabled: bool = True

    # Silent-success sweep (engine/silent_success.py): cross-check what a
    # completed run *claimed* against the ledger and the audit chain. Evidence
    # is written from more than one session, and the run row itself is written
    # by the worker after the executor returns, so a claim observed this soon
    # after it was made may simply be waiting for a record that is on its way.
    # Claims younger than this are counted in the report, never flagged. 0
    # disables the window.
    silent_success_lag_hours: float = 1.0

    # Crash-resume (queue/worker.py: _recover_stuck_runs). A run stranded in
    # RUNNING by a dead worker is requeued in its own effect scope and
    # re-executes from the top; the ledger memoizes the prefix that already
    # landed and the resume journal replays the live steps that completed, so
    # nothing that committed sends twice and the prefix costs $0 (limits:
    # docs/design/049-resume-determinism.md). Turning this off
    # restores the pre-0.46 behaviour: a crashed run goes straight to FAILED.
    # Resume is *refused* - and the run failed as before - whenever the ledger
    # is off or unreachable, because a replay without it would re-fire every
    # completed effect, which is the exact bug 0.45 fixed.
    crash_resume_enabled: bool = True
    # How many times one run may be requeued after a crash before it is failed
    # for good. Small on purpose: a run that kills its worker on the same step
    # every time (OOM, a segfaulting sandbox) is a poison run, and this cap is
    # the only thing standing between it and an infinite requeue loop.
    max_recovery_attempts: int = 2
    # Resume journal (engine/resume_journal.py, 0.49): record what each live
    # leaf step returned so a crash-resumed run replays it instead of asking
    # the world again - otherwise a GET answering differently changes the body
    # of the POST after it and the ledger sees a new effect. Also off whenever
    # the ledger or crash_resume_enabled is off.
    resume_journal_enabled: bool = True
    # How often each worker sweeps for runs stranded in RUNNING by a dead
    # worker (an arq cron job), on top of the sweep at startup. Whole seconds;
    # values under 60 should divide 60, values over 60 are rounded to minutes.
    # 0 disables the periodic sweep (startup-only, the pre-0.49 behaviour).
    stuck_run_sweep_seconds: int = 60
    # Worker heartbeat on the run row. A RUNNING run whose heartbeat is older
    # than run_heartbeat_stale_seconds is treated as orphaned without waiting
    # 2 x the job timeout. The stale window is deliberately many beats long: a
    # live worker whose event loop is blocked cannot beat either, and a false
    # "dead" verdict means a second worker replays a run that is still going.
    run_heartbeat_seconds: float = 30.0
    run_heartbeat_stale_seconds: int = 300

    # Hierarchical workflows
    max_workflow_depth: int = 5
    # Ceiling on what one evolution run may spend when the request does not set
    # budget_limit_usd. Without it the loop ran to max_iterations - up to 100
    # paid iterations, each executing the full eval suite - bounded only by the
    # arq job timeout. A request may set a lower limit; it cannot exceed this.
    evolution_default_budget_usd: float = 5.0

    # Scheduler (disable in multi-worker deployments; run a dedicated scheduler service)
    scheduler_enabled: bool = True

    # Admin bootstrap key (auto-created on startup if set and not yet in DB)
    admin_api_key: str = ""

    # Model failover
    failover_cooldown_seconds: float = 60.0

    # Model Time Machine: judge model used to score old vs new outputs on live
    # replays (any provider-registry model string; default = cheap Claude tier)
    timemachine_judge_model: str = "haiku"

    # Tool connector credentials
    tool_slack_bot_token: str = ""
    tool_jira_api_token: str = ""
    tool_jira_base_url: str = ""
    tool_jira_email: str = ""
    tool_github_token: str = ""
    tool_notion_api_key: str = ""
    tool_hubspot_api_key: str = ""
    tool_salesforce_client_id: str = ""
    tool_salesforce_client_secret: str = ""
    tool_salesforce_refresh_token: str = ""
    tool_salesforce_instance_url: str = ""
    tool_zendesk_subdomain: str = ""
    tool_zendesk_email: str = ""
    tool_zendesk_api_token: str = ""
    tool_teams_webhook_url: str = ""
    tool_google_service_account: str = ""
    tool_postgresql_url: str = ""
    tool_smtp_host: str = ""
    tool_smtp_port: int = 587
    tool_smtp_user: str = ""
    tool_smtp_password: str = ""

    # Memory
    memory_enabled: bool = True
    memory_backend: str = "local"  # "local" | "cloud" | "filesystem"
    memory_graph_enabled: bool = False
    memory_max_age_days: int = 90  # TTL for memory decay (0 = no expiry)
    memory_admit_threshold: float = 0.3  # Minimum importance score to store

    # Filesystem ("markdown vault") backend. Only read when
    # memory_backend == "filesystem"; empty root means <data_dir>/memory-vault.
    memory_fs_root: str = ""
    memory_fs_git: bool = True  # Commit each run's memory changes to the vault repo

    # Security
    credential_encryption_key: str = ""  # Fernet key for encrypting tool credentials at rest
    key_rotation_grace_hours: int = 24  # Grace period for old key after rotation
    csp_report_only: bool = False  # Set to True for Content-Security-Policy-Report-Only

    # Docker hardening
    docker_seccomp_profile: str = ""  # Path to seccomp JSON profile (empty = bundled default)
    docker_pids_limit: int = 100  # Max PIDs per container
    docker_cpu_period: int = 100_000  # CPU period in microseconds
    docker_cpu_quota: int = 50_000  # CPU quota in microseconds (50% of one core)

    # Browser backends
    lightpanda_path: str = ""  # Path to lightpanda binary (empty = use PATH)
    browserbase_api_key: str = ""  # Browserbase cloud browser API key
    browserbase_project_id: str = ""  # Browserbase project ID (optional)

    # License
    license_key: str = ""  # Ed25519-signed license key (sc_lic_...)

    # Telemetry (opt-in error reporting)
    telemetry_enabled: bool = False  # Set to True to send error reports via Sentry
    sentry_dsn: str = ""  # Sentry DSN - get one free at sentry.io

    # Privacy Router (PII redaction)
    privacy_enabled: bool = False
    privacy_entities: str = "email,phone,ssn,credit_card"  # comma-separated entity types
    privacy_apply_to: str = "outputs,webhooks"  # comma-separated apply_to targets

    # Compliance mode:
    #   ""          - disabled
    #   "eu_ai_act" - EU AI Act enforcement (high-risk approval gates, etc.)
    #   "black_box" - flight-recorder mode: every run is recorded to a signed,
    #                 tamper-evident cassette; requires data_residency=local and
    #                 a configured audit_key, and run responses expose the
    #                 signed chain head. Verify with `sandcastle audit verify`.
    compliance_mode: str = ""

    # Secret key for signing audit chains (HMAC-SHA256). Set via the
    # SANDCASTLE_AUDIT_KEY (or AUDIT_KEY) env var - never hardcode it.
    audit_key: str = Field(
        default="",
        validation_alias=AliasChoices("SANDCASTLE_AUDIT_KEY", "AUDIT_KEY", "audit_key"),
    )

    # Audit checkpoints and anchoring (design 049). The audit hash chain lives in
    # the database it protects, so on its own it only detects changes by parties
    # WITHOUT database write access. Checkpoints seal a run's chain when the run
    # ends and link every checkpoint into one instance-level sequence; anchors put
    # a copy outside the database. Sealing is on by default (it is a DB write plus
    # a hash, and the run response then carries the receipt a client can keep);
    # every anchor sink is off by default.
    audit_checkpoints_enabled: bool = True
    # Ed25519 private key for signing checkpoints: PEM (PKCS#8), or the 32-byte
    # raw seed as hex/base64. Read from the environment or a file, never from the
    # database. Needs the optional `security` extra (cryptography). Without a key,
    # checkpoints are produced unsigned and every status report says so.
    audit_signing_key: str = Field(
        default="",
        validation_alias=AliasChoices(
            "SANDCASTLE_AUDIT_SIGNING_KEY", "AUDIT_SIGNING_KEY", "audit_signing_key"
        ),
    )
    audit_signing_key_file: str = ""  # Path to the same key material (PEM or seed)
    # Comma-separated anchor sinks: "file", "webhook". ("rfc3161" is reserved and
    # not implemented - configuring it is reported as a failed anchor.)
    audit_anchor_sinks: str = ""
    audit_anchor_file_path: str = ""  # Append-only JSONL; put it on another volume
    audit_anchor_webhook_url: str = ""  # SIEM endpoint; SSRF-pinned like webhooks
    # What a failed anchor does: "mark" (default) records the run's audit status as
    # unanchored and surfaces it in run responses and verify output; "log" only
    # logs it. Fail-closed default: a silently missing anchor reads as protection
    # that is not there. Anchoring never blocks or fails the run either way.
    audit_anchor_failure_policy: str = "mark"

    # Data residency: "" = no restriction, "eu" = EU only, "local" = local/on-prem only
    data_residency: str = ""  # "", "eu", "local"

    # Advisor quality mode for SLO-aware routing:
    #   "auto"           - pick model tier by purpose (generation=high, judge=low, etc.)
    #   "always_best"    - always use highest-quality model regardless of purpose
    #   "always_cheapest"- always use cheapest model regardless of purpose
    advisor_quality_mode: str = "auto"

    # OpenTelemetry (distributed tracing)
    otel_enabled: bool = False  # Set to True to enable OTLP trace export
    otel_endpoint: str = ""  # OTLP HTTP endpoint, e.g. "http://localhost:4318"
    otel_service_name: str = "sandcastle"  # Service name reported in traces

    # Verified template marketplace - static index of .sctpl bundles used by
    # `sandcastle template search`. Point this at any static index.json you host.
    template_index_url: str = (
        "https://raw.githubusercontent.com/gizmax/Sandcastle/main/hub/template-index.json"
    )

    # Auto-update settings
    update_channel: str = "stable"  # "stable" | "beta" | "pin"
    pinned_version: str = ""  # only used with "pin" channel
    auto_update_check: bool = True  # check for updates on startup
    update_blackout_start: str = ""  # e.g. "22:00" - no updates during this window
    update_blackout_end: str = ""  # e.g. "06:00"
    update_approval_required: bool = False  # enterprise: admin must approve

    # Sandcastle Mesh: multiple machines forming one orchestration mesh.
    # The coordinator routes steps with `requires: [...]` to nodes whose
    # capability manifest satisfies ALL required capabilities.
    mesh_enabled: bool = False
    mesh_token: str = ""  # shared secret for node registration/heartbeat/execution
    mesh_heartbeat_seconds: int = 15  # node heartbeat interval; dead after 3 missed beats

    # Logging
    log_level: str = "info"

    @field_validator("sandbox_backend", mode="after")
    @classmethod
    def _validate_sandbox_backend(cls, v: str) -> str:
        """Validate sandbox_backend against known backends."""
        v = v.strip().lower()
        if v not in _VALID_SANDBOX_BACKENDS:
            _logger.warning(
                "Unknown SANDBOX_BACKEND '%s', falling back to 'e2b'. "
                "Valid options: %s",
                v,
                ", ".join(sorted(_VALID_SANDBOX_BACKENDS)),
            )
            return "e2b"
        return v

    @field_validator("ocr_backend", mode="after")
    @classmethod
    def _validate_ocr_backend(cls, v: str) -> str:
        """Validate ocr_backend against known OCR engines."""
        v = v.strip().lower()
        if v not in _VALID_OCR_BACKENDS:
            _logger.warning(
                "Unknown OCR_BACKEND '%s', falling back to 'paddleocr-vl'. Valid options: %s",
                v,
                ", ".join(sorted(_VALID_OCR_BACKENDS)),
            )
            return "paddleocr-vl"
        return v

    @field_validator("ocr_server_backend", mode="after")
    @classmethod
    def _validate_ocr_server_backend(cls, v: str) -> str:
        """Validate ocr_server_backend against the PaddleOCR client flavours."""
        v = v.strip().lower()
        if v not in _VALID_OCR_SERVER_BACKENDS:
            _logger.warning(
                "Unknown OCR_SERVER_BACKEND '%s', falling back to 'vllm-server'. "
                "Valid options: %s",
                v,
                ", ".join(sorted(_VALID_OCR_SERVER_BACKENDS)),
            )
            return "vllm-server"
        return v

    @field_validator("storage_backend", mode="after")
    @classmethod
    def _validate_storage_backend(cls, v: str) -> str:
        """Validate storage_backend against known backends."""
        v = v.strip().lower()
        if v not in _VALID_STORAGE_BACKENDS:
            _logger.warning(
                "Unknown STORAGE_BACKEND '%s', falling back to 'local'. "
                "Valid options: %s",
                v,
                ", ".join(sorted(_VALID_STORAGE_BACKENDS)),
            )
            return "local"
        return v

    @field_validator("memory_backend", mode="after")
    @classmethod
    def _validate_memory_backend(cls, v: str) -> str:
        """Validate memory_backend against known backends."""
        v = v.strip().lower()
        if v not in _VALID_MEMORY_BACKENDS:
            _logger.warning(
                "Unknown MEMORY_BACKEND '%s', falling back to 'local'. "
                "Valid options: %s",
                v,
                ", ".join(sorted(_VALID_MEMORY_BACKENDS)),
            )
            return "local"
        return v

    @field_validator("mesh_heartbeat_seconds", mode="after")
    @classmethod
    def _validate_mesh_heartbeat(cls, v: int) -> int:
        """Ensure mesh_heartbeat_seconds is at least 1."""
        if v < 1:
            _logger.warning(
                "MESH_HEARTBEAT_SECONDS=%d is invalid (must be >= 1), using 15", v
            )
            return 15
        return v

    @field_validator("log_level", mode="after")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        """Validate log_level against known levels."""
        v = v.strip().lower()
        if v not in _VALID_LOG_LEVELS:
            _logger.warning(
                "Unknown LOG_LEVEL '%s', falling back to 'info'. "
                "Valid options: %s",
                v,
                ", ".join(sorted(_VALID_LOG_LEVELS)),
            )
            return "info"
        return v

    @field_validator("openai_api_mode", mode="after")
    @classmethod
    def _validate_openai_api_mode(cls, v: str) -> str:
        """Validate openai_api_mode; unknown values fall back to 'auto'."""
        v = v.strip().lower()
        if v not in _VALID_OPENAI_API_MODES:
            _logger.warning(
                "Unknown OPENAI_API_MODE '%s', falling back to 'auto'. Valid options: %s",
                v,
                ", ".join(sorted(_VALID_OPENAI_API_MODES)),
            )
            return "auto"
        return v

    @field_validator("update_channel", mode="after")
    @classmethod
    def _validate_update_channel(cls, v: str) -> str:
        """Validate update_channel against known channels."""
        v = v.strip().lower()
        if v not in _VALID_UPDATE_CHANNELS:
            _logger.warning(
                "Unknown UPDATE_CHANNEL '%s', falling back to 'stable'. "
                "Valid options: %s",
                v,
                ", ".join(sorted(_VALID_UPDATE_CHANNELS)),
            )
            return "stable"
        return v

    @field_validator("max_concurrent_sandboxes", mode="after")
    @classmethod
    def _validate_max_concurrent(cls, v: int) -> int:
        """Ensure max_concurrent_sandboxes is between 1 and 50.

        Spark Mode auto-config: on a detected DGX Spark, bump the default (5) to
        40 so wide fan-outs use the box's headroom - unless the operator set
        MAX_CONCURRENT_SANDBOXES explicitly (then their value is respected).
        """
        if v == 5 and not os.getenv("MAX_CONCURRENT_SANDBOXES"):
            try:
                if get_spark_info().is_spark:
                    v = 40
            except Exception:  # noqa: BLE001 - detection must never break config load
                pass
        if v < 1:
            _logger.warning(
                "MAX_CONCURRENT_SANDBOXES=%d is invalid (must be >= 1), "
                "using 1",
                v,
            )
            return 1
        if v > 50:
            _logger.warning(
                "MAX_CONCURRENT_SANDBOXES=%d exceeds maximum (50), "
                "clamping to 50 to prevent resource exhaustion",
                v,
            )
            return 50
        return v

    @field_validator("default_max_cost_usd", mode="after")
    @classmethod
    def _validate_default_max_cost(cls, v: float) -> float:
        """Ensure default_max_cost_usd is non-negative (0 = no limit)."""
        if v < 0:
            _logger.warning(
                "DEFAULT_MAX_COST_USD=%.2f is invalid (must be >= 0), "
                "using 0.0 (no limit)",
                v,
            )
            return 0.0
        return v

    @field_validator("architect_max_iterations", mode="after")
    @classmethod
    def _validate_architect_max_iterations(cls, v: int) -> int:
        """Ensure architect_max_iterations is at least 1."""
        if v < 1:
            _logger.warning(
                "ARCHITECT_MAX_ITERATIONS=%d is invalid (must be >= 1), using 3", v
            )
            return 3
        return v

    @field_validator("architect_budget_usd", mode="after")
    @classmethod
    def _validate_architect_budget(cls, v: float) -> float:
        """Ensure architect_budget_usd is positive."""
        if v <= 0:
            _logger.warning(
                "ARCHITECT_BUDGET_USD=%.2f is invalid (must be > 0), using 1.0", v
            )
            return 1.0
        return v

    @field_validator("architect_score_threshold", mode="after")
    @classmethod
    def _validate_architect_threshold(cls, v: float) -> float:
        """Clamp architect_score_threshold to [0.0, 1.0]."""
        if v < 0.0 or v > 1.0:
            clamped = max(0.0, min(1.0, v))
            _logger.warning(
                "ARCHITECT_SCORE_THRESHOLD=%.2f is out of range [0.0, 1.0], "
                "clamping to %.2f",
                v,
                clamped,
            )
            return clamped
        return v

    @field_validator("tool_smtp_port", mode="after")
    @classmethod
    def _validate_tool_smtp_port(cls, v: int) -> int:
        """Ensure tool_smtp_port is a valid port number."""
        if v < 1 or v > 65535:
            _logger.warning(
                "TOOL_SMTP_PORT=%d is invalid (must be 1-65535), using 587",
                v,
            )
            return 587
        return v

    @field_validator("memory_admit_threshold", mode="after")
    @classmethod
    def _validate_admit_threshold(cls, v: float) -> float:
        """Clamp memory_admit_threshold to [0.0, 1.0]."""
        if v < 0.0 or v > 1.0:
            clamped = max(0.0, min(1.0, v))
            _logger.warning(
                "MEMORY_ADMIT_THRESHOLD=%.2f is out of range [0.0, 1.0], "
                "clamping to %.2f",
                v,
                clamped,
            )
            return clamped
        return v

    @field_validator("memory_max_age_days", mode="after")
    @classmethod
    def _validate_max_age_days(cls, v: int) -> int:
        """Ensure memory_max_age_days is non-negative."""
        if v < 0:
            _logger.warning(
                "MEMORY_MAX_AGE_DAYS=%d is invalid (must be >= 0), "
                "using 0 (no expiry)",
                v,
            )
            return 0
        return v

    @field_validator("failover_cooldown_seconds", mode="after")
    @classmethod
    def _validate_failover_cooldown(cls, v: float) -> float:
        """Ensure failover_cooldown_seconds is positive."""
        if v <= 0:
            _logger.warning(
                "FAILOVER_COOLDOWN_SECONDS=%.1f is invalid (must be > 0), "
                "using 60.0",
                v,
            )
            return 60.0
        return v

    @field_validator("docker_pids_limit", mode="after")
    @classmethod
    def _validate_docker_pids_limit(cls, v: int) -> int:
        """Ensure docker_pids_limit is at least 1."""
        if v < 1:
            _logger.warning(
                "DOCKER_PIDS_LIMIT=%d is invalid (must be >= 1), using 100",
                v,
            )
            return 100
        return v

    @field_validator("docker_cpu_period", mode="after")
    @classmethod
    def _validate_docker_cpu_period(cls, v: int) -> int:
        """Ensure docker_cpu_period is positive."""
        if v < 1000:
            _logger.warning(
                "DOCKER_CPU_PERIOD=%d is invalid (must be >= 1000), "
                "using 100000",
                v,
            )
            return 100_000
        return v

    @field_validator("docker_cpu_quota", mode="after")
    @classmethod
    def _validate_docker_cpu_quota(cls, v: int) -> int:
        """Ensure docker_cpu_quota is positive."""
        if v < 1000:
            _logger.warning(
                "DOCKER_CPU_QUOTA=%d is invalid (must be >= 1000), "
                "using 50000",
                v,
            )
            return 50_000
        return v

    @field_validator("key_rotation_grace_hours", mode="after")
    @classmethod
    def _validate_key_rotation_grace(cls, v: int) -> int:
        """Ensure key_rotation_grace_hours is non-negative."""
        if v < 0:
            _logger.warning(
                "KEY_ROTATION_GRACE_HOURS=%d is invalid (must be >= 0), "
                "using 24",
                v,
            )
            return 24
        return v

    @field_validator("max_workflow_depth", mode="after")
    @classmethod
    def _validate_max_workflow_depth(cls, v: int) -> int:
        """Ensure max_workflow_depth is between 1 and 20."""
        if v < 1:
            _logger.warning(
                "MAX_WORKFLOW_DEPTH=%d is invalid (must be >= 1), using 5",
                v,
            )
            return 5
        if v > 20:
            _logger.warning(
                "MAX_WORKFLOW_DEPTH=%d exceeds maximum (20), clamping to 20 "
                "to prevent stack overflow in recursive workflows",
                v,
            )
            return 20
        return v

    @field_validator("redis_url", mode="after")
    @classmethod
    def _validate_redis_url(cls, v: str) -> str:
        """Validate redis_url scheme when set (empty = in-process queue)."""
        v = v.strip()
        if not v:
            return ""
        _valid_redis_schemes = ("redis://", "rediss://", "unix://")
        if not any(v.startswith(s) for s in _valid_redis_schemes):
            _logger.warning(
                "REDIS_URL '%s' has invalid scheme. "
                "Expected one of: %s. Falling back to empty (in-process queue).",
                v[:30] + ("..." if len(v) > 30 else ""),
                ", ".join(_valid_redis_schemes),
            )
            return ""
        return v

    @field_validator("update_blackout_start", "update_blackout_end", mode="after")
    @classmethod
    def _validate_blackout_time(cls, v: str) -> str:
        """Validate HH:MM format for update blackout window times."""
        v = v.strip()
        if not v:
            return ""
        parts = v.split(":")
        if len(parts) != 2:
            _logger.warning(
                "Invalid blackout time '%s' (expected HH:MM format), ignoring", v
            )
            return ""
        try:
            h, m = int(parts[0]), int(parts[1])
            if not (0 <= h <= 23 and 0 <= m <= 59):
                raise ValueError("out of range")
        except (ValueError, TypeError):
            _logger.warning(
                "Invalid blackout time '%s' (expected HH:MM with valid hour/minute), ignoring", v
            )
            return ""
        return v

    @field_validator("dashboard_origin", mode="after")
    @classmethod
    def _validate_dashboard_origin(cls, v: str) -> str:
        """Strip whitespace and trailing slashes from dashboard_origin."""
        v = v.strip().rstrip("/")
        return v

    @field_validator("data_dir", "workflows_dir", mode="after")
    @classmethod
    def _expand_home(cls, v: str, info) -> str:
        """Expand ~ and resolve empty/relative paths to absolute.

        Empty string is treated as the field default to prevent the data
        directory accidentally pointing at the process working directory.
        """
        if not v:
            # Fall back to field default when empty string is provided.
            default = cls.model_fields[info.field_name].default
            if default:
                v = default
            else:
                v = str(Path.home() / ".sandcastle")
        p = Path(v).expanduser()
        # Resolve relative paths to absolute so data does not silently
        # land in whatever the current working directory happens to be.
        if not p.is_absolute():
            p = p.resolve()
        return str(p)

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    # Fields that contain secrets and must be redacted in safe_dump / logs
    _SENSITIVE_FIELDS: frozenset[str] = frozenset({
        "anthropic_api_key", "e2b_api_key", "openai_api_key",
        "openrouter_api_key", "minimax_api_key", "mistral_api_key", "sentry_dsn",
        "admin_api_key", "webhook_secret", "credential_encryption_key", "audit_key",
        "audit_signing_key",
        "aws_access_key_id", "aws_secret_access_key",
        "database_url", "redis_url", "license_key",
        "tool_slack_bot_token", "tool_jira_api_token",
        "tool_github_token", "tool_notion_api_key",
        "tool_hubspot_api_key", "tool_salesforce_client_id",
        "tool_salesforce_client_secret", "tool_salesforce_refresh_token",
        "tool_zendesk_api_token", "tool_smtp_password",
        "tool_google_service_account", "tool_teams_webhook_url",
        "tool_postgresql_url",
        "browserbase_api_key",
        "nim_api_key",
        "ocr_server_api_key",
        "mesh_token",
    })

    def safe_dump(self) -> dict:
        """Return settings dict with sensitive values redacted.

        Use this instead of model_dump() when exposing settings in logs,
        debug endpoints, or error messages to prevent credential leakage.
        """
        data = self.model_dump()
        for key in self._SENSITIVE_FIELDS:
            if key in data and data[key]:
                data[key] = "***"
        return data

    @computed_field
    @property
    def is_local_mode(self) -> bool:
        """True when running in local mode (SQLite + filesystem + in-process queue)."""
        return not self.database_url or self.database_url.startswith("sqlite")

    @computed_field
    @property
    def spark_mode(self) -> bool:
        """True when running on a DGX Spark (and Spark Mode is not disabled).

        SANDCASTLE_SPARK_MODE=on|off overrides hardware auto-detection. This is the
        single source of truth other features read; they never re-detect hardware.
        """
        override = os.getenv("SANDCASTLE_SPARK_MODE", "").strip().lower()
        if override in ("on", "true", "1", "yes"):
            return True
        if override in ("off", "false", "0", "no"):
            return False
        try:
            return get_spark_info().is_spark
        except Exception:  # noqa: BLE001 - detection must never break config access
            return False


settings = Settings()


_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def validate_server_bind(host: str, config: Settings | None = None) -> None:
    """Refuse unauthenticated network binds unless explicitly opted out."""
    active_config = config or settings
    if (
        host.strip().lower() in _LOOPBACK_BIND_HOSTS
        or active_config.auth_required
        or active_config.allow_insecure_bind
    ):
        return
    raise RuntimeError(
        "Refusing to bind to a non-loopback host while AUTH_REQUIRED=false. "
        "Set AUTH_REQUIRED=true or explicitly set SANDCASTLE_ALLOW_INSECURE_BIND=true."
    )
