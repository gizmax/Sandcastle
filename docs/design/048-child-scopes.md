# 0.48 workstream 1: deterministic child effect scopes

A `sub_workflow` or `delegate` step launches a whole second workflow. That
child's steps take their own effect-ledger claims - and until now they took
them in a scope nobody could ever name again, because the scope was the child's
freshly minted `uuid4()` run id. So the guarantee the ledger exists to give
("a side effect fires once per replay lineage") stopped at the parent's
boundary: resume the parent, and the child re-charges the card.

This is the scope derivation the 0.46 crash-resume merge said was owed, written
before the code that implements it.

Modules touched: `src/sandcastle/engine/effects.py` (the derivation),
`src/sandcastle/engine/executor.py` (the two handlers plus the index that has
to reach them), `src/sandcastle/config.py` (the kill switch).

---

## 1. What is actually true today

Read out of the tree at `66c109d`; anchors are `file:line` at that commit.

### The parent side is already right

`_begin_effect_guard` (executor.py:1687) claims under
`context.effect_scope_id or context.run_id`, and `compute_effect_key`
(effects.py:279) folds six things into the SHA-256 identity of an effect:

```
scope_id, tenant_id, step_id, parallel_index, iteration_index, fingerprint
```

Replay and fork inherit the lineage explicitly - `effect_scope_id =
original_run.effect_scope_id or original_run.id` (routes.py:7179, routes.py:7325)
- and so does crash-resume (`scope_id = run.effect_scope_id or run.id`,
worker.py:518). All three agree, and all three are correct.

### The child side is not

Both handlers mint a child run id and never pass a scope:

- `_execute_sub_workflow_step` (executor.py:3345) - `execute_workflow(...)` at
  executor.py:3447 (fan-out) and executor.py:3503 (single), neither with
  `effect_scope_id`.
- `_execute_delegate_step` (executor.py:8195) - `execute_workflow(...)` at
  executor.py:8291, same omission.

`execute_workflow` then defaults `effect_scope_id=effect_scope_id or run_id`
(executor.py:10519). The child is its own lineage, every single time. Nothing
the parent does - resume, replay, fork - can ever map onto it again.

### The index does not reach the handlers

`_execute_step_by_type` (executor.py:9710) takes `workflow` and `depth` but not
`parallel_index`; its one caller (executor.py:1965) has the value and drops it.
So a `sub_workflow` step spread across a step-level `parallel_over` cannot, as
the code stands, tell item 0 from item 1.

Two of the three index sources *do* already reach the handlers, and it matters
for the argument below that they are counted honestly:

| source | where it lives | visible to the handler today |
|---|---|---|
| step-level `parallel_over` | `parallel_index=i` (executor.py:10036) | **no** - dropped at executor.py:1965 |
| loop iteration | `context.input["_index"]` via `RunContext.with_item` (executor.py:151, 6655) | yes, on `context` |
| `sub_workflow.parallel_over` | `run_sub(item, index)` (executor.py:3437) | yes, it is a local |

### Column widths, which constrain the answer

- `runs.effect_scope_id` is **`Uuid`** (models/db.py:128).
- `run_step_effects.effect_scope_id` is **`String(64)`** (models/db.py:581).

The executor writes **no `runs` row** for a child - `execute_workflow` never
inserts one; run rows come from the API and the worker. So a child scope only
ever has to fit `String(64)`. But keeping it UUID-shaped anyway is free, and it
keeps the door open for a future child run row, for `silent_success.py`'s
`str(run.effect_scope_id or run.id)` comparisons (silent_success.py:704), and
for the `[:12]` log slicing that assumes a stable-width identifier.

---

## 2. Why the naive fix is wrong, precisely

"Pass the parent's scope down" fails on two counts, and it is worth being exact
about which, because one of them is smaller than the 0.46 warning implied.

**Count 1 - child step ids collide with parent step ids.** This one is total.
The effect key folds `step_id` but nothing about *which workflow* the step
belongs to. A parent with a step `notify` and a child with a step `notify`,
sharing a scope, share an effect key whenever their fingerprints match, and the
second one silently returns the first one's output. Nothing in the key
distinguishes "the parent's notify" from "the child's notify".

**Count 2 - fan-out collapse.** Partly, not wholly. The child's input carries
`{"_item": item, "_index": index}` (executor.py:3439) and `merged_input.update(
input_data)` (executor.py:10478) preserves it, so a *single-level*
`sub_workflow` fan-out would in fact keep its children apart under a shared
scope, via `iteration_index`. The collapse is real one level down: parent
fan-out item `i` runs a child that itself fans out to item `j`, and the
grandchild's `_index` is `j`, overwriting `i`. `(i=0, j=1)` and `(i=1, j=1)`
become the same key. `delegate` has no fan-out of its own but inherits
`context.input` wholesale (executor.py:8271), so a delegate under a loop
carries the loop's `_index` into the child - which is accidental, not designed,
and stops being load-bearing the moment the scope itself is distinct.

So: the naive fix is fatal on count 1 regardless, and count 2 bites at depth 2.
Neither is fixable by adding more to the *key*; the scope has to differ.

Measured, not reasoned. With `_child_effect_scope` temporarily returning
`context.effect_scope_id or context.run_id` - the naive fix, wired in - the
tests in §7 report:

| test | naive result | correct |
|---|---|---|
| parent `charge` + child `charge` | **1** POST | 2 |
| two middles x two leaves | **2** POSTs | 4 |
| single-level fan-out of 3 | 3 POSTs, **1** scope | 3 POSTs, 3 scopes |

The third row is the honest correction to the 0.46 warning: a single-level
`sub_workflow` fan-out does *not* collapse under the naive fix, because
`_index` reaches the child. The other two rows are why it is wrong anyway.

---

## 3. The derivation

```
child_scope = uuid8(sha256(canonical({
    v:      "sandcastle/effect-scope/v1",
    parent: parent_scope_id,       # context.effect_scope_id or context.run_id
    tenant: tenant_id or "_none_",
    step:   step_id,               # the sub_workflow/delegate step
    pidx:   parallel_index,        # step-level parallel_over, or None
    iidx:   iteration_index,       # context.input["_index"] if int, else None
    cidx:   child_index,           # sub_workflow.parallel_over item, or None
})))
```

`derive_child_scope_id` lives in `effects.py` next to `compute_effect_key`,
reusing its `_canonical` encoder. It returns a 36-character RFC 9562 **version
8** UUID string: the first 16 bytes of the SHA-256 digest with the version and
variant nibbles stamped in.

Each requirement, against this:

1. **Deterministic.** Every input is either fixed (`v`), inherited from the
   parent lineage (`parent`, `tenant`), or a position that is itself derived
   from the workflow definition and the parent's data (`step`, the three
   indexes). Resume, replay and fork all pin the parent scope explicitly
   (§1), so the parent scope is identical across all three - and therefore so
   is every child scope beneath it. No clock, no random, no run id.

2. **Collision-free.**
   - *Against the parent:* the child scope is a different value from the
     parent scope, and scope is folded into the effect key, so no child step
     can share a key with a parent step whatever their ids.
   - *Against siblings:* `pidx`, `iidx` and `cidx` are three independent slots,
     not one overloaded field, so a `sub_workflow` that is simultaneously
     inside a loop, inside a step-level fan-out, and fanning out itself still
     resolves to a distinct scope per (iteration, item, child) triple.
   - *Against unrelated runs:* engine-minted run ids are `uuid4` - version
     nibble `4`. A derived scope carries version nibble `8`. The two families
     cannot collide by construction, not merely with high probability. (A
     caller-supplied `run_id` is not covered by that argument; there the
     ordinary 122-bit collision bound applies.)
   - *Across tenants:* `tenant_id` is folded into the derivation **and**
     remains folded into `compute_effect_key`. A hypothetical scope collision
     therefore still could not surface another tenant's memoized output,
     because tenant is a separate term in the key.

3. **Nested nesting.** The derivation reads `context.effect_scope_id`, which
   inside a child *is* that child's derived scope. Depth 2 is depth 1 applied
   twice; nothing special-cases it. The recursion is bounded where it always
   was, by `settings.max_workflow_depth` (executor.py:3362, executor.py:8212).

4. **Backwards compatibility.** See §5.

5. **Cassette / Black Box.** See §6.

### Length and index limits

There are none, and that is the point of hashing. A composite scope id such as
`parent/step#idx` would be bounded by `String(64)`: a 36-character parent UUID
leaves 27 characters for a step id that the schema allows to be 255, and
nesting concatenates. Two levels of nesting overflow it on realistic step
names, and the overflow mode is truncation - i.e. *silent* collision, in the
one table whose whole job is not colliding. A digest is fixed-width at any
depth and any index magnitude; a 10,000-item fan-out costs the same 36
characters as a single child.

### Rejected alternatives

- **Composite path (`parent_scope/step_id#index`).** Rejected on the column
  width above. Human-readable scopes are genuinely useful for debugging, so
  the readable path is emitted as a DEBUG log line at derivation time instead
  of being the stored identifier - the debugging value without the truncation
  risk.
- **`uuid.uuid5(namespace, name)`.** Same shape, one stdlib call, and it was
  the first choice. Rejected because uuid5 is SHA-1, and part of the name
  (`step_id`) is attacker-controllable in a multi-tenant install. The
  consequence of a forced collision is bounded (tenant is a separate term in
  the effect key), but SHA-256 costs nothing and removes the question.
- **Pass the parent scope down unchanged.** §2.
- **Fold a `depth` term into the key instead of deriving a scope.** Separates
  parent from child but not sibling from sibling, and not a child of step A
  from a child of step B at the same depth.
- **Make the child's `run_id` deterministic and let the existing default
  (`effect_scope_id or run_id`) do the work.** Tempting, one line. Rejected:
  `run_id` is written into `run_steps` rows, so a deterministic child run id
  would make a resumed parent's child *overwrite* the pre-crash child's step
  rows rather than write its own, destroying exactly the audit history
  crash-resume was built to keep. The scope and the run id are different
  things and want different lifetimes. The child run id stays `uuid4`.
- **Derive it inside `execute_workflow` from `depth` and the caller.**
  `execute_workflow` cannot see which step invoked it, nor at which fan-out
  index. The information only exists in the handler.

### Kill switch

`CHILD_EFFECT_SCOPES_ENABLED=0` (`settings.child_effect_scopes_enabled`,
default `True`) restores the pre-0.48 behaviour exactly: the handlers pass no
scope and `execute_workflow` falls back to the child run id. This follows
`EFFECT_LEDGER_ENABLED` and `CRASH_RESUME_ENABLED` - a behaviour change that
can suppress a send gets an off switch, because the failure mode of a wrong
derivation is a *missing* side effect, which is worse than a duplicate one for
some workloads.

---

## 4. Wiring

Four surgical edits in `executor.py`, plus the derivation in `effects.py`:

1. `_execute_step_by_type` (executor.py:9710) gains a keyword-only
   `parallel_index: int | None = None`; its one caller (executor.py:1965)
   passes the value it already has.
2. The `delegate` and `sub_workflow` dispatch arms forward it.
3. `_execute_sub_workflow_step` gains `parallel_index` and calls
   `_child_effect_scope(context, step.id, parallel_index=..., child_index=...)`
   at both `execute_workflow` sites - `child_index=i` for the fan-out,
   `child_index=None` for the single child.
4. `_execute_delegate_step` gains `parallel_index` and does the same, with
   `child_index=None`.

`_child_effect_scope` is a module-level helper in `executor.py` that reads
`_index` off the context, applies the kill switch, and returns `None` when it
is off - `None` being precisely "let `execute_workflow` default", i.e. today's
behaviour.

Nothing in `worker.py` or `routes.py` changes. Child scopes are never persisted
to `runs.effect_scope_id`, so **there is no migration**; the alembic head stays
at `023`.

---

## 5. Migration story, stated plainly

**Old rows are unreachable, and that is the whole story.**

Under the old semantics a child's scope was `uuid4()`, minted fresh at every
execution. It was never stable, so nothing ever memoized against it - not
across replay, not across fork, not across resume. There is consequently no
"old-style memoization" to preserve: the old rows are dead weight that
`prune_expired_effects` will clear on the ordinary 30-day TTL.

There is also **no backfill**, and none is possible. A `run_step_effects` row
records the *child's* `run_id` and the *child's* `step_id`; it carries no link
back to the parent step that launched it, so the derived scope cannot be
reconstructed for a historical row even in principle.

The concrete consequence, said out loud:

> **An in-flight run that crashes before the upgrade and resumes after it will
> re-execute its children's side effects exactly once.** The parent's own steps
> still memoize (the parent scope is unchanged); the child's steps were
> recorded under a random scope that will never be derived again, so they run
> live, and *that* run records under the new derived scope. Every subsequent
> resume of that same parent memoizes the child correctly.

This is not a regression - it is exactly the behaviour those runs had before
the upgrade, applied one last time. There is no version of this fix that can do
better, because the information needed to do better was never recorded. A test
pins it (`test_old_style_child_rows_do_not_memoize_against_new_scopes`), so the
claim is verified rather than assumed.

New-style scopes cannot accidentally match old-style ones: version nibble `8`
against `4` (§3).

---

## 6. Cassette and Black Box

**The cassette is unaffected.** Its key is
`_compute_cache_key(workflow_name, step_id, fingerprint, model, tenant_id)`
(executor.py:1657) - the effect scope is not a term in it, by design, because a
cassette is a portable file that travels with a bundle while the ledger is
installation-local (effects.py module docstring). Bundle replay verification
therefore produces byte-identical keys before and after this change, and no
recorded bundle needs re-recording.

Worth recording as a *separate* gap, not fixed here: the two handlers pass
neither `cassette` nor `cassette_mode` to the child (executor.py:3447,
executor.py:3503, executor.py:8291), so a child workflow's steps are not in the
cassette at all today. That is a real hole in bundle replay - a bundle
containing a `sub_workflow` cannot replay offline below the top level - but it
is a cassette-propagation change with its own bundle-format consequences, and
folding it into a scope-derivation change would make both harder to review.
Follow-up.

**The Black Box gains resolution.** `silent_success.py` collects
`{str(r.effect_scope_id or r.id) for r in runs}` (silent_success.py:636) and
matches ledger rows against it. Child effects were already invisible to that
sweep - they lived under a random scope belonging to no run row - and they still
are, for the same reason. The change is that a child's effects now live under a
scope that is at least *derivable* from the parent's, so a future sweep can
walk into children instead of stopping at the boundary. Not built here.

---

## 7. Tests

`tests/test_child_effect_scopes_048.py`, exercising the real recovery path
(`_recover_stuck_runs` + the local queue drain) rather than calling
`execute_workflow` directly, following `tests/test_crash_resume_046.py`.

| test | asserts |
|---|---|
| `test_crashed_parent_does_not_refire_the_childs_post` | DoD (a): parent killed after the child's POST committed; recovery; charge count stays 1 |
| `test_the_childs_effect_lives_in_a_derived_scope_not_its_run_id` | anti-false-pass: the row is under the derivation, version nibble 8 |
| `test_fanout_of_three_children_posts_three_times_then_zero` | DoD (b): 3 POSTs first run, 0 on resume |
| `test_the_three_fanout_children_have_distinct_effect_keys` | 3 rows, 3 keys, 3 scopes - "zero on resume" is not "two were suppressed" |
| `test_depth_two_fanout_does_not_collapse` | 2 middles x 2 leaves = 4 POSTs, 4 scopes, matching the two-step derivation |
| `test_nested_derivation_is_distinct_per_position` | depth-2 algebra: 9 `(i, j)` pairs, 9 scopes, disjoint from level 1 |
| `test_child_step_id_colliding_with_parent_step_id_still_fires` | requirement 2, count 1: parent `charge` + child `charge` = 2 effects |
| `test_delegate_child_does_not_refire_on_resume` | delegate parity, end to end through recovery |
| `test_delegate_and_sub_workflow_share_one_derivation` | neither step type has a scheme of its own |
| `test_child_scope_is_stable_and_every_input_is_load_bearing` | same inputs ⇒ same scope; each of the six terms changes it; no slot aliases another |
| `test_child_scope_fits_the_scope_column_at_any_depth` | ten levels of nesting on a 255-character step id, still 36 characters |
| `test_two_tenants_never_derive_the_same_child_scope` | cross-tenant |
| `test_old_style_child_rows_do_not_memoize_against_new_scopes` | §5 - a forged pre-0.48 row carrying the *real* fingerprint suppresses nothing |
| `test_kill_switch_restores_a_fresh_scope_per_child` | `CHILD_EFFECT_SCOPES_ENABLED=0` ⇒ the scope is a `uuid4` run id again |

Two harness details worth stating, because both were flakes before they were
fixtures. The crash point waits for the ledger **commit**, not for the request:
cancelling between the POST and `_finish_effect_guard` leaves the claim
`in_flight`, and the resumed run then reports the effect *uncertain* rather
than memoizing it - real behaviour, but not the behaviour under test. And
`_recover_stuck_runs` sweeps every run stranded in RUNNING across the shared
test database, not only the one the test inserted, so the fixture quiesces
foreign stuck runs and the assertions count charges by URL rather than by HTTP
method.
