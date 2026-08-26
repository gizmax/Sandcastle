"""Workstream 1: a child workflow's side effects fire once per parent lineage.

0.46 gave a crashed run the ability to resume in its own effect scope and left
one hole open in writing: a ``sub_workflow`` or ``delegate`` child ran in a
scope of its own freshly minted run id, so a resumed parent re-executed a
completed child's POST. This closes it by *deriving* the child's scope from the
parent's lineage plus the step's fan-out position.

The two headline tests are the roadmap's definition of done: kill a parent
after its child's POST committed and the POST fires zero more times; fan out to
three children and see three POSTs on the first run, zero on resume, under
three provably distinct effect keys.

Like ``tests/test_crash_resume_046.py``, the recovery tests go through the real
worker entry points rather than calling ``execute_workflow`` directly - the
thing under test is what a *resumed* parent does. The derivation itself is also
tested directly, because properties like "depth 2 does not collide" are
cheaper and sharper to state as algebra than to stage as a workflow.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from sandcastle.engine.effects import derive_child_scope_id
from sandcastle.models.db import Run, RunStatus, StepEffect, async_session
from sandcastle.queue import worker as worker_mod
from sandcastle.queue.worker import _recover_stuck_runs

# The child that spends. One POST, constant URL and constant body, so nothing
# about the *request* distinguishes one child from another - only the scope
# does. That is deliberate: a fan-out test whose children POST different bodies
# would pass on the fingerprint alone and prove nothing about scopes.
WF_CHILD_CHARGE = """
name: child-charge
description: The child that spends
default_model: sonnet
steps:
  - id: charge
    type: http
    http_config:
      url: https://billing.internal/v1/charges
      method: POST
      body: '{"amount": 4200}'
"""

# A single child, then a GET that hangs. The GET is ``replay: live``
# (SAFE_HTTP_METHODS) so it takes no claim of its own - a clean way to strand
# the parent after the child's POST has committed. Same trick as 0.46.
WF_PARENT_ONE_CHILD = """
name: parent-one-child
description: A sub_workflow that spends, then a poll that hangs
default_model: sonnet
steps:
  - id: spend
    type: sub_workflow
    sub_workflow:
      workflow: child-charge
  - id: poll
    type: http
    depends_on: [spend]
    http_config:
      url: https://billing.internal/v1/status
      method: GET
"""

WF_PARENT_FANOUT = """
name: parent-fanout
description: Three children that each spend, then a poll that hangs
default_model: sonnet
steps:
  - id: spend
    type: sub_workflow
    sub_workflow:
      workflow: child-charge
      parallel_over: "{input.targets}"
      max_concurrent: 3
  - id: poll
    type: http
    depends_on: [spend]
    http_config:
      url: https://billing.internal/v1/status
      method: GET
"""

WF_PARENT_DELEGATE = """
name: parent-delegate
description: A delegate that spends, then a poll that hangs
default_model: sonnet
steps:
  - id: spend
    type: delegate
    delegate_config:
      workflow: child-charge
      task_description: "charge the customer"
  - id: poll
    type: http
    depends_on: [spend]
    http_config:
      url: https://billing.internal/v1/status
      method: GET
"""

# Depth 2: two middles, each fanning out to two leaves. Four POSTs, and under
# the naive "hand the parent's scope down" fix only two - the grandchild's
# ``_index`` (j) overwrites the middle's (i), so (i=0,j=1) and (i=1,j=1)
# collapse. This is the shape that warning was about.
WF_MID_FANOUT = """
name: mid-fanout
description: Middle layer - fans out to two leaves
default_model: sonnet
steps:
  - id: leaves
    type: sub_workflow
    sub_workflow:
      workflow: child-charge
      parallel_over: "{input.leaves}"
      max_concurrent: 2
"""

WF_PARENT_DEPTH_TWO = """
name: parent-depth-two
description: Two middles, each fanning out to two leaves
default_model: sonnet
steps:
  - id: spend
    type: sub_workflow
    sub_workflow:
      workflow: mid-fanout
      parallel_over: "{input.targets}"
      max_concurrent: 2
      input_mapping:
        leaves: input.leaves
"""

# A parent whose own step id is the same as the child's. Under a shared scope
# these two POSTs are one effect and the second silently returns the first's
# output; under derived scopes they are two.
WF_PARENT_SAME_STEP_ID = """
name: parent-same-step-id
description: Parent and child both have a step called 'charge'
default_model: sonnet
steps:
  - id: charge
    type: http
    http_config:
      url: https://billing.internal/v1/charges
      method: POST
      body: '{"amount": 4200}'
  - id: spend
    type: sub_workflow
    depends_on: [charge]
    sub_workflow:
      workflow: child-charge
"""


class _Recorder:
    """Counts outbound requests, split by method, made through patched httpx."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.hang_on_get = False

    def count(self, method: str, url_fragment: str = "") -> int:
        return sum(
            1
            for c in self.calls
            if str(c.get("method", "")).upper() == method.upper()
            and url_fragment in str(c.get("url", ""))
        )

    def charges(self) -> int:
        """POSTs to the billing endpoint only.

        Named rather than counted by method alone because ``_recover_stuck_runs``
        sweeps *every* stranded run in the shared test database, and a
        neighbour's recovered run would otherwise be counted as one of ours.
        """
        return self.count("POST", "/v1/charges")

    def polls(self) -> int:
        return self.count("GET", "/v1/status")


@pytest.fixture
async def empty_ledger():
    """Start the test with an empty ledger and nobody else's run left stranded.

    Two pieces of shared state, one SQLite file for the whole session:

    - These tests count ledger rows for a step called ``charge``, so a
      neighbour's rows would be counted as ours.
    - ``_recover_stuck_runs`` sweeps **every** run stranded in RUNNING, not
      just the one the test inserted. A test that deliberately crashes a parent
      and never recovers it leaves exactly such a run behind, and the next
      test's sweep would re-execute it - re-charging, and inflating the count
      the assertion is about.

    Both are cleared before the test, never after, so a test can never delete
    something a neighbour is mid-way through writing. Not autouse: the pure
    derivation tests are synchronous and touch no database.
    """
    from sqlalchemy import delete, update

    async with async_session() as session:
        await session.execute(delete(StepEffect))
        await session.execute(
            update(Run)
            .where(Run.status == RunStatus.RUNNING)
            .values(status=RunStatus.FAILED, error="quiesced by test setup")
        )
        await session.commit()
    yield


@pytest.fixture
def patched_httpx():
    """Patch httpx.AsyncClient so no request can leave the process."""
    recorder = _Recorder()

    response = MagicMock()
    response.json.return_value = {"charge": "CH-4200"}
    response.status_code = 200
    response.text = '{"charge": "CH-4200"}'
    response.headers = {"content-type": "application/json"}

    async def _request(**kwargs):
        recorder.calls.append(kwargs)
        if recorder.hang_on_get and str(kwargs.get("method", "")).upper() == "GET":
            # The worker dies here, exactly as arq's job timeout or a SIGKILL
            # would abandon the task.
            await asyncio.sleep(3600)
        return response

    with patch("httpx.AsyncClient") as client_cls:
        client = AsyncMock()
        client.request = AsyncMock(side_effect=_request)
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client_cls.return_value = client
        yield recorder


@pytest.fixture
def workflows_on_disk(tmp_path):
    """Point ``workflows_dir`` at a tmp dir and return a writer for it.

    Both halves need it: recovery reloads the parent through the version-aware
    loader (which falls back to disk), and ``_execute_sub_workflow_step``
    resolves the child by name inside ``workflows_dir``.
    """
    from sandcastle.config import settings

    original = settings.workflows_dir
    settings.workflows_dir = str(tmp_path)

    def _write(name: str, yaml_text: str) -> None:
        (tmp_path / f"{name}.yaml").write_text(yaml_text)

    _write("child-charge", WF_CHILD_CHARGE)
    yield _write
    settings.workflows_dir = original


async def _insert_stuck_run(
    workflow_name: str,
    *,
    input_data: dict | None = None,
    stale_seconds: int = 86_400,
) -> uuid.UUID:
    """Insert a run in exactly the state a dead worker leaves behind."""
    run_id = uuid.uuid4()
    async with async_session() as session:
        session.add(
            Run(
                id=run_id,
                workflow_name=workflow_name,
                status=RunStatus.RUNNING,
                input_data=input_data or {},
                started_at=datetime.now(timezone.utc)
                - timedelta(seconds=stale_seconds),
                recovery_attempts=0,
            )
        )
        await session.commit()
    return run_id


async def _drain_local_queue() -> None:
    """Await the in-process tasks ``enqueue_workflow`` spawns in local mode."""
    for _ in range(50):
        pending = [t for t in list(worker_mod._background_tasks) if not t.done()]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)
    worker_mod._background_tasks.clear()


async def _load_run(run_id: uuid.UUID) -> Run:
    async with async_session() as session:
        return await session.get(Run, run_id)


async def _wait_for_committed_charges(expected: int) -> int:
    """Let the event loop run until *expected* charges are committed.

    The crash has to land after the child's POST **committed**, which is a
    later moment than the POST being sent: the ledger row is settled by
    ``_finish_effect_guard`` once the step returns. Waiting on the request
    count instead - or on a fixed sleep - leaves the claim ``in_flight`` under
    suite load, and a resumed run then reports the effect as *uncertain*
    rather than memoizing it. Poll the thing the assertion is actually about.
    """
    for _ in range(600):
        rows = await _committed_charges()
        if len(rows) >= expected:
            return len(rows)
        await asyncio.sleep(0.01)
    return len(await _committed_charges())


async def _crash_after_the_children_charge(
    run_id: uuid.UUID,
    workflow_yaml: str,
    recorder: _Recorder,
    expected_posts: int,
    input_data: dict | None = None,
) -> None:
    """Execute the parent for real, then abandon it mid-flight.

    The children's POSTs land and commit; the parent's GET hangs and the task
    is cancelled underneath it, leaving the run row stranded in RUNNING the way
    a killed worker would.
    """
    from sandcastle.engine.dag import build_plan, parse_yaml_string
    from sandcastle.engine.executor import execute_workflow
    from sandcastle.engine.storage import create_storage

    workflow = parse_yaml_string(workflow_yaml)
    recorder.hang_on_get = True
    task = asyncio.create_task(
        execute_workflow(
            workflow=workflow,
            plan=build_plan(workflow),
            input_data=input_data or {},
            run_id=str(run_id),
            storage=create_storage(),
            effect_scope_id=str(run_id),
        )
    )
    committed = await _wait_for_committed_charges(expected_posts)
    assert committed == expected_posts, (
        f"the crash must land after {expected_posts} committed charge(s), "
        f"saw {committed}"
    )
    # ...and while the parent is hanging on its poll, which is the crash this
    # models: the children are paid for, the parent is not finished.
    for _ in range(600):
        if recorder.polls() >= 1:
            break
        await asyncio.sleep(0.01)
    assert recorder.polls() == 1, "the parent should be stuck on its poll"
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    recorder.hang_on_get = False


async def _committed_charges() -> list[StepEffect]:
    """Every committed ledger row for a ``charge`` step.

    The ``empty_ledger`` fixture is what makes an unqualified count honest.
    """
    async with async_session() as session:
        rows = (
            await session.scalars(
                select(StepEffect).where(
                    StepEffect.step_id == "charge",
                    StepEffect.status == "committed",
                )
            )
        ).all()
    return list(rows)


# ---------------------------------------------------------------------------
# DoD (a): a resumed parent does not re-charge through its child
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_crashed_parent_does_not_refire_the_childs_post(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """The headline guarantee of workstream 1.

    A parent dies with its child's committed POST behind it. Recovery requeues
    the parent, it replays from the top, the ``sub_workflow`` step re-executes
    (composites are never memoized - they are guard-exempt), and the child's
    POST comes back out of the ledger instead of the network.
    """
    workflows_on_disk("parent-one-child", WF_PARENT_ONE_CHILD)
    run_id = await _insert_stuck_run("parent-one-child")

    await _crash_after_the_children_charge(
        run_id, WF_PARENT_ONE_CHILD, patched_httpx, expected_posts=1
    )
    assert patched_httpx.charges() == 1, "the child's charge should have landed"

    await _recover_stuck_runs()
    await _drain_local_queue()

    assert patched_httpx.charges() == 1  # <-- THE assertion

    # The parent really did re-run - otherwise this passes on a run that never
    # restarted at all.
    assert patched_httpx.polls() == 2

    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error
    assert run.recovery_attempts == 1


@pytest.mark.asyncio
async def test_the_childs_effect_lives_in_a_derived_scope_not_its_run_id(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """Anti-false-pass guard for the test above.

    The POST is suppressed only because the child landed in a scope the parent
    can name again. Pin that the scope is exactly the derivation - not the
    parent's own scope (which would collide step ids) and not a run id.
    """
    workflows_on_disk("parent-one-child", WF_PARENT_ONE_CHILD)
    run_id = await _insert_stuck_run("parent-one-child")

    await _crash_after_the_children_charge(
        run_id, WF_PARENT_ONE_CHILD, patched_httpx, expected_posts=1
    )

    rows = await _committed_charges()
    assert len(rows) == 1
    expected = derive_child_scope_id(str(run_id), "spend")
    assert rows[0].effect_scope_id == expected
    assert rows[0].effect_scope_id != str(run_id)
    # Version nibble 8, not 4: a derived scope can never be mistaken for an
    # engine-minted run id.
    assert uuid.UUID(rows[0].effect_scope_id).version == 8


# ---------------------------------------------------------------------------
# DoD (b): a fan-out of three stays three
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fanout_of_three_children_posts_three_times_then_zero(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """Three children, three POSTs on the first run, zero on resume."""
    workflows_on_disk("parent-fanout", WF_PARENT_FANOUT)
    run_id = await _insert_stuck_run(
        "parent-fanout", input_data={"targets": ["a", "b", "c"]}
    )

    await _crash_after_the_children_charge(
        run_id,
        WF_PARENT_FANOUT,
        patched_httpx,
        expected_posts=3,
        input_data={"targets": ["a", "b", "c"]},
    )
    assert patched_httpx.charges() == 3, "each child charges once"

    await _recover_stuck_runs()
    await _drain_local_queue()

    assert patched_httpx.charges() == 3  # <-- THE assertion

    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error


@pytest.mark.asyncio
async def test_the_three_fanout_children_have_distinct_effect_keys(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """"Zero on resume" must not be "one fired and two were suppressed".

    The three children POST an identical body to an identical URL, so their
    fingerprints are equal by construction. Only the scope separates them, and
    the ledger has to show three rows, three scopes, three keys.
    """
    workflows_on_disk("parent-fanout", WF_PARENT_FANOUT)
    run_id = await _insert_stuck_run(
        "parent-fanout", input_data={"targets": ["a", "b", "c"]}
    )

    await _crash_after_the_children_charge(
        run_id,
        WF_PARENT_FANOUT,
        patched_httpx,
        expected_posts=3,
        input_data={"targets": ["a", "b", "c"]},
    )

    rows = await _committed_charges()
    assert len(rows) == 3
    assert len({r.effect_key for r in rows}) == 3
    assert len({r.effect_scope_id for r in rows}) == 3
    assert {r.effect_scope_id for r in rows} == {
        derive_child_scope_id(str(run_id), "spend", child_index=i) for i in range(3)
    }


# ---------------------------------------------------------------------------
# Nesting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_depth_two_fanout_does_not_collapse(patched_httpx, workflows_on_disk, empty_ledger):
    """Two middles x two leaves = four POSTs, not two.

    This is the shape the 0.46 warning named. Handing the parent's scope down
    would have (i=0,j=1) and (i=1,j=1) share a key, because the grandchild's
    ``_index`` is j and nothing carries i any more.
    """
    workflows_on_disk("mid-fanout", WF_MID_FANOUT)
    workflows_on_disk("parent-depth-two", WF_PARENT_DEPTH_TWO)
    input_data = {"targets": ["m0", "m1"], "leaves": ["l0", "l1"]}
    run_id = await _insert_stuck_run("parent-depth-two", input_data=input_data)

    from sandcastle.engine.dag import build_plan, parse_yaml_string
    from sandcastle.engine.executor import execute_workflow
    from sandcastle.engine.storage import create_storage

    workflow = parse_yaml_string(WF_PARENT_DEPTH_TWO)
    result = await execute_workflow(
        workflow=workflow,
        plan=build_plan(workflow),
        input_data=input_data,
        run_id=str(run_id),
        storage=create_storage(),
        effect_scope_id=str(run_id),
    )
    assert result.status == "completed", result.error
    assert patched_httpx.charges() == 4

    rows = await _committed_charges()
    assert len({r.effect_scope_id for r in rows}) == 4

    # And the scopes are the two-step derivation, not something ad hoc.
    expected = {
        derive_child_scope_id(
            derive_child_scope_id(str(run_id), "spend", child_index=i),
            "leaves",
            iteration_index=i,
            child_index=j,
        )
        for i in range(2)
        for j in range(2)
    }
    assert {r.effect_scope_id for r in rows} == expected


def test_nested_derivation_is_distinct_per_position():
    """Depth-2 algebra, stated directly: no (i, j) pair collides."""
    parent = str(uuid.uuid4())
    scopes = {
        (i, j): derive_child_scope_id(
            derive_child_scope_id(parent, "outer", child_index=i),
            "inner",
            child_index=j,
        )
        for i in range(3)
        for j in range(3)
    }
    assert len(set(scopes.values())) == 9
    # And the level-1 scopes are not reachable from level 2.
    level_one = {derive_child_scope_id(parent, "outer", child_index=i) for i in range(3)}
    assert not level_one & set(scopes.values())
    assert parent not in set(scopes.values())


# ---------------------------------------------------------------------------
# Requirement 2, count 1: a child step id that matches a parent step id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_child_step_id_colliding_with_parent_step_id_still_fires(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """Parent's ``charge`` and child's ``charge`` are two effects, not one.

    Identical step id, identical URL, identical body - so under a shared scope
    the second would be memoized into silence. Two POSTs is the whole point of
    deriving a scope rather than inheriting one.
    """
    workflows_on_disk("parent-same-step-id", WF_PARENT_SAME_STEP_ID)
    run_id = await _insert_stuck_run("parent-same-step-id")

    from sandcastle.engine.dag import build_plan, parse_yaml_string
    from sandcastle.engine.executor import execute_workflow
    from sandcastle.engine.storage import create_storage

    workflow = parse_yaml_string(WF_PARENT_SAME_STEP_ID)
    result = await execute_workflow(
        workflow=workflow,
        plan=build_plan(workflow),
        input_data={},
        run_id=str(run_id),
        storage=create_storage(),
        effect_scope_id=str(run_id),
    )
    assert result.status == "completed", result.error
    assert patched_httpx.charges() == 2

    rows = await _committed_charges()
    assert len(rows) == 2
    assert len({r.effect_key for r in rows}) == 2
    assert {r.effect_scope_id for r in rows} == {
        str(run_id),
        derive_child_scope_id(str(run_id), "spend"),
    }


# ---------------------------------------------------------------------------
# Delegate parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delegate_child_does_not_refire_on_resume(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """``delegate`` gets the same guarantee as ``sub_workflow``.

    It has no fan-out of its own, so ``child_index`` is None - but the scope is
    derived by the same function from the same lineage, and the resumed parent
    memoizes the delegated run's POST.
    """
    workflows_on_disk("parent-delegate", WF_PARENT_DELEGATE)
    run_id = await _insert_stuck_run("parent-delegate")

    await _crash_after_the_children_charge(
        run_id, WF_PARENT_DELEGATE, patched_httpx, expected_posts=1
    )
    assert patched_httpx.charges() == 1

    rows = await _committed_charges()
    assert len(rows) == 1
    assert rows[0].effect_scope_id == derive_child_scope_id(str(run_id), "spend")

    await _recover_stuck_runs()
    await _drain_local_queue()

    assert patched_httpx.charges() == 1  # <-- THE assertion
    assert patched_httpx.polls() == 2

    run = await _load_run(run_id)
    assert run.status == RunStatus.COMPLETED, run.error


def test_delegate_and_sub_workflow_share_one_derivation():
    """Parity as algebra: neither step type has a scheme of its own."""
    parent = str(uuid.uuid4())
    assert derive_child_scope_id(parent, "spend") == derive_child_scope_id(
        parent, "spend"
    )
    # The step id is what separates a delegate from a sub_workflow in practice,
    # since two steps in one workflow cannot share an id.
    assert derive_child_scope_id(parent, "spend") != derive_child_scope_id(
        parent, "delegate_spend"
    )


# ---------------------------------------------------------------------------
# The derivation's own properties
# ---------------------------------------------------------------------------


def test_child_scope_is_stable_and_every_input_is_load_bearing():
    parent = str(uuid.uuid4())
    base = derive_child_scope_id(parent, "spend")
    assert derive_child_scope_id(parent, "spend") == base

    variants = {
        "parent": derive_child_scope_id(str(uuid.uuid4()), "spend"),
        "step": derive_child_scope_id(parent, "other"),
        "tenant": derive_child_scope_id(parent, "spend", tenant_id="acme"),
        "pidx": derive_child_scope_id(parent, "spend", parallel_index=0),
        "iidx": derive_child_scope_id(parent, "spend", iteration_index=0),
        "cidx": derive_child_scope_id(parent, "spend", child_index=0),
    }
    assert base not in variants.values()
    assert len(set(variants.values())) == len(variants), "the slots must not alias"


def test_child_scope_fits_the_scope_column_at_any_depth():
    """``run_step_effects.effect_scope_id`` is String(64); nesting must not grow."""
    scope = "x" * 300  # a hostile parent scope
    for _ in range(10):
        scope = derive_child_scope_id(scope, "a" * 255, child_index=999_999)
        assert len(scope) == 36
    assert uuid.UUID(scope).version == 8


def test_two_tenants_never_derive_the_same_child_scope():
    parent = str(uuid.uuid4())
    a = derive_child_scope_id(parent, "spend", tenant_id="acme")
    b = derive_child_scope_id(parent, "spend", tenant_id="globex")
    none = derive_child_scope_id(parent, "spend")
    assert len({a, b, none}) == 3


# ---------------------------------------------------------------------------
# Migration: old rows are unreachable, and stay that way
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_old_style_child_rows_do_not_memoize_against_new_scopes(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """The migration story, verified rather than assumed.

    A row recorded under the pre-0.48 semantics (scope = the child's random run
    id) carries the same step id, the same fingerprint and a committed output.
    It must not suppress the new run's POST: the scopes differ, so the effect
    is a different effect. This is the "old in-flight runs replay their
    children live once" claim, said in code.
    """
    from sandcastle.engine.dag import parse_yaml_string as _parse
    from sandcastle.engine.effects import (
        EffectLedger,
        compute_effect_key,
        step_effect_fingerprint,
    )
    from sandcastle.engine.executor import RunContext

    workflows_on_disk("parent-one-child", WF_PARENT_ONE_CHILD)
    run_id = await _insert_stuck_run("parent-one-child")

    # Forge the old-style row: a scope that is somebody's uuid4 run id, but the
    # *real* fingerprint of the child's charge step, so the only thing that can
    # possibly keep the two effects apart is the scope.
    stale_scope = str(uuid.uuid4())
    charge_step = _parse(WF_CHILD_CHARGE).get_step("charge")
    fingerprint = step_effect_fingerprint(
        charge_step, RunContext(run_id=stale_scope, input={})
    )
    ledger = EffectLedger()
    stale_key = compute_effect_key(stale_scope, None, "charge", fingerprint)
    assert stale_key != compute_effect_key(
        derive_child_scope_id(str(run_id), "spend"), None, "charge", fingerprint
    )
    claim = await ledger.claim(
        effect_key=stale_key,
        scope_id=stale_scope,
        run_id=stale_scope,
        tenant_id=None,
        step_id="charge",
        step_type="http",
    )
    assert claim.outcome == "owned"
    await ledger.commit(stale_key, {"charge": "OLD"}, 0.0, run_id=stale_scope)

    from sandcastle.engine.dag import build_plan, parse_yaml_string
    from sandcastle.engine.executor import execute_workflow
    from sandcastle.engine.storage import create_storage

    workflow = parse_yaml_string(WF_PARENT_ONE_CHILD)
    result = await execute_workflow(
        workflow=workflow,
        plan=build_plan(workflow),
        input_data={},
        run_id=str(run_id),
        storage=create_storage(),
        effect_scope_id=str(run_id),
    )
    assert result.status == "completed", result.error

    # The stale row memoized nothing: the child charged live, exactly once.
    assert patched_httpx.charges() == 1
    rows = await _committed_charges()
    scopes = {r.effect_scope_id for r in rows}
    assert derive_child_scope_id(str(run_id), "spend") in scopes
    assert stale_scope in scopes  # still there, still inert

    # And the other direction: the new row is not visible under the old scope.
    async with async_session() as session:
        old_row = await session.scalar(
            select(StepEffect).where(StepEffect.effect_scope_id == stale_scope)
        )
    assert old_row.output_data == {"value": {"charge": "OLD"}}


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kill_switch_restores_a_fresh_scope_per_child(
    patched_httpx, workflows_on_disk, empty_ledger
):
    """``CHILD_EFFECT_SCOPES_ENABLED=0`` is byte-for-byte the old behaviour.

    The child's ledger row lands under a scope that is neither the parent's nor
    the derivation's - it is the child's own run id, unreachable forever, which
    is precisely what 0.48 stopped doing.
    """
    from sandcastle.config import settings

    workflows_on_disk("parent-one-child", WF_PARENT_ONE_CHILD)
    run_id = await _insert_stuck_run("parent-one-child")

    from sandcastle.engine.dag import build_plan, parse_yaml_string
    from sandcastle.engine.executor import execute_workflow
    from sandcastle.engine.storage import create_storage

    original = settings.child_effect_scopes_enabled
    settings.child_effect_scopes_enabled = False
    try:
        workflow = parse_yaml_string(WF_PARENT_ONE_CHILD)
        result = await execute_workflow(
            workflow=workflow,
            plan=build_plan(workflow),
            input_data={},
            run_id=str(run_id),
            storage=create_storage(),
            effect_scope_id=str(run_id),
        )
    finally:
        settings.child_effect_scopes_enabled = original

    assert result.status == "completed", result.error
    rows = await _committed_charges()
    assert len(rows) == 1
    assert rows[0].effect_scope_id != str(run_id)
    assert rows[0].effect_scope_id != derive_child_scope_id(str(run_id), "spend")
    assert uuid.UUID(rows[0].effect_scope_id).version == 4
