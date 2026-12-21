# Agent orchestration

- Status: Active operating procedure
- Owner: Platform maintainers
- Last reviewed: 2026-12-21

Use the project-local role contracts, routing plan and task registry to make
delegation reviewable. The implementation uses Python's standard library and
Git metadata; it creates no server, database, external API dependency or
automatic background worker. It does not create agent sessions. The primary
must use a supported agent interface for that and must report only work that
actually ran.

## Start and route a task

From the repository root, validate role/config links and preview the derived
role index:

```bash
python3 platform/tools/platform_orchestrator.py check --repo-root .
python3 platform/tools/platform_orchestrator.py preview --repo-root .
```

`check` reports missing or stale derived state. `preview` prints a stable
proposal and ID without writing. For a known changed path, include the path to
show the canonical verification plan and applicable `AGENTS.md` files:

```bash
python3 platform/tools/platform_orchestrator.py preview --repo-root . \
  --changed-path platform/apps/platform_api/app/main.py
```

The role map is generated at `platform/docs/agent-routing.json` from
`.codex/agents/*.toml`, `.codex/config.toml`, active component paths and
recognized skill files. Gate routing comes from
`platform/tools/platform_verify.py impact`; nested `AGENTS.md` files are
included by path ancestry. New valid roles/skills need no per-name classifier
entry; malformed or arbitrary executable files keep the fail-closed full
fallback. The docs gate checks role contracts and local links.

When startup or closeout finds drift in only the generated routing index, the
coordinator performs `preview`, confirms that role/config/component/skill
sources are valid and the proposal changes only `platform/docs/agent-routing.json`,
then passes that preview ID directly to `apply`. This is a sequenced
coordinator operation; `check` itself never writes. If any authored source or
unrelated file would change, stop and route it as an ordinary reviewed code
change. A new session re-runs `check` and `preview`; there is no stale ID to
copy from a previous session.

The apply operation writes only `platform/docs/agent-routing.json` and requires the
exact current preview ID:

```bash
python3 platform/tools/platform_orchestrator.py apply --repo-root . \
  --expected-preview-id <preview-id-from-current-preview>
```

The ID is an internal handoff between coordinator tool calls, not a value the
user must copy. If source or previous-index state changed, stop, inspect the
new diff, and create a fresh preview. To abort, do not apply. To restore an
earlier reviewed mapping, restore
its role/config source files through ordinary Git review, then preview and
apply again. Do not edit the generated index by hand.

## Assign work and record actual results

Keep the primary as coordinator. Use one executor for simple work. Split a
complex request only into independent directions with explicit paths, owner,
acceptance evidence and required checks. Respect available agent slots; queue
excess work instead of waiting on circular dependencies. Do not start a child
agent unless the supported interface can actually create that session.
The primary delegates implementation, inspection and gate commands to assigned
workers; workers do not spawn agents or re-delegate.

For durable local task claims, use the task CLI from `platform/`:

```bash
python3 tools/platform_orchestrator_tasks.py plan --input - <<'JSON'
{"task_id":"example","complexity":"complex","available_slots":2,"nested_delegation":false,"directions":[{"id":"classifier","depends_on":[]},{"id":"docs","depends_on":[]}]}
JSON
```

The plan output identifies admitted and queued directions. Claim each admitted
direction with its exact owner and repository-relative paths:

```bash
python3 tools/platform_orchestrator_tasks.py claim \
  --task-id example --owner executor --paths platform/tools/platform_ci_classifier.py \
  --contracts classifier-test docs-gate --secret-file /private/path/task-token
```

The shared registry is `<git-common-dir>/codex-agent-tasks/registry.json`,
protected by a mode-0600 lock sidecar. A claim is local to this common Git
directory. It does not coordinate another clone, host or chat session. The
claim command verifies root, branch and HEAD and writes an opaque token only to
the caller's new private file; registry and CLI JSON contain only its digest.
Do not copy or print the token.

After the executor finishes, record a real report bound to the current HEAD:

```bash
python3 tools/platform_orchestrator_tasks.py report --task-id example \
  --owner executor --secret-file /private/path/task-token --input - <<'JSON'
{"status":"completed","summary":"Classifier routing updated","source_sha":"<40-lowercase-hex-current-head>","evidence":[{"kind":"command","value":"platform_verify.py backend --focused tests.test_platform_orchestrator"}],"checks":[{"name":"focused orchestrator contracts","status":"passed","command":"platform_verify.py backend --focused tests.test_platform_orchestrator"}],"risks":[],"blocker":null,"next":"coordinator acceptance"}
JSON
```

Completed reports need nonempty evidence objects (`kind` is `command` or
`receipt`, with a value) and check objects with `name`, `status` and either a
command or receipt binding. A lead verifies those bindings against actual
output and the report SHA; the helper validates shape, not whether a command
really ran. Do not claim a pending gate is passed.

Review with `review --task-id example --reviewer lead --decision accept \
  --source-sha <same-report-sha> --feedback '<at least 20 chars>'`. Acceptance
requires a completed report with every check passed. Use `revise` with
actionable feedback to return the same task to the same owner; three revisions
are allowed, and a fourth stops the task. `reassign` queues the task. The
current owner must release the exact claim before the lead assigns and claims
it for a new owner. Reassignment preserves bounded history and the revision
counter. `blocked`, `failed` and `completed` are distinct report states. Never
write a simulated interaction as a real report or accept an unrun check.

Release an accepted or stopped task's exact claim and private token:

```bash
python3 tools/platform_orchestrator_tasks.py release --task-id example \
  --owner executor --secret-file /private/path/task-token
```

Release removes the token file only if it still has the same inode and exact
private token. If ownership or identity changed, it preserves the file and
reports that it was not removed. Accepted/stopped metadata is removed on
release. Unfinished released or queued records keep bounded continuity
metadata; raw reports and claims are removed. Registry caps are 64 task
records/claims, four reports per task, and 16 evidence/check/risk entries per
report. Use `forget --task-id ID --owner OWNER` only for an inactive
released/queued record. There is no expiry or automatic stale-claim reaper.
Corrupt or ambiguous registry state is fail-closed; do not delete registry or
lock files as a shortcut.

After confirming a record is inactive and released/queued, the exact owner may
remove its bounded continuity metadata:

```bash
python3 tools/platform_orchestrator_tasks.py forget \
  --task-id example --owner executor
```

## Review branches and cleanup candidates

Branch assessment is read-only and uses local Git refs plus supplied verified
GitHub evidence. It does not query GitHub itself or delete a ref/worktree.
Provide a closed evidence file only when a verified report exists:

```json
{"source":"verified-github-report","pull_request_state":"merged","merged_commit":"<full-sha>"}
```

Then run:

```bash
python3 tools/platform_orchestrator_branches.py \
  --repo . --branch <branch> --base dev --evidence /private/path/verified-pr.json
```

Output includes exact head/base SHAs, evidence completeness, classification,
disposition, reason and actions. Incomplete evidence yields review/retain
outcomes. Even verified integration yields `owner_decision_required`; no branch
is deleted. Keep a cleanup queue with the exact branch/worktree/artifact path,
type, owner, evidence source and SHA, active/dirty status, proposed action and
reason for preserving or blocking. Recheck all bindings before any separately
authorized cleanup using its native owner procedure. Age, size, name, or a
search miss is not proof of safe removal.

GitHub currently reports `delete_branch_on_merge=false` for
`StrayForest/old_sparky`. Changing this repository-wide setting is outside this
workflow. An owner may separately review the team-wide effect and repository
policy before proposing it; until then, preserve remote branches.

## Adapt policy and reduce repeated work

At task start, check whether source facts, repo files, expected route or
available slots changed. Reuse an executor with relevant context for related
work, avoid repeated reads and successful gates, and run independent work in
parallel only where path ownership cannot overlap. Do not choose models, depth,
parallelism, budgets or checks from agent instructions or arbitrary task text:
stay within `.codex/config.toml`, current capacity and mandatory project gates.

For a persistent configuration change, record the observation and source, old
and proposed behavior, reason, expected effect, evidence and rollback. Compare
similar tasks by first-pass success, rework and elapsed time; do not treat
estimates as measurements. If evidence is insufficient, keep the current
policy. Stop adaptation when inputs are ambiguous or a change would widen
permissions, budget, publication authority or remove a required gate; route
that proposal to the responsible owner.

At task close, release only owned claims and clean only exact task-owned
scratch/output through its owning helper. Add stale candidates to the
reviewable queue instead of sweeping shared caches, other worktrees, user data
or remote branches. Preserve evidence required by the task and state what
remains blocked or needs an owner decision.
