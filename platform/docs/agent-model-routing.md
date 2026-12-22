# Agent model routing

- Status: Active operating procedure
- Owner: Platform maintainers
- Last reviewed: 2026-12-22

Use this procedure after [startup and path routing](agent-orchestration.md#start-and-route-a-task).
The primary coordinates. Select the lead, each leaf and any separate reviewer
independently. The CLI recommends and records assignments. Only the coordinator
or an authorized nested lead can launch sessions through the live client.

## Select and launch

1. Inspect the active client's roles, free slots, nesting and model controls.
   Use `list_agent_models` when exposed, or page through the active provider's
   [App Server model/list](https://developers.openai.com/codex/app-server/)
   with hidden entries excluded. Build `inventory` as a JSON object mapping
   each available model ID to its supported effort strings. Include only
   authorized pairs within existing budget, user constraints and client
   limits. Reuse this inventory until availability, session, permissions or
   constraints change. Never derive it from a prompt or a static model list.
2. Profile the actual assignment from the routed paths, dependencies and
   acceptance criteria. Use `simple` or `complex`, 1–64 affected components,
   low/medium/high uncertainty and regression likelihood, low/medium/high or
   critical risk, and a boolean architecture impact. The highest applicable
   floor wins. Resolve ambiguity conservatively before delegating.

| Floor | Examples and triggers |
| --- | --- |
| Economy | A local search (`search`), documentation edit (`docs`) or isolated fix (`local_bug`) with low risk and clear evidence |
| Balanced | A `feature`, two components or any medium rating |
| Complex | `architecture`, `refactor`, architecture impact, complex work, any high rating or at least three components |
| Critical | `database`, `security`, `production` or critical risk, including release or data-integrity work |

3. From `platform/`, run the example below with the real filtered inventory.
   Adapt the profile to the assignment. Supply the same configured `role`
   and `required_effort` for recommendation and planning. The higher of that
   minimum and the planning floor applies. Both commands may persist a policy decision.
   Never use the live registry for a simulated assignment.

```bash
profile='{"kind":"docs","complexity":"simple","components":1,"risk":"low","uncertainty":"low","regression":"low","architecture":false}'
python3 -B tools/platform_orchestrator_tasks.py recommend --input - <<JSON
{"profile":$profile,"role":"executor","required_effort":"low","inventory":${inventory:?live inventory required}}
JSON
```

4. For `assign` or `escalate`, use the exact returned model and effort. The
   [reviewed policy](../../.codex/orchestrator-policy.toml) orders initial
   choices and fallbacks within the floor or above. These are hypotheses.
   Capability ceilings do not establish availability, price or performance.
   Queue if no authorized route or matching role is available after the
   worker check below. If nesting alone is unavailable, coordinate the
   leaves directly.
5. Reuse an idle exact match with current instructions, otherwise launch via
   the supported agent interface. Where available, set `agent_type`, `model`,
   `reasoning_effort` and `fork_turns="none"` explicitly. Send only the scope,
   agreed checkout and base, applicable instructions, acceptance evidence and
   limits. Require confirmation of the instruction paths and live settings
   before assignment. Keep the child idle until admitted. If explicit settings
   are unavailable, verify the effective inherited pair or queue. On a
   mismatch, refresh capabilities and replan. Never claim an inferred match.
   The [Codex subagent rules](https://developers.openai.com/codex/subagents/)
   give role-file model and effort settings precedence over launch options.
   The project contract rejects both role pins and shared defaults. The
   primary session, global configuration and provider stay unchanged.
6. Set `owner`, `live_model` and `live_effort` from the actual executor session
   and `reviewer` to the distinct assigned orchestrator reviewer (`/root` or
   `orchestrator` as applicable). For one configured executor run

```bash
plan_id="agent-orchestration-$(date -u +%Y%m%dT%H%M%SZ)"
python3 -B tools/platform_orchestrator_tasks.py plan --input - <<JSON
{"task_id":"$plan_id","complexity":"simple","profile":$profile,"required_effort":"low","inventory":$inventory,"available_slots":1,"available_agents":[{"id":"${owner:?}","role":"executor","model":"${live_model:?}","effort":"${live_effort:?}"}],"nested_delegation":false}
JSON
```

Prefer the configured `executor`. If the live client omits it or fixes its
model or effort to a value incompatible with the selected pair, record that
constraint and treat `executor` as unavailable for this assignment. Keep the
selected pair and all permissions unchanged. The built-in `worker` may execute
the leaf only after confirming it is the native role and can apply the full
[executor instructions](../../.codex/agents/executor.toml) with the same scope,
permissions, model, effort, review and gates. Provide those instructions in
the packet and verify acknowledgment before admission. Set the slot's
`role` to `worker` and top-level `native_worker_fallback` to `true`. Never mix
worker and configured executor slots in the same inventory. Require
`session_role=worker` and `owner_role=executor` in the admission and claim
with `--role executor`. Never describe the custom role as loaded. Exclude
generic or shadowed roles. This fallback cannot lead, review or delegate.
Queue the assignment if the worker cannot meet every condition.

For complex plans use `complexity=complex`, one `directions` entry per leaf
with `id`, `depends_on`, `role`, `required_effort` and `profile`. Recommend
the lead independently with `role=orchestrator` and at least medium effort and pass its profile as
`lead_profile`. Count each real session once. Enable `nested_delegation` only
with a matching lead and a free executor. An unavailable or mismatched lead
returns control to the primary. Keep three levels including the primary.
Confirm `routes`, `lead_route`, `lead` and `admitted` against live settings, then
[claim and review](agent-orchestration.md#assign-work-and-record-actual-results).
Reuse the same plan ID and immutable definition to refresh pending directions.
Respect dependencies, held claims, independent review and planning effort
floors. New plans require a profile for every direction, supplied individually
or inherited from the top level, and the live inventory. If availability
vanishes, refresh with an empty inventory to revoke pending admissions.
Unprofiled plans are for exact legacy continuity only. Claim rechecks the
route, decision and trial reservation. If the binding has changed, refresh
the inventory and plan before assigning work.

Start with one executor. Use additional slots for disjoint work or necessary
review. Serialize shared writes, uncertain dependencies and risky operations.
If comparable attempts failed for lack of context, send the missing evidence
before adding a worker or increasing effort. If handoffs drove rework or
cost, keep related work with a matching session. No fallback can
expand access, cost limits, concurrency, tools or release authority, skip a
required gate or replace a missing reviewer.

## Record outcomes

The authenticated `review` records each attempt. When verified measurements
exist, append `--measurements < "$measurements"` to that same review command.
Use a private JSON object with the lower-case `receipt_sha256` of the checked
evidence and only supported fields. Use unsigned integer counters and omit
unavailable values or use null. Never estimate cost from effort or fill
unknown values with zero.

- `model` and `effort` record actual settings if independently verified.
  When evidence contradicts the launch and verifies only one setting, the
  other stays unknown. Assessments count outcomes with incomplete settings
  under `unattributed` and retain their measured costs. An unattributed attempt
  pauses trials and promotions for its cohort in the comparison window.
  `cause` is one of `model`, `context`, `scope`, `dependency`, `infrastructure`
  or `unknown`. Include verified `errors` and review `findings`.
- Count `tokens` once across the attempt from attributable usage, such as
  App Server `thread/tokenUsage/updated` deltas. Use measured integer
  micro-USD for `work_cost`, `checks_cost` and `review_cost`. Include planning,
  handoffs and corrections exactly once across attempts. If the client
  exposes no billing or usage evidence, leave those measurements unknown.
- The ledger aggregates attempts under the initial route through reassignment,
  including revisions, failed checks and elapsed time through handoffs. Compare total
  cost of all completed and stopped tasks divided by accepted tasks. Missing
  costs block promotion. Status also includes unresolved work in the numerator.
  A receipt digest binds evidence checked by a reviewer.
  It cannot independently verify a supplier's account or prove execution.

Capture the opaque `outcome_id` from exact `task-status` before release. After
a verified follow-up on an acceptance, record `regression=yes` or `no` with
the receipt digest. Missing follow-up stays unknown. A later confirmed
regression may supersede a clean follow-up. Repeating the same outcome leaves
history unchanged. Inspect only the needed fields
locally, keeping private evidence and raw status out of logs and Git.

```bash
python3 -B tools/platform_orchestrator_tasks.py metrics-followup \
  --outcome-id "$outcome_id" --regression "$regression" --receipt-sha256 "$receipt_sha256"
python3 -B tools/platform_orchestrator_tasks.py metrics-status | \
  python3 -B -c 'import json,sys; d=json.load(sys.stdin); print(d["pending"], d["assessments"])'
```

## Compare approved routes on ordinary work

The comparison unit is the configured project role, effective minimum
effort and all seven task profile fields. A lead, reviewer or stricter
assignment cannot borrow evidence from an easier executor task. Old records
without that binding stay outside the comparison. With no verified spend,
retain the reviewed route. Never run duplicate assignments to collect data.

The [reviewed comparison table](../../.codex/orchestrator-policy.toml)
permits two alternatives on simple, single-component executor work with
low risk, uncertainty and regression likelihood and no architecture impact.
Both pairs must be live, authorized and within the applicable floor.

| Work | Initial pair | Eligible alternative |
| --- | --- | --- |
| Search, docs or local fix | `gpt-6-luna` high | `gpt-6-luna` medium |
| Feature | `gpt-6.2-sol` medium | `gpt-6.1-sol` medium |

Use the optional `challenger` object only with verified local evidence that
the current client enforces an existing all-in cap for this comparison and
provides attributable billing. Supply the same object to `recommend` and to
the simple `plan` request or the corresponding complex plan direction.
Set `receipt_sha256` to the lower-case SHA-256 of that evidence and
`max_cost` to the positive integer cap in micro-USD. The CLI cannot set or
verify provider limits. Omit the object when the cap, billing, approval or
scope is uncertain. Never increase a limit to make the comparison eligible.

The latest eight incumbent outcomes must have complete quality and cost
evidence. The cap must not exceed their measured cost per acceptance.
A returned `challenger` marks one
ordinary assignment using the alternative. The registry permits only one
pending or active comparison per cohort. Require three intervening
incumbent outcomes between comparisons. With full evidence this yields
eight trials in 37 ordinary tasks within 30 days. Apply the same review,
checks and follow-up to every assignment. Missing follow-up, failed checks,
rework, errors, findings, changed proof or spend above the cap halt further
trials in that window. Eight trials exhaust the sample allowance. Verify
the selected pair and decision via `metrics-status` after the next routing
call. A trial alone never establishes savings.

## Recover and adapt

- For a focused correction use `revise`. To change owners use `reassign`,
  release the old credentials and pass the exact `previous_outcome_id` to
  `recommend`. Keep the original role, effective minimum effort and profile
  on both recommendation and plan refresh. A changed role or floor requires
  owner review. Preserve the objective, accepted evidence and checkpoint. A
  model failure permits only the immediately stronger tier when available.
  Resolve a missing dependency, repair infrastructure or context, or split oversized scope
  before retry. Bind the verified repair digest as `repair_sha256` and include
  `repairs` mapping the direction ID to that digest on replan. Never use a
  repair to mask a model failure. Repaired work may retry once on the same
  pair. Queue if that pair disappears. Stop for owner review on unknown
  causes, exhausted retries or unavailable escalation.
- Automatic promotion compares identical cohorts over 30 days, after the
  last decision. Require eight recent distinct terminal tasks per route.
  Both disjoint groups of four and the combined sample must preserve
  acceptance, first-pass success, errors, failed checks, findings and
  revisions, with no candidate regression. Require at least 15% lower cost
  per acceptance or, at equal cost, at least 20% lower time per acceptance.
  These margins and the seven-day cooldown limit churn from noisy batches.
  They provide no statistical guarantee. Incomplete or confounded windows
  cannot establish a saving. Unresolved attempts within the window suspend
  promotion and trials. Only evidence collected under the same cap proof
  can establish a trial-based promotion.
- A confirmed regression on the active promoted pair's evidence or a later
  task using that pair reverses the promotion in the same `metrics-followup`
  write. The returned `rollback_id` and the reversal's receipt digest remain
  verifiable after the outcome leaves the sample. At the next routing call,
  four new comparable outcomes with worse quality or over 15% higher cost
  per acceptance than the baseline also trigger rollback. Inspect `metrics-status` locally for
  the decision ID, previous and selected settings, evidence IDs, statistics,
  reason, expected effect and rollback condition. To reverse only the current
  promotion for its profile after review, run
  `python3 -B tools/platform_orchestrator_tasks.py metrics-rollback --decision-id "$decision_id"`.
  Verify the appended reversal before replanning. The rejected pair remains
  excluded for this cohort across later decisions, retries and fallbacks.
  Queue if no eligible pair remains.
- The local Git common directory holds `codex-agent-tasks/metrics.json` under
  the registry lock. It retains 128 recent outcomes and up to 128 decisions
  within 4 MiB. Promotions stop after 64 decisions to reserve rollback space.
  If a recent outcome is evicted, trials and promotions pause for its cohort
  until the newest missing outcome ages out of the 30-day window. The ledger
  keeps up to 128 cohort timestamps in `evicted_at`. Beyond this limit the
  newest discarded timestamp in `overflow_at` applies to every cohort.
  Rollbacks remain available.
  Pending events replay by opaque ID across interrupted writes without
  double counting. If integrity, capacity or synchronization fails, preserve
  the files and escalate to the owner. Never edit history by hand.
- Changing permanent defaults, thresholds or approved pairs requires a
  separate reviewed repository change with the evidence, expected effect,
  tests and rollback. Revert that exact change through review if needed.
  No metric authorizes configuration writes, new privileges or global edits.
