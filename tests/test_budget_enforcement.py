"""Cost caps: the run budget and per-step ``max_cost_usd`` (design note 049).

Every test here uses stubs. ``RunnerStub`` stands in for the sandbox runtime
and behaves the way runner.mjs / runner-openai.mjs do: each agent turn costs a
fixed amount, and when the request carries ``max_budget_usd`` the loop stops
before a turn that would start at or past it, returning a result marked
``budget_exceeded``. Without a cap it runs to its turn limit - which is what
an agent step did before the executor passed one.

Costs are binary fractions (1/16, 1/8, ...) so the sums are exact.
"""

from __future__ import annotations

import json
import math
from unittest.mock import AsyncMock, patch

import pytest

from sandcastle.engine.dag import StepDefinition, build_plan, parse_yaml_string, validate
from sandcastle.engine.executor import (
    RunContext,
    StepResult,
    execute_step_with_retry,
    execute_workflow,
)
from sandcastle.engine.sandshore import SandshoreResult, SandshoreRuntime
from sandcastle.engine.storage import LocalStorage

TURN = 0.0625  # $1/16 per agent turn


@pytest.fixture(autouse=True)
def _no_db():
    with (
        patch("sandcastle.engine.executor._save_run_step", new_callable=AsyncMock),
        patch("sandcastle.engine.executor._save_checkpoint", new_callable=AsyncMock),
        patch(
            "sandcastle.engine.executor._get_cached_result",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("sandcastle.engine.executor._save_to_cache", new_callable=AsyncMock),
        patch(
            "sandcastle.engine.executor._check_cancel",
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch("sandcastle.engine.executor._save_routing_decision", new_callable=AsyncMock),
        patch("sandcastle.engine.executor._save_policy_violations", new_callable=AsyncMock),
        patch("sandcastle.engine.executor.asyncio.sleep", new_callable=AsyncMock),
        patch("sandcastle.engine.telemetry.set_workflow_context"),
        patch("sandcastle.engine.telemetry.capture_step_error"),
    ):
        yield


class RunnerStub:
    """A sandbox runtime whose agent would keep spending until told to stop."""

    def __init__(
        self,
        turns: int = 50,
        turn_cost: float = TURN,
        output: str = "done",
        turns_by_marker: dict[str, int] | None = None,
    ):
        self.turns = turns
        self.turn_cost = turn_cost
        self.output = output
        self.turns_by_marker = turns_by_marker or {}
        self.requests: list[dict] = []

    async def query(self, request: dict, cancel_event=None) -> SandshoreResult:
        self.requests.append(dict(request))
        turns = self.turns
        for marker, n in self.turns_by_marker.items():
            if marker in request.get("prompt", ""):
                turns = n
        cap = request.get("max_budget_usd")
        spent = 0.0
        done = 0
        while done < turns:
            if cap is not None and spent >= cap:
                result = SandshoreResult(text="partial", total_cost_usd=spent, num_turns=done)
                result.budget_exceeded = True
                result.budget_cap_usd = cap
                return result
            done += 1
            spent += self.turn_cost
        return SandshoreResult(text=self.output, total_cost_usd=spent, num_turns=done)


def _sandbox(stub: RunnerStub):
    sb = AsyncMock(spec=SandshoreRuntime)
    sb.query = AsyncMock(side_effect=stub.query)
    return sb


async def _run(
    yaml_str: str,
    stub: RunnerStub,
    max_cost_usd: float | None,
    tmp_path,
    input_data: dict | None = None,
):
    wf = parse_yaml_string(yaml_str)
    errors = validate(wf)
    assert not errors, errors
    plan = build_plan(wf)
    sandbox = _sandbox(stub)
    with patch("sandcastle.engine.executor.get_sandshore_runtime", return_value=sandbox):
        result = await execute_workflow(
            workflow=wf,
            plan=plan,
            input_data=input_data or {},
            storage=LocalStorage(str(tmp_path)),
            max_cost_usd=max_cost_usd,
            admin_trusted=True,
        )
    return result, sandbox


# ---------------------------------------------------------------------------
# 1. Agent steps get a cap while they run
# ---------------------------------------------------------------------------


async def test_agent_step_is_stopped_at_the_run_budget(tmp_path):
    """One agent step, $0.25 run budget, an agent that would spend $3.125."""
    stub = RunnerStub(turns=50)
    result, _ = await _run(
        """
name: run-budget
steps:
  - id: agent
    prompt: "work forever"
""",
        stub,
        max_cost_usd=0.25,
        tmp_path=tmp_path,
    )
    assert stub.requests[0].get("max_budget_usd") == pytest.approx(0.25)
    assert result.status == "budget_exceeded"
    # The runner stops before the turn that would start at the cap: 4 turns.
    assert result.total_cost_usd == pytest.approx(0.25)


async def test_agent_step_cap_comes_from_its_own_max_cost_usd(tmp_path):
    stub = RunnerStub(turns=50)
    result, sandbox = await _run(
        """
name: step-cap
steps:
  - id: agent
    prompt: "work forever"
    max_cost_usd: 0.125
    retry:
      max_attempts: 3
""",
        stub,
        max_cost_usd=10.0,
        tmp_path=tmp_path,
    )
    assert stub.requests[0]["max_budget_usd"] == pytest.approx(0.125)
    # A budget stop is not retried: one call, not three.
    assert sandbox.query.await_count == 1
    assert result.status == "failed"
    assert result.total_cost_usd == pytest.approx(0.125)
    # The error shows the arithmetic and where the cap came from.
    assert "$0.1250" in result.error
    assert "max_cost_usd" in result.error


async def test_cap_is_the_smaller_of_step_cap_and_run_remainder(tmp_path):
    stub = RunnerStub(turns_by_marker={"FIRST": 2})  # first step spends $0.125
    result, _ = await _run(
        """
name: smaller-cap
steps:
  - id: first
    prompt: "FIRST"
  - id: agent
    prompt: "work forever"
    max_cost_usd: 1.0
    depends_on: [first]
""",
        stub,
        max_cost_usd=0.25,
        tmp_path=tmp_path,
    )
    assert stub.requests[1]["max_budget_usd"] == pytest.approx(0.125)
    assert result.status == "budget_exceeded"
    assert result.total_cost_usd == pytest.approx(0.25)


async def test_budget_stop_does_not_run_the_fallback(tmp_path):
    stub = RunnerStub(turns=50)
    result, sandbox = await _run(
        """
name: no-fallback
steps:
  - id: agent
    prompt: "work forever"
    max_cost_usd: 0.125
    retry:
      max_attempts: 2
      on_failure: fallback
    fallback:
      prompt: "cheaper try"
      model: haiku
""",
        stub,
        max_cost_usd=None,
        tmp_path=tmp_path,
    )
    assert sandbox.query.await_count == 1
    # on_failure: fallback does not abort the run; the step simply has no output.
    assert result.outputs["agent"] is None
    assert result.total_cost_usd == pytest.approx(0.125)


async def test_fan_out_children_share_what_remains_of_the_run_budget(tmp_path):
    stub = RunnerStub(turns_by_marker={"FIRST": 2})
    result, _ = await _run(
        """
name: fan-out-share
steps:
  - id: first
    prompt: "FIRST"
  - id: each
    prompt: "work forever on {input._item}"
    parallel_over: "input.items"
    depends_on: [first]
""",
        stub,
        max_cost_usd=0.25,
        tmp_path=tmp_path,
        input_data={"items": ["a", "b"]},
    )
    child_caps = sorted(r["max_budget_usd"] for r in stub.requests[1:])
    # $0.25 - $0.125 already spent, split between two children.
    assert child_caps == [pytest.approx(0.0625), pytest.approx(0.0625)]
    assert result.total_cost_usd <= 0.25 + 1e-9


async def test_loop_iterations_see_what_the_loop_already_spent(tmp_path):
    stub = RunnerStub(turns_by_marker={"STEP": 3})  # each iteration $0.1875
    result, _ = await _run(
        """
name: loop-share
steps:
  - id: loop
    type: loop
    loop_config:
      over: "input.items"
      step_ids: [body]
  - id: body
    prompt: "STEP {input._item}"
    depends_on: [loop]
""",
        stub,
        max_cost_usd=0.25,
        tmp_path=tmp_path,
        input_data={"items": [1, 2, 3]},
    )
    loop_calls = [r for r in stub.requests if "STEP" in r["prompt"]]
    # Iteration 2 starts with $0.25 - $0.1875 left and is capped there.
    assert loop_calls[1]["max_budget_usd"] == pytest.approx(0.0625)
    assert result.status == "budget_exceeded"
    assert result.total_cost_usd == pytest.approx(0.25)


# ---------------------------------------------------------------------------
# 2. Per-step max_cost_usd across retries
# ---------------------------------------------------------------------------


async def test_step_cap_counts_the_sum_over_retries_for_agent_steps():
    # Every attempt spends $0.125 and then fails with a retryable error.
    stub = RunnerStub(turns=2)
    step = StepDefinition(id="flaky", prompt="x", max_cost_usd=0.3)
    from sandcastle.engine.dag import RetryConfig

    step.retry = RetryConfig(max_attempts=6, backoff="fixed")
    context = RunContext(run_id="00000000-0000-0000-0000-000000000001", input={})
    with patch(
        "sandcastle.engine.executor._apply_step_policies",
        side_effect=RuntimeError("transient failure after the agent ran"),
    ):
        result = await execute_step_with_retry(step, context, _sandbox(stub), AsyncMock())
    # $0.125, $0.25, then a third attempt capped at the remaining $0.05; the
    # stub (like a runner) stops at the cap only between turns, so the third
    # attempt overshoots by part of one turn: $0.0625 against $0.05.
    assert len(stub.requests) == 3
    assert [r["max_budget_usd"] for r in stub.requests] == [
        pytest.approx(0.3),
        pytest.approx(0.175),
        pytest.approx(0.05),
    ]
    assert result.status == "failed"
    assert result.retryable is False
    assert result.cost_usd == pytest.approx(0.3125)
    assert "max_cost_usd $0.3000" in result.error
    assert "step total $0.3125 over 3 attempt(s)" in result.error


async def test_step_cap_counts_the_sum_over_retries_for_llm_steps():
    step = StepDefinition(id="judge", type="llm", prompt="x", max_cost_usd=0.3)
    from sandcastle.engine.dag import RetryConfig

    step.retry = RetryConfig(max_attempts=6, backoff="fixed")
    leaf = AsyncMock(
        return_value=StepResult(step_id="judge", status="failed", error="boom", cost_usd=0.125)
    )
    context = RunContext(run_id="00000000-0000-0000-0000-000000000002", input={})
    with patch("sandcastle.engine.executor._execute_llm_step", leaf):
        result = await execute_step_with_retry(step, context, AsyncMock(), AsyncMock())
    assert leaf.await_count == 3
    assert result.status == "failed"
    assert result.cost_usd == pytest.approx(0.375)
    assert "boom" in result.error
    assert "max_cost_usd $0.3000" in result.error


async def test_llm_call_that_lands_over_the_step_cap_fails_without_retry():
    step = StepDefinition(id="big", type="llm", prompt="x", max_cost_usd=0.25)
    from sandcastle.engine.dag import RetryConfig

    step.retry = RetryConfig(max_attempts=3, backoff="fixed")
    leaf = AsyncMock(
        return_value=StepResult(step_id="big", status="completed", output="ok", cost_usd=0.5)
    )
    context = RunContext(run_id="00000000-0000-0000-0000-000000000003", input={})
    with patch("sandcastle.engine.executor._execute_llm_step", leaf):
        result = await execute_step_with_retry(step, context, AsyncMock(), AsyncMock())
    assert leaf.await_count == 1
    assert result.status == "failed"
    assert result.cost_usd == pytest.approx(0.5)
    assert "$0.5000" in result.error and "$0.2500" in result.error


# ---------------------------------------------------------------------------
# 3. No call is launched on an exhausted budget
# ---------------------------------------------------------------------------


def _spent_context(spent: float, budget: float) -> RunContext:
    return RunContext(
        run_id="00000000-0000-0000-0000-000000000004",
        input={},
        costs=[spent],
        max_cost_usd=budget,
    )


async def test_exhausted_run_budget_launches_no_agent_call():
    stub = RunnerStub()
    sandbox = _sandbox(stub)
    step = StepDefinition(id="agent", prompt="x")
    result = await execute_step_with_retry(step, _spent_context(1.0, 1.0), sandbox, AsyncMock())
    sandbox.query.assert_not_awaited()
    assert result.status == "failed"
    assert result.cost_usd == 0.0
    assert "run budget" in result.error
    assert "$1.0000" in result.error


async def test_exhausted_run_budget_launches_no_llm_call():
    leaf = AsyncMock(return_value=StepResult(step_id="llm", output="x", cost_usd=0.1))
    step = StepDefinition(id="llm", type="llm", prompt="x")
    with patch("sandcastle.engine.executor._execute_llm_step", leaf):
        result = await execute_step_with_retry(
            step, _spent_context(1.0, 1.0), AsyncMock(), AsyncMock()
        )
    leaf.assert_not_awaited()
    assert result.status == "failed"
    assert "run budget" in result.error


async def test_exhausted_budget_still_serves_a_free_cache_hit():
    stub = RunnerStub()
    sandbox = _sandbox(stub)
    step = StepDefinition(id="agent", prompt="x")
    with patch(
        "sandcastle.engine.executor._get_cached_result",
        new_callable=AsyncMock,
        return_value={"output": "cached"},
    ):
        result = await execute_step_with_retry(step, _spent_context(1.0, 1.0), sandbox, AsyncMock())
    sandbox.query.assert_not_awaited()
    assert result.status == "completed"
    assert result.output == "cached"


async def test_exhausted_budget_still_lets_free_steps_run():
    step = StepDefinition(
        id="shape",
        type="transform",
        transform_config=None,
    )
    from sandcastle.engine.dag import TransformConfig

    step.transform_config = TransformConfig(template="ok")
    result = await execute_step_with_retry(step, _spent_context(1.0, 1.0), AsyncMock(), AsyncMock())
    assert "budget" not in (result.error or "")


async def test_accept_judges_stop_once_the_accept_budget_is_used_up():
    from sandcastle.engine.dag import AcceptConfig, AcceptJudge
    from sandcastle.engine.executor import _accept_judge_round

    judges = [AcceptJudge(rubric="r", name=f"j{i}") for i in range(3)]
    cfg = AcceptConfig(targets=["work"], judges=judges, max_cost_usd=0.15)
    step = StepDefinition(id="acc", type="accept", accept_config=cfg)
    context = RunContext(
        run_id="00000000-0000-0000-0000-000000000005", input={}, step_outputs={"work": "text"}
    )
    judge = AsyncMock(
        return_value={
            "name": "j",
            "model": "haiku",
            "verdict": "approved",
            "reason": "ok",
            "cost_usd": 0.1,
        }
    )
    with patch("sandcastle.engine.executor._run_accept_judge", judge):
        evidence = await _accept_judge_round(step, cfg, context, 1)
    # $0 < $0.15 -> judge 1; $0.10 < $0.15 -> judge 2; $0.20 -> judge 3 not paid.
    assert judge.await_count == 2
    assert evidence["judges"][2]["verdict"] == "rejected"
    assert "not run" in evidence["judges"][2]["reason"]
    assert evidence["decision"] == "rejected"  # unanimous quorum, fail closed


async def test_accept_judges_stop_once_the_run_budget_is_used_up():
    from sandcastle.engine.dag import AcceptConfig, AcceptJudge
    from sandcastle.engine.executor import _accept_judge_round

    cfg = AcceptConfig(targets=["work"], judges=[AcceptJudge(rubric="r", name="j")])
    step = StepDefinition(id="acc", type="accept", accept_config=cfg)
    context = _spent_context(1.0, 1.0)
    context.step_outputs["work"] = "text"
    judge = AsyncMock()
    with patch("sandcastle.engine.executor._run_accept_judge", judge):
        evidence = await _accept_judge_round(step, cfg, context, 1)
    judge.assert_not_awaited()
    assert evidence["decision"] == "rejected"


# ---------------------------------------------------------------------------
# 5. Memoized replays cost 0 and are not counted twice
# ---------------------------------------------------------------------------


async def test_memoized_replay_is_free_and_leaves_the_budget_alone(tmp_path):
    from sandcastle.engine import executor as ex

    real_guard = ex._begin_effect_guard

    async def guard(step, context, parallel_index):
        if step.id == "paid":
            return None, StepResult(
                step_id="paid",
                output="remembered",
                cost_usd=0.0,
                replayed=True,
                original_cost_usd=5.0,
            )
        return await real_guard(step, context, parallel_index)

    stub = RunnerStub(turns=2)
    with patch("sandcastle.engine.executor._begin_effect_guard", side_effect=guard):
        result, _ = await _run(
            """
name: memo
steps:
  - id: paid
    type: llm
    prompt: "expensive the first time"
    max_cost_usd: 0.01
  - id: agent
    prompt: "uses {steps.paid.output}"
    depends_on: [paid]
""",
            stub,
            max_cost_usd=0.25,
            tmp_path=tmp_path,
        )
    assert result.status == "completed"
    assert result.outputs["paid"] == "remembered"
    # The $5 the first execution paid is not charged again: the agent step
    # still gets the whole $0.25.
    assert stub.requests[0]["max_budget_usd"] == pytest.approx(0.25)
    assert result.total_cost_usd == pytest.approx(0.125)


# ---------------------------------------------------------------------------
# Parsing and validation of max_cost_usd
# ---------------------------------------------------------------------------


def _wf(step_yaml: str):
    return parse_yaml_string(f"name: caps\nsteps:\n{step_yaml}")


def test_max_cost_usd_is_parsed_on_costed_steps():
    wf = _wf(
        '  - id: a\n    prompt: "x"\n    max_cost_usd: 0.5\n'
        '  - id: b\n    type: llm\n    prompt: "x"\n    max_cost_usd: 2\n'
    )
    assert wf.get_step("a").max_cost_usd == 0.5
    assert wf.get_step("b").max_cost_usd == 2.0
    assert validate(wf) == []


def test_max_cost_usd_defaults_to_no_cap():
    wf = _wf('  - id: a\n    prompt: "x"\n')
    assert wf.get_step("a").max_cost_usd is None


def test_negative_max_cost_usd_is_rejected_naming_the_step():
    wf = _wf('  - id: pricey\n    prompt: "x"\n    max_cost_usd: -1\n')
    errors = validate(wf)
    assert any("pricey" in e and "max_cost_usd" in e for e in errors), errors


@pytest.mark.parametrize("bad", ['"lots"', "true", ".nan", ".inf"])
def test_non_numeric_max_cost_usd_is_rejected(bad):
    with pytest.raises(ValueError, match="pricey.*max_cost_usd"):
        _wf(f'  - id: pricey\n    prompt: "x"\n    max_cost_usd: {bad}\n')


def test_max_cost_usd_on_a_step_that_spends_nothing_is_rejected():
    wf = _wf(
        "  - id: shape\n    type: transform\n    transform_config:\n"
        '      template: "1"\n    max_cost_usd: 1\n'
    )
    errors = validate(wf)
    assert any("shape" in e and "max_cost_usd" in e for e in errors), errors


# ---------------------------------------------------------------------------
# The cap reaches the runner unchanged on every sandbox backend
# ---------------------------------------------------------------------------


def _runtime(backend: str = "local") -> SandshoreRuntime:
    return SandshoreRuntime(anthropic_api_key="k", e2b_api_key="", sandbox_backend=backend)


def test_build_env_carries_max_budget_usd_in_the_runner_request():
    rt = _runtime()
    envs, _, _, _ = rt._build_env({"prompt": "p", "model": "sonnet", "max_budget_usd": 0.125})
    assert json.loads(envs["SANDCASTLE_REQUEST"])["max_budget_usd"] == 0.125


async def test_sandshore_result_carries_the_budget_stop():
    from sandcastle.engine.backends import SSEEvent

    rt = _runtime()

    async def stream(request, cancel_event=None):
        yield SSEEvent(
            event="result",
            data={
                "type": "result",
                "subtype": "error_max_budget_usd",
                "result": "partial",
                "total_cost_usd": 0.3,
                "num_turns": 3,
                "budget_exceeded": True,
                "budget_cap_usd": 0.25,
            },
        )

    with patch.object(rt, "query_stream", stream):
        result = await rt.query({"prompt": "p"})
    assert result.budget_exceeded is True
    assert result.budget_cap_usd == 0.25
    assert result.total_cost_usd == 0.3


async def test_local_backend_hands_the_request_to_node_unchanged(tmp_path):
    """Run a real node process that echoes the request it was given."""
    import shutil

    if shutil.which("node") is None:
        pytest.skip("node not installed")
    from sandcastle.engine.backends import LocalBackend

    (tmp_path / "runner-openai.mjs").write_text(
        "const r = JSON.parse(process.env.SANDCASTLE_REQUEST);\n"
        "process.stdout.write(JSON.stringify({type: 'result', result: 'x',"
        " cap: r.max_budget_usd}) + '\\n');\n"
    )
    request = {"prompt": "p", "max_budget_usd": 0.0625}
    with patch("sandcastle.engine.backends._RUNNER_DIR", tmp_path):
        events = [
            e
            async for e in LocalBackend(timeout=30).start(
                runner_file="runner-openai.mjs",
                envs={"SANDCASTLE_REQUEST": json.dumps(request)},
                use_claude_runner=False,
                timeout=30,
            )
        ]
    assert events[-1].data["cap"] == 0.0625


async def test_cloudflare_docker_and_e2b_backends_forward_the_request_env(tmp_path):
    """Read-the-code check made executable: each backend ships envs as given."""
    from unittest.mock import MagicMock

    from sandcastle.engine.backends import CloudflareBackend, DockerBackend, E2BBackend

    (tmp_path / "runner.mjs").write_text("// runner")
    request_env = json.dumps({"prompt": "p", "max_budget_usd": 0.0625})
    envs = {"SANDCASTLE_REQUEST": request_env}

    class Captured(Exception):
        pass

    # Cloudflare: the envs dict goes into the /run payload.
    seen: dict = {}
    client = AsyncMock()

    async def post(url, json=None, headers=None):
        seen["cf"] = json["envs"]["SANDCASTLE_REQUEST"]
        raise Captured

    client.post = post
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    with (
        patch("sandcastle.engine.backends._RUNNER_DIR", tmp_path),
        patch("httpx.AsyncClient", return_value=client),
    ):
        with pytest.raises(Captured):
            async for _ in CloudflareBackend(worker_url="https://w.example.dev").start(
                runner_file="runner.mjs", envs=envs, use_claude_runner=True, timeout=5
            ):
                pass

    # Docker: the envs become the container's Env list.
    docker_instance = MagicMock()

    async def create(config=None, **kwargs):
        seen["docker"] = config["Env"]
        raise Captured

    docker_instance.containers.create = create
    docker_module = MagicMock()
    docker_module.Docker = MagicMock(return_value=docker_instance)
    with (
        patch.dict("sys.modules", {"aiodocker": docker_module}),
        patch("sandcastle.engine.backends._RUNNER_DIR", tmp_path),
    ):
        backend = DockerBackend()
        with pytest.raises(Exception):
            async for _ in backend.start(
                runner_file="runner.mjs", envs=envs, use_claude_runner=True, timeout=5
            ):
                pass

    # E2B: the envs are the sandbox's environment.
    async def e2b_create(**kwargs):
        seen["e2b"] = kwargs["envs"]["SANDCASTLE_REQUEST"]
        raise Captured

    with patch("e2b.AsyncSandbox.create", side_effect=e2b_create):
        with pytest.raises(Captured):
            async for _ in E2BBackend(e2b_api_key="k").start(
                runner_file="runner.mjs", envs=envs, use_claude_runner=True, timeout=5
            ):
                pass

    assert seen["cf"] == request_env
    assert f"SANDCASTLE_REQUEST={request_env}" in seen["docker"]
    assert seen["e2b"] == request_env


def test_binary_fraction_costs_are_exact():
    # Guard for the arithmetic the tests above rely on.
    assert math.fsum([TURN] * 4) == 0.25
