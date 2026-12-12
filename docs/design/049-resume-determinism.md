# 049: Deterministic crash-resume, and stuck runs found while workers live

Status: implemented on `feat/usp-ledger`. Tests: `tests/test_resume_determinism_049.py`.
Migration: `024` (chained on `023`).

## The claim, and the two holes in it

The claim is: *after a crash, a run resumes and no side effect that already
happened happens again.* 0.46 built crash-resume as a replay from the first
step in the run's own effect scope, with the 0.45 effect ledger suppressing
every effect that had already committed. Two holes:

1. **A live step that answers differently on resume re-fires a later effect.**
   The ledger keys an effect on the *resolved* request
   (`step_effect_fingerprint`). Live steps (`http` GET/HEAD/OPTIONS, `code`,
   `transform`, `parse`, `report`, `sensor`, `classify`, `gate`, `race`, and
   `standard` prompt steps, which the ledger never sees) re-execute on resume.
   If one returns something else the second time, every effect downstream of it
   resolves a different body, gets a different key, and the ledger treats it as
   new. Reproduced through the real recovery path
   (`run_workflow_job` → simulated crash → `_recover_stuck_runs` → local queue):
   - `test_live_get_that_changes_on_resume_does_not_reorder`: GET stock (7, then
     9) → POST order `{"qty": 7}`. The order was placed twice.
   - `test_nondeterministic_code_step_does_not_recharge`: same with a `code` step.
   - `test_classify_keeps_its_branch_and_does_not_respend`: `classify` calls a
     model. On resume it paid again, and a different answer would have selected
     the other branch and fired *that* branch's POST.
   - `test_fan_out_items_replay_by_parallel_index`, and
     `test_child_workflow_live_steps_replay_on_parent_resume` for a
     `sub_workflow` child.
   All five fail with the journal disabled (`RESUME_JOURNAL_ENABLED=0`) and pass
   with it.

2. **Stuck runs were recovered only when a worker started.** A run whose worker
   died while the others kept running stayed RUNNING until some worker
   restarted, and even then only after 2 × the job timeout (default 1200 s).

## Mechanism for hole 1: the resume journal

`engine/resume_journal.py`, table `run_step_journal`, hooked into
`execute_step_with_retry` next to the effect guard.

- **What is recorded.** The completed `StepResult` (output, policy outputs,
  cost, model) of every *leaf* step the ledger does not memoize:
  `standard` steps, every hybrid step whose `effect_mode_for` is `live`, and the
  guard-exempt `classify`, `gate` and `race` as units. Never: `approval`,
  `accept` (they pause or re-run other steps, a recorded return would swallow
  the act), `condition` (pure over inputs that are now identical), and the
  composites `loop`, `sub_workflow`, `delegate` (they re-execute and their
  children replay individually, keeping per-child records and ledger claims).
- **When it is read.** Only in an execution of a run with
  `recovery_attempts > 0` (`run_workflow_job` passes
  `resume_journal_reads`). A run that never crashed only writes.
- **What a replay looks like.** An ordinary completed `StepResult` with
  `replayed=True`, `cost_usd=0`, `original_cost_usd` = what the first execution
  paid. It goes through `_handle_step_result`, so it gets a `run_steps` row, its
  output lands in `step_outputs`, and `{steps.X.output}` / `{steps.X.status}`
  resolve. For `classify` the recorded category re-applies branch selection
  through the same `_apply_classify_branches` the live step uses. Downstream
  fingerprints are therefore identical and committed effects memoize.
- **A step in flight at the crash** has no record and runs again (live steps)
  or hits its ledger claim (memoized steps), as before.

### Keying, and why it is not the effect scope

`sha256(journal id, tenant, step id, parallel index, iteration index,
fingerprint, occurrence)`.

- **Journal id = run id**, not the effect scope. User replay and fork mint a new
  run id inside the parent's scope, so they never read the parent's journal: a
  replayed GET is fresh, exactly as before (`test_user_replay_still_fetches_fresh`).
  Replay/fork semantics are unchanged. A `sub_workflow`/`delegate` child gets a
  fresh run id per launch, so its journal id is derived from the parent's journal
  id, the child's derived effect scope (048) and a per-execution launch counter;
  `_child_effect_scope` registers the launch and the child's `execute_workflow`
  consumes it.
- **parallel/iteration index**: same reason as the ledger key. Fan-out items and
  loop iterations of one step are separate executions.
- **fingerprint** (the effect fingerprint plus `classify_config`, `gate_config`,
  `race_config`): if a step's resolved inputs differ on resume, it has different
  work to do and runs live.
- **occurrence**: the n-th execution of that exact (step, indices, fingerprint)
  in one execution of the run. An `accept` re-work round or a polling loop can
  repeat a step on identical inputs; the counter maps the n-th execution after
  the crash to the n-th before it. Counters live on a `JournalSession` shared by
  reference across fan-out, loop and race child contexts.

### Requirements, checked

- **SQLite and Postgres**: plain table, INSERT-or-lose on a unique key (the
  ledger's pattern), JSON/JSONB column. Exercised on SQLite in tests; Postgres
  only through the migration, which CI's `postgres-migrations` job applies.
- **Kill switch**: off with `EFFECT_LEDGER_ENABLED=0`, `CRASH_RESUME_ENABLED=0`
  or the new `RESUME_JOURNAL_ENABLED=0` (`test_kill_switch_writes_no_journal`).
- **Ledger unavailable**: a journal that cannot be *read* during a resume follows
  `_ledger_is_required`: the step fails non-retryably on a server
  (`test_unreachable_journal_on_resume_fails_closed_on_a_server`) and runs live
  with a warning in `--local` (`test_unreachable_journal_in_local_mode_runs_live`).
  A failed *write* only logs; that step then behaves as in 0.48 on a later resume.
- **Approval steps** are never journaled and still pause and resume through the
  checkpoint path (`tests/test_approval.py` passes unchanged).
- **Secrets/PII**: `result_data` is stored with the same privacy-router scrub
  `_handle_step_result` applies to the `run_steps` row, and not at all if the
  scrub fails. Same database, same TTL and prune as the ledger
  (`EFFECT_LEDGER_TTL_DAYS`, pruned at worker startup).

Cost: one INSERT per completed live leaf step on every run, one SELECT per
such step on a resumed execution.

## Mechanism for hole 2: periodic sweep and heartbeat

- **Periodic sweep.** `WorkerSettings.cron_jobs` runs `recover_stuck_runs_job`
  every `STUCK_RUN_SWEEP_SECONDS` (default 60, `0` = startup only). arq cron
  matches wall-clock fields, so sub-minute intervals should divide 60 and longer
  ones round to whole minutes. arq's `unique` cron ids normally let one worker
  sweep per tick; when several do, the RUNNING → QUEUED compare-and-swap on
  status and `recovery_attempts` lets exactly one requeue win
  (`test_concurrent_sweeps_requeue_a_run_exactly_once`, five concurrent sweeps on
  SQLite).
- **Heartbeat.** `run_workflow_job` stamps `runs.heartbeat_at` at pickup
  (equal to `started_at`) and every `RUN_HEARTBEAT_SECONDS` (30) while the run is
  RUNNING; the beat stops when the run leaves RUNNING or the job task ends. A
  run is now considered dead when `started_at` is older than 2 × job timeout
  (unchanged) **or** its heartbeat is at least as new as `started_at` and older
  than `RUN_HEARTBEAT_STALE_SECONDS` (300). Detection drops from 1200 s to about
  300 s plus one sweep interval. The `heartbeat_at >= started_at` condition
  keeps a run picked up by a pre-0.49 worker (which leaves the previous
  attempt's beat in place) from looking dead; requeue also clears the beat.

  Why 300 s and not 90: a worker whose event loop is blocked cannot beat, and
  there is no fencing token, so a false "dead" verdict means a second worker
  replays a run that is still executing. The ledger still prevents a duplicate
  memoized effect in that case (the live claim is in flight, so the replica's
  step fails as uncertain), but the two executions race on the run row. The
  2 × timeout rule has the same failure for a loop blocked longer than that; the
  heartbeat only shortens the window, it does not add a new failure class.
  Fencing (tagging every run-row write with the attempt number) is not done.

## Where the guarantee stops

Guaranteed, for a run executed by a worker with the ledger and journal on:
a step that **completed** before the crash is not executed again on resume -
memoized steps through the ledger, live leaf steps through the journal - and so
no effect whose ledger row is `committed` fires again. A step whose effect
claim is `in_flight` past its lease fails as `EffectUncertain` unless
`on_uncertain: retry`.

It does not cover:

- **Effects inside one agent step.** Tool calls made by an `agent`/`llm`/
  `managed-agent` step are not guarded individually; the step is memoized as one
  unit. A crash in the middle of an agent turn leaves the step's claim
  `in_flight`, so the resumed step fails as `EffectUncertain` - unless it is
  marked `on_uncertain: retry`, in which case the whole turn re-runs and every
  tool call it had already made can happen again.
- **`--local` with an unreachable ledger or journal**: the step runs live with
  a warning unless `EFFECT_LEDGER_REQUIRED=1`.
- **`--local` mode has no recovery at all.** Runs execute inside the API
  process; nothing sweeps them. The sweep and heartbeat apply to arq workers.
- **Inputs that are not step results.** A template expanding `{date}` or an
  `{env.X}` that changed between crash and resume, or a `{storage.x}` reference
  whose content changed, changes the downstream fingerprint; the journal records
  step results, not template expansions.
- **Nondeterministic control flow above leaves.** `condition` re-evaluates
  (deterministic given its now-identical inputs). An `accept` verdict and the
  rounds it chooses are re-judged live; a model judge can decide differently.
  An unfinished `race` re-races, and its winner can change.
- **Fan-out inside a loop.** `with_item` overwrites `_index`, and loop children
  are not given a `parallel_index`, so two fan-out items running the same loop
  iteration of a step with identical resolved inputs share a ledger key and a
  journal key. This is pre-existing in the ledger; the journal inherits it.
- **Privacy router + loop/race siblings.** Loop bodies and race branches hand
  the *unscrubbed* output to the next sibling, while the journal stores the
  scrubbed one; with an outputs privacy router configured, a replayed scrubbed
  value can differ from what the sibling saw before the crash.
- **Approval after a crash.** A run that crashes after an approval was granted
  replays from the top and asks for that approval again (pre-existing; the
  granted decision is not journaled).
- **Child workflows with `CHILD_EFFECT_SCOPES_ENABLED=0`**: no derived scope, so
  no journal lineage; the child's live steps run fresh on resume.
- **Records past their TTL** (`EFFECT_LEDGER_TTL_DAYS`, default 30) are gone; a
  resume after that behaves as if they were never written.
- **A blocked event loop** longer than the heartbeat stale window (or 2 × the
  job timeout) can be mistaken for a dead worker; see above.
