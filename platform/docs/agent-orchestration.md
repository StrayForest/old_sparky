# Agent orchestration

- Status: Active operating procedure
- Owner: Platform maintainers
- Last reviewed: 2026-12-31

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

Before a task claim, verify the session checkout and instruction chain against
the agreed base. From the repository root, use the context command with that
base and each package path:

```bash
python3 platform/tools/platform_orchestrator.py context --repo-root . \
  --base-ref origin/dev --changed-path platform/docs/agent-orchestration.md
```

Use the base agreed for the task; do not assume `origin/dev` when another base
was approved. Treat a missing base, stale checkout, missing instruction file or
over-budget chain as blocked until the coordinator refreshes or selects the
correct worktree. The command compares local Git refs only; it does not fetch
or query GitHub. The coordinator must establish that the agreed base ref is
current through the approved remote evidence path before trusting the check.
The separate `CURRENT.md` summary compares the recorded dev head with cached
`origin/dev` only. When the task depends on fresh evidence, follow
[the current-state check](documentation-governance.md#checking-current-state).
The context output also inventories registered worktrees using Git's
NUL-delimited porcelain metadata. It shows aggregate registered, extra,
detached, locked and prunable counts without printing other worktree paths.
Ordinary context remains advisory when extra registered worktrees belong to
parallel tasks; it does not remove copies or block an otherwise valid route.
Before adding another copy, resolve existing registrations by exact task
handoffs and owners. Use `git show <sha>:<path>` for source inspection and
`platform_task_scratch.py` for file-based diagnostics that need no Git
metadata. Do not silently layer a worktree over an unresolved leftover.

When completion is expected to leave only the primary checkout, and no
authorized C29 source is registered in the same common directory, run the
strict check from that verified primary:

```bash
python3 platform/tools/platform_orchestrator.py context --repo-root . \
  --base-ref origin/dev --require-single-worktree
```

Strict mode fails on extra, detached or prunable registrations, unavailable or
malformed Git metadata, or when invoked from a linked worktree. Do not use it
as a startup gate while legitimate parallel worktrees or an authorized C29
source are active. Under parallel work, record ordinary inventory before and
after exact closeout, use the closeout receipt and exact task record to confirm
that the owned registration is gone, and explain other changes by owner. Run
strict mode at the next startup when no other copy is expected. A crash does
not authorize a timer, sweep or deletion: preserve an ambiguous copy for its
owner and resolve it before creating another.
The command checks files on disk and cannot prove which
instructions an already-running session received. For a fresh Codex app-server
thread, compare `result.instructionSources` from `thread/start` with the paths
reported by the context command. This response lists loaded file paths only; it
does not attest to their contents or revision. Start the session after the
intended instruction changes and restart it if an instruction changes later.
OpenAI documents this response field in the [Codex App Server
protocol](https://developers.openai.com/codex/app-server/). Starting a thread
does not run a model turn; do not start a turn just to inspect loaded paths. A
normal `thread/start` creates a thread and may persist it; there is no
documented ephemeral option for this method. Do not inspect or resume unrelated
threads. Codex stops adding project
instructions at `project_doc_max_bytes`, which defaults to 32 KiB and can be
overridden by client configuration. Keep each root-to-current-directory chain
below the effective limit; if it is over budget, shorten or split the project
instructions and restart the session. See [Codex instruction discovery and
limits](https://developers.openai.com/codex/guides/agents-md/).

## Assign work and record actual results

Keep the primary as coordinator. Use one executor for simple work. For a
complex direction, create a configured orchestrator-role lead when the
supported interface permits nested sessions and there are slots for the lead
and at least one executor. The lead decomposes the direction and integrates its
leaves; executors own leaves and do not delegate. If nested sessions are
unavailable or the required slots do not exist, the primary coordinates the
independent leaves directly and queues excess work. Never count a waiting lead
as an executor slot or wait on a cycle where a lead holds the only available
slot. Split work only into independent directions with explicit paths, owner,
acceptance evidence and required checks. Do not start a child agent unless the
supported interface can actually create that session.
The primary delegates implementation, inspection and gate commands to assigned
workers. The configured lead may use session messaging to receive executor
reports, request focused corrections and integrate the direction. Executor
leaves and reviewers do not spawn agents or re-delegate; the primary remains
responsible for final review.

Follow [model routing](agent-model-routing.md) for each lead, leaf and reviewer.
Run `recommend`, then use real sessions and a profiled `plan` from `platform/`.
Use only the admitted `plan_id`, direction ID, owner, role, model and effort.
Reserve the colon for `plan_id:direction_id` (128 characters total). Each segment must match `[A-Za-z0-9][A-Za-z0-9._-]*`.
The example continues the documentation plan with an independent reviewer.
Use two distinct private files outside every linked worktree and keep this
shell open through release.

```bash
umask 077
secret_dir="$(mktemp -d /tmp/oldsparky-task-secrets.XXXXXX)"
direction_id=primary
task_id="$plan_id:$direction_id"
role=executor
effort="$live_effort"
python3 tools/platform_orchestrator_tasks.py claim \
  --task-id "$task_id" --plan-id "$plan_id" --direction-id "$direction_id" \
  --owner "$owner" --role "$role" --effort "$effort" --reviewer "$reviewer" \
  --paths platform/docs/agent-orchestration.md --contracts agent-orchestration \
  --secret-file "$secret_dir/owner-token" \
  --reviewer-secret-file "$secret_dir/reviewer-token"
```

The shared registry is `<git-common-dir>/codex-agent-tasks/registry.json`,
protected by a mode-0600 lock sidecar. It coordinates only this common Git
directory, not another clone, host or chat session. Claim verifies the plan
assignment, admitted effort, repository, branch and HEAD. It writes
separate owner/reviewer tokens to the new private files; registry and ordinary
CLI results contain only digests and metadata. Never copy or print either
token. If no real matching session is available, leave the direction queued;
planning does not start sessions.
For a pre-upgrade active claim, the owner can use `bind-reviewer` with the
owner secret to create the separate reviewer credential. If an old report has
no scope binding, the same owner must submit a fresh report after binding
before `show-report` or `review` can accept it.

After completion, record a report bound to current HEAD and actual evidence.
Only mark a check passed when its command or receipt proves it:

```bash
.venv_platform/bin/python tools/platform_verify.py docs
python3 tools/platform_orchestrator_tasks.py report --task-id "$task_id" \
  --owner "$owner" --secret-file "$secret_dir/owner-token" --input - <<JSON
{"status":"completed","summary":"Assigned documentation update completed","source_sha":"$(git rev-parse HEAD)","evidence":[{"kind":"command","value":".venv_platform/bin/python tools/platform_verify.py docs"}],"checks":[{"name":"documentation gate","status":"passed","command":".venv_platform/bin/python tools/platform_verify.py docs"}],"risks":[],"blocker":null,"next":"review by orchestrator"}
JSON
```

Replace the example evidence with the actual command and result for the task;
CLI validates shape and source/scope binding, not whether a command really ran.
The assigned reviewer reads only this exact report and reviews its current
source SHA. Include [verified measurements](agent-model-routing.md#record-outcomes)
in the same review when available.

```bash
python3 tools/platform_orchestrator_tasks.py show-report --task-id "$task_id" \
  --reviewer "$reviewer" --reviewer-secret-file "$secret_dir/reviewer-token"
python3 tools/platform_orchestrator_tasks.py review --task-id "$task_id" \
  --reviewer "$reviewer" --reviewer-secret-file "$secret_dir/reviewer-token" \
  --decision accept --source-sha "$(git rev-parse HEAD)" \
  --feedback 'Reviewed the exact report and its bound source scope.'
```

Acceptance requires a completed report with every check passed. `revise`
returns work to the same owner; the fourth revision stops the task. `reassign`
queues it for an exact new claim. Never record simulated work as a real report
or accept an unrun check.

Review automatically records the outcome. Use `metrics-status` for the
[model and effort routing ledger](agent-model-routing.md#recover-and-adapt).
It retains up to 128 recent outcomes and 128 routing decisions within 4 MiB.

The optional legacy `policy-*` commands manage a separate planning effort
floor. To change it, record a terminal observation before releasing the
claim using the reviewer credential and a measured receipt. Keep sensitive
data out of all inputs, including receipts, reasons and rollback conditions.

```bash
python3 tools/platform_orchestrator_tasks.py policy-observe --task-id "$task_id" \
  --reviewer "$reviewer" --reviewer-secret-file "$secret_dir/reviewer-token" \
  --receipt "$measurement_receipt"
```

`policy-decide` sets a local low or medium planning floor after three distinct
comparable observations. Supply the current floor for rollback, a reason and
a concrete rollback condition.

```bash
python3 tools/platform_orchestrator_tasks.py policy-decide \
  --value medium --reason "$decision_reason" \
  --observation-ids "$observation_1" "$observation_2" "$observation_3" \
  --rollback-value low --rollback-condition "$rollback_condition"
```

Use the emitted exact `policy-rollback` command when that condition is met.
`policy-status` returns up to 64 observations and 32 manual decisions.
It omits receipt text but includes task IDs and the supplied `reason` and
`rollback_condition` text. Keep output private. Manual `measured_cost`
values do not enter the automatic ledger or its cost-per-acceptance totals.

After acceptance or stop, release the claim and both private tokens:

```bash
python3 tools/platform_orchestrator_tasks.py release --task-id "$task_id" \
  --owner "$owner" --secret-file "$secret_dir/owner-token" \
  --reviewer "$reviewer" --reviewer-secret-file "$secret_dir/reviewer-token"
rmdir "$secret_dir"
```

Release removes a token only when its inode and contents still match. It clears claims, raw reports and accepted or stopped task records. Released and queued tasks retain continuity. The registry allows 64 tasks, four reports per task and 16 entries per evidence, check or risk list.

At 64 plans, submit the new profiled `plan` normally. If still full after expiry cleanup, the planner retires one eligible root plan under the creation lock. It selects the oldest by creation time, breaking ties by plan ID.
Every direction must be accepted or stopped, with no remaining claim, admission or task record. Refreshing a plan never triggers this capacity rule.

Each retirement reserves the plan ID's SHA-256 digest for 30 days. Planning and exact retirement prune expired digests. The 1,920 entries allow 64 daily retirements across that window.
If all are live, wait for expiry before retrying retirement. Keep using any free plan slots.

If no eligible plan remains, finish and release known work or ask the owner to review an exact ID. To retire an inactive, unexpired root plan, use its reviewed `plan_sha256` from exact `task-status`. Never list or edit registry files.

```bash
python3 tools/platform_orchestrator_tasks.py task-status --task-id "$plan_id"
python3 tools/platform_orchestrator_tasks.py forget-plan --task-id "$plan_id" --owner root --expected-plan-sha256 "$plan_sha256"
```

Under lock, `forget-plan` rechecks the digest and refuses expired plans. Only planning retires expired plans. Both paths preserve claims, unclaimed admissions and unresolved work. They remove only the plan and released tasks with matching plan and direction IDs.
On ambiguity, preserve exact `task-status` for owner review. After 30 days, plan expiry blocks refresh and new claims. Existing owners and reviewers retain scope protection and can still report, review and release with their credentials.

An exact owner may remove bounded continuity metadata for an inactive released/queued task:

```bash
python3 tools/platform_orchestrator_tasks.py forget \
  --task-id example --owner executor-1
```

### Advance a HEAD-bound claim to exact-SHA CI

Claims, reports and reviews bind the current worktree `HEAD`. If a missing local dependency requires hosted CI, submit a `blocked` report with the skipped gate and exact blocker.
Save the evidence and `outcome_id` from exact `task-status` before release removes the report. Never accept a blocked report.
Before committing, the assigned reviewer verifies the report and prepares [private measurements](agent-model-routing.md#record-outcomes) with `"cause":"dependency"` and the verified `receipt_sha256`.

```bash
python3 -B tools/platform_orchestrator_tasks.py review --task-id "$task_id" --reviewer "$reviewer" \
  --reviewer-secret-file "$secret_dir/reviewer-token" --decision reassign --source-sha "$(git rev-parse HEAD)" \
  --feedback 'Verified the missing local dependency. Await exact-SHA hosted evidence.' --measurements < "$measurements"
```

Verify reassignment, then release the exact claim and both credentials as above. Unreviewed release blocks automatic retry. Escalate unknown causes or exhausted retries to the owner.
After committing, verify checkout and base and wait for the required hosted gate to pass on that exact SHA. Follow the [repair procedure](agent-model-routing.md#recover-and-adapt)
with the saved ID as `previous_outcome_id` and the verified hosted receipt digest as `repair_sha256`. Refresh the same plan with that digest in `repairs` under the direction ID.
After readmission on the same pair, reclaim the same task, scope and reviewer at the new `HEAD` with fresh credentials. Submit the exact-SHA evidence for review and release after the terminal decision.

## Review branches and cleanup candidates

Keep concrete obsolete-code candidates in this section so a later task can
recheck them. Add a row only after a bounded review identifies a specific
symbol or file and a source-backed reason to investigate retirement. Record the
owner, the reported signal, possible dynamic or external consumers, the exact
recheck, and the condition required before removal. A missing static reference
is a lead, not proof that code is unused. At the next task touching that area,
repeat the consumer search and relevant contract checks; keep or block the row
if the owner, consumers or result remain unclear. Mark a row accepted only
after a reviewed change removes the exact item and verifies its consumers.
Delete a row only after acceptance or when the signal is disproved, recording
the reason in the same reviewed change. Do not use this ledger to authorize
deletion.

| Candidate (symbol or path) | Owner | Signal and source | Dynamic or external consumers to check | Recheck and removal condition | Status |
| --- | --- | --- | --- | --- | --- |
| None currently recorded | — | — | — | Add only from a concrete reviewed finding | — |

Branch assessment is read-only. It checks local refs, tracked and untracked
changes in linked worktrees, and active claims in this worktree's shared task
registry. The helper does not query GitHub or mutate refs, worktrees, or claims.
Use the list mode for a bounded branch inventory; it fetches GitHub data through
the authenticated `gh` CLI, requires the local `origin/<base>` to match the
live base SHA, and feeds candidates to the existing assessor. It does not
fetch Git refs, delete branches, mutate claims or take the owner decision.
Run it from `platform/` in the checkout being assessed:

```bash
python3 tools/platform_orchestrator_branches.py --inventory --repo . \
  --base dev --limit 30 --max-pages 3
```

The output is `complete`, `partial` or `blocked`. The command makes bounded,
paginated reads of closed PRs, all open PR dependency pages and the branches
list; it does not issue one API request per branch. With `--max-pages 3`, the
configured bound is at most 11 GitHub requests. `--limit` caps displayed
confirmed candidates, not the page scan; `omitted_count` is the exact number of
additional confirmed candidates. The output reports whether each page stream
was complete, and separates unresolved `blocked_count` from known, excluded
`excluded_count`. Partial or blocked inventory cannot support cleanup; resolve
the missing state or report the exact blocker. Only assessor results requiring
owner decision become candidates. Review a specific candidate with the
single-branch mode below when needed; it remains an explicit audit and does not
require repeating the full manual GitHub snapshot collection for every branch.
For focused fixture checks, use minimal `git init`
repositories and temporary files; do not clone the full project or carry
`.env*` files into them.

The single-branch audit accepts a structured, operator-supplied snapshot; its
`source` field is a format label, not authentication. Capture the exact PR,
current base ref and dependent open-PR pages for that explicit audit. This
example keeps the response in process memory and pipes the snapshot to the
helper, so no token or evidence file is stored:

```bash
set -euo pipefail
repo=StrayForest/old_sparky
branch=feature/example
pr_number=123
python3 - "$repo" "$branch" "$pr_number" <<'PY'
from datetime import datetime, timezone
import json
import re
import subprocess
import sys

repo, branch, pr_number = sys.argv[1:]

def gh_api(*args: str) -> str:
    result = subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True
    )
    return result.stdout

def parse_paginated_json(raw: str) -> list[object]:
    if len(raw.encode("utf-8")) > 32 * 1024 * 1024:
        raise SystemExit("GitHub open-PR snapshot exceeds the 32 MiB limit")
    decoder = json.JSONDecoder()
    values: list[object] = []
    offset = 0
    while True:
        while offset < len(raw) and raw[offset].isspace():
            offset += 1
        if offset == len(raw):
            return values
        value, offset = decoder.raw_decode(raw, offset)
        if isinstance(value, list):
            values.extend(value)
        elif isinstance(value, dict):
            values.append(value)
        else:
            raise SystemExit("GitHub pagination returned an unsupported JSON page")

pr = json.loads(gh_api(f"repos/{repo}/pulls/{pr_number}"))
base_ref = pr["base"]["ref"]
if (
    not isinstance(base_ref, str)
    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", base_ref)
    or ".." in base_ref
):
    raise SystemExit("GitHub returned an unsafe base ref")
subprocess.run(["git", "check-ref-format", "--branch", base_ref], check=True)
subprocess.run(
    [
        "git", "fetch", "origin",
        f"refs/heads/{base_ref}:refs/remotes/origin/{base_ref}",
    ],
    check=True,
)
current_base = json.loads(
    gh_api(f"repos/{repo}/git/ref/heads/{base_ref}")
)["object"]
if current_base.get("type") != "commit":
    raise SystemExit("GitHub base ref does not resolve directly to a commit")

pages = parse_paginated_json(
    gh_api("--paginate", f"repos/{repo}/pulls?state=open&per_page=100")
)
dependents = [
    {
        "number": item["number"],
        "url": item["html_url"],
        "base_repository": item["base"]["repo"]["full_name"],
        "base_ref": item["base"]["ref"],
        "base_sha": item["base"]["sha"],
        "head_repository": (item["head"]["repo"] or {}).get("full_name", ""),
        "head_ref": item["head"]["ref"],
        "head_sha": item["head"]["sha"],
    }
    for item in pages
    if item["base"]["repo"]["full_name"] == repo
    and item["base"]["ref"] == branch
    and item["number"] != pr["number"]
]
evidence = {
    "schema": 2,
    "source": "gh-api-read-only-snapshot",
    "repository": repo,
    "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    "current_base_ref": {
        "repository": repo,
        "ref": base_ref,
        "sha": current_base["sha"],
    },
    "pull_request": {
        "number": pr["number"],
        "url": pr["html_url"],
        "state": pr["state"],
        "merged_at": pr["merged_at"],
        "merge_commit_sha": pr["merge_commit_sha"],
        "base_repository": pr["base"]["repo"]["full_name"],
        "base_ref": base_ref,
        "base_sha": pr["base"]["sha"],
        "head_repository": (pr["head"]["repo"] or {}).get("full_name", ""),
        "head_ref": pr["head"]["ref"],
        "head_sha": pr["head"]["sha"],
        "updated_at": pr["updated_at"],
    },
    "dependent_open_pull_requests": dependents,
    "dependencies_complete": True,
}
result = subprocess.run(
    [
        "python3", "tools/platform_orchestrator_branches.py",
        "--repo", ".", "--branch", branch, "--base", f"origin/{base_ref}",
        "--evidence", "/dev/stdin",
    ],
    input=json.dumps(evidence, separators=(",", ":")),
    check=False,
    text=True,
)
raise SystemExit(result.returncode)
PY
```

If any GitHub request or pagination fails, stop and do not claim a complete
snapshot. `dependencies_complete` is the operator's assertion that every open
PR page was read. The helper validates schema, freshness, repository, branch,
base and exact SHAs; it cannot prove the snapshot came from GitHub. The helper
does not fetch or access the network. Keep the two GitHub base identities
separate: `.pull_request.base.sha` is the historical base recorded for that PR,
while `.current_base_ref.sha` is the current target branch ref fetched from the
GitHub refs API. The historical base must be an ancestor of the merge commit
and of the current target. The current ref must bind to the exact repo and
`base_ref`, and its SHA must equal the exact fetched
`refs/remotes/origin/<branch>` commit. A later dev advance is valid when the
historical base and merge commit remain in that fetched target history. If the
GitHub ref changes between capture and fetch, or any ancestry/ref binding fails,
stop and recapture/review. The helper rejects missing refs and revision
expressions.
Output includes those bindings, linked-worktree and active-claim status,
classification, disposition, reason and an empty action list. Stale, mismatched,
or incomplete evidence cannot support an integration outcome. Even a matching
integrated branch yields `owner_decision_required`; no branch is deleted.

At task start and close, inventory only the exact current and previous task IDs
named in the handoff, using `task-status --task-id ID` for each ID. Do not query
a global task list or infer IDs from registry contents. Record each exact
object as accepted (the owned work is verified complete), retained (kept with a
reason), proposed (awaiting owner decision), or blocked (state cannot be
established safely). Unknown ownership, branch, worktree, activity, or evidence
is blocked. Remove only task-owned scratch via
`platform_task_scratch.py` or close the exact owned worktree using its documented
closeout procedure; preserve proposed/blocked objects for owner review. Never
perform bulk cleanup or alter GitHub state through this audit.

Run the bounded inventory with IDs copied from the current and previous task
handoffs. If the previous task ID is unavailable, record that inventory as
blocked; do not discover it by listing the registry:

```bash
# Set both values from the current and previous handoffs before running.
current_task_id='exact-current-handoff-id'
previous_task_id='exact-previous-handoff-id'
for task_id in "$current_task_id" "$previous_task_id"; do
  python3 tools/platform_orchestrator_tasks.py task-status --task-id "$task_id"
done
```

`task-status` is read-only and returns only the named task's status, owner and
role, reviewer, branch/worktree/HEAD, claimed paths/contracts, plan/direction
IDs, and report count with latest report/scope SHAs. It does not expose tokens,
report bodies, or another task's paths. Apply the four inventory categories to
those exact outputs and stop on a blocked or ambiguous record.

## Start and retire task branches

Use the supplied primary checkout with a new branch from the agreed
`origin/dev` base by default. Before adding a linked worktree, run ordinary
context, resolve every registration by task handoff and owner, and bind the
exact path, branch and owner. Use `git show` or task scratch for diagnostics
that need no Git metadata; create a linked copy only for concrete isolation.
Follow the [agent work protocol](agent-token-efficiency.md#orchestrator-and-delegation)
for exact branch-preserving closeout, strict-vs-parallel checks and crash
recovery. Never force-remove a copy or remove another owner’s worktree.

Check the current repository setting when planning a merge or a branch-policy
change; do not treat a checked-in value as current. A repository owner can
inspect it read-only with:

```bash
gh api repos/StrayForest/old_sparky --jq '{default_branch, delete_branch_on_merge}'
```

Changing `delete_branch_on_merge` affects the whole repository and requires a
separate owner decision. If it is enabled, preview and apply the exact task
worktree closeout from the verified primary checkout before merging, while the
source branch still exists. The closeout preserves the local branch and
refuses a missing or mismatched live remote ref; see the
[worktree closeout procedure](agent-token-efficiency.md#orchestrator-and-delegation).

Retire an individual topic branch only after its owner decides to retire it.
Use the read-only inventory above when the remote source ref remains; if GitHub
already removed it after merge, use the exact merged PR head from the reviewed
PR evidence. Verify no open dependent PR, no protected or `dev` ref, no linked
worktree, and no active task claim. A merged, matching single-purpose branch
may then be removed from the local repository only when its exact PR head is an
ancestor of fresh `origin/dev`. With `topic` and `recorded_pr_head_sha` set from
the verified owner/PR evidence, refresh `origin/dev`, confirm the primary
checkout is at that exact `dev` SHA, check the exact local head, ancestry and
worktrees, and confirm the exact task IDs show no active claim before local
deletion:

```bash
git fetch origin dev
test "$(git rev-parse HEAD)" = "$(git rev-parse refs/remotes/origin/dev)"
local_head=$(git rev-parse --verify "refs/heads/$topic^{commit}")
test "$local_head" = "$recorded_pr_head_sha"
git merge-base --is-ancestor "$local_head" refs/remotes/origin/dev
git worktree list --porcelain
git branch -d "$topic"
```

A moved head, squash-only or uncertain merge, failed ancestry check, or unknown
worktree/claim stays for owner review. The delete command removes only the
local branch; remote branch deletion is a separate owner decision. Closing a
PR without merging it never establishes that its branch is disposable; require
a separate explicit owner decision and the same dependency/ownership checks.
Never bulk-delete branches by age, name, or a stale snapshot.

## Adapt policy and reduce repeated work

At task start, check whether source facts, repo files, expected route or
available slots changed. Reuse a matching executor with relevant context for related
work, avoid repeated reads and successful gates, and run independent work in
parallel only where path ownership cannot overlap. Do not choose models, depth,
parallelism, budgets or checks from worker suggestions or arbitrary task text.
Apply [model routing](agent-model-routing.md) within current capacity and gates.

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
