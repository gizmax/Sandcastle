"""DAG parser and dependency resolver for workflow definitions."""

from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)


@dataclass
class RetryConfig:
    """Retry configuration for a step."""

    max_attempts: int = 3
    backoff: str = "exponential"  # "exponential" | "fixed"
    on_failure: str = "abort"  # "skip" | "abort" | "fallback"


@dataclass
class FallbackConfig:
    """Fallback configuration for a step."""

    prompt: str = ""
    model: str = "haiku"


@dataclass
class CompletionConfig:
    """Workflow completion configuration."""

    webhook: str | None = None
    storage_path: str | None = None


@dataclass
class FailureConfig:
    """Workflow failure configuration."""

    dead_letter: bool = False
    webhook: str | None = None


@dataclass
class ApprovalConfig:
    """Configuration for an approval gate step."""

    message: str = ""
    show_data: str | None = None  # Variable path to resolve and show reviewer
    show_images: list[str] | None = None  # Variable paths to image data (Imagen API responses)
    timeout_hours: float | None = None
    on_timeout: str = "abort"  # "abort" | "skip"
    allow_edit: bool = False


@dataclass
class VariantConfig:
    """Configuration for an AutoPilot experiment variant."""

    id: str = ""
    model: str | None = None
    prompt: str | None = None
    max_turns: int | None = None


@dataclass
class EvaluationConfig:
    """How to evaluate AutoPilot experiment results."""

    method: str = "llm_judge"  # "llm_judge" | "schema_completeness" | "custom"
    criteria: str = ""


@dataclass
class AutoPilotConfig:
    """Configuration for self-optimizing step experiments."""

    enabled: bool = False
    optimize_for: str = "quality"  # "quality" | "cost" | "latency" | "pareto"
    variants: list[VariantConfig] = field(default_factory=list)
    evaluation: EvaluationConfig | None = None
    sample_rate: float = 1.0  # 0.0-1.0 fraction of runs to sample
    min_samples: int = 10
    auto_deploy: bool = True
    quality_threshold: float = 0.7  # Minimum quality score to consider


@dataclass
class CsvOutputConfig:
    """Configuration for CSV file export of step output."""

    directory: str = "./output"
    mode: str = "new_file"  # "append" | "new_file"
    filename: str = ""  # Custom filename (without extension)


@dataclass
class PdfReportConfig:
    """Configuration for PDF report generation from step output."""

    directory: str = "./output"
    language: str = "en"
    filename: str = ""  # Custom filename (without extension)


@dataclass
class ReportConfig:
    """Configuration for the report step type (WeasyPrint + Jinja2 PDF generation)."""

    template: str = "research-report"  # template name
    format: str = "pdf"  # pdf | html
    theme: str = "professional"  # professional | minimal | academic
    title: str = ""  # report title (can use {input.X} templates)
    subtitle: str = ""
    author: str = ""
    logo_url: str = ""  # optional logo image URL
    accent_color: str = "#f59e0b"  # theme accent color
    include_toc: bool = True  # table of contents
    include_page_numbers: bool = True
    paper_size: str = "A4"  # A4 | letter



@dataclass
class SubWorkflowConfig:
    """Configuration for a sub-workflow (workflow-as-step)."""

    workflow: str = ""  # Workflow file name
    input_mapping: dict[str, str] = field(default_factory=dict)
    output_mapping: dict[str, str] = field(default_factory=dict)
    parallel_over: str | None = None  # Fan-out over this variable
    max_concurrent: int = 5
    timeout: int = 600


@dataclass
class LlmConfig:
    """Configuration for a lightweight LLM step (no sandbox)."""

    system_prompt: str = ""
    temperature: float | None = None
    max_tokens: int | None = None


@dataclass
class PaymentConfig:
    """Per-step x402 payment opt-in for a ``type: http`` step.

    Every field here is static policy, never a secret: wallet material comes
    from the environment (``settings.payment_private_key_env``) and must never
    appear in YAML. This block IS part of the effect fingerprint, which is
    correct - changing the cap changes the effect. The payment *header* is
    not, and must never be written back into ``http_config``; see
    ``docs/design/048-x402.md`` §4.
    """

    pay: bool = False
    max_payment_usd: float | None = None
    # Optional narrowing of which x402 networks this step will pay on, e.g.
    # ["base"] or ["eip155:8453"]. Empty = whatever global policy allows.
    networks: list[str] = field(default_factory=list)


@dataclass
class HttpConfig:
    """Configuration for an HTTP request step."""

    url: str = ""
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: str | dict | None = None
    auth: str | None = None  # "bearer:{token}" or env var ref
    value_map: dict[str, dict[str, str]] | None = None  # Post-resolution value mapping
    cost_per_call: float = 0.0  # Declared cost per API call (e.g. $0.02 for Imagen)
    fail_on_error: bool = True  # Treat HTTP >= 400 as a failed step (set False to keep legacy pass-through)
    payment: PaymentConfig | None = None  # x402: opt in to paying a 402
    parse: str = ""  # "" = JSON if possible, else text; "feed" = RSS/Atom -> items
    max_chars: int = 5000  # cap on a non-JSON text response


@dataclass
class CodeConfig:
    """Configuration for inline code execution."""

    code: str = ""
    language: str = "python"


@dataclass
class ToolConfig:
    """Configuration for a tool connector invocation step.

    Deterministically invokes a registered .mjs connector via its CLI dispatch
    (spawning node/bun) and returns its JSON output as the step output. Lets a
    workflow call connectors (e.g. nano-banana, openai) directly, including
    passing reference images - no sandbox and no base64 plumbing required.
    """

    tool: str = ""  # Tool name from the registry (e.g. "nano-banana", "openai")
    function: str = ""  # Connector function to call (e.g. "generate", "generate_image")
    # Positional arguments passed to the connector function. Strings are passed
    # through (after template resolution); dict/list values are JSON-encoded,
    # matching the connector CLI convention `node x.mjs <fn> <arg1> <arg2>`.
    arguments: list = field(default_factory=list)
    cost_per_call: float = 0.0  # Optional declared cost per invocation


@dataclass
class ConditionConfig:
    """Configuration for if/else branching."""

    expression: str = ""
    then_steps: list[str] = field(default_factory=list)
    else_steps: list[str] = field(default_factory=list)


@dataclass
class ClassifyConfig:
    """Configuration for LLM-based routing."""

    categories: list[str] = field(default_factory=list)
    input: str = ""
    model: str = "haiku"
    branches: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class LoopConfig:
    """Configuration for for-each iteration."""

    over: str = ""
    step_ids: list[str] = field(default_factory=list)
    max_iterations: int = 100
    until: str | None = None


@dataclass
class RaceConfig:
    """Configuration for racing parallel branches - first valid result wins."""

    branches: list[list[str]] = field(default_factory=list)  # list of step ID lists
    validator: str | None = None  # optional validation expression


@dataclass
class SensorConfig:
    """Configuration for polling an external endpoint until a condition is met."""

    url: str = ""
    check_interval: int = 30  # seconds
    timeout: int = 1800  # seconds
    condition: str = ""  # expression to evaluate on response
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class GateConfig:
    """Configuration for multi-strategy approval gates."""

    strategies: list[dict] = field(
        default_factory=list
    )  # [{type: "llm_eval"|"human"|"timeout", config: {...}}]
    # A rejected gate fails the step, so the workflow stops instead of walking
    # past its own guard rail.  Set False to keep the legacy advisory behavior,
    # where the rejection lands in output.decision and nothing acts on it.
    fail_on_reject: bool = True


# An accept step may re-work its target at most this many times, whatever the
# YAML asks for.  A judge that can be re-rolled without limit is a dice cup.
MAX_ACCEPT_ROUNDS = 5

VALID_ACCEPT_ON_REJECT = frozenset({"fail", "retry_target", "escalate_to_human"})

# ``llm_judge`` is banned in checks:.  It routes into the eval harness's
# advisor path, which returns bare text, discards the cost it estimated and
# fabricates a 0.5 score on error.  checks: is the deterministic, free half of
# the verdict; paid judging belongs in judges:, billed through _safe_cost.
BANNED_ACCEPT_CHECK_TYPES = frozenset({"llm_judge"})

VALID_ACCEPT_CHECK_TYPES = frozenset(
    {
        "contains",
        "not_contains",
        "not_empty",
        "equals",
        "regex_match",
        "schema_match",
        "max_cost",
        "max_duration",
    }
)


@dataclass
class AcceptJudge:
    """One LLM judge on an ``accept`` step's panel."""

    rubric: str = ""
    model: str = "haiku"
    name: str = ""
    max_tokens: int = 512


@dataclass
class AcceptConfig:
    """Configuration for a ``type: accept`` step - an outcome gate.

    A worker step produced output; an accept step decides whether that work met
    the goal before the run is allowed to continue.  "The agent finished" and
    "the agent succeeded" are different facts, and only this step records the
    second one.

    Cost is meant to stay visible: ``checks`` are deterministic and run first,
    so work can be rejected for $0 before any judge is paid, and the defaults
    are one judge and a unanimous quorum.
    """

    # The step(s) whose output is judged.  Spelled ``target:`` in the singular
    # for the common one-step case.
    targets: list[str] = field(default_factory=list)
    # Deterministic assertions, evaluated before any judge runs.  These are
    # eval.AssertionDef - the same objects an eval suite uses.
    checks: list = field(default_factory=list)
    judges: list[AcceptJudge] = field(default_factory=list)
    # N-of-M.  0 means unanimous, resolved against len(judges) at runtime, so
    # adding a judge tightens the panel rather than silently loosening it.
    quorum: int = 0
    on_reject: str = "fail"  # fail | retry_target | escalate_to_human
    max_rounds: int = 1  # re-work rounds; hard-capped at MAX_ACCEPT_ROUNDS
    max_cost_usd: float = 0.0  # accept-local judge budget; 0 = no local cap
    # Mirrors GateConfig: a rejected accept fails the step so the workflow
    # stops.  False keeps the verdict advisory, in output.decision.
    fail_on_reject: bool = True
    # Human fallback, raised through the existing ApprovalRequest surface.
    escalation_message: str = "Accept gate needs a human verdict"
    timeout_hours: float | None = None
    on_timeout: str = "abort"


@dataclass
class TransformConfig:
    """Configuration for a template-based data transformation step."""

    template: str = ""  # Jinja2-style template string


@dataclass
class NotifyConfig:
    """Configuration for a notification step."""

    service: str = ""  # Tool connector name (slack, teams, gmail, etc.)
    channel: str = ""  # Target channel/recipient
    message: str = ""  # Message template with {steps.X.output} vars
    subject: str = "Sandcastle notification"  # Email subject / Teams card title
    dry_run: bool = False  # Explicitly log without delivering


@dataclass
class DelegateConfig:
    """Configuration for delegating to another workflow."""

    workflow: str = ""  # Workflow name to run
    task_description: str = ""  # NL description with template vars
    timeout: int = 3600  # Max wait time in seconds


@dataclass
class BrowserConfig:
    """Configuration for a browser automation step."""

    mode: str = "playwright"  # "playwright" | "computer_use" | "dom" | "lightpanda" | "browserbase"
    start_url: str = ""
    viewport_width: int = 1280
    viewport_height: int = 720
    timeout_seconds: int = 120
    wait_after_action: float = 0.5
    screenshot_on_error: bool = True
    headless: bool = True
    credentials_env: str = ""
    # New fields
    max_actions: int = 100  # Safety limit for computer_use mode
    capture_screenshots: bool = False  # Save screenshot after each action for replay
    output_schema: dict | None = None  # JSON schema for structured data extraction
    captcha_strategy: str = "pause"  # "pause" (HITL) | "skip" | "fail"


@dataclass
class ComposioConfig:
    """Configuration for a Composio integration step (500+ tools)."""

    action: str = ""  # Composio action ID, e.g. "gmail_send_email"
    params: dict = field(default_factory=dict)  # Dynamic params for the action
    connected_account_id: str = ""  # Composio connected account (optional)
    app: str = ""  # Composio app name, e.g. "github" (optional, for discovery)


@dataclass
class OpenClawConfig:
    """Configuration for OpenClaw agent gateway step."""

    gateway_url: str = ""
    message: str = ""
    skills: list[str] = field(default_factory=list)
    api_token: str = ""  # Bearer token for gateway auth
    timeout_seconds: int = 300
    cost_per_call: float = 0.0


@dataclass
class AcpConfig:
    """Configuration for a ``type: acp`` step - an external agent harness.

    Sandcastle spawns the harness as a subprocess and talks Agent Client
    Protocol (newline-delimited JSON-RPC over stdio) to it. Every default here
    is the closed one: no filesystem, no terminal, permissions rejected, no
    inherited environment. See ``engine/acp_client.py`` and ``docs/acp.md``.
    """

    # Which harness. Exactly one of command / agent.
    command: str = ""                # argv[0]; resolved against PATH, never shell-interpreted
    args: list[str] = field(default_factory=list)
    agent: str = ""                  # shorthand: claude | codex | gemini | goose
    env: dict = field(default_factory=dict)          # extra vars, template-resolved
    env_passthrough: list[str] = field(default_factory=list)  # parent vars to forward, by name

    # Session
    cwd: str = ""                    # required; absolute, inside settings.acp_allowed_roots
    additional_directories: list[str] = field(default_factory=list)
    mcp_servers: list = field(default_factory=list)  # passed through as ACP McpServer[]
    mode: str = ""                   # opaque agent-defined modeId; grants no safety
    config_options: dict = field(default_factory=dict)

    # The prompt
    message: str = ""                # falls back to step.prompt

    # What the agent is allowed to do to us
    permission: str = "reject"       # reject | allow_once | allow_always | ask
    permission_rules: list = field(default_factory=list)  # ordered, first match wins
    filesystem: str = "none"         # none | read | readwrite
    terminal: bool = False           # 0.45: must stay False
    elicitation: str = "decline"     # 0.45: decline only

    # Limits and accounting
    timeout: int = 900               # seconds for the whole turn, spawn included
    idle_timeout: int = 180          # seconds without a session/update before we abort
    max_output_chars: int = 200000
    # Flat declared cost, used when the harness reports none. ACP v1 has no
    # per-turn token counts, so max_cost_usd is ADVISORY for acp steps: a
    # harness that volunteers no cost is invisible to the budget guard.
    cost_per_call: float = 0.0
    protocol_version: int = 1        # the integer on the wire; 2 is an unstable draft
    strict_version: bool = True

    # Shaping the result
    output_format: str = "text"      # text | json | full
    include_thoughts: bool = False
    include_tool_calls: bool = True


@dataclass
class ManagedAgentConfig:
    """Configuration for delegating to Anthropic Claude Managed Agents.

    Also used by the universal ``type: agent`` step via the ``agent_config``
    alias. The ``runtime`` field selects which execution backend to use.
    """

    agent_id: str = ""              # Anthropic agent ID (required, or "auto" for ad-hoc)
    environment_id: str = ""        # Container environment ID (required for sessions)
    message: str = ""               # Message template to send (can use {input.X}, {steps.X.output})
    timeout: int = 600              # Max session time in seconds
    model: str = "claude-sonnet-4-6"  # Model for the managed agent
    tools_enabled: list[str] | None = None  # Which tools to enable (None = all)
    stream: bool = True             # Stream events
    system_prompt: str = ""         # System prompt for ad-hoc agent
    packages: list[str] | None = None  # pip packages to install in environment
    network_access: bool = True     # Allow internet access in environment
    agent_template: str = ""        # Built-in template name (see agent_templates.py)
    describe: str = ""              # Natural language description - AI designs the agent config
    # Agent chaining: output format for downstream consumption
    output_format: str = "text"     # "text" | "json" | "files" | "markdown"
    # Agent collaboration: mount file outputs from previous steps
    shared_files: list[str] | None = None  # step IDs whose file outputs to mount
    # Retry with different template on failure - accepts a single template name
    # or an ordered list walked left-to-right until one succeeds.
    fallback_template: str | list[str] = ""
    # Runtime abstraction: "auto" | "anthropic" | "local"
    runtime: str = "auto"
    # Sampling controls forwarded to the agent-create call. When None, the
    # field is omitted from the request and Anthropic uses its default.
    temperature: float | None = None
    max_tokens: int | None = None
    thinking_budget: int | None = None
    # v0.32 prep: Memory Stores, multiagent coordinator, outcomes
    memory_stores: list[str] | None = None  # IDs of memory_stores to mount
    multiagent: dict | None = None          # raw multiagent config (validated at runtime)
    outcomes: list[dict] | None = None      # list of OutcomeDefinition payloads


@dataclass
class TrajectoryReplayConfig:
    """Configuration for a ``type: trajectory-replay`` step.

    Mirrors the public types in ``sandcastle.engine.trajectory_replay``.
    The step loads a golden trajectory by ``golden_run_id``, extracts the
    candidate trajectory from the current run, diffs them, and fails when
    either the replay score drops below ``fail_below_score`` or the
    cost delta exceeds ``allow_cost_delta_pct`` percent.
    """

    golden_run_id: str = ""
    fail_below_score: float = 0.8
    allow_cost_delta_pct: float = 10.0
    weights: dict | None = None  # forwarded to replay_score()
    cost_budget_usd: float = 0.01


@dataclass
class ComputerUseStepConfig:
    """Configuration for a ``type: computer-use`` step.

    Mirrors :class:`sandcastle.engine.computer_use.ComputerUseConfig` but
    is intentionally a plain dataclass on the YAML side so the executor
    can build the actual :class:`ComputerUseConfig` at runtime without
    coupling the DAG parser to the computer_use module.
    """

    display_width_px: int = 1280
    display_height_px: int = 800
    tools: list[str] = field(
        default_factory=lambda: ["bash", "text_editor", "computer"]
    )
    model: str = "claude-sonnet-4-6"
    require_human_approval_for: list[str] = field(
        default_factory=lambda: ["mouse_click", "key_combo", "submit_form"]
    )
    sandbox_url: str | None = None
    message: str = ""  # initial message / task description
    max_turns: int = 20
    timeout: int = 600


@dataclass
class ParseConfig:
    """Configuration for document parsing step."""

    output: str = "markdown"  # text, markdown, json
    pages: str | None = None  # "1-5,10-20" or None for all
    ocr: bool = False
    ocr_engine: str = "auto"  # "auto" | "pymupdf" | "paddleocr-vl" | "chandra" | "glm-ocr"
    languages: list[str] | None = None  # e.g. ["cs", "en"]; recorded, no engine uses it


@dataclass
class SLOConfig:
    """Service Level Objective for optimizer-driven model selection."""

    quality_min: float = 0.6
    cost_max_usd: float = 0.20
    latency_max_seconds: int = 120
    optimize_for: str = "balanced"  # "cost" | "quality" | "latency" | "balanced"


@dataclass
class ModelPoolOption:
    """A model variant available for optimizer selection."""

    id: str
    model: str
    max_turns: int = 10


@dataclass
class PolicyPattern:
    """A pattern to match in step output."""

    type: str  # "email", "phone", "ssn", "credit_card", "regex"
    pattern: str | None = None


@dataclass
class PolicyTrigger:
    """When to evaluate a policy."""

    type: str  # "output_contains", "condition"
    patterns: list[PolicyPattern] | None = None
    expression: str | None = None


@dataclass
class PolicyAction:
    """What to do when a policy triggers."""

    type: str  # "redact", "inject_approval", "alert", "block", "log"
    replacement: str | None = None
    apply_to: list[str] | None = None
    approval_config: dict | None = None
    message: str | None = None
    notify: list[str] | None = None


@dataclass
class PolicyDefinition:
    """A declarative policy rule."""

    id: str
    trigger: PolicyTrigger
    action: PolicyAction
    description: str | None = None
    severity: str = "medium"


@dataclass
class StepMemoryConfig:
    """Memory read/write configuration for a single step."""

    read: bool = True
    write: bool = False
    admit_threshold: float = 0.0  # 0 = use workflow/global default


@dataclass
class MemoryConfig:
    """Workflow-level memory configuration."""

    agent: str = ""
    scope: str = "workflow"  # workflow | agent | global
    auto_inject: bool = True
    max_inject: int = 10
    max_age_days: int = 0  # 0 = use global default from config
    admit_threshold: float = 0.0  # 0 = use global default from config
    graph: bool = False  # Enable graph memory (requires neo4j)
    enrich: bool = True  # Auto-enrich with keywords/tags
    conflict_check: bool = True  # Detect contradictions before saving


VALID_STEP_TYPES = frozenset(
    {
        "standard",
        "approval",
        "sub_workflow",
        "llm",
        "http",
        "code",
        "condition",
        "classify",
        "loop",
        "race",
        "sensor",
        "gate",
        "transform",
        "notify",
        "delegate",
        "browser",
        "composio",
        "openclaw",
        "parse",
        "report",
        "managed-agent",
        "agent",
        "trajectory-replay",
        "computer-use",
        "tool",
        "acp",
        "accept",
    }
)

# Types that don't need a prompt
NON_PROMPT_TYPES = frozenset(
    {
        "http", "code", "condition", "loop", "race", "sensor", "gate",
        "transform", "notify", "composio", "openclaw", "parse",
        "managed-agent", "agent", "trajectory-replay", "computer-use", "tool",
        "acp",
        # An accept step carries no prompt of its own; each judge brings a rubric.
        "accept",
    }
)

# Types that don't use an LLM model (skip model validation)
NON_LLM_TYPES = frozenset(
    {
        "http", "code", "condition", "loop", "race", "sensor",
        "transform", "notify", "composio", "openclaw", "parse",
        "managed-agent", "agent", "trajectory-replay", "computer-use", "tool",
        # An accept step's models live on its judges, not on step.model.
        "accept",
        # The model an ACP harness picks is its own business, not ours - it runs
        # against its own credentials. Without this, every acp step would fail
        # parsing on a model name we never validated in the first place.
        "acp",
    }
)

# Step types whose execution can spend money (a model call, an agent session,
# a paid connector or an x402 payment), and so may carry a per-step
# max_cost_usd. Composites (loop, race, sub_workflow, delegate, accept) are not
# here: their children carry their own caps, and accept has
# accept_config.max_cost_usd.
COSTED_STEP_TYPES = frozenset(
    {
        "standard",
        "llm",
        "classify",
        "browser",
        "computer-use",
        "agent",
        "managed-agent",
        "acp",
        "openclaw",
        "report",
        "http",
        "tool",
        "notify",
    }
)


def _parse_step_cost_cap(value: Any, step_id: Any) -> float | None:
    """Read a step's ``max_cost_usd``: a finite number, or absent.

    The range (negative) is checked in validate(); a value that is not a
    number at all cannot become a StepDefinition, so it fails here, naming
    the step.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"Step '{step_id}' max_cost_usd must be a number of US dollars, "
            f"got {value!r}"
        )
    cap = float(value)
    if math.isnan(cap) or math.isinf(cap):
        raise ValueError(f"Step '{step_id}' max_cost_usd must be finite, got {value!r}")
    return cap


@dataclass
class StepDefinition:
    """Definition of a single workflow step."""

    id: str
    prompt: str = ""
    depends_on: list[str] = field(default_factory=list)
    model: str = "sonnet"
    max_turns: int = 10
    timeout: int = 300
    parallel_over: str | None = None
    max_parallel: int = 0  # cap on concurrent fan-out items; 0 = unbounded
    output_schema: dict | None = None
    retry: RetryConfig | None = None
    fallback: FallbackConfig | None = None
    type: str = "standard"
    # "standard" | "approval" | "sub_workflow" | "llm" | "http"
    # | "code" | "condition" | "classify" | "loop" | "race"
    # | "sensor" | "gate" | "transform" | "notify" | "delegate"
    # | "browser" | "composio" | "managed-agent" | "agent"
    approval_config: ApprovalConfig | None = None
    autopilot: AutoPilotConfig | None = None
    sub_workflow: SubWorkflowConfig | None = None
    csv_output: CsvOutputConfig | None = None
    pdf_report: PdfReportConfig | None = None
    policies: list[str | PolicyDefinition] | None = None  # Policy refs or inline defs
    slo: SLOConfig | None = None
    model_pool: list[ModelPoolOption] | None = None
    tools: list[str] | None = None  # Tool connectors for this step (e.g. ["slack", "jira"])
    memory: StepMemoryConfig | None = None
    llm_config: LlmConfig | None = None
    http_config: HttpConfig | None = None
    code_config: CodeConfig | None = None
    tool_config: ToolConfig | None = None
    condition_config: ConditionConfig | None = None
    classify_config: ClassifyConfig | None = None
    loop_config: LoopConfig | None = None
    race_config: RaceConfig | None = None
    sensor_config: SensorConfig | None = None
    gate_config: GateConfig | None = None
    transform_config: TransformConfig | None = None
    notify_config: NotifyConfig | None = None
    delegate_config: DelegateConfig | None = None
    browser_config: BrowserConfig | None = None
    composio_config: ComposioConfig | None = None
    openclaw_config: OpenClawConfig | None = None
    parse_config: ParseConfig | None = None
    report_config: ReportConfig | None = None
    managed_agent_config: ManagedAgentConfig | None = None
    acp_config: AcpConfig | None = None
    accept_config: AcceptConfig | None = None
    trajectory_replay_config: dict | None = None
    computer_use_config: dict | None = None
    # Dynamic context retrieval before execution
    context_query: str = ""  # Search query to fetch relevant context
    context_source: str = "memory"  # "memory" | "web" | "files" | "custom"
    context_max_tokens: int = 2000  # Max tokens of context to inject
    # Token optimization: shrink step output before passing to dependents
    output_max_tokens: int = 0  # 0 = no limit, >0 = compact output before passing to dependents
    # How oversized text is shrunk once a token budget is exceeded:
    #   truncate  - cut at the budget (default; keeps the historical behaviour)
    #   head_tail - keep both ends, drop the middle (free, keeps conclusions)
    #   prune     - shorten long arrays and repeated lines (free, keeps shape)
    #   summarize - ask a model; costs a call, so point it at a local model
    context_strategy: str = "truncate"
    # Model used by the summarize strategy. Empty = the workflow default model.
    context_model: str = ""
    # Sandcastle Mesh: capabilities this step requires (e.g. ["gpu", "browser"]).
    # Empty = run locally as always. Non-empty = the dispatcher picks a live mesh
    # node whose capability manifest satisfies ALL entries (local node preferred).
    requires: list[str] = field(default_factory=list)
    # Step effect ledger (engine/effects.py). "" = the per-type default:
    # anything that spends money or changes the world memoizes, pure and
    # composite types stay live, and http splits on method (GET is live).
    #   memoize - claim the effect once per replay lineage, then reuse it
    #   live    - always re-execute; never consult or write the ledger
    replay: str = ""
    # What to do when a previous attempt claimed this effect and never reported
    # an outcome: "fail" (default - we do not know whether the POST landed, so
    # refuse to guess) or "retry" (the endpoint is genuinely idempotent).
    on_uncertain: str = "fail"
    # Per-step cost cap in USD across all attempts of this step; None or 0 =
    # no step cap (the run budget still applies). Only on COSTED_STEP_TYPES.
    # How hard it is depends on the type: docs/design/049-budget-enforcement.md
    max_cost_usd: float | None = None
    # Self-describing metadata
    responsibility: str = ""  # WHAT this step does in one sentence
    source_hint: str = ""  # WHY this step exists (business reason, ticket, who requested)
    owner: str = ""  # WHO is responsible for this step
    added_date: str = ""  # WHEN was this step added (YYYY-MM-DD)


VALID_CONTEXT_SOURCES = frozenset({"memory", "web", "files", "custom"})

VALID_RISK_LEVELS = frozenset({"minimal", "limited", "high", "unacceptable"})


@dataclass
class WorkflowDefinition:
    """Full workflow definition parsed from YAML."""

    name: str
    description: str
    default_model: str
    default_max_turns: int
    default_timeout: int
    steps: list[StepDefinition]
    input_schema: dict | None = None
    on_complete: CompletionConfig | None = None
    on_failure: FailureConfig | None = None
    schedule: str | None = None
    policies: list[PolicyDefinition] = field(default_factory=list)
    default_tools: list[str] = field(default_factory=list)  # Workflow-level default tools
    memory: MemoryConfig | None = None
    risk_level: str = "minimal"  # EU AI Act risk classification
    privacy: dict | None = None  # PrivacyRouter config (parsed from YAML privacy: block)

    def get_step(self, step_id: str) -> StepDefinition:
        """Get a step by its ID."""
        for step in self.steps:
            if step.id == step_id:
                return step
        raise ValueError(f"Step '{step_id}' not found in workflow '{self.name}'")

    def summary(self) -> str:
        """Generate human-readable workflow summary with responsibilities."""
        lines: list[str] = [f"{self.name}"]
        if self.description:
            lines.append(self.description.strip())
        lines.append("")
        lines.append("Steps:")
        for i, step in enumerate(self.steps, 1):
            deps = ""
            if step.depends_on:
                deps = f" (after: {', '.join(step.depends_on)})"
            lines.append(f"  {i}. [{step.type}] {step.id}{deps}")
            if step.responsibility:
                lines.append(f"     -> {step.responsibility}")
            if step.source_hint:
                lines.append(f"     Why: {step.source_hint}")
            if step.owner:
                lines.append(f"     Owner: {step.owner}")
            if step.added_date:
                lines.append(f"     Added: {step.added_date}")
            lines.append("")
        return "\n".join(lines)

    def owners(self) -> set[str]:
        """Return set of all step owners."""
        result: set[str] = set()
        for step in self.steps:
            if step.owner:
                result.add(step.owner)
        return result

    def health(self) -> dict:
        """Check metadata completeness.

        Returns dict with 'ok' (bool) and 'issues' (list of strings).
        """
        issues: list[str] = []
        total_fields = 0
        filled_fields = 0
        for step in self.steps:
            # Check responsibility
            total_fields += 1
            if step.responsibility:
                filled_fields += 1
            else:
                issues.append(f"Step '{step.id}' missing responsibility")
            # Check source_hint (only flag for non-trivial steps)
            total_fields += 1
            if step.source_hint:
                filled_fields += 1
            elif step.type not in ("transform", "notify"):
                issues.append(f"Step '{step.id}' missing source_hint")
            else:
                # Non-trivial check skipped, but still count as unfilled
                pass
            # Check owner
            total_fields += 1
            if step.owner:
                filled_fields += 1
            # Check added_date
            total_fields += 1
            if step.added_date:
                filled_fields += 1
        return {
            "ok": len(issues) == 0,
            "issues": issues,
            "total_fields": total_fields,
            "filled_fields": filled_fields,
        }


@dataclass
class ExecutionPlan:
    """Topologically sorted execution stages."""

    stages: list[list[str]]  # e.g. [["scrape"], ["enrich"], ["score"]]


def _resolve_env_vars(value: str) -> str:
    """Replace ${ENV_VAR} patterns with environment variable values.

    Returns empty string if any variable is unresolved, so callers
    can fall back to config defaults via `resolved or fallback`.
    """

    def _replace(match: re.Match) -> str:
        var_name = match.group(1)
        return os.environ.get(var_name, "")

    return re.sub(r"\$\{(\w+)\}", _replace, value)


def _normalize_compaction_strategy(value: object) -> str:
    """Coerce a configured context_strategy onto a known compaction strategy.

    Unknown values fall back to ``truncate`` rather than raising: a typo in a
    workflow should not stop a run, and truncate is what the engine did before
    the strategies existed.
    """
    from sandcastle.engine.compaction import STRATEGIES

    v = str(value or "truncate").strip().lower().replace("-", "_")
    if v not in STRATEGIES:
        logger.warning(
            "Unknown context_strategy %r; falling back to 'truncate'. Valid: %s",
            value,
            ", ".join(STRATEGIES),
        )
        return "truncate"
    return v


def _validate_context_source(source: str) -> str:
    """Validate context_source value."""
    if source not in VALID_CONTEXT_SOURCES:
        raise ValueError(
            f"Invalid context_source '{source}'. "
            f"Valid sources: {', '.join(sorted(VALID_CONTEXT_SOURCES))}"
        )
    return source


def _validate_replay_mode(value: object) -> str:
    """Validate the step-level ``replay:`` mode.

    Unknown values raise rather than falling back: a typo'd ``replay: memoise``
    silently meaning "live" would re-fire the very side effect the author was
    trying to guard.
    """
    from sandcastle.engine.effects import VALID_REPLAY_MODES

    v = str(value or "").strip().lower()
    if v not in VALID_REPLAY_MODES:
        raise ValueError(
            f"Invalid replay mode '{value}'. Valid modes: "
            f"{', '.join(sorted(m for m in VALID_REPLAY_MODES if m))}"
        )
    return v


def _validate_on_uncertain(value: object) -> str:
    """Validate the step-level ``on_uncertain:`` policy."""
    from sandcastle.engine.effects import VALID_ON_UNCERTAIN

    v = str(value or "fail").strip().lower()
    if v not in VALID_ON_UNCERTAIN:
        raise ValueError(
            f"Invalid on_uncertain '{value}'. Valid values: "
            f"{', '.join(sorted(VALID_ON_UNCERTAIN))}"
        )
    return v


def _parse_retry(data: dict | None) -> RetryConfig | None:
    """Parse retry configuration from YAML data."""
    if data is None:
        return None
    return RetryConfig(
        max_attempts=data.get("max_attempts", 3),
        backoff=data.get("backoff", "exponential"),
        on_failure=data.get("on_failure", "abort"),
    )


def _parse_fallback(data: dict | None) -> FallbackConfig | None:
    """Parse fallback configuration from YAML data."""
    if data is None:
        return None
    return FallbackConfig(
        prompt=data.get("prompt", ""),
        model=data.get("model", "haiku"),
    )


def _parse_approval_config(data: dict | None) -> ApprovalConfig | None:
    """Parse approval configuration from YAML data."""
    if data is None:
        return None
    show_images = data.get("show_images")
    if isinstance(show_images, str):
        show_images = [show_images]
    return ApprovalConfig(
        message=data.get("message", ""),
        show_data=data.get("show_data"),
        show_images=show_images,
        timeout_hours=data.get("timeout_hours"),
        on_timeout=data.get("on_timeout", "abort"),
        allow_edit=data.get("allow_edit", False),
    )


def _parse_autopilot_config(data: dict | None) -> AutoPilotConfig | None:
    """Parse autopilot configuration from YAML data."""
    if data is None:
        return None
    variants = []
    for v in data.get("variants", []):
        variants.append(
            VariantConfig(
                id=v.get("id", ""),
                model=v.get("model"),
                prompt=v.get("prompt"),
                max_turns=v.get("max_turns"),
            )
        )

    eval_data = data.get("evaluation")
    evaluation = None
    if eval_data:
        evaluation = EvaluationConfig(
            method=eval_data.get("method", "llm_judge"),
            criteria=eval_data.get("criteria", ""),
        )

    return AutoPilotConfig(
        enabled=data.get("enabled", False),
        optimize_for=data.get("optimize_for", "quality"),
        variants=variants,
        evaluation=evaluation,
        sample_rate=data.get("sample_rate", 1.0),
        min_samples=data.get("min_samples", 10),
        auto_deploy=data.get("auto_deploy", True),
        quality_threshold=data.get("quality_threshold", 0.7),
    )


def _parse_sub_workflow_config(data: dict | None) -> SubWorkflowConfig | None:
    """Parse sub-workflow configuration from YAML data."""
    if data is None:
        return None
    return SubWorkflowConfig(
        workflow=data.get("workflow", ""),
        input_mapping=data.get("input_mapping", {}),
        output_mapping=data.get("output_mapping", {}),
        parallel_over=data.get("parallel_over"),
        max_concurrent=data.get("max_concurrent", 5),
        timeout=data.get("timeout", 600),
    )


def _parse_policy_pattern(data: dict) -> PolicyPattern:
    """Parse a single policy pattern from YAML data."""
    return PolicyPattern(
        type=data.get("type", "regex"),
        pattern=data.get("pattern"),
    )


def _parse_policy_trigger(data: dict) -> PolicyTrigger:
    """Parse a policy trigger from YAML data."""
    patterns = None
    if "patterns" in data:
        patterns = [_parse_policy_pattern(p) for p in data["patterns"]]
    return PolicyTrigger(
        type=data.get("type", "condition"),
        patterns=patterns,
        expression=data.get("expression"),
    )


def _parse_policy_action(data: dict) -> PolicyAction:
    """Parse a policy action from YAML data."""
    return PolicyAction(
        type=data.get("type", "log"),
        replacement=data.get("replacement"),
        apply_to=data.get("apply_to"),
        approval_config=data.get("approval_config"),
        message=data.get("message"),
        notify=data.get("notify"),
    )


def _parse_policy(data: dict) -> PolicyDefinition:
    """Parse a single policy definition from YAML data."""
    return PolicyDefinition(
        id=data["id"],
        trigger=_parse_policy_trigger(data.get("trigger", {})),
        action=_parse_policy_action(data.get("action", {})),
        description=data.get("description"),
        severity=data.get("severity", "medium"),
    )


def _parse_step_policies(
    data: list | None,
) -> list[str | PolicyDefinition] | None:
    """Parse step-level policies (can be references or inline definitions)."""
    if data is None:
        return None
    result: list[str | PolicyDefinition] = []
    for item in data:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict) and "id" in item:
            result.append(_parse_policy(item))
        elif isinstance(item, dict):
            # Inline policy without explicit id
            item.setdefault("id", f"inline-{len(result)}")
            result.append(_parse_policy(item))
    return result


def _parse_slo_config(data: dict | None) -> SLOConfig | None:
    """Parse SLO configuration from YAML data."""
    if data is None:
        return None
    return SLOConfig(
        quality_min=data.get("quality_min", 0.6),
        cost_max_usd=data.get("cost_max_usd", 0.20),
        latency_max_seconds=data.get("latency_max_seconds", 120),
        optimize_for=data.get("optimize_for", "balanced"),
    )


def _parse_csv_output(data: dict | None) -> CsvOutputConfig | None:
    """Parse CSV output configuration from YAML data."""
    if data is None:
        return None
    return CsvOutputConfig(
        directory=data.get("directory", "./output"),
        mode=data.get("mode", "new_file"),
        filename=data.get("filename", ""),
    )


def _parse_pdf_report(data: dict | None) -> PdfReportConfig | None:
    """Parse PDF report configuration from YAML data."""
    if data is None:
        return None
    return PdfReportConfig(
        directory=data.get("directory", "./output"),
        language=data.get("language", "en"),
        filename=data.get("filename", ""),
    )


def _parse_report_config(data: dict | None) -> ReportConfig | None:
    """Parse report step configuration from YAML data."""
    if data is None:
        return None
    return ReportConfig(
        template=data.get("template", "research-report"),
        format=data.get("format", "pdf"),
        theme=data.get("theme", "professional"),
        title=data.get("title", ""),
        subtitle=data.get("subtitle", ""),
        author=data.get("author", ""),
        logo_url=data.get("logo_url", ""),
        accent_color=data.get("accent_color", "#f59e0b"),
        include_toc=data.get("include_toc", True),
        include_page_numbers=data.get("include_page_numbers", True),
        paper_size=data.get("paper_size", "A4"),
    )


def _parse_model_pool(data) -> list[ModelPoolOption] | None:
    """Parse model pool from YAML data.

    Accepts a list of dicts or the string "auto" for default pool.
    """
    if data is None:
        return None
    if data == "auto":
        return [
            ModelPoolOption(id="fast-cheap", model="haiku", max_turns=5),
            ModelPoolOption(id="balanced", model="sonnet", max_turns=10),
            ModelPoolOption(id="thorough", model="opus", max_turns=20),
            ModelPoolOption(id="minimax-m2.5", model="minimax/m2.5", max_turns=15),
            ModelPoolOption(id="openai-codex-mini", model="openai/codex-mini", max_turns=10),
        ]
    if isinstance(data, list):
        return [
            ModelPoolOption(
                id=item.get("id", f"option-{i}"),
                model=item.get("model", "sonnet"),
                max_turns=item.get("max_turns", 10),
            )
            for i, item in enumerate(data)
        ]
    return None


def _parse_step_memory(data) -> StepMemoryConfig | None:
    """Parse step-level memory configuration from YAML data."""
    if data is None:
        return None
    if isinstance(data, bool):
        return StepMemoryConfig(read=data, write=data)
    return StepMemoryConfig(
        read=data.get("read", True),
        write=data.get("write", False),
        admit_threshold=float(data.get("admit_threshold", 0.0)),
    )


def _parse_memory_config(data) -> MemoryConfig | None:
    """Parse workflow-level memory configuration from YAML data."""
    if data is None:
        return None
    return MemoryConfig(
        agent=data.get("agent", ""),
        scope=data.get("scope", "workflow"),
        auto_inject=data.get("auto_inject", True),
        max_inject=data.get("max_inject", 10),
        max_age_days=int(data.get("max_age_days", 0)),
        admit_threshold=float(data.get("admit_threshold", 0.0)),
        graph=data.get("graph", False),
        enrich=data.get("enrich", True),
        conflict_check=data.get("conflict_check", True),
    )


def _parse_requires(data: object) -> list[str]:
    """Coerce a step's ``requires`` field to a normalized list of capability strings.

    Accepts a YAML list (``requires: [gpu, browser]``) or a single scalar
    (``requires: gpu``). Entries are lowercased and stripped; empty entries are
    dropped. Backward compatible: missing/None yields [] (= run locally).
    """
    if data is None:
        return []
    items = data if isinstance(data, list) else [data]
    out: list[str] = []
    for item in items:
        cap = str(item).strip().lower()
        if cap and cap not in out:
            out.append(cap)
    return out


def _parse_llm_config(data: dict | None) -> LlmConfig | None:
    """Parse LLM step configuration from YAML data."""
    if data is None:
        return None
    temperature = data.get("temperature")
    if temperature is not None:
        try:
            temperature = float(temperature)
        except (TypeError, ValueError) as exc:
            raise ValueError("llm_config.temperature must be a number between 0 and 2") from exc
        if not 0 <= temperature <= 2:
            raise ValueError("llm_config.temperature must be between 0 and 2")

    max_tokens = data.get("max_tokens")
    if max_tokens is not None:
        if isinstance(max_tokens, bool):
            raise ValueError("llm_config.max_tokens must be a positive integer")
        try:
            parsed_max_tokens = int(max_tokens)
        except (TypeError, ValueError) as exc:
            raise ValueError("llm_config.max_tokens must be a positive integer") from exc
        if parsed_max_tokens <= 0 or (
            isinstance(max_tokens, float) and not max_tokens.is_integer()
        ):
            raise ValueError("llm_config.max_tokens must be a positive integer")
        max_tokens = parsed_max_tokens

    return LlmConfig(
        system_prompt=data.get("system_prompt", ""),
        temperature=temperature,
        max_tokens=max_tokens,
    )


def _parse_payment_config(data: Any) -> PaymentConfig | None:
    """Parse ``http_config.payment`` from YAML data.

    Types are coerced rather than trusted: these values gate a wallet. A
    ``max_payment_usd`` that YAML delivered as the string "0.05" must still
    compare as a number, and a cap that cannot be parsed is treated as absent
    (so the global cap applies) rather than as infinity.
    """
    if data is None:
        return None
    if isinstance(data, bool):
        # `payment: true` is the short form of `payment: {pay: true}`.
        return PaymentConfig(pay=data)
    if not isinstance(data, dict):
        return PaymentConfig()

    raw_cap = data.get("max_payment_usd")
    try:
        cap = None if raw_cap is None else float(raw_cap)
    except (TypeError, ValueError):
        cap = None
    return PaymentConfig(
        pay=bool(data.get("pay", False)),
        max_payment_usd=cap,
        networks=_str_list(data.get("networks")),
    )


def _parse_int_field(value: Any, default: int, name: str) -> int:
    """Read an integer workflow field; ``None`` means the default.

    A non-integer value raises a ValueError naming the field, instead of the
    bare ``int()`` error a workflow author cannot place.
    """
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {value!r}") from exc


def _parse_http_config(data: dict | None) -> HttpConfig | None:
    """Parse HTTP step configuration from YAML data."""
    if data is None:
        return None
    return HttpConfig(
        url=data.get("url", ""),
        method=data.get("method", "GET"),
        headers=data.get("headers", {}),
        body=data.get("body"),
        auth=data.get("auth"),
        value_map=data.get("value_map"),
        cost_per_call=float(data.get("cost_per_call", 0.0)),
        fail_on_error=bool(data.get("fail_on_error", True)),
        payment=_parse_payment_config(data.get("payment")),
        parse=str(data.get("parse", "") or ""),
        max_chars=_parse_int_field(data.get("max_chars"), 5000, "http_config.max_chars"),
    )


def _parse_code_config(data: dict | None) -> CodeConfig | None:
    """Parse code step configuration from YAML data."""
    if data is None:
        return None
    return CodeConfig(
        code=data.get("code", ""),
        language=data.get("language", "python"),
    )


def _parse_tool_config(data: dict | None) -> ToolConfig | None:
    """Parse tool connector step configuration from YAML data."""
    if data is None:
        return None
    args = data.get("arguments", [])
    if not isinstance(args, list):
        args = [args]
    return ToolConfig(
        tool=data.get("tool", ""),
        function=data.get("function", ""),
        arguments=args,
        cost_per_call=float(data.get("cost_per_call", 0.0)),
    )


def _parse_condition_config(data: dict | None) -> ConditionConfig | None:
    """Parse condition step configuration from YAML data."""
    if data is None:
        return None
    return ConditionConfig(
        expression=data.get("expression", ""),
        then_steps=data.get("then", []),
        else_steps=data.get("else", []),
    )


def _parse_classify_config(data: dict | None) -> ClassifyConfig | None:
    """Parse classify step configuration from YAML data."""
    if data is None:
        return None
    return ClassifyConfig(
        categories=data.get("categories", []),
        input=data.get("input", ""),
        model=data.get("model", "haiku"),
        branches=data.get("branches", {}),
    )


def _parse_loop_config(data: dict | None) -> LoopConfig | None:
    """Parse loop step configuration from YAML data."""
    if data is None:
        return None
    return LoopConfig(
        over=data.get("over", ""),
        step_ids=data.get("step_ids", []),
        max_iterations=data.get("max_iterations", 100),
        until=data.get("until"),
    )


def _parse_race_config(data: dict | None) -> RaceConfig | None:
    """Parse race step configuration from YAML data."""
    if data is None:
        return None
    return RaceConfig(
        branches=data.get("branches", []),
        validator=data.get("validator"),
    )


def _parse_sensor_config(data: dict | None) -> SensorConfig | None:
    """Parse sensor step configuration from YAML data."""
    if data is None:
        return None
    return SensorConfig(
        url=data.get("url", ""),
        check_interval=data.get("check_interval", 30),
        timeout=data.get("timeout", 1800),
        condition=data.get("condition", ""),
        method=data.get("method", "GET"),
        headers=data.get("headers", {}),
    )


def _parse_gate_config(data: dict | None) -> GateConfig | None:
    """Parse gate step configuration from YAML data."""
    if data is None:
        return None
    return GateConfig(
        strategies=data.get("strategies", []),
        fail_on_reject=bool(data.get("fail_on_reject", True)),
    )


def _parse_transform_config(data: dict | None) -> TransformConfig | None:
    """Parse transform step configuration from YAML data."""
    if data is None:
        return None
    return TransformConfig(
        template=data.get("template", ""),
    )


def _parse_notify_config(data: dict | None) -> NotifyConfig | None:
    """Parse notify step configuration from YAML data."""
    if data is None:
        return None
    return NotifyConfig(
        service=data.get("service", ""),
        channel=data.get("channel", ""),
        message=data.get("message", ""),
        subject=data.get("subject", "Sandcastle notification"),
        dry_run=bool(data.get("dry_run", False)),
    )


def _parse_delegate_config(data: dict | None) -> DelegateConfig | None:
    """Parse delegate step configuration from YAML data."""
    if data is None:
        return None
    return DelegateConfig(
        workflow=data.get("workflow", ""),
        task_description=data.get("task_description", ""),
        timeout=data.get("timeout", 3600),
    )


def _parse_browser_config(data: dict | None) -> BrowserConfig | None:
    """Parse browser step configuration from YAML data."""
    if data is None:
        return None
    return BrowserConfig(
        mode=data.get("mode", "playwright"),
        start_url=data.get("start_url", ""),
        viewport_width=data.get("viewport_width", 1280),
        viewport_height=data.get("viewport_height", 720),
        timeout_seconds=data.get("timeout_seconds", 120),
        wait_after_action=data.get("wait_after_action", 0.5),
        screenshot_on_error=data.get("screenshot_on_error", True),
        headless=data.get("headless", True),
        credentials_env=data.get("credentials_env", ""),
        max_actions=data.get("max_actions", 100),
        capture_screenshots=data.get("capture_screenshots", False),
        output_schema=data.get("output_schema"),
        captcha_strategy=data.get("captcha_strategy", "pause"),
    )


def _parse_composio_config(data: dict | None) -> ComposioConfig | None:
    """Parse Composio configuration from YAML data."""
    if data is None:
        return None
    return ComposioConfig(
        action=data.get("action", ""),
        params=data.get("params", {}),
        connected_account_id=data.get("connected_account_id", ""),
        app=data.get("app", ""),
    )


def _parse_openclaw_config(data: dict | None) -> OpenClawConfig | None:
    """Parse OpenClaw gateway configuration from YAML data."""
    if data is None:
        return None
    return OpenClawConfig(
        gateway_url=data.get("gateway_url", ""),
        message=data.get("message", ""),
        skills=data.get("skills", []),
        api_token=data.get("api_token", ""),
        timeout_seconds=data.get("timeout_seconds", 300),
        cost_per_call=float(data.get("cost_per_call", 0.0)),
    )


def _str_list(value: Any) -> list[str]:
    """Coerce a YAML scalar or sequence into a list of strings."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _str_dict(value: Any) -> dict:
    """Coerce a YAML mapping into ``dict[str, str]``; anything else is empty."""
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def _parse_acp_config(data: dict | None) -> AcpConfig | None:
    """Parse ``acp_config`` from YAML data.

    Types are coerced explicitly rather than trusted, because these values reach
    a subprocess spawn and a permission decision. A YAML author writing
    ``args: "--acp"`` means one argument, not four characters.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        return AcpConfig()
    rules = data.get("permission_rules")
    return AcpConfig(
        command=str(data.get("command", "") or ""),
        args=_str_list(data.get("args")),
        agent=str(data.get("agent", "") or ""),
        env=_str_dict(data.get("env")),
        env_passthrough=_str_list(data.get("env_passthrough")),
        cwd=str(data.get("cwd", "") or ""),
        additional_directories=_str_list(data.get("additional_directories")),
        mcp_servers=list(data.get("mcp_servers") or []),
        mode=str(data.get("mode", "") or ""),
        config_options=_str_dict(data.get("config_options")),
        message=str(data.get("message", "") or ""),
        permission=str(data.get("permission", "reject") or "reject"),
        permission_rules=[r for r in rules if isinstance(r, dict)] if isinstance(rules, list) else [],
        filesystem=str(data.get("filesystem", "none") or "none"),
        terminal=bool(data.get("terminal", False)),
        elicitation=str(data.get("elicitation", "decline") or "decline"),
        timeout=int(data.get("timeout", 900) or 900),
        idle_timeout=int(data.get("idle_timeout", 180) or 0),
        max_output_chars=int(data.get("max_output_chars", 200000) or 0),
        cost_per_call=float(data.get("cost_per_call", 0.0) or 0.0),
        protocol_version=int(data.get("protocol_version", 1) or 1),
        strict_version=bool(data.get("strict_version", True)),
        output_format=str(data.get("output_format", "text") or "text"),
        include_thoughts=bool(data.get("include_thoughts", False)),
        include_tool_calls=bool(data.get("include_tool_calls", True)),
    )


def _parse_accept_config(data: dict | None) -> AcceptConfig | None:
    """Parse ``accept_config`` from YAML data.

    ``target:`` is accepted as the singular spelling of ``targets:`` - judging
    one step is the common case, and the plural reads badly there.

    Checks are built as ``eval.AssertionDef`` rather than a new assertion type,
    because ``eval.check_assertion`` is a pure async function over a value and
    already implements every deterministic check an accept step needs.
    """
    if data is None:
        return None
    if not isinstance(data, dict):
        return AcceptConfig()

    from sandcastle.engine.eval import AssertionDef

    targets = _str_list(data.get("targets")) or _str_list(data.get("target"))

    checks: list = []
    for entry in data.get("checks") or []:
        if not isinstance(entry, dict):
            continue
        checks.append(
            AssertionDef(
                type=str(entry.get("type", "") or ""),
                value=entry.get("value"),
                criteria=str(entry.get("criteria", "") or ""),
                threshold=float(entry.get("threshold", 0.7) or 0.7),
                step=entry.get("step"),
            )
        )

    judges: list[AcceptJudge] = []
    for index, entry in enumerate(data.get("judges") or []):
        if not isinstance(entry, dict):
            continue
        judges.append(
            AcceptJudge(
                rubric=str(entry.get("rubric", "") or ""),
                model=str(entry.get("model", "haiku") or "haiku"),
                name=str(entry.get("name", "") or "judge_%d" % (index + 1)),
                max_tokens=int(entry.get("max_tokens", 512) or 512),
            )
        )

    timeout_hours = data.get("timeout_hours")
    default_message = "Accept gate needs a human verdict"
    return AcceptConfig(
        targets=targets,
        checks=checks,
        judges=judges,
        quorum=int(data.get("quorum", 0) or 0),
        on_reject=str(data.get("on_reject", "fail") or "fail"),
        max_rounds=int(data.get("max_rounds", 1) or 1),
        max_cost_usd=float(data.get("max_cost_usd", 0.0) or 0.0),
        fail_on_reject=bool(data.get("fail_on_reject", True)),
        escalation_message=str(
            data.get("escalation_message", default_message) or default_message
        ),
        timeout_hours=float(timeout_hours) if timeout_hours is not None else None,
        on_timeout=str(data.get("on_timeout", "abort") or "abort"),
    )


def _parse_managed_agent_config(data: dict | None) -> ManagedAgentConfig | None:
    """Parse Managed Agent / universal agent configuration from YAML data.

    Accepts both ``managed_agent_config`` and ``agent_config`` keys.
    The ``template`` key is treated as an alias for ``agent_template``
    (useful for the shorter ``type: agent`` syntax).
    """
    if data is None:
        return None
    tools = data.get("tools_enabled")
    if tools is not None and not isinstance(tools, list):
        tools = [str(tools)]
    packages = data.get("packages")
    if packages is not None and not isinstance(packages, list):
        packages = [str(packages)]
    shared = data.get("shared_files")
    if shared is not None and not isinstance(shared, list):
        shared = [str(shared)]
    # fallback_template accepts a single template name (str) or a list of names
    fb = data.get("fallback_template", "")
    if isinstance(fb, list):
        fb = [str(x) for x in fb]
    return ManagedAgentConfig(
        agent_id=data.get("agent_id", ""),
        environment_id=data.get("environment_id", ""),
        message=data.get("message", ""),
        timeout=data.get("timeout", 600),
        model=data.get("model", "claude-sonnet-4-6"),
        tools_enabled=tools,
        stream=data.get("stream", True),
        system_prompt=data.get("system_prompt", ""),
        packages=packages,
        network_access=data.get("network_access", True),
        agent_template=data.get("agent_template", "") or data.get("template", ""),
        describe=data.get("describe", ""),
        output_format=data.get("output_format", "text"),
        shared_files=shared,
        fallback_template=fb,
        runtime=data.get("runtime", "auto"),
        temperature=data.get("temperature"),
        max_tokens=data.get("max_tokens"),
        thinking_budget=data.get("thinking_budget"),
        memory_stores=(
            [str(s) for s in data["memory_stores"]]
            if isinstance(data.get("memory_stores"), list)
            else None
        ),
        multiagent=(
            dict(data["multiagent"])
            if isinstance(data.get("multiagent"), dict)
            else None
        ),
        outcomes=(
            [dict(o) for o in data["outcomes"] if isinstance(o, dict)]
            if isinstance(data.get("outcomes"), list)
            else None
        ),
    )


def _parse_parse_config(data: dict | None) -> ParseConfig | None:
    """Parse document parsing step configuration from YAML data."""
    if data is None:
        return None
    return ParseConfig(
        output=data.get("output", "markdown"),
        pages=data.get("pages"),
        ocr=bool(data.get("ocr", False)),
        ocr_engine=data.get("ocr_engine", "auto"),
        languages=data.get("languages"),
    )


def _parse_step(data: dict, defaults: dict) -> StepDefinition:
    """Parse a single step definition from YAML data."""
    if not isinstance(data, dict):
        raise ValueError(
            f"Each step must be a mapping, got {type(data).__name__}: {str(data)[:100]}"
        )
    if "id" not in data or not data["id"]:
        raise ValueError("Every step must have a non-empty 'id' field")
    if not isinstance(data["id"], str):
        raise ValueError(f"Step 'id' must be a string, got {type(data['id']).__name__}")
    step_type = data.get("type", "standard")
    # Approval steps don't require a prompt - use message as fallback
    prompt = data.get("prompt", "")
    if step_type == "approval" and not prompt:
        ac = data.get("approval_config", {})
        prompt = ac.get("message", "Approval required")
    # Sub-workflow steps don't require a prompt
    if step_type == "sub_workflow" and not prompt:
        sw = data.get("sub_workflow", {})
        prompt = f"Sub-workflow: {sw.get('workflow', 'unknown')}"
    # Non-prompt types get a placeholder prompt
    if step_type in NON_PROMPT_TYPES and not prompt:
        prompt = f"{step_type} step"

    # Parse SLO config
    slo = _parse_slo_config(data.get("slo"))
    model_pool = _parse_model_pool(data.get("model_pool"))

    # If step has SLO but no model_pool, default to auto
    if slo and not model_pool:
        model_pool = _parse_model_pool("auto")

    # Coerce depends_on to list of strings. YAML may parse bare numbers
    # as integers (e.g. ``depends_on: [1]``), which would crash downstream
    # set operations and dict lookups that expect string step IDs.
    raw_deps = data.get("depends_on", [])
    if not isinstance(raw_deps, list):
        raw_deps = [raw_deps] if raw_deps is not None else []
    depends_on = [str(d) for d in raw_deps]

    return StepDefinition(
        id=data["id"],
        prompt=prompt,
        depends_on=depends_on,
        model=data.get("model", defaults.get("model", "sonnet")),
        max_turns=data.get("max_turns", defaults.get("max_turns", 10)),
        timeout=data.get("timeout", defaults.get("timeout", 300)),
        parallel_over=data.get("parallel_over"),
        max_parallel=_parse_int_field(data.get("max_parallel"), 0, "max_parallel"),
        output_schema=data.get("output_schema"),
        retry=_parse_retry(data.get("retry")),
        fallback=_parse_fallback(data.get("fallback")),
        type=step_type,
        approval_config=_parse_approval_config(data.get("approval_config")),
        autopilot=_parse_autopilot_config(data.get("autopilot")),
        sub_workflow=_parse_sub_workflow_config(data.get("sub_workflow")),
        csv_output=_parse_csv_output(data.get("csv_output")),
        pdf_report=_parse_pdf_report(data.get("pdf_report")),
        policies=_parse_step_policies(data.get("policies")),
        slo=slo,
        model_pool=model_pool,
        tools=data.get("tools"),
        memory=_parse_step_memory(data.get("memory")),
        llm_config=_parse_llm_config(data.get("llm_config")),
        http_config=_parse_http_config(data.get("http_config")),
        code_config=_parse_code_config(data.get("code_config")),
        tool_config=_parse_tool_config(data.get("tool_config")),
        condition_config=_parse_condition_config(data.get("condition_config")),
        classify_config=_parse_classify_config(data.get("classify_config")),
        loop_config=_parse_loop_config(data.get("loop_config")),
        race_config=_parse_race_config(data.get("race_config")),
        sensor_config=_parse_sensor_config(data.get("sensor_config")),
        gate_config=_parse_gate_config(data.get("gate_config")),
        transform_config=_parse_transform_config(data.get("transform_config")),
        notify_config=_parse_notify_config(data.get("notify_config")),
        delegate_config=_parse_delegate_config(data.get("delegate_config")),
        browser_config=_parse_browser_config(data.get("browser_config")),
        composio_config=_parse_composio_config(data.get("composio_config")),
        openclaw_config=_parse_openclaw_config(data.get("openclaw_config")),
        parse_config=_parse_parse_config(data.get("parse_config")),
        report_config=_parse_report_config(data.get("report_config")),
        managed_agent_config=_parse_managed_agent_config(
            data.get("managed_agent_config") if "managed_agent_config" in data
            else data.get("agent_config")
        ),
        acp_config=_parse_acp_config(data.get("acp_config")),
        accept_config=_parse_accept_config(data.get("accept_config")),
        trajectory_replay_config=(
            dict(data["trajectory_replay_config"])
            if isinstance(data.get("trajectory_replay_config"), dict)
            else None
        ),
        computer_use_config=(
            dict(data["computer_use_config"])
            if isinstance(data.get("computer_use_config"), dict)
            else None
        ),
        # Dynamic context retrieval
        context_query=data.get("context_query", ""),
        context_source=_validate_context_source(data.get("context_source", "memory")),
        context_max_tokens=data.get("context_max_tokens", 2000),
        # Token optimization
        output_max_tokens=data.get("output_max_tokens", 0),
        context_strategy=_normalize_compaction_strategy(data.get("context_strategy", "truncate")),
        context_model=data.get("context_model", ""),
        # Sandcastle Mesh capability requirements (coerce to list[str])
        requires=_parse_requires(data.get("requires")),
        # Step effect ledger
        replay=_validate_replay_mode(data.get("replay", "")),
        on_uncertain=_validate_on_uncertain(data.get("on_uncertain", "fail")),
        max_cost_usd=_parse_step_cost_cap(data.get("max_cost_usd"), data["id"]),
        # Self-describing metadata
        responsibility=data.get("responsibility", ""),
        source_hint=data.get("source_hint", ""),
        owner=data.get("owner", ""),
        added_date=data.get("added_date", ""),
    )


def _parse_raw(data: dict) -> WorkflowDefinition:
    """Parse a raw YAML dict into a WorkflowDefinition."""
    if "name" not in data:
        raise ValueError("Workflow YAML must have a 'name' field")
    default_model = data.get("default_model", "sonnet")
    default_max_turns = data.get("default_max_turns", 10)
    default_timeout = data.get("default_timeout", 300)

    defaults = {
        "model": default_model,
        "max_turns": default_max_turns,
        "timeout": default_timeout,
    }

    raw_steps = data.get("steps", [])
    if not isinstance(raw_steps, list):
        raise ValueError(f"Workflow 'steps' must be a list, got {type(raw_steps).__name__}")
    steps = [_parse_step(s, defaults) for s in raw_steps]

    on_complete = None
    if "on_complete" in data:
        oc = data["on_complete"]
        on_complete = CompletionConfig(
            webhook=(_resolve_env_vars(oc["webhook"]) if oc.get("webhook") else None),
            storage_path=oc.get("storage_path"),
        )

    on_failure = None
    if "on_failure" in data:
        of = data["on_failure"]
        on_failure = FailureConfig(
            dead_letter=of.get("dead_letter", False),
            webhook=(_resolve_env_vars(of["webhook"]) if of.get("webhook") else None),
        )

    global_policies = [_parse_policy(p) for p in data.get("policies", [])]

    return WorkflowDefinition(
        name=data["name"],
        description=data.get("description", ""),
        default_model=default_model,
        default_max_turns=default_max_turns,
        default_timeout=default_timeout,
        steps=steps,
        input_schema=data.get("input_schema"),
        on_complete=on_complete,
        on_failure=on_failure,
        schedule=data.get("schedule"),
        policies=global_policies,
        default_tools=data.get("default_tools", []),
        memory=_parse_memory_config(data.get("memory")),
        risk_level=data.get("risk_level", "minimal"),
        privacy=data.get("privacy") if isinstance(data.get("privacy"), dict) else None,
    )


def parse(yaml_path: str) -> WorkflowDefinition:
    """Parse a workflow YAML file into a WorkflowDefinition."""
    path = Path(yaml_path)
    with path.open() as f:
        data = yaml.safe_load(f)
    if data is None:
        raise ValueError(f"Workflow YAML file is empty: {yaml_path}")
    if not isinstance(data, dict):
        raise ValueError(
            f"Workflow YAML must be a mapping, got {type(data).__name__} in {yaml_path}"
        )
    return _parse_raw(data)


_MAX_YAML_SIZE = 1024 * 1024  # 1MB limit for workflow YAML


def parse_yaml_string(yaml_content: str) -> WorkflowDefinition:
    """Parse a workflow from a YAML string (for API submissions)."""
    if not yaml_content or not yaml_content.strip():
        raise ValueError("Workflow YAML content is empty")
    if len(yaml_content) > _MAX_YAML_SIZE:
        raise ValueError(
            f"Workflow YAML too large ({len(yaml_content)} bytes, max {_MAX_YAML_SIZE})"
        )
    try:
        data = yaml.safe_load(yaml_content)
    except yaml.YAMLError as e:
        # Surface the exact line/column instead of a generic 422 downstream.
        mark = getattr(e, "problem_mark", None)
        if mark is not None:
            detail = getattr(e, "problem", None) or str(e)
            raise ValueError(
                f"Invalid workflow YAML at line {mark.line + 1}, column {mark.column + 1}: {detail}"
            ) from e
        raise ValueError(f"Invalid workflow YAML: {e}") from e
    if data is None:
        raise ValueError("Workflow YAML parsed to None (empty document)")
    if not isinstance(data, dict):
        raise ValueError(f"Workflow YAML must be a mapping, got {type(data).__name__}")
    return _parse_raw(data)


def _validate_http_payment(step: StepDefinition) -> list[str]:
    """Validate ``http_config.payment``.

    Only two things can be wrong at parse time; everything else about a payment
    is a runtime policy decision made against the server's actual requirements.
    """
    cfg = step.http_config
    payment = getattr(cfg, "payment", None) if cfg else None
    if payment is None or not payment.pay:
        return []

    errors: list[str] = []
    if payment.max_payment_usd is not None and payment.max_payment_usd <= 0:
        errors.append(
            f"HTTP step '{step.id}': http_config.payment.max_payment_usd must be "
            "greater than 0"
        )
    if (getattr(step, "replay", "") or "").strip().lower() == "live":
        # "live" means re-execute on every replay. On a paying step that means
        # re-pay on every replay, which contradicts the one guarantee the
        # effect ledger exists to provide. Refused rather than silently
        # overridden, so the trade-off is never made behind the author's back.
        errors.append(
            f"HTTP step '{step.id}': replay: live cannot be combined with "
            "http_config.payment.pay - a paid step must memoize, or it re-pays "
            "on every replay"
        )
    return errors


VALID_HTTP_PARSE_MODES = {"", "feed"}


def _validate_http_response_options(step: StepDefinition) -> list[str]:
    """Validate ``http_config.parse`` and ``http_config.max_chars``."""
    cfg = step.http_config
    if cfg is None:
        return []
    errors: list[str] = []
    if cfg.parse not in VALID_HTTP_PARSE_MODES:
        errors.append(
            f"HTTP step '{step.id}': http_config.parse must be 'feed' or omitted, "
            f"got '{cfg.parse}'"
        )
    if not 1 <= cfg.max_chars <= 1_000_000:
        errors.append(
            f"HTTP step '{step.id}': http_config.max_chars must be between 1 and 1000000"
        )
    return errors


def validate(workflow: WorkflowDefinition) -> list[str]:
    """Validate a workflow definition. Returns list of error messages (empty = valid)."""
    errors: list[str] = []

    if not workflow.name:
        errors.append("Workflow name is required")
    elif len(workflow.name) > 200:
        errors.append(f"Workflow name too long ({len(workflow.name)} chars, max 200)")

    # Validate EU AI Act risk level
    if workflow.risk_level not in VALID_RISK_LEVELS:
        errors.append(
            f"Invalid risk_level '{workflow.risk_level}'. "
            f"Must be one of: {', '.join(sorted(VALID_RISK_LEVELS))}"
        )
    elif workflow.risk_level == "unacceptable":
        errors.append(
            "Unacceptable risk workflows cannot be executed under EU AI Act"
        )
    elif workflow.risk_level == "high":
        has_approval = any(s.type == "approval" for s in workflow.steps)
        if not has_approval:
            errors.append(
                "High-risk workflow has no approval step. "
                "EU AI Act requires human oversight for high-risk AI systems."
            )

    if not workflow.steps:
        errors.append("Workflow must have at least one step")
    elif len(workflow.steps) > 500:
        errors.append(
            f"Workflow has too many steps ({len(workflow.steps)}, max 500)"
        )

    step_ids = {s.id for s in workflow.steps}
    _STEP_ID_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_\-]{0,99}$")

    # Check for duplicate step IDs and validate format
    seen: set[str] = set()
    for step in workflow.steps:
        if step.id in seen:
            errors.append(f"Duplicate step ID: '{step.id}'")
        seen.add(step.id)
        if not _STEP_ID_RE.match(step.id):
            errors.append(
                f"Step ID '{step.id}' is invalid. Must be 1-100 chars, "
                "alphanumeric/underscore/hyphen, starting with alphanumeric or underscore"
            )

    # Check depends_on references
    for step in workflow.steps:
        for dep in step.depends_on:
            if not isinstance(dep, str):
                errors.append(
                    f"Step '{step.id}' depends_on contains non-string value: {dep!r}"
                )
            elif dep not in step_ids:
                errors.append(f"Step '{step.id}' depends on unknown step '{dep}'")

    # Check implicit template references to nonexistent steps
    for step in workflow.steps:
        for text in _collect_step_template_fields(step):
            for ref in _extract_step_refs(text):
                if ref not in step_ids:
                    errors.append(
                        f"Step '{step.id}' references unknown step '{ref}' "
                        f"via template variable"
                    )

    for step in workflow.steps:
        if step.max_parallel < 0:
            errors.append(f"Step '{step.id}': max_parallel must be >= 0")

    # Reject unknown step types
    for step in workflow.steps:
        if step.type not in VALID_STEP_TYPES:
            errors.append(
                f"Step '{step.id}' has unknown type '{step.type}'. "
                f"Valid types: {', '.join(sorted(VALID_STEP_TYPES))}"
            )

    # Check approval steps have required config
    for step in workflow.steps:
        if step.type == "approval":
            if not step.approval_config or not step.approval_config.message:
                errors.append(f"Approval step '{step.id}' must have approval_config with a message")
        if step.type == "sub_workflow":
            if not step.sub_workflow or not step.sub_workflow.workflow:
                errors.append(f"Sub-workflow step '{step.id}' must have sub_workflow.workflow")

    # Validate hybrid step types
    for step in workflow.steps:
        if step.type == "llm":
            if not step.prompt or step.prompt == "llm step":
                errors.append(f"LLM step '{step.id}' must have a prompt")
        elif step.type == "http":
            if not step.http_config or not step.http_config.url:
                errors.append(f"HTTP step '{step.id}' must have http_config with a url")
            errors.extend(_validate_http_payment(step))
            errors.extend(_validate_http_response_options(step))
        elif step.type == "code":
            if not step.code_config or not step.code_config.code:
                errors.append(f"Code step '{step.id}' must have code_config with code")
        elif step.type == "tool":
            if not step.tool_config or not step.tool_config.tool or not step.tool_config.function:
                errors.append(
                    f"Tool step '{step.id}' must have tool_config with 'tool' and 'function'"
                )
            else:
                # Validate the connector and function exist in the registry so
                # typos fail at parse time instead of at runtime (mirrors how
                # the executor resolves tool_config.tool via get_tool()).
                from sandcastle.engine.tools.registry import get_tool

                try:
                    tool_def = get_tool(step.tool_config.tool)
                except KeyError as exc:
                    errors.append(f"Tool step '{step.id}': {exc}")
                else:
                    valid_fns = {fn.name for fn in tool_def.functions}
                    if step.tool_config.function not in valid_fns:
                        errors.append(
                            f"Tool step '{step.id}': function "
                            f"'{step.tool_config.function}' is not defined for tool "
                            f"'{step.tool_config.tool}'. Available: "
                            f"{', '.join(sorted(valid_fns))}"
                        )
        elif step.type == "condition":
            if not step.condition_config or not step.condition_config.expression:
                errors.append(
                    f"Condition step '{step.id}' must have condition_config with an expression"
                )
            if step.condition_config and not step.condition_config.then_steps \
                    and not step.condition_config.else_steps:
                # Three shipped workflows had exactly this: then_steps:/else_steps:
                # instead of then:/else:, parsed as two empty branches, and the
                # condition silently routed nothing.
                errors.append(
                    f"Condition step '{step.id}' routes nothing: both branches are "
                    f"empty. The YAML keys are 'then:' and 'else:' - "
                    f"'then_steps:'/'else_steps:' are silently ignored."
                )
            if step.condition_config:
                for sid in step.condition_config.then_steps:
                    if sid not in step_ids:
                        errors.append(
                            f"Condition step '{step.id}' then references unknown step '{sid}'"
                        )
                for sid in step.condition_config.else_steps:
                    if sid not in step_ids:
                        errors.append(
                            f"Condition step '{step.id}' else references unknown step '{sid}'"
                        )
        elif step.type == "classify":
            if not step.classify_config or not step.classify_config.categories:
                errors.append(
                    f"Classify step '{step.id}' must have classify_config with categories"
                )
            if step.classify_config:
                for cat, branch_steps in step.classify_config.branches.items():
                    for sid in branch_steps:
                        if sid not in step_ids:
                            errors.append(
                                f"Classify step '{step.id}' branch "
                                f"'{cat}' references unknown step '{sid}'"
                            )
        elif step.type == "loop":
            if not step.loop_config or not step.loop_config.over:
                errors.append(f"Loop step '{step.id}' must have loop_config with over")
            if step.loop_config and step.loop_config.max_iterations < 1:
                errors.append(
                    f"Loop step '{step.id}' max_iterations must be >= 1, "
                    f"got {step.loop_config.max_iterations}"
                )
            if step.loop_config and step.loop_config.max_iterations > 10000:
                errors.append(
                    f"Loop step '{step.id}' max_iterations must be <= 10000, "
                    f"got {step.loop_config.max_iterations}"
                )
            # Unlike condition/classify/race, loop bodies were never checked.
            # A loop listing itself recurses through the executor's dispatcher
            # until the stack gives out, and the resulting RecursionError is
            # swallowed by the retry wrapper, so the step reports success while
            # the worker is gone. Same reasoning as the race check below.
            if step.loop_config:
                for sid in step.loop_config.step_ids:
                    if sid == step.id:
                        errors.append(
                            f"Loop step '{step.id}' cannot include itself in step_ids"
                        )
                    elif sid not in step_ids:
                        errors.append(
                            f"Loop step '{step.id}' references unknown step '{sid}'"
                        )
        elif step.type == "race":
            if not step.race_config or not step.race_config.branches:
                errors.append(f"Race step '{step.id}' must have race_config with branches")
            if step.race_config:
                for branch in step.race_config.branches:
                    for sid in branch:
                        if sid == step.id:
                            errors.append(
                                f"Race step '{step.id}' cannot include itself in a branch"
                            )
                        elif sid not in step_ids:
                            errors.append(f"Race step '{step.id}' references unknown step '{sid}'")
        elif step.type == "sensor":
            if not step.sensor_config or not step.sensor_config.url:
                errors.append(f"Sensor step '{step.id}' must have sensor_config with a url")
            if step.sensor_config and not step.sensor_config.condition:
                errors.append(f"Sensor step '{step.id}' must have sensor_config with a condition")
            if step.sensor_config and step.sensor_config.check_interval <= 0:
                errors.append(
                    f"Sensor step '{step.id}' check_interval must be > 0, "
                    f"got {step.sensor_config.check_interval}"
                )
            if step.sensor_config and step.sensor_config.timeout <= 0:
                errors.append(
                    f"Sensor step '{step.id}' timeout must be > 0, "
                    f"got {step.sensor_config.timeout}"
                )
        elif step.type == "gate":
            if not step.gate_config or not step.gate_config.strategies:
                errors.append(f"Gate step '{step.id}' must have gate_config with strategies")
        elif step.type == "transform":
            if not step.transform_config or not step.transform_config.template:
                errors.append(
                    f"Transform step '{step.id}' must have transform_config with a template"
                )
        elif step.type == "notify":
            if not step.notify_config or not step.notify_config.service:
                errors.append(f"Notify step '{step.id}' must have notify_config with a service")
            if not step.notify_config or not step.notify_config.message:
                errors.append(f"Notify step '{step.id}' must have notify_config with a message")
        elif step.type == "delegate":
            if not step.delegate_config or not step.delegate_config.workflow:
                errors.append(
                    f"Delegate step '{step.id}' must have delegate_config with a workflow"
                )
            if step.delegate_config and step.delegate_config.timeout <= 0:
                errors.append(
                    f"Delegate step '{step.id}' timeout must be > 0, "
                    f"got {step.delegate_config.timeout}"
                )
        elif step.type == "browser":
            if not step.browser_config:
                errors.append(f"Browser step '{step.id}' must have browser_config")
            elif step.browser_config.mode not in (
                "playwright",
                "computer_use",
                "dom",
                "lightpanda",
                "browserbase",
            ):
                errors.append(
                    f"Step '{step.id}': browser mode must be one of 'playwright', "
                    "'computer_use', 'dom', 'lightpanda', 'browserbase'"
                )
        elif step.type == "composio":
            if not step.composio_config or not step.composio_config.action:
                errors.append(
                    f"Composio step '{step.id}' must have composio_config with an action"
                )
        elif step.type == "openclaw":
            if not step.openclaw_config or not step.openclaw_config.gateway_url:
                errors.append(
                    f"OpenClaw step '{step.id}' must have openclaw_config with gateway_url"
                )
        elif step.type == "managed-agent":
            cfg = step.managed_agent_config
            if not cfg:
                errors.append(
                    f"Managed-agent step '{step.id}' must have managed_agent_config"
                )
            elif not cfg.agent_id and not cfg.agent_template and not cfg.describe:
                errors.append(
                    f"Managed-agent step '{step.id}' must have "
                    "agent_id, agent_template, or describe"
                )
            elif cfg.agent_template:
                from sandcastle.engine.agent_templates import VALID_AGENT_TEMPLATES
                if cfg.agent_template not in VALID_AGENT_TEMPLATES:
                    errors.append(
                        f"Managed-agent step '{step.id}' has unknown agent_template "
                        f"'{cfg.agent_template}'. Valid templates: "
                        f"{', '.join(sorted(VALID_AGENT_TEMPLATES))}"
                    )
            if cfg and cfg.fallback_template:
                from sandcastle.engine.agent_templates import VALID_AGENT_TEMPLATES as _vat
                # Accept either a single name (str) or an ordered list of names
                if isinstance(cfg.fallback_template, str):
                    _fb_chain: list[str] = [cfg.fallback_template]
                else:
                    _fb_chain = list(cfg.fallback_template)
                for _fb in _fb_chain:
                    if _fb and _fb not in _vat:
                        errors.append(
                            f"Managed-agent step '{step.id}' has unknown fallback_template "
                            f"'{_fb}'. Valid templates: "
                            f"{', '.join(sorted(_vat))}"
                        )
            if cfg and cfg.output_format not in ("text", "json", "files", "markdown"):
                errors.append(
                    f"Managed-agent step '{step.id}' has invalid output_format "
                    f"'{cfg.output_format}'. Must be 'text', 'json', 'files', or 'markdown'"
                )
            if cfg and cfg.timeout <= 0:
                errors.append(
                    f"Managed-agent step '{step.id}' timeout must be > 0, "
                    f"got {cfg.timeout}"
                )
        elif step.type == "acp":
            errors.extend(_validate_acp_step(step))
        elif step.type == "accept":
            errors.extend(_validate_accept_step(step, workflow, step_ids))
        elif step.type == "parse":
            cfg = step.parse_config or ParseConfig()
            if cfg.output not in ("text", "markdown", "json"):
                errors.append(
                    f"Parse step '{step.id}' has invalid output format '{cfg.output}'. "
                    "Must be 'text', 'markdown', or 'json'"
                )
            if cfg.ocr_engine not in ("auto", "pymupdf", "paddleocr-vl", "chandra", "glm-ocr"):
                errors.append(
                    f"Parse step '{step.id}' has invalid ocr_engine '{cfg.ocr_engine}'. "
                    "Must be 'auto', 'pymupdf', 'paddleocr-vl', 'chandra', or 'glm-ocr'"
                )
            # Warn when no file reference is provided (prompt is the NON_PROMPT placeholder)
            has_file_ref = (
                step.prompt
                and step.prompt != "parse step"
                and (
                    step.prompt.startswith("@upload:")
                    or step.prompt.startswith("@file:")
                    or step.prompt.startswith("/")
                    or "{" in step.prompt  # template variable
                )
            )
            if not has_file_ref and not step.depends_on:
                errors.append(
                    f"Parse step '{step.id}' should have a prompt with a file reference "
                    "(@upload:file_id, @file:path, or a template variable) "
                    "or a depends_on step providing the path"
                )
        elif step.type == "report":
            cfg = step.report_config or ReportConfig()
            if cfg.format not in ("pdf", "html"):
                errors.append(
                    f"Report step '{step.id}' has invalid format '{cfg.format}'. "
                    "Must be 'pdf' or 'html'"
                )
            if cfg.theme not in ("professional", "minimal", "academic"):
                errors.append(
                    f"Report step '{step.id}' has invalid theme '{cfg.theme}'. "
                    "Must be 'professional', 'minimal', or 'academic'"
                )
            if cfg.paper_size not in ("A4", "letter"):
                errors.append(
                    f"Report step '{step.id}' has invalid paper_size '{cfg.paper_size}'. "
                    "Must be 'A4' or 'letter'"
                )

    # Validate sub_workflow configuration
    for step in workflow.steps:
        if step.type == "sub_workflow" and step.sub_workflow:
            if step.sub_workflow.max_concurrent < 1:
                errors.append(
                    f"Sub-workflow step '{step.id}' max_concurrent must be >= 1, "
                    f"got {step.sub_workflow.max_concurrent}"
                )
            if step.sub_workflow.timeout <= 0:
                errors.append(
                    f"Sub-workflow step '{step.id}' timeout must be > 0, "
                    f"got {step.sub_workflow.timeout}"
                )

    # Validate retry configuration
    for step in workflow.steps:
        if step.retry:
            if step.retry.max_attempts < 1:
                errors.append(
                    f"Step '{step.id}' retry.max_attempts must be >= 1, "
                    f"got {step.retry.max_attempts}"
                )
            if step.retry.max_attempts > 100:
                errors.append(
                    f"Step '{step.id}' retry.max_attempts must be <= 100, "
                    f"got {step.retry.max_attempts}"
                )
            if step.retry.backoff not in ("exponential", "fixed"):
                errors.append(
                    f"Step '{step.id}' retry.backoff must be 'exponential' or 'fixed', "
                    f"got '{step.retry.backoff}'"
                )
            if step.retry.on_failure not in ("abort", "skip", "fallback"):
                errors.append(
                    f"Step '{step.id}' retry.on_failure must be 'abort', 'skip', or 'fallback', "
                    f"got '{step.retry.on_failure}'"
                )

    # Check model names against provider registry
    from sandcastle.engine.providers import KNOWN_MODELS, is_known_model

    all_models = {workflow.default_model}
    for step in workflow.steps:
        # Skip model validation for step types that don't use LLMs
        if step.type not in NON_LLM_TYPES:
            all_models.add(step.model)
        if step.fallback:
            all_models.add(step.fallback.model)
        if step.autopilot:
            for variant in step.autopilot.variants:
                if variant.model:
                    all_models.add(variant.model)
        # Validate classify config model
        if step.classify_config and step.classify_config.model:
            all_models.add(step.classify_config.model)
        # Each accept judge names its own model.
        if step.accept_config:
            for judge in step.accept_config.judges:
                if judge.model:
                    all_models.add(judge.model)
    for model_name in all_models:
        if not is_known_model(model_name):
            errors.append(
                f"Unknown model '{model_name}'. Available: {', '.join(sorted(KNOWN_MODELS))}"
            )

    # Validate step timeout and max_turns boundaries
    for step in workflow.steps:
        cap = getattr(step, "max_cost_usd", None)
        if cap is not None:
            if not isinstance(cap, (int, float)) or isinstance(cap, bool) or not math.isfinite(cap):
                errors.append(
                    f"Step '{step.id}' max_cost_usd must be a finite number, got {cap!r}"
                )
            elif cap < 0:
                errors.append(
                    f"Step '{step.id}' max_cost_usd must be >= 0 (0 = no step cap), got {cap}"
                )
            elif cap > 0 and step.type not in COSTED_STEP_TYPES:
                errors.append(
                    f"Step '{step.id}' has max_cost_usd but its type '{step.type}' spends "
                    f"nothing itself; cap the steps it runs, the run budget, or "
                    f"accept_config.max_cost_usd instead"
                )
        if step.timeout <= 0:
            errors.append(
                f"Step '{step.id}' timeout must be > 0, got {step.timeout}"
            )
        if step.timeout > 86400:
            errors.append(
                f"Step '{step.id}' timeout must be <= 86400 (24h), got {step.timeout}"
            )
        if step.max_turns < 1:
            errors.append(
                f"Step '{step.id}' max_turns must be >= 1, got {step.max_turns}"
            )
        if step.max_turns > 1000:
            errors.append(
                f"Step '{step.id}' max_turns must be <= 1000, got {step.max_turns}"
            )

    # Check SLO configuration
    for step in workflow.steps:
        if step.slo and step.slo.optimize_for not in ("cost", "quality", "latency", "balanced"):
            errors.append(
                f"Step '{step.id}' has invalid SLO optimize_for: '{step.slo.optimize_for}'"
            )

    # Check tool names against tool registry (supports tool:connection syntax)
    from sandcastle.engine.tools.registry import KNOWN_TOOLS, parse_tool_ref

    all_tools: set[str] = set(workflow.default_tools)
    for step in workflow.steps:
        if step.tools:
            all_tools.update(step.tools)
    for tool_ref in all_tools:
        try:
            base_name, _ = parse_tool_ref(tool_ref)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if base_name not in KNOWN_TOOLS:
            errors.append(
                f"Unknown tool '{base_name}'. Available: {', '.join(sorted(KNOWN_TOOLS))}"
            )

    # Check memory configuration
    if workflow.memory:
        if workflow.memory.scope not in ("workflow", "agent", "global"):
            errors.append(
                f"Invalid memory scope '{workflow.memory.scope}'. "
                "Must be 'workflow', 'agent', or 'global'"
            )
        if workflow.memory.scope == "agent" and not workflow.memory.agent:
            errors.append("Memory scope 'agent' requires 'agent' name to be set")

    # Validate webhook URLs (early feedback; runtime also validates before delivery)
    from sandcastle.webhooks.dispatcher import validate_callback_url

    webhook_urls_to_check: list[tuple[str, str]] = []
    if workflow.on_complete and workflow.on_complete.webhook:
        webhook_urls_to_check.append(("on_complete.webhook", workflow.on_complete.webhook))
    if workflow.on_failure and workflow.on_failure.webhook:
        webhook_urls_to_check.append(("on_failure.webhook", workflow.on_failure.webhook))

    for label, wh_url in webhook_urls_to_check:
        try:
            validate_callback_url(wh_url)
        except ValueError as e:
            errors.append(f"Workflow {label} URL is invalid: {e}")

    # Check for cycles
    cycle_errors = _detect_cycles(workflow.steps)
    errors.extend(cycle_errors)

    return errors


def _detect_cycles(steps: list[StepDefinition]) -> list[str]:
    """Detect cycles in the step dependency graph."""
    adj: dict[str, list[str]] = {s.id: list(s.depends_on) for s in steps}
    visited: set[str] = set()
    in_stack: set[str] = set()
    path: list[str] = []
    errors: list[str] = []

    def dfs(node: str) -> bool:
        visited.add(node)
        in_stack.add(node)
        path.append(node)
        found_cycle = False
        for neighbor in adj.get(node, []):
            if neighbor in in_stack:
                # Report the full loop, e.g. "a -> b -> c -> a", instead of just the
                # closing edge - it points straight at every step in the cycle.
                loop = path[path.index(neighbor):] + [neighbor]
                errors.append("Cycle detected: " + " -> ".join(loop))
                found_cycle = True
                # Continue checking other neighbors to find all cycles
            elif neighbor not in visited:
                if dfs(neighbor):
                    found_cycle = True
        in_stack.discard(node)
        path.pop()
        return found_cycle

    for step in steps:
        if step.id not in visited:
            dfs(step.id)

    return errors


def _extract_step_refs(text: str) -> set[str]:
    """Extract step IDs referenced via {steps.STEP_ID.output} patterns in a string."""
    if not text:
        return set()
    return set(re.findall(r"\{steps\.([a-zA-Z0-9_\-]+)\.output", text))


def _validate_acp_step(step: StepDefinition) -> list[str]:
    """Validate one ``type: acp`` step. Everything unsupported is an error, not a warning.

    An acp step spawns an arbitrary local executable with a working directory
    and a network connection, so the rejections here are the cheapest place to
    stop a workflow that would have asked for a shell or a draft protocol
    version. ``terminal`` and ``elicitation: ask`` are refused rather than
    silently downgraded: a workflow that asked for them and did not get them
    should say so at parse time.
    """
    from sandcastle.engine.acp_client import (
        _BUILTIN_ACP_AGENTS,
        ACP_PROTOCOL_VERSION,
        PERMISSION_KINDS,
        VALID_ELICITATION_MODES,
        VALID_FILESYSTEM_MODES,
        VALID_OUTPUT_FORMATS,
        VALID_PERMISSION_DEFAULTS,
    )

    errors: list[str] = []
    cfg = step.acp_config
    if not cfg:
        return [f"ACP step '{step.id}' must have acp_config"]

    if bool(cfg.command) == bool(cfg.agent):
        errors.append(
            f"ACP step '{step.id}' must set exactly one of acp_config.command "
            "or acp_config.agent"
        )
    if cfg.agent and cfg.agent not in _BUILTIN_ACP_AGENTS:
        errors.append(
            f"ACP step '{step.id}' has unknown agent '{cfg.agent}'. "
            f"Known: {', '.join(sorted(_BUILTIN_ACP_AGENTS))}"
        )
    if not cfg.cwd:
        errors.append(f"ACP step '{step.id}' must set acp_config.cwd")
    if cfg.timeout <= 0:
        errors.append(f"ACP step '{step.id}' timeout must be > 0, got {cfg.timeout}")
    if cfg.idle_timeout < 0:
        errors.append(
            f"ACP step '{step.id}' idle_timeout must be >= 0, got {cfg.idle_timeout}"
        )
    if cfg.max_output_chars <= 0:
        errors.append(
            f"ACP step '{step.id}' max_output_chars must be > 0, "
            f"got {cfg.max_output_chars}"
        )
    if cfg.permission not in VALID_PERMISSION_DEFAULTS:
        errors.append(
            f"ACP step '{step.id}' has invalid permission '{cfg.permission}'. "
            f"Must be one of {', '.join(sorted(VALID_PERMISSION_DEFAULTS))}"
        )
    for index, rule in enumerate(cfg.permission_rules):
        decision = str(rule.get("decision", ""))
        if decision not in PERMISSION_KINDS:
            errors.append(
                f"ACP step '{step.id}' permission_rules[{index}] has invalid "
                f"decision '{decision}'. Must be one of "
                f"{', '.join(sorted(PERMISSION_KINDS))}"
            )
    if cfg.filesystem not in VALID_FILESYSTEM_MODES:
        errors.append(
            f"ACP step '{step.id}' has invalid filesystem '{cfg.filesystem}'. "
            f"Must be one of {', '.join(sorted(VALID_FILESYSTEM_MODES))}"
        )
    if cfg.terminal:
        errors.append(
            f"ACP step '{step.id}': acp_config.terminal is not supported in 0.45 - "
            "granting an external agent a shell needs a sandbox story Sandcastle "
            "does not have for local subprocesses"
        )
    if cfg.elicitation not in VALID_ELICITATION_MODES:
        errors.append(
            f"ACP step '{step.id}' has invalid elicitation '{cfg.elicitation}'. "
            f"Must be one of {', '.join(sorted(VALID_ELICITATION_MODES))}"
        )
    elif cfg.elicitation == "ask":
        errors.append(
            f"ACP step '{step.id}': elicitation 'ask' is not supported in 0.45 - "
            "there is no human-in-the-loop wiring for an agent's mid-turn question"
        )
    if cfg.output_format not in VALID_OUTPUT_FORMATS:
        errors.append(
            f"ACP step '{step.id}' has invalid output_format '{cfg.output_format}'. "
            f"Must be one of {', '.join(sorted(VALID_OUTPUT_FORMATS))}"
        )
    if cfg.protocol_version != ACP_PROTOCOL_VERSION:
        errors.append(
            f"ACP step '{step.id}': protocol_version must be "
            f"{ACP_PROTOCOL_VERSION}, got {cfg.protocol_version} "
            "(version 2 is an unstable draft)"
        )
    for index, server in enumerate(cfg.mcp_servers):
        if not isinstance(server, dict):
            errors.append(
                f"ACP step '{step.id}' mcp_servers[{index}] must be a mapping"
            )
            continue
        if not server.get("name"):
            errors.append(f"ACP step '{step.id}' mcp_servers[{index}] needs a name")
        # An stdio MCP server is another arbitrary local exec, so it needs the
        # same shape check the harness command gets. http/sse entries carry a
        # url instead and are capability-gated by the agent at runtime.
        if not server.get("url") and not server.get("command"):
            errors.append(
                f"ACP step '{step.id}' mcp_servers[{index}] needs either "
                "'command' (stdio) or 'url' (http/sse)"
            )
    return errors


def _accept_dependency_closure(
    workflow: "WorkflowDefinition", start: str
) -> set[str]:
    """Every step *start* transitively depends on, explicit edges and template
    references alike.

    Used to prove an accept step is not inside the dependency closure of the
    step it judges, which would make ``on_reject: retry_target`` re-run
    something that needs the accept step's own output.
    """
    step_map = {s.id: s for s in workflow.steps}
    seen: set[str] = set()
    stack = [start]
    while stack:
        current = stack.pop()
        step = step_map.get(current)
        if step is None:
            continue
        deps = set(step.depends_on)
        for text in _collect_step_template_fields(step):
            deps |= _extract_step_refs(text)
        for dep in deps:
            if dep not in seen:
                seen.add(dep)
                stack.append(dep)
    return seen


def _validate_accept_step(
    step: StepDefinition, workflow: "WorkflowDefinition", step_ids: set[str]
) -> list[str]:
    """Validate a ``type: accept`` step.

    The structural bans matter more than the field checks: an accept step that
    targets itself, or that sits inside its target's dependency closure, would
    turn ``on_reject: retry_target`` into an unbounded re-execution loop at
    runtime.  Both are cheap to prove false here and expensive to discover in
    production.
    """
    errors: list[str] = []
    cfg = step.accept_config
    if not cfg:
        return ["Accept step '%s' must have accept_config" % step.id]

    if not cfg.targets:
        errors.append(
            "Accept step '%s' must have accept_config with a target" % step.id
        )
    for target in cfg.targets:
        if target == step.id:
            errors.append("Accept step '%s' cannot target itself" % step.id)
        elif target not in step_ids:
            errors.append(
                "Accept step '%s' targets unknown step '%s'" % (step.id, target)
            )
        elif step.id in _accept_dependency_closure(workflow, target):
            errors.append(
                "Accept step '%s' cannot target '%s': that step depends on the "
                "accept step, so re-working it would never terminate"
                % (step.id, target)
            )

    if not cfg.judges and not cfg.checks:
        errors.append(
            "Accept step '%s' must have at least one check or one judge - "
            "otherwise there is nothing to decide with" % step.id
        )

    for index, judge in enumerate(cfg.judges):
        if not judge.rubric:
            errors.append(
                "Accept step '%s' judges[%d] must have a rubric" % (step.id, index)
            )
        if judge.max_tokens <= 0:
            errors.append(
                "Accept step '%s' judges[%d] max_tokens must be > 0, got %d"
                % (step.id, index, judge.max_tokens)
            )

    names = [judge.name for judge in cfg.judges]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        errors.append(
            "Accept step '%s' has duplicate judge names: %s"
            % (step.id, ", ".join(duplicates))
        )

    for index, check in enumerate(cfg.checks):
        ctype = getattr(check, "type", "")
        if ctype in BANNED_ACCEPT_CHECK_TYPES:
            errors.append(
                "Accept step '%s' checks[%d] uses '%s', which is not allowed in "
                "checks: it is an LLM call with no cost accounting. Use judges: "
                "instead" % (step.id, index, ctype)
            )
        elif ctype not in VALID_ACCEPT_CHECK_TYPES:
            errors.append(
                "Accept step '%s' checks[%d] has unknown type '%s'. Must be one "
                "of %s"
                % (step.id, index, ctype, ", ".join(sorted(VALID_ACCEPT_CHECK_TYPES)))
            )

    if cfg.quorum < 0:
        errors.append(
            "Accept step '%s' quorum must be >= 0, got %d" % (step.id, cfg.quorum)
        )
    elif cfg.quorum > len(cfg.judges):
        errors.append(
            "Accept step '%s' quorum is %d but only %d judge(s) are configured"
            % (step.id, cfg.quorum, len(cfg.judges))
        )

    if cfg.on_reject not in VALID_ACCEPT_ON_REJECT:
        errors.append(
            "Accept step '%s' has invalid on_reject '%s'. Must be one of %s"
            % (step.id, cfg.on_reject, ", ".join(sorted(VALID_ACCEPT_ON_REJECT)))
        )

    if cfg.max_rounds < 1:
        errors.append(
            "Accept step '%s' max_rounds must be >= 1, got %d"
            % (step.id, cfg.max_rounds)
        )
    elif cfg.max_rounds > MAX_ACCEPT_ROUNDS:
        errors.append(
            "Accept step '%s' max_rounds must be <= %d, got %d"
            % (step.id, MAX_ACCEPT_ROUNDS, cfg.max_rounds)
        )

    if cfg.max_cost_usd < 0:
        errors.append(
            "Accept step '%s' max_cost_usd must be >= 0, got %s"
            % (step.id, cfg.max_cost_usd)
        )

    if cfg.on_timeout not in ("abort", "approve", "reject"):
        errors.append(
            "Accept step '%s' has invalid on_timeout '%s'. Must be 'abort', "
            "'approve' or 'reject'" % (step.id, cfg.on_timeout)
        )

    return errors


def _collect_step_template_fields(step: StepDefinition) -> list[str]:
    """Collect all text fields from a step that may contain template variables."""
    fields: list[str] = [step.prompt]
    if step.condition_config:
        fields.append(step.condition_config.expression)
    if step.classify_config:
        fields.append(step.classify_config.input)
    if step.loop_config:
        fields.append(step.loop_config.over)
        if step.loop_config.until:
            fields.append(step.loop_config.until)
    if step.http_config:
        fields.append(step.http_config.url)
        if isinstance(step.http_config.body, str):
            fields.append(step.http_config.body)
    if step.transform_config:
        fields.append(step.transform_config.template)
    if step.notify_config:
        fields.append(step.notify_config.message)
        fields.append(step.notify_config.channel)
    if step.delegate_config:
        fields.append(step.delegate_config.task_description)
    if step.sensor_config:
        fields.append(step.sensor_config.url)
        fields.append(step.sensor_config.condition)
    if step.race_config and step.race_config.validator:
        fields.append(step.race_config.validator)
    if step.composio_config:
        fields.append(step.composio_config.action)
        if step.composio_config.connected_account_id:
            fields.append(step.composio_config.connected_account_id)
        if step.composio_config.app:
            fields.append(step.composio_config.app)
        if isinstance(step.composio_config.params, dict):
            import json as _json
            fields.append(_json.dumps(step.composio_config.params))
    if step.openclaw_config:
        fields.append(step.openclaw_config.gateway_url)
        if step.openclaw_config.message:
            fields.append(step.openclaw_config.message)
    if step.managed_agent_config:
        fields.append(step.managed_agent_config.agent_id)
        if step.managed_agent_config.message:
            fields.append(step.managed_agent_config.message)
    if step.acp_config:
        # message/cwd/env are the three template-resolved fields; command and
        # args deliberately are NOT, so an upstream step's output can never
        # become the executable we spawn.
        if step.acp_config.message:
            fields.append(step.acp_config.message)
        if step.acp_config.cwd:
            fields.append(step.acp_config.cwd)
        fields.extend(str(v) for v in step.acp_config.env.values())
    if step.accept_config:
        # Naming a target is a data dependency, so express it the way every
        # other implicit edge is expressed: the DAG builder and the
        # unknown-step check both read it out of this list for free.
        for target in step.accept_config.targets:
            fields.append("{steps.%s.output}" % target)
        for judge in step.accept_config.judges:
            fields.append(judge.rubric)
        fields.append(step.accept_config.escalation_message)
    if step.tool_config:
        # Tool arguments carry {steps.X.output} / {input.X} refs that drive
        # both implicit dependency ordering and unknown-ref validation. dict/
        # list args are JSON-encoded at runtime, so scan their JSON form too.
        for arg in step.tool_config.arguments:
            if isinstance(arg, str):
                fields.append(arg)
            elif isinstance(arg, (dict, list)):
                import json as _json

                fields.append(_json.dumps(arg))
    return fields


def _extract_implicit_deps(step: StepDefinition, valid_step_ids: set[str]) -> set[str]:
    """Extract implicit dependencies from template variable references in step fields.

    Scans all text fields of a step for {steps.X.output} patterns and returns
    referenced step IDs that are valid (exist in the workflow) and are not
    already listed in explicit depends_on.
    """
    refs: set[str] = set()
    for text in _collect_step_template_fields(step):
        refs |= _extract_step_refs(text)
    # Only include references to steps that actually exist and are not
    # already explicit dependencies (or self-references).
    explicit = set(step.depends_on)
    return (refs & valid_step_ids) - explicit - {step.id}


def build_plan(workflow: WorkflowDefinition) -> ExecutionPlan:
    """Build an execution plan using topological sort.

    Groups steps into stages where all steps in a stage can run in parallel.
    Includes both explicit depends_on and implicit dependencies inferred from
    {steps.X.output} template variable references.
    """
    step_map = {s.id: s for s in workflow.steps}
    valid_ids = set(step_map.keys())
    in_degree: dict[str, int] = {s.id: 0 for s in workflow.steps}
    dependents: dict[str, list[str]] = {s.id: [] for s in workflow.steps}

    for step in workflow.steps:
        all_deps = set(step.depends_on) | _extract_implicit_deps(step, valid_ids)
        for dep in all_deps:
            if dep in step_map:
                in_degree[step.id] += 1
                dependents[dep].append(step.id)

    stages: list[list[str]] = []
    ready = [sid for sid, deg in in_degree.items() if deg == 0]

    while ready:
        # Sort for deterministic ordering
        stage = sorted(ready)
        stages.append(stage)

        next_ready: list[str] = []
        for sid in stage:
            for dependent in dependents[sid]:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    next_ready.append(dependent)
        ready = next_ready

    # Check if all steps were scheduled (if not, there's a cycle)
    scheduled = {sid for stage in stages for sid in stage}
    if scheduled != set(step_map.keys()):
        unscheduled = set(step_map.keys()) - scheduled
        raise ValueError(f"Cannot build plan: unschedulable steps (cycle?): {unscheduled}")

    return ExecutionPlan(stages=stages)
