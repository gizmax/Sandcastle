"""0.49: crash-resume is deterministic, and stuck runs are found while workers live.

0.46 made a crashed run replay from its first step and leaned on the effect
ledger to suppress the prefix that had already landed. That holds only while
every step upstream of a committed effect returns the same thing the second
time. A live step - an ``http`` GET, a ``code`` step reading the clock, a
``classify`` asking a model - does not, so the downstream POST resolves a
different body, gets a different fingerprint, and the ledger sees a brand new
effect. These tests reproduce that through the real worker entry points
(``run_workflow_job`` for the execution that dies, ``_recover_stuck_runs`` and
the local queue for the resume) and pin the fix: the resume journal.

The second half covers the other hole: recovery used to run only when a worker
started, so a run whose worker died while its siblings lived stayed RUNNING.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update

from sandcastle.models.db import Run, RunStatus, RunStep, async_session
from sandcastle.queue import worker as worker_mod
from sandcastle.queue.worker import _recover_stuck_runs

# ---------------------------------------------------------------------------
# Fixtures: a fake network that answers differently the second time
# ---------------------------------------------------------------------------


class _Network:
    """Patched httpx: records every request, varies GET answers, can hang."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.hang_url: str | None = None
        self.model_replies: list[str] = []
        self.model_calls = 0
        self._counters: dict[str, int] = {}

    def count(self, method: str, fragment: str = "") -> int:
        return sum(1 for m, url, _ in self.calls if m == method.upper() and fragment in url)

    def bodies(self, fragment: str) -> list:
        return [kw.get("content") or kw.get("json") for m, url, kw in self.calls if fragment in url]

    def _next(self, key: str) -> int:
        self._counters[key] = self._counters.get(key, 0) + 1
        return self._counters[key]

    def answer(self, method: str, url: str) -> dict:
        if "inventory" in url:
            # The world moved between the crash and the resume.
            return {"level": 5 + 2 * self._next("stock")}
        if "pricing" in url:
            # One counter across all SKUs: every answer differs, so a replay
            # that handed item b's record to item a would change the order body.
            return {"price": 100 + self._next("pricing")}
        return {"ok": True, "n": self._next(url)}


def _response(payload: dict) -> MagicMock:
    import json

    response = MagicMock()
    response.json.return_value = payload
    response.status_code = 200
    response.text = json.dumps(payload)
    response.content = response.text.encode()
    response.headers = {"content-type": "application/json"}
    response.raise_for_status = MagicMock()
    return response


@pytest.fixture(autouse=True)
async def _settle_runs_left_behind():
    """The test DB is shared across the session, and every recovery sweep reads
    all RUNNING runs. Settle the ones these tests strand so a later sweep in
    another file never requeues them."""
    yield
    async with async_session() as session:
        await session.execute(
            update(Run)
            .where(
                Run.workflow_name.like("resume-%"),
                Run.status.in_([RunStatus.RUNNING, RunStatus.QUEUED]),
            )
            .values(status=RunStatus.CANCELLED)
        )
        await session.commit()


@pytest.fixture
def network():
    net = _Network()

    async def _request(**kwargs):
        method = str(kwargs.get("method", "")).upper()
        url = str(kwargs.get("url", ""))
        net.calls.append((method, url, kwargs))
        if net.hang_url and net.hang_url in url:
            # The worker dies here: the task is cancelled underneath the
            # request, as arq's timeout or a SIGKILL would abandon it.
            await asyncio.sleep(3600)
        return _response(net.answer(method, url))

    async def _post(url, headers=None, json=None, **_):
        # Only the classify step uses client.post (the model provider).
        net.model_calls += 1
        reply = net.model_replies.pop(0) if net.model_replies else "refund"
        return _response(
            {
                "content": [{"type": "text", "text": reply}],
                "usage": {"input_tokens": 1000, "output_tokens": 5},
            }
        )

    with patch("httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.request = AsyncMock(side_effect=_request)
        client.post = AsyncMock(side_effect=_post)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client_cls.return_value = client
        yield net


@pytest.fixture
def workflows_on_disk(tmp_path):
    from sandcastle.config import settings

    settings.workflows_dir = str(tmp_path)

    def _write(name: str, yaml_text: str) -> None:
        (tmp_path / f"{name}.yaml").write_text(yaml_text)

    return _write


async def _insert_queued_run(workflow_name: str, input_data: dict | None = None) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with async_session() as session:
        session.add(
            Run(
                id=run_id,
                workflow_name=workflow_name,
                status=RunStatus.QUEUED,
                input_data=input_data or {},
            )
        )
        await session.commit()
    return run_id


async def _wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached before the simulated crash")
        await asyncio.sleep(0.01)


async def _run_then_kill_worker(
    run_id: uuid.UUID,
    yaml_text: str,
    net: _Network,
    hang_url: str,
    input_data: dict | None = None,
) -> None:
    """Execute the run through the real worker job, then kill it mid-flight.

    The job is cancelled while ``hang_url`` is in flight, which leaves the run
    row exactly as a dead worker does: RUNNING, never completed. The start time
    is then aged past the dead-worker threshold, which is the only thing a
    real crash would add (wall-clock time).
    """
    net.hang_url = hang_url
    job = asyncio.create_task(
        worker_mod.run_workflow_job({}, yaml_text, input_data or {}, str(run_id))
    )
    await _wait_for(lambda: net.count("GET", hang_url) >= 1)
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)
    net.hang_url = None

    async with async_session() as session:
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(started_at=datetime.now(timezone.utc) - timedelta(days=1))
        )
        await session.commit()
    run = await _load_run(run_id)
    assert run.status == RunStatus.RUNNING, "the simulated crash must strand the run"


async def _drain_local_queue() -> None:
    for _ in range(50):
        pending = [t for t in list(worker_mod._background_tasks) if not t.done()]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)
    worker_mod._background_tasks.clear()


async def _load_run(run_id: uuid.UUID) -> Run:
    async with async_session() as session:
        return await session.get(Run, run_id)


async def _step_row(run_id: uuid.UUID, step_id: str) -> RunStep | None:
    async with async_session() as session:
        return await session.scalar(
            select(RunStep).where(RunStep.run_id == run_id, RunStep.step_id == step_id)
        )


# ---------------------------------------------------------------------------
# Hole 1: a live step answering differently on resume re-fires a later effect
# ---------------------------------------------------------------------------

WF_STOCK_THEN_ORDER = """
name: resume-stock-then-order
description: Read stock, order that many, confirm (the confirm hangs once)
default_model: sonnet
steps:
  - id: stock
    type: http
    http_config:
      url: https://inventory.internal/v1/stock
      method: GET
  - id: order
    type: http
    depends_on: [stock]
    http_config:
      url: https://orders.internal/v1/orders
      method: POST
      body: '{"qty": {steps.stock.output.level}}'
  - id: confirm
    type: http
    depends_on: [order]
    http_config:
      url: https://orders.internal/v1/confirm?stock={steps.stock.status}
      method: GET
"""


@pytest.mark.asyncio
async def test_live_get_that_changes_on_resume_does_not_reorder(network, workflows_on_disk):
    """The headline: GET stock -> POST order, crash, resume. One order, not two.

    Before 0.49 the resumed GET returned 9 instead of 7, the POST body became
    {"qty": 9}, its fingerprint changed, and the ledger let a second order out.
    """
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")

    await _run_then_kill_worker(run_id, WF_STOCK_THEN_ORDER, network, "/v1/confirm")
    assert network.count("POST", "/v1/orders") == 1, "the order landed before the crash"

    await _recover_stuck_runs()
    await _drain_local_queue()

    assert network.count("POST", "/v1/orders") == 1  # <-- THE assertion
    # The completed GET came back out of the journal rather than the network...
    assert network.count("GET", "/v1/stock") == 1
    # ...while the step that was in flight at the crash ran again.
    assert network.count("GET", "/v1/confirm") == 2

    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error
    assert run.recovery_attempts == 1

    # Through the ordinary completion path: a real run_steps row with the
    # recorded output, flagged as replayed...
    stock = await _step_row(run_id, "stock")
    assert stock.status == "completed"
    assert stock.output_data["level"] == 7
    assert stock.replayed is True
    # ...and a working {steps.stock.status} reference downstream.
    confirm_urls = [url for m, url, _ in network.calls if "/v1/confirm" in url]
    assert confirm_urls[-1].endswith("stock=completed"), confirm_urls


WF_CODE_THEN_CHARGE = """
name: resume-code-then-charge
description: A code step that is not deterministic, then a charge built from it
default_model: sonnet
steps:
  - id: nonce
    type: code
    code_config:
      code: "result = {'nonce': 1}"
  - id: charge
    type: http
    depends_on: [nonce]
    http_config:
      url: https://billing.internal/v1/charges
      method: POST
      body: '{"idempotency": "{steps.nonce.output.nonce}"}'
  - id: confirm
    type: http
    depends_on: [charge]
    http_config:
      url: https://billing.internal/v1/confirm
      method: GET
"""


@pytest.mark.asyncio
async def test_nondeterministic_code_step_does_not_recharge(network, workflows_on_disk):
    """Same hole through a ``code`` step using the clock or randomness."""
    from sandcastle.engine.executor import StepResult

    workflows_on_disk("resume-code-then-charge", WF_CODE_THEN_CHARGE)
    run_id = await _insert_queued_run("resume-code-then-charge")
    calls = {"n": 0}

    async def _clocky_code(step, context, *args, **kwargs):
        calls["n"] += 1
        return StepResult(step_id=step.id, output={"nonce": f"t{calls['n']}"}, status="completed")

    with patch("sandcastle.engine.executor._execute_code_step", side_effect=_clocky_code):
        await _run_then_kill_worker(run_id, WF_CODE_THEN_CHARGE, network, "/v1/confirm")
        await _recover_stuck_runs()
        await _drain_local_queue()

    assert network.count("POST", "/v1/charges") == 1
    assert calls["n"] == 1, "the completed code step is replayed, not re-run"
    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error


WF_CLASSIFY_THEN_BRANCH = """
name: resume-classify-then-branch
description: A model picks a branch; each branch performs a different POST
default_model: sonnet
steps:
  - id: triage
    type: classify
    classify_config:
      categories: [refund, complaint]
      input: "Customer wrote in about order 42"
      model: haiku
      branches:
        refund: [refund_post]
        complaint: [complaint_post]
  - id: refund_post
    type: http
    depends_on: [triage]
    http_config:
      url: https://crm.internal/v1/refunds
      method: POST
      body: '{"order": 42}'
  - id: complaint_post
    type: http
    depends_on: [triage]
    http_config:
      url: https://crm.internal/v1/complaints
      method: POST
      body: '{"order": 42}'
  - id: confirm
    type: http
    depends_on: [refund_post, complaint_post]
    http_config:
      url: https://crm.internal/v1/confirm
      method: GET
"""


@pytest.fixture
def fake_model():
    info = MagicMock(
        provider="claude",
        api_model_id="claude-haiku",
        input_price_per_m=1.0,
        output_price_per_m=5.0,
        api_base_url=None,
    )
    with (
        patch("sandcastle.engine.providers.resolve_model", return_value=info),
        patch("sandcastle.engine.providers.get_api_key", return_value="test-key"),
    ):
        yield


@pytest.mark.asyncio
async def test_classify_keeps_its_branch_and_does_not_respend(
    network, fake_model, workflows_on_disk
):
    """``classify`` calls a model: on resume it re-spent and could switch branch.

    The model says "refund" before the crash and would say "complaint" after.
    The resumed run must stay on the refund branch - the complaint POST never
    fires - and must not pay for the classification twice.
    """
    workflows_on_disk("resume-classify-then-branch", WF_CLASSIFY_THEN_BRANCH)
    run_id = await _insert_queued_run("resume-classify-then-branch")
    network.model_replies = ["refund", "complaint"]

    await _run_then_kill_worker(run_id, WF_CLASSIFY_THEN_BRANCH, network, "/v1/confirm")
    assert network.count("POST", "/v1/refunds") == 1

    await _recover_stuck_runs()
    await _drain_local_queue()

    assert network.model_calls == 1, "the classification is paid for once"
    assert network.count("POST", "/v1/complaints") == 0, "the other branch stays skipped"
    assert network.count("POST", "/v1/refunds") == 1
    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error
    triage = await _step_row(run_id, "triage")
    assert triage.output_data["category"] == "refund"
    assert triage.replayed is True
    skipped = await _step_row(run_id, "complaint_post")
    assert skipped is None or skipped.status != "completed"


WF_FANOUT_THEN_ORDER = """
name: resume-fanout-then-order
description: Price each SKU in parallel, place one order with the prices
default_model: sonnet
steps:
  - id: price
    type: http
    parallel_over: "{input.skus}"
    http_config:
      url: https://pricing.internal/v1/price?sku={input._item}
      method: GET
  - id: order
    type: http
    depends_on: [price]
    http_config:
      url: https://orders.internal/v1/orders
      method: POST
      body: '{"prices": {steps.price.output}}'
  - id: confirm
    type: http
    depends_on: [order]
    http_config:
      url: https://orders.internal/v1/confirm
      method: GET
"""


@pytest.mark.asyncio
async def test_fan_out_items_replay_by_parallel_index(network, workflows_on_disk):
    """Each fan-out item replays its own recorded answer, not a sibling's."""
    workflows_on_disk("resume-fanout-then-order", WF_FANOUT_THEN_ORDER)
    skus = {"skus": ["a", "b", "c"]}
    run_id = await _insert_queued_run("resume-fanout-then-order", skus)

    await _run_then_kill_worker(
        run_id, WF_FANOUT_THEN_ORDER, network, "/v1/confirm", input_data=skus
    )
    await _recover_stuck_runs()
    await _drain_local_queue()

    # One order: the resumed body listed the same prices in the same order.
    assert network.count("POST", "/v1/orders") == 1
    assert network.count("GET", "pricing.internal") == 3
    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error


WF_CHILD_STOCK_ORDER = """
name: resume-child-stock-order
description: Child workflow - read stock, order that many
default_model: sonnet
steps:
  - id: stock
    type: http
    http_config:
      url: https://inventory.internal/v1/stock
      method: GET
  - id: order
    type: http
    depends_on: [stock]
    http_config:
      url: https://orders.internal/v1/orders
      method: POST
      body: '{"qty": {steps.stock.output.level}}'
"""

WF_PARENT_OF_CHILD = """
name: resume-parent-of-child
description: Runs the child, then confirms (the confirm hangs once)
default_model: sonnet
steps:
  - id: buy
    type: sub_workflow
    sub_workflow:
      workflow: resume-child-stock-order
  - id: confirm
    type: http
    depends_on: [buy]
    http_config:
      url: https://orders.internal/v1/confirm
      method: GET
"""


@pytest.mark.asyncio
async def test_child_workflow_live_steps_replay_on_parent_resume(network, workflows_on_disk):
    """A sub_workflow child gets a fresh run id on every launch; its journal
    lineage is derived from the parent's, so its GET still replays."""
    workflows_on_disk("resume-child-stock-order", WF_CHILD_STOCK_ORDER)
    workflows_on_disk("resume-parent-of-child", WF_PARENT_OF_CHILD)
    run_id = await _insert_queued_run("resume-parent-of-child")

    await _run_then_kill_worker(run_id, WF_PARENT_OF_CHILD, network, "/v1/confirm")
    assert network.count("POST", "/v1/orders") == 1

    await _recover_stuck_runs()
    await _drain_local_queue()

    assert network.count("POST", "/v1/orders") == 1
    assert network.count("GET", "/v1/stock") == 1
    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error


@pytest.mark.asyncio
async def test_user_replay_still_fetches_fresh(network, workflows_on_disk):
    """Replay and fork keep their semantics: a fresh GET, in the same scope.

    The journal is keyed by the run (and its resume lineage), not by the
    effect scope, so a replay - a new run in the parent's scope - never sees
    the parent's recorded GET.
    """
    from sandcastle.engine.dag import build_plan, parse_yaml_string
    from sandcastle.engine.executor import execute_workflow
    from sandcastle.engine.storage import create_storage

    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")
    await _run_then_kill_worker(run_id, WF_STOCK_THEN_ORDER, network, "/v1/confirm")

    workflow = parse_yaml_string(WF_STOCK_THEN_ORDER)
    await execute_workflow(
        workflow=workflow,
        plan=build_plan(workflow),
        input_data={},
        run_id=str(uuid.uuid4()),
        storage=create_storage(),
        effect_scope_id=str(run_id),
    )
    assert network.count("GET", "/v1/stock") == 2, "a replay reads the world again"


@pytest.mark.asyncio
async def test_kill_switch_writes_no_journal(network, workflows_on_disk):
    """``EFFECT_LEDGER_ENABLED=0`` turns the journal off along with the ledger."""
    from sandcastle.config import settings
    from sandcastle.models.db import StepJournal

    settings.effect_ledger_enabled = False
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")
    await worker_mod.run_workflow_job({}, WF_STOCK_THEN_ORDER, {}, str(run_id))

    async with async_session() as session:
        rows = (
            await session.scalars(select(StepJournal).where(StepJournal.run_id == str(run_id)))
        ).all()
    assert rows == []


@pytest.mark.asyncio
async def test_first_execution_records_but_never_reads(network, workflows_on_disk):
    """A run that never crashed reads nothing back: every GET is live."""
    from sandcastle.models.db import StepJournal

    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")
    with patch(
        "sandcastle.engine.resume_journal.ResumeJournal.lookup",
        new_callable=AsyncMock,
    ) as lookup:
        await worker_mod.run_workflow_job({}, WF_STOCK_THEN_ORDER, {}, str(run_id))
    lookup.assert_not_awaited()

    async with async_session() as session:
        rows = (
            await session.scalars(select(StepJournal).where(StepJournal.run_id == str(run_id)))
        ).all()
    # stock and confirm are live leaves; order is the ledger's, not the journal's.
    assert sorted(r.step_id for r in rows) == ["confirm", "stock"]


@pytest.mark.asyncio
async def test_unreachable_journal_on_resume_fails_closed_on_a_server(network, workflows_on_disk):
    """A resume that cannot read the journal does not silently go live.

    Same rule as the ledger: on a server (``EFFECT_LEDGER_REQUIRED`` unset, not
    local mode) an unreadable record fails the step instead of guessing.
    """
    from sandcastle.config import settings

    # What a server deployment resolves EFFECT_LEDGER_REQUIRED to by default
    # (the test DB is SQLite, which reads as local mode).
    settings.effect_ledger_required = True
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")
    await _run_then_kill_worker(run_id, WF_STOCK_THEN_ORDER, network, "/v1/confirm")

    with patch(
        "sandcastle.engine.resume_journal.ResumeJournal._select",
        new_callable=AsyncMock,
        side_effect=RuntimeError("no such table: run_step_journal"),
    ):
        await _recover_stuck_runs()
        await _drain_local_queue()

    assert network.count("POST", "/v1/orders") == 1
    assert network.count("GET", "/v1/stock") == 1, "no live re-read without a journal"
    run = await _load_run(run_id)
    assert run.status == RunStatus.FAILED
    assert "resume journal" in (run.error or "")


@pytest.mark.asyncio
async def test_unreachable_journal_in_local_mode_runs_live(network, workflows_on_disk):
    """``--local`` keeps the documented degrade: warn and execute live."""
    from sandcastle.config import settings

    assert settings.is_local_mode, "the test DB is SQLite"
    settings.effect_ledger_required = None
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")
    await _run_then_kill_worker(run_id, WF_STOCK_THEN_ORDER, network, "/v1/confirm")

    with patch(
        "sandcastle.engine.resume_journal.ResumeJournal._select",
        new_callable=AsyncMock,
        side_effect=RuntimeError("no such table: run_step_journal"),
    ):
        await _recover_stuck_runs()
        await _drain_local_queue()

    assert network.count("GET", "/v1/stock") == 2
    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error


# ---------------------------------------------------------------------------
# Journal keys: loop iterations and repeated executions stay apart
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_journal_keys_separate_iterations_and_occurrences():
    """``iteration_index`` and the occurrence counter are load-bearing.

    Without them every loop iteration of a step with a constant fingerprint,
    or an ``accept`` re-work round of the same target, would share one record
    and the resume would hand iteration 0's answer to all of them.
    """
    from sandcastle.engine.resume_journal import journal_key

    base = dict(journal_id="j", tenant_id=None, step_id="s", fingerprint="f")
    keys = {
        journal_key(**base, parallel_index=None, iteration_index=0, occurrence=0),
        journal_key(**base, parallel_index=None, iteration_index=1, occurrence=0),
        journal_key(**base, parallel_index=0, iteration_index=None, occurrence=0),
        journal_key(**base, parallel_index=None, iteration_index=None, occurrence=0),
        journal_key(**base, parallel_index=None, iteration_index=None, occurrence=1),
        journal_key(
            **{**base, "tenant_id": "t2"}, parallel_index=None, iteration_index=None, occurrence=0
        ),
    }
    assert len(keys) == 6


# ---------------------------------------------------------------------------
# Hole 2: recovery runs while workers are alive, not only at startup
# ---------------------------------------------------------------------------


async def _insert_stuck_run(workflow_name: str) -> uuid.UUID:
    run_id = uuid.uuid4()
    async with async_session() as session:
        session.add(
            Run(
                id=run_id,
                workflow_name=workflow_name,
                status=RunStatus.RUNNING,
                input_data={},
                started_at=datetime.now(timezone.utc) - timedelta(days=1),
            )
        )
        await session.commit()
    return run_id


def test_worker_sweeps_stuck_runs_on_a_schedule():
    """A cron job, not just the startup hook, recovers stranded runs."""
    jobs = getattr(worker_mod.WorkerSettings, "cron_jobs", None) or []
    names = [getattr(job, "name", "") for job in jobs]
    assert any("recover_stuck_runs" in name for name in names), names


@pytest.mark.asyncio
async def test_periodic_sweep_requeues_a_run_orphaned_while_workers_live(workflows_on_disk):
    """The cron entry point actually recovers - no worker restart involved."""
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_stuck_run("resume-stock-then-order")

    with patch("sandcastle.queue.worker.enqueue_workflow", new_callable=AsyncMock) as enq:
        await worker_mod.recover_stuck_runs_job({})

    assert [c.args[2] for c in enq.await_args_list].count(str(run_id)) == 1
    run = await _load_run(run_id)
    assert run.status == RunStatus.QUEUED
    assert run.recovery_attempts == 1


def test_sweep_interval_is_a_setting_with_a_safe_default():
    from sandcastle.config import Settings
    from sandcastle.queue.worker import _sweep_cron_kwargs

    assert Settings.model_fields["stuck_run_sweep_seconds"].default == 60
    assert _sweep_cron_kwargs(60) == {"second": {0}}
    assert _sweep_cron_kwargs(15) == {"second": {0, 15, 30, 45}}
    assert _sweep_cron_kwargs(300) == {
        "minute": {0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
        "second": {0},
    }
    assert _sweep_cron_kwargs(0) is None


@pytest.mark.asyncio
async def test_concurrent_sweeps_requeue_a_run_exactly_once(workflows_on_disk):
    """Several workers sweeping in the same instant: one requeue, attempt 1.

    The RUNNING -> QUEUED transition is a compare-and-swap on status and the
    attempt counter, so the losers' UPDATEs match no row.
    """
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_stuck_run("resume-stock-then-order")

    with patch("sandcastle.queue.worker.enqueue_workflow", new_callable=AsyncMock) as enq:
        await asyncio.gather(*[_recover_stuck_runs() for _ in range(5)])

    ours = [c for c in enq.await_args_list if c.args[2] == str(run_id)]
    assert len(ours) == 1
    run = await _load_run(run_id)
    assert run.status == RunStatus.QUEUED
    assert run.recovery_attempts == 1


@pytest.mark.asyncio
async def test_stale_heartbeat_marks_a_run_dead_before_twice_the_timeout(workflows_on_disk):
    """A heartbeat cuts detection from 2 x job timeout to the stale window."""
    from sandcastle.config import settings

    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    now = datetime.now(timezone.utc)
    stale = uuid.uuid4()
    fresh = uuid.uuid4()
    async with async_session() as session:
        for rid, beat in (
            (stale, now - timedelta(seconds=settings.run_heartbeat_stale_seconds + 30)),
            (fresh, now - timedelta(seconds=5)),
        ):
            session.add(
                Run(
                    id=rid,
                    workflow_name="resume-stock-then-order",
                    status=RunStatus.RUNNING,
                    input_data={},
                    # Well inside 2 x job timeout: the old rule would wait.
                    started_at=now - timedelta(minutes=6),
                    heartbeat_at=beat,
                )
            )
        await session.commit()

    with patch("sandcastle.queue.worker.enqueue_workflow", new_callable=AsyncMock):
        await _recover_stuck_runs()

    assert (await _load_run(stale)).status == RunStatus.QUEUED
    assert (await _load_run(fresh)).status == RunStatus.RUNNING


@pytest.mark.asyncio
async def test_running_job_beats_its_heartbeat(network, workflows_on_disk):
    """``run_workflow_job`` stamps ``heartbeat_at`` while it executes."""
    from sandcastle.config import settings

    settings.run_heartbeat_seconds = 0.05
    workflows_on_disk("resume-stock-then-order", WF_STOCK_THEN_ORDER)
    run_id = await _insert_queued_run("resume-stock-then-order")
    network.hang_url = "/v1/confirm"
    job = asyncio.create_task(worker_mod.run_workflow_job({}, WF_STOCK_THEN_ORDER, {}, str(run_id)))
    await _wait_for(lambda: network.count("GET", "/v1/confirm") >= 1)
    first = (await _load_run(run_id)).heartbeat_at
    await asyncio.sleep(0.2)
    second = (await _load_run(run_id)).heartbeat_at
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)
    assert first is not None and second is not None
    assert second > first
