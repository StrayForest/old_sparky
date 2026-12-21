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

For durable local task claims, use the task CLI from `platform/`. Plan from
real available sessions and their configured roles; do not invent agent IDs.
The example assumes one currently available `executor` session named
`executor-1`; replace it with the exact real ID and role before planning.

```bash
owner=executor-1
plan_id="agent-orchestration-$(date -u +%Y%m%dT%H%M%SZ)"
python3 tools/platform_orchestrator_tasks.py plan --input - <<JSON
{"task_id":"$plan_id","complexity":"simple","available_slots":1,"available_agents":[{"id":"$owner","role":"executor"}],"nested_delegation":false,"directions":[{"id":"primary","depends_on":[],"role":"executor","required_effort":"low"}]}
JSON
```

The persisted plan output includes `plan_id`, admitted directions with exact
owner/role/effort, queued directions and expiry. Claim only an admitted
direction, using the exact values from that output and two different private
secret files outside every linked worktree. Keep this shell open through
release so the exact private directory can be removed afterward:

```bash
umask 077
secret_dir="$(mktemp -d /tmp/oldsparky-task-secrets.XXXXXX)"
direction_id=primary
task_id="$plan_id:$direction_id"
role=executor
effort=low
python3 tools/platform_orchestrator_tasks.py claim \
  --task-id "$task_id" --plan-id "$plan_id" --direction-id "$direction_id" \
  --owner "$owner" --role "$role" --effort "$effort" --reviewer orchestrator \
  --paths platform/docs/agent-orchestration.md --contracts agent-orchestration \
  --secret-file "$secret_dir/owner-token" \
  --reviewer-secret-file "$secret_dir/reviewer-token"
```

The shared registry is `<git-common-dir>/codex-agent-tasks/registry.json`,
protected by a mode-0600 lock sidecar. It coordinates only this common Git
directory, not another clone, host or chat session. Claim verifies the plan
assignment, role effort ceiling, repository, branch and HEAD. It writes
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
python3 tools/platform_docs_check.py
python3 tools/platform_orchestrator_tasks.py report --task-id "$task_id" \
  --owner "$owner" --secret-file "$secret_dir/owner-token" --input - <<JSON
{"status":"completed","summary":"Assigned documentation update completed","source_sha":"$(git rev-parse HEAD)","evidence":[{"kind":"command","value":"python3 tools/platform_docs_check.py"}],"checks":[{"name":"documentation gate","status":"passed","command":"python3 tools/platform_docs_check.py"}],"risks":[],"blocker":null,"next":"review by orchestrator"}
JSON
```

Replace the example evidence with the actual command and result for the task;
CLI validates shape and source/scope binding, not whether a command really ran.
The assigned reviewer reads only this exact report, then reviews its current
source SHA:

```bash
python3 tools/platform_orchestrator_tasks.py show-report --task-id "$task_id" \
  --reviewer orchestrator --reviewer-secret-file "$secret_dir/reviewer-token"
python3 tools/platform_orchestrator_tasks.py review --task-id "$task_id" \
  --reviewer orchestrator --reviewer-secret-file "$secret_dir/reviewer-token" \
  --decision accept --source-sha "$(git rev-parse HEAD)" \
  --feedback 'Reviewed the exact report and its bound source scope.'
```

Acceptance requires a completed report with every check passed. `revise`
returns work to the same owner; the fourth revision stops the task. `reassign`
queues it for an exact new claim. Never record simulated work as a real report
or accept an unrun check.

For a real terminal task review, record a policy observation before releasing
the claim. Provide the reviewer credential and actual measured receipt; elapsed
time and cost flags are optional:

```bash
python3 tools/platform_orchestrator_tasks.py policy-observe --task-id "$task_id" \
  --reviewer orchestrator --reviewer-secret-file "$secret_dir/reviewer-token" \
  --receipt "$measurement_receipt"
```

`policy-decide` is an explicit manual planning hint: it requires three distinct
comparable task observations, a reason and a concrete rollback condition. It
does not change configuration or assign agents:

```bash
python3 tools/platform_orchestrator_tasks.py policy-decide \
  --value medium --reason "$decision_reason" \
  --observation-ids "$observation_1" "$observation_2" "$observation_3" \
  --rollback-value low --rollback-condition "$rollback_condition"
```

Use the emitted exact `policy-rollback` command when that condition is met.
`policy-status` reports bounded sanitized observations and decisions; receipt
text is not returned.

After acceptance or stop, release the claim and both private tokens:

```bash
python3 tools/platform_orchestrator_tasks.py release --task-id "$task_id" \
  --owner "$owner" --secret-file "$secret_dir/owner-token" \
  --reviewer orchestrator --reviewer-secret-file "$secret_dir/reviewer-token"
rmdir "$secret_dir"
```

Release removes a token file only if it still has the same inode and exact
token; otherwise it preserves the file and reports that fact. Accepted/stopped
metadata is removed on release. Unfinished released/queued records keep bounded
continuity metadata; raw reports and claims are removed. Registry limits are
64 task records, four reports per task, and 16 evidence/check/risk entries per
report. `task-status --task-id ID` reads only that exact task or plan, never a
global list. Plans expire after 30 days and are capped at 32 records; there is
no automatic stale-claim reaper. Corrupt or ambiguous state is fail-closed.
Use `forget --task-id ID --owner OWNER` only for an inactive released/queued
record, and never delete registry or lock files as a shortcut.

After confirming a record is inactive and released/queued, the exact owner may
remove its bounded continuity metadata:

```bash
python3 tools/platform_orchestrator_tasks.py forget \
  --task-id example --owner executor-1
```

## Review branches and cleanup candidates

Branch assessment is read-only. It checks local refs, tracked and untracked
changes in linked worktrees, and active claims in this worktree's shared task
registry. The helper does not query GitHub or mutate refs, worktrees, or claims.
Focused fixture checks use the existing minimal `git init` repositories and
temporary files; do not clone the full project or carry `.env*` files into them.
It accepts a structured, operator-supplied snapshot; the `source` field is a
format label, not authentication. Capture the PR, current base ref and every
open PR page before assessment. This example keeps all responses in process
memory and pipes the snapshot directly to the helper, so no token or evidence
file is stored. Run it from `platform/` in the checkout being assessed:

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
