# OldSparky Agent Guide

## Priority

- This is a site-only repository; application work belongs under `platform/`.
- Read `platform/docs/CURRENT.md`, then use `platform/docs/README.md` to route
  the task to its owner document. Keep routine context focused.
- Follow [`platform/docs/agent-token-efficiency.md`](platform/docs/agent-token-efficiency.md)
  for checkout reuse, temporary-copy closeout, task-artifact cleanup, compact
  handoffs and bounded reads. Use the supplied checkout by default; create a
  clone or linked worktree only for a concrete task need, and close that exact
  copy when its local work is complete.
- Use the primary checkout with a separate task branch by default. Before
  creating a linked worktree, run the read-only orchestrator context inventory
  and resolve existing copies by owner; do not layer a new copy over unknown
  leftovers. Use `git show` or task scratch for diagnostics that need no Git
  metadata. Close only your exact owned worktree before merge; use strict
  single-worktree context only when no parallel worktree or authorized C29
  source is registered. Otherwise compare inventory before/after exact closeout
  and confirm no own registration remains. The agent work protocol owns the
  exact commands and crash recovery.
- Run task-local builds, browser/test commands and temporary project copies
  through `platform/tools/platform_task_scratch.py`; it owns only its exact
  private scratch root and refuses cleanup when ownership or activity is
  unclear. Run commands that deliberately hand fixtures or work to another
  UID through their native documented runner outside the private 0700 scratch
  root; that root cannot be traversed by the delegated UID. Use the scratch
  helper for temporary project-local output owned by the invoking task, not
  when the harness requires cross-UID access. For an exact published worktree
  that no longer needs local state, use the task-worktree closeout procedure;
  it preserves the branch and does not wait for PR merge.
- Local validation instructions also apply to ad-hoc shell commands outside
  task scratch. Never change host mount propagation, enter or create host
  namespaces, shut down or flush host Redis, or start, stop, restart or reload
  host services for a local test. Run resource-bearing tests only through the
  canonical `platform_verify.py` gates; their disposable DB/Redis cleanup is
  blocked when the canonical installed production host is detected. Scratch
  isolation does not make host-wide commands safe.
- At task start, the primary agent remains coordinator and uses the project
  orchestrator contract check and preview before assigning repository work.
  Route bounded tasks through the supported Codex agent configurations in
  `.codex/config.toml`; delegate repository inspection, edits, checks and
  operations to the matching role. The primary assigns non-overlapping path
  ownership, tracks explicit claims and reports, and performs acceptance. It
  must not claim a path already held by another task. The local task registry
  coordinates only this shared Git common directory; it does not connect
  independent ChatGPT/Codex sessions or start agents by itself. Use the actual
  supported agent interface for session creation and record only real reports.
  For each lead, executor and reviewer, follow the
  [model routing procedure](platform/docs/agent-model-routing.md). Use live
  authorized capabilities and a task profile to `recommend` the model and
  reasoning effort. Launch with the selected pair and a compact fresh context
  or reuse an exact match. Persist profiled plans from real available IDs,
  roles and settings. If the client lacks the configured executor, use a
  native `worker` only under the full executor contract with the same limits.
  Record the actual runtime role. Claim only admitted directions. A claim creates
  separate owner and reviewer credentials; only the assigned reviewer may read
  and decide on the exact bound report. Release both credentials with the exact
  claim. `task-status` is exact-ID only. Record verified outcomes and follow
  the bounded retry and rollback rules. Local decisions may adjust routing
  within existing limits. Permanent changes require independent review.
  For a complex direction, start a configured orchestrator-role lead when the
  supported interface can create nested sessions and there are slots for both
  that lead and at least one executor. The lead decomposes and integrates its
  direction; executors own leaves and never delegate. If nesting is unavailable
  or those slots do not exist, the primary coordinates the leaves directly and
  queues excess work without waiting on a slot held by a blocked lead.
  Before a claim, check the exact worktree HEAD against its agreed base and
  confirm the actual new session loaded the expected instruction paths. Do not
  accept a stale or incomplete context as current.
  Delegate implementation, read-only inspection and gate commands to the
  assigned workers. The configured lead may use session messaging to receive
  executor reports, request focused corrections and integrate the direction;
  executor leaves and reviewers do not spawn agents or re-delegate. The
  primary remains responsible for final review.
  See [`platform/docs/agent-orchestration.md`](platform/docs/agent-orchestration.md).
- Preserve unrelated dirty files and never commit secrets, `.env*` files,
  tokens, passwords, cookies, private reports or live personal data.

## Scope and architecture

- Active application areas are `platform/apps`, `platform/python_packages`,
  `platform/alembic`, `platform/deploy`, `platform/tools` and `platform/tests`.
- Platform data uses `platformdb`, schema `platform`; never touch the retired
  legacy bot or `sparkydb` from platform work.
- Keep routes/handlers thin, domain rules in services, persistence in models/
  migrations/repositories, and release behavior in `platform/tools`.
- Use `apply_patch` for manual edits. Prefer `rg` and focused reads; do not
  scan dependency trees, generated output or session history without a reason.

## Instruction and skill hierarchy

- Root rules apply globally. More specific `platform/AGENTS.md`,
  `platform/apps/platform_web/AGENTS.md` and
  `platform/apps/platform_draft/AGENTS.md` add path-specific rules.
- For docs, AGENTS or skills, use `$platform-documentation-maintenance` and
  read `platform/docs/documentation-governance.md`.
- For behavior or architecture changes, use `$platform-implementation-strategy`
  to identify affected owner docs; keep the owner map and closeout rule in
  `platform/docs/documentation-governance.md`.
- Use `$openai-knowledge` for OpenAI/Codex/API/model/prompt documentation;
  `$platform-implementation-strategy` before platform API, schema, permission,
  workflow, runtime, release or cross-module changes;
  `$deadlock-backend-production` for platform backend work;
  `$deadlock-workflow-guardrails` before Deadlock workflow changes;
  `$frontend-ux-polish` for meaningful web UI changes;
  `$platform-performance-monitoring` for performance/observability work;
  `$platform-launch-qa` for launch or live QA; and `$release-handoff-summary`
  at the end of substantive work.
- After any code, docs, skill, test or tooling package, use
  `$code-cleanup-after-changes` and `$platform-code-change-verification`.

## Change and verification rules

- Prefer the smallest sufficient solution; avoid unrelated refactors. Independent
  task parts should proceed without blocking one another. One executor is the
  default; add agents only for a concrete useful parallel task or required review.
- Do not repeat a check unless its inputs changed, it failed, or a fresh result is
  needed before a risky operation. Repeat an expensive check only after fixing
  the cause it exposed.
- For every fix, update the affected operational instructions or scripts in
  the same change before declaring the corresponding stage done. When you find
  a stale, wrong or ambiguous instruction, or a repeated failure that reveals
  one, identify its owner document and repair it in the same task. Distinguish
  a documentation defect from an execution error against a correct instruction;
  for the latter, follow the existing procedure and do not add redundant rules.
  Replace obsolete commands and steps rather than appending a postmortem. Keep
  operational runbooks actionable with exact commands, required inputs and
  source bindings, validation and success criteria, and abort and cleanup
  steps; omit investigation history and implementation chronology. See
  `platform/docs/documentation-governance.md` for the maintenance workflow.
- When a failure recurs, verify its underlying cause and fix the shared
  mechanism within scope. When feasible, verify the fix with a focused
  regression or reproducible gate that fails before and passes after the fix.
  Continue authorized service recovery as needed and verify recurrence
  prevention separately. If a safe durable fix is blocked, report the
  remaining exposure, blocker and next action.
- Define behavior, owner layer, permissions, data impact, rollback risk and
  focused tests before changing behavior. Put test placement and gate ownership
  in `platform/docs/test-suite-governance.md`.
- Use the canonical registry `platform/tools/platform_verify.py`; run it from
  `platform/` through the quiet wrapper when normal output is unnecessary.
- A missing safe dependency is `LOCAL GATE BLOCKED`, not a reduced pass. Do not
  hide failures with exclusions or silent retries.

## Production and publication

- An assigned release or recovery task authorizes the scoped actions needed to
  complete it, including restoration of a verified prior release and steps
  discovered as necessary while completing that task. Do not request separate
  conversational approval; retain all release authority, exact-source proofs,
  technical guards and evidence requirements. This does not extend to unrelated
  tasks.
- For every assigned change, the main orchestrator must publish the branch,
  open or update a PR to `dev`, and carry it through review, merge and the
  automatic production outcome. Do not stop at a local patch, an open PR,
  green CI or merge. Resolve review findings and fix in-scope failures. Merge only the
  agreed HEAD after independent review and exact-SHA `Platform security and
  build` pass. Follow the production chain through applicable post-deploy
  checks. Report the installed version, workflow and QA results separately, or
  confirm an authorized no-op. If an external blocker remains after all
  authorized work, keep the task open and record the evidence and exact
  condition for resuming. Do not remove or weaken rulesets, branch protections,
  reviews or gates; self-approve; bypass protections or use admin override;
  force-push; manually deploy; or change GitHub settings. This does not apply
  to unrelated tasks.
- GitHub Actions is the release authority. A reviewed push to `dev` must pass
  exact-SHA `Platform security and build`, then the automatic production
  chain; do not manually dispatch normal production deployment or call low-
  level release installers directly. Follow
  [`platform/docs/deployment-runbook.md`](platform/docs/deployment-runbook.md)
  for the exceptional recovery/fallback paths.
- Before pushing a reviewed release-sensitive commit, use the root-owned
  common-Git-directory pre-push guard described in
  [`platform/docs/development-guide.md`](platform/docs/development-guide.md#release-pre-push-publication).
  It validates the installed payload, the clean exact candidate SHA and the
  exact remote base, then runs the trusted bounded GET-only production
  compatibility probe. It does not execute candidate code or run the test
  suite locally. GitHub Actions remains the sole full-suite authority: require
  the exact-SHA `Platform security and build` result once before production;
  do not repeat the same full suite locally. Use focused local checks only for
  changed inputs or diagnosis. Never treat the metadata/compatibility guard as
  a replacement for exact-SHA Security/build or production gates.
- Substantive work is complete only after applicable checks, stale-artifact
  cleanup, a coherent commit, push to the matching branch, and a post-push
  fetch proving local `HEAD == origin/<branch>`. Never force-push automatically.
- If publication or a required external gate is unavailable, name it clearly in
  the handoff instead of claiming completion.
