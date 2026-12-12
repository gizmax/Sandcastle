# 049 - Budget enforcement: what each cap really guarantees

Status: implemented on `feat/usp-budget`.
Tests: `tests/test_budget_enforcement.py`, `tests/node/runner-budget.test.mjs`.

The product claims "budget caps per step and per run". Before this change the
run budget was checked only between step launches, and a per-step cap did not
exist outside `accept_config.max_cost_usd`. One agent step could spend any
amount: `runner.mjs` knew how to pass `max_budget_usd` to the Claude Agent SDK,
but no Python code ever set it, and `runner-openai.mjs` had no cap at all. With
a $0.25 run budget, a stub agent that keeps calling tools ran to `max_turns`
and spent $3.125 (`test_agent_step_is_stopped_at_the_run_budget` against the
old engine).

This note says what is enforced now, where, and by how much each cap can be
overshot. None of the caps is hard to the cent. Each one is checked at some
boundary (between agent turns, or after a call returns), and the call in
flight when the boundary is crossed is paid in full.

## The two caps

- **Run budget** (`max_cost_usd` on the run request, tenant key limit or
  `DEFAULT_MAX_COST_USD`). Unchanged meaning: 0 or unset = unlimited.
- **Step cap** (`max_cost_usd:` on a step, new). Counts the sum over all
  attempts of that step. Allowed on the types that can spend money
  (`dag.COSTED_STEP_TYPES`: standard, llm, classify, browser, computer-use,
  agent, managed-agent, acp, openclaw, report, http, tool, notify). Rejected on
  composites and free types, negative values rejected, non-numbers rejected at
  parse time; every error names the step. 0 or unset = no step cap.

## Mechanisms

1. **Effective cap per call** (`executor._call_cap`). The smaller of
   - step cap minus what earlier attempts of the step spent, and
   - run budget (or this context's share of it, see 4) minus everything
     already spent, including spend not yet in `context.costs`: earlier
     attempts of this step and the pending attempt of an enclosing accept
     or loop step. That pending spend travels in two ContextVars,
     `_STEP_SPENT_USD` and `_PENDING_COST_USD`, set by the retry loop.

   The error message carries the source, e.g.
   `Step 'agent' stopped at its cost cap: spent $0.1250 against a cap of
   $0.1250 (step max_cost_usd $0.1250); not retried`.

2. **No call on an exhausted budget.** If the effective cap is used up the
   call is not made and the step fails with
   `was not started: no budget left (...)`. For `standard` steps the check sits
   in `_execute_step_once` after the cache and cassette lookups, so a free hit
   is still served. For other types it runs in the retry loop before each
   attempt, for the types that always pay (`_PAID_CALL_TYPES`) and for http,
   openclaw and tool only when their config says they pay (x402 enabled,
   `cost_per_call > 0`). The fallback prompt is also capped, and is not run at
   all after a budget stop or once the run budget is exceeded.

3. **Cap while an agent runs.** `standard` steps put the effective cap into
   the runner request as `max_budget_usd`.
   - `runner.mjs` passes it to the Claude Agent SDK as `maxBudgetUsd`. The SDK
     checks it between turns, using its own price table, and ends with an
     `error_max_budget_usd` result; the runner marks that result
     `budget_exceeded: true` with `budget_cap_usd`.
   - `runner-openai.mjs` checks `totalCost()` (registry prices) before every
     model call, both the Chat Completions and the Responses path. Once the
     spend has reached the cap no further call starts; it emits a result with
     `subtype: error_max_budget_usd`, `budget_exceeded: true`, the cap, the cost
     actually spent and the turn count.
   - Python (`SandshoreResult.budget_exceeded`) turns that result into a failed
     step that keeps the spend, is not retried (`retryable=False`,
     `budget_stop=True`) and gets no fallback.

4. **Children get what is left, not the whole budget.** A child context
   cannot see what its parent spent, so its budget is computed at creation:
   fan-out children and race branches get an equal share of what remains
   (previously the fan-out shares added up to the *whole* budget, ignoring
   what was already spent, and race branches and loop iterations each got the
   whole budget); each loop iteration gets what the
   loop has left; sub-workflow and delegate child runs get what remains instead
   of the whole budget. An exhausted parent hands down a tiny positive budget
   (`_EXHAUSTED_BUDGET_USD`), never 0, because 0 means unlimited.

5. **Step cap after each attempt** (`_execute_step_with_retry_inner`). A
   failed attempt that brings the step total to the cap ends the retries; a
   completed attempt that lands over the cap turns the step into a failure.
   The money is spent either way; the failure makes the broken contract
   visible and stops dependants from running on it.

6. **Accept judges** are checked one by one: no judge is paid once
   `accept_config.max_cost_usd` or the run budget is used up. A judge that did
   not run is a rejection (fail closed). Re-run targets see the accept step's
   own spend as pending.

## Worst-case overshoot per path

`t` = the cost of one model turn or call: its input tokens at the input price
plus its output tokens at the output price, where output is bounded by the
model's (or the step's) max output tokens. `R` = what was left of the
applicable budget when the step started.

| Path | Where the cap is checked | Worst-case overshoot | Shown by a test |
|---|---|---|---|
| `llm` step | Before the call (refuse if used up); after the call | One call: prompt tokens x input price + `max_tokens` (default 4096) x output price | Refusal, retries summed, over-cap failure (`test_step_cap_counts_the_sum_over_retries_for_llm_steps`, `test_llm_call_that_lands_over_the_step_cap_fails_without_retry`, `test_exhausted_run_budget_launches_no_llm_call`) |
| Agent step, Claude runner | In the SDK between turns (`maxBudgetUsd`); refusal before launch; step cap after the attempt | One turn, measured with the SDK's own prices. If the registry price used for our accounting is higher than the SDK's by a factor r, the recorded spend can exceed the cap by a further (r - 1) x cap. The runner allows no Task subagents, so a turn is one model call plus local tools | The SDK stops and the stop is marked (`runner-budget.test.mjs`, Claude case: a $0.50 cap with $1 turns stops after one turn). The one-turn bound beyond that is SDK behaviour, not proven here |
| Agent step, OpenAI-compatible runner | Before every model call, registry prices | One turn (the call that crossed the cap). A call retried on 429/5xx is still one turn. Models with price 0 are never capped (they cost nothing in our accounting) | Exact: $2.50 cap with $1 turns stops at $3 after 3 calls (chat); $2 cap stops at $2 (responses) |
| Python side of agent steps | Cap passed to the runner, budget stop not retried, no fallback | As the runner | `test_agent_step_is_stopped_at_the_run_budget`, `test_agent_step_cap_comes_from_its_own_max_cost_usd`, `test_cap_is_the_smaller_of_step_cap_and_run_remainder`, `test_budget_stop_does_not_run_the_fallback`, `test_step_cap_counts_the_sum_over_retries_for_agent_steps` (stub runner) |
| Retries of one step | Step total before each attempt and after each attempt | One turn (agent) or one call (llm) on the attempt that crosses | Both retry tests above |
| Parallel fan-out (`parallel_over`), n items | Each child capped at R / n | n x t (every child may overshoot its share by one turn or call) | `test_fan_out_children_share_what_remains_of_the_run_budget` |
| Loop | Each iteration capped at what the loop has left; sub-steps within an iteration see each other's spend; loop also stops after an iteration that reaches the budget | t (the sub-step that crosses); later paid sub-steps are refused | `test_loop_iterations_see_what_the_loop_already_spent` |
| Race, n branches | Each branch capped at R / n | n x t | Not tested separately (same share code as fan-out) |
| Accept judges | Before every judge (accept budget and run budget) | One judge call (prompt + `max_tokens`, default 512) | `test_accept_judges_stop_once_the_accept_budget_is_used_up`, `..._run_budget_is_used_up` |
| Accept re-run targets | As their own type, with the accept spend counted as pending | As their type | No |
| `acp` | Refusal before the turn; step cap after the turn against the cost the harness reports, else `cost_per_call` | Unbounded within the turn (only `timeout` / `idle_timeout` bound it). A harness that reports no cost and has `cost_per_call: 0` is invisible to every cap | No (advisory, documented) |
| `agent` / `managed-agent` / `computer-use` | Refusal before the session; step cap after it | One whole session (bounded only by its turn limit and timeout). `type: agent` on the local runtimes estimates cost at Sonnet prices | Refusal path only (shared code) |
| `classify`, `browser`, `report`, paid `http`/`tool`/`openclaw`/`notify` | Refusal before (where paid); step cap after | One call or one step execution | Shared code with `llm` |
| Concurrent steps in independent DAG branches, k of them | Each sees the same R at launch | Up to (k - 1) x R plus one turn each. Not fixed: reserving budget per running step would starve ordinary parallel runs (the first step would reserve everything) | No |
| `sub_workflow` / `delegate` | Child run gets R as its budget; the child's own rules apply inside | As the child's paths | No |
| Mesh-routed steps (`requires:`) | Step cap travels with the step; the run budget does not; the cost is added when the remote result returns | One remote step execution against the run budget | No |
| Memoized replay (effect ledger, cassette, step cache) | Not checked: it costs $0 and makes no call | None; the original cost is not charged again and a replay is served even on an exhausted budget | `test_memoized_replay_is_free_and_leaves_the_budget_alone`, `test_exhausted_budget_still_serves_a_free_cache_hit` |

## Refusing calls on their worst case: not done

The task asked whether to also refuse a call whose worst case (max output
tokens x price) cannot fit in what remains. It is not implemented:

- The worst case is far above the typical cost. An `llm` step's default
  `max_tokens` is 4096; on a $15/M-output model that is about $0.06, while a
  typical answer of a few hundred tokens costs well under $0.01. Refusing
  whenever less than the worst case remains would end ordinary runs early,
  in the last 5-10% of every small budget.
- Input tokens cannot be counted exactly without each provider's tokenizer.
  The only safe bound (UTF-8 bytes) is about four times the real count.
- Agent steps have no per-call bound to compare against at all: each turn
  resends the whole growing conversation.

The bound a user can rely on is therefore "one call or one turn past the cap",
as in the table, not "never past the cap".

## Interaction with the effect ledger

A memoized step returns from `execute_step_with_retry` before the retry loop
with `cost_usd=0.0` and `original_cost_usd` for display. `context.costs` only
ever sees `cost_usd`, so a replay is not charged twice and does not shrink the
budget of the steps after it. The same holds for cassette replay and step
cache hits inside `_execute_step_once`, which return before the budget
refusal.

## Sandbox backends

`SandshoreRuntime._build_env` serialises the whole request, `max_budget_usd`
included, into `SANDCASTLE_REQUEST`; every backend forwards the env dict as
given.

- **local**: verified end to end - a real `node` process receives the request
  unchanged (`test_local_backend_hands_the_request_to_node_unchanged`).
- **docker**: the env becomes the container `Env` list (mocked aiodocker, same
  test file); the runner file is uploaded from this repo on every run, so the
  current runner code is what runs.
- **e2b**: the env is passed to `AsyncSandbox.create` (mocked). Caveat: with
  `E2B_TEMPLATE` set, the runner baked into the template runs instead of the
  repo copy. A template built before this change runs an OpenAI runner with
  no cap; its Claude runner already passed `maxBudgetUsd`, and the SDK's
  `error_max_budget_usd` subtype is recognised by Python even without the new
  `budget_exceeded` flag. Rebuild the template to get the OpenAI cap.
- **cloudflare**: the env dict goes into the `/run` payload together with the
  runner source (mocked httpx). The Worker that executes it is not in this
  repository, so whether it sets the env unchanged was checked only by reading
  the Python side.

## Known gaps left open

- Concurrent independent steps share one remaining budget (table above).
- A runner attempt that ends in an `error` event (provider failure, crash)
  raises before any result arrives, so its partial spend is not recorded at
  all - by any cap or by the run total. This predates this change.
- The Claude SDK's price table and our registry can disagree; the in-flight
  stop uses the SDK's numbers, the accounting uses ours.
- `acp`, `agent`, `managed-agent` and `computer-use` cannot be stopped mid-run
  by cost.
