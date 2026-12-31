# Agent token-efficient work protocol

- Status: Active working reference
- Owner: Platform maintainers
- Last reviewed: 2026-12-21

Use this protocol to reduce repeated context and tool output while preserving
required evidence, review, safety checks and release gates.

## Orchestrator and delegation

At task start, the primary agent runs the project orchestrator's read-only
`check` and `preview`, reads only the routed owner documents, and keeps the
coordinator role. Use role files in `.codex/agents/` through a supported Codex
agent interface; repository routing and the local Git-common-dir registry do
not create or connect independent chat sessions. Record exact non-overlapping
claims, real reports and acceptance. The task registry persists across
worktrees that share the same Git common directory, not across clones or
machines. Before claiming work, compare the exact checkout against its agreed
base and inspect the instruction chain with the context command in the
[agent orchestration procedure](agent-orchestration.md). When a fresh session
is needed, confirm its reported instruction sources against that on-disk
chain. Its detailed commands and abort/restore behavior live in the
[agent orchestration procedure](agent-orchestration.md).

- Reuse the supplied primary checkout with a dedicated task branch by default;
  do not revive superseded branches or copy a checkout as a safety backup.
  Before adding a linked worktree, run the `context` inventory below and resolve
  every existing copy by its exact owner and task record. Do not silently add
  another copy over leftovers. Use `git show <sha>:<path>` for source inspection
  and `platform_task_scratch.py` for file-based diagnostics that need no Git
  metadata. Add a linked worktree only when isolation materially helps; use an
  archived source copy under task scratch when Git metadata is unnecessary, and
  make a separate clone only when independent repository metadata is required.
  Record each exact path and owner, then close only your copy when its local
  work is complete. For an independent private clone use the
  [exact clone procedure](#close-a-private-task-clone).
- The ordinary startup inventory is read-only and allows legitimate parallel
  work. From the selected primary checkout, use the agreed task base:

  ```bash
  python3 platform/tools/platform_orchestrator.py context --repo-root . \
    --base-ref origin/dev
  ```

  It reports registered, extra, detached, locked and prunable counts without
  printing paths of other worktrees. If extras exist, identify owners from the
  task handoffs and exact task IDs; do not remove another owner's registration.
  A broken or inaccessible inventory is an owner-resolution issue, not
  permission to create another copy.
- Use one code executor by default. Add a second agent only for a concrete,
  independent read-only review or task that cannot safely be serialized; do
  not use parallel workers merely to increase throughput. The primary
  coordinates only: it assigns repository inspection, edits, checks and
  operational work to the selected executor, states the owned scope and
  reports results. It does not inspect or edit implementation files or run
  repository checks. Keep implementation ownership explicit and avoid
  overlapping edits.
- A linked worktree is a task-owned copy. Lock only your own active worktree
  with `git worktree lock <path> --reason <task-id>` so routine retention cannot
  remove it. Never lock or unlock another owner's worktree. At close, stop your
  work and consumers, then unlock only your own recorded lock. For a published
  branch, use the exact closeout command below; an open PR does not require
  retaining a local copy and closeout does not require a merge. It
  verifies the canonical GitHub `origin` branch still points to the expected
  `HEAD`, checks that the worktree is clean except for exact allowlisted
  generated paths, checks every descendant owner and active process, and
  removes only that unlocked path with native Git. It leaves the branch ref
  intact and does not require merge into `dev`.

  From the trusted primary checkout's `platform/`, outside the target, preview
  first. Run only the reviewed helper present in that checkout; never import or
  execute the target worktree's unmerged helper as root. If the helper is not
  yet available in the primary checkout, leave the path for trusted owner
  closeout after integration and report that blocker.

  ```bash
  python3 -m tools.platform_task_worktree_closeout --path <absolute-worktree-path> --branch <exact-branch> --head <exact-40-or-64-digit-sha>
  ```

  If the preview is current and the exact path is yours, repeat with `--apply`.
  The command accepts only the project GitHub origin and verifies generated
  output inventories again before native Git removes the worktree. It does not
  unlock worktrees, force removal, delete branches, or remove the primary
  checkout. Locked, dirty, unpublished, active or ambiguous worktrees stay in
  place for their owner. If GitHub's current `delete_branch_on_merge` setting
  is enabled for the PR, complete this closeout before merging while the exact
  source branch remains available. Preserve unique unpublished work and
  identify its owner and next action in the handoff.
  After closing your own copy, run `context --require-single-worktree` from the
  verified primary only when no parallel worktree or authorized C29 source is
  registered:

  ```bash
  python3 platform/tools/platform_orchestrator.py context --repo-root . \
    --base-ref origin/dev --require-single-worktree
  ```

  During parallel work or an authorized C29 operation, do not run strict mode.
  Record ordinary inventory before and after your exact closeout, use the
  closeout result and exact task handoff to confirm your registration is gone,
  and explain any other count change by its owner. Close your own published
  copy through the helper; if it is unpublished, active, locked or ambiguous,
  preserve it and report the owner blocker. At the next startup, repeat ordinary
  inventory and use strict mode when the primary is expected to be the only
  copy. A crash does not start a timer or authorize a sweep: leave the
  identity-uncertain copy for its owner and resolve it before creating another.
  `/tmp/oldsparky-p-candidate-c29` remains excluded from automatic retention;
  its short-lived, operator-owned creation and native removal are defined by
  the [host-tools provisioning ADR](adr/production-host-tools-provisioning.md).
  The daily operator retention timer remains a separate backstop for eligible
  inactive worktrees; it is not task closeout and cannot remove C29.
- Follow [model and effort selection](agent-model-routing.md) for each lead,
  executor and reviewer. Reuse an idle session only if its role, effective
  settings, checkout, instructions and relevant context still match.
- Give each agent one clear owner scope and only the task-relevant context.
  Parallelize independent work within available capacity.
- When an agent fails or is interrupted, diagnose the cause and resume the
  objective from the latest checkpoint. Pass the error, current worktree/branch,
  owned paths and concise `git diff` summary. The retry checks the current diff,
  preserves valid work and completes only the remaining work; do not repeat
  completed actions or successful gates without a new change or failure signal.
  Do not loop on an unchanged external blocker.
- Keep checks narrow but complete: remove redundant exploration/output, never
  required gates or evidence. The delegated owner runs checks and returns their
  exact command, status, and report location.
- The primary agent gives short, meaningful progress updates when a decision,
  blocker or milestone changes. Do not repeat unchanged status or repeatedly
  poll agents for reports; use the worker's checkpoint and request an update
  when a dependency or handoff needs it. Keep the final handoff concise.
- Token efficiency never justifies dropping security checks, required tests,
  independent review or release/production gates.

## Close a private task clone

Only the recorded owner may close a disposable `git clone --no-hardlinks`
of this project under a root-owned 0700 `/tmp/oldsparky-task-XXXXXXXX`.
Use this procedure after integration into `dev`. The clone and every linked
checkout must be separate direct children of that root. The helper leaves
the parent, all other siblings and the trusted primary untouched. The
ordinary scratch finalizer continues to reject all Git metadata.

1. Match the root, checkout paths, branches and full commit IDs to the
   task handoff. Finish reviews, release all claims and credentials, stop
   consumers and close all writers. Resolve each lock with its owner.
   The owner can run `git worktree unlock "$linked"` from the owning clone
   for their own recorded lock. Preserve all private evidence, credentials
   and reports in their existing owner locations. Never remove a lock or
   move an active registry to make a check pass.
2. From the trusted primary, refresh `origin/dev`. Use only the integrated
   helper from that checkout. Substitute the exact verified paths and
   bindings. Repeat `--linked` once per registered linked checkout and omit
   it when none exists.

   ```bash
   set -euo pipefail
   cd /root/old_sparky/platform
   git fetch --no-tags origin refs/heads/dev:refs/remotes/origin/dev
   task_root='/tmp/oldsparky-task-XXXXXXXX'
   clone="$task_root/work"
   linked="$task_root/registry"
   bindings=(--clone "$clone" '<clone-branch>' '<clone-40-digit-head>'
             --linked "$linked" '<linked-branch>' '<linked-40-digit-head>')
   ```

3. If the private coordination directory exists, retain it as an exact
   sibling after confirming every task in this clone is closed and the
   registry owner has authorized the move. Confirm both parents are real
   directories in this private root on the same filesystem. This step
   moves the inactive registry intact. Keep the retained path in the owner
   handoff. If identity or activity is unclear, stop before moving anything.

   ```bash
   registry="$clone/.git/codex-agent-tasks"
   retained="$task_root/retained-agent-tasks"
   test -d "$registry"
   test ! -L "$registry"
   test ! -e "$retained"
   test ! -L "$retained"
   mv -nT -- "$registry" "$retained"
   test ! -e "$registry"
   test -d "$retained"
   ```

4. Preview in the same trusted directory with no `GIT_*` overrides. The
   command requires root for full process checks. It prints each verified
   path, branch and full HEAD, the checkout count, the live `dev` SHA and a
   digest.

   ```bash
   /usr/bin/python3 -B -m tools.platform_task_clone_closeout "${bindings[@]}"
   ```

   Check every supplied binding and the printed count and SHA. Every
   local and remote ref and reflog commit must be in published `dev`
   history. Git may create `.git/worktrees/<id>/refs` for a registered
   worktree. The helper accepts that directory only when empty. Preserve
   any entries for owner review. All objects, including unreachable ones,
   must exist in the primary. If a missing object is a transient
   GitHub-generated PR merge,
   independently verify its full SHA and parents on GitHub first. Only for
   that verified remote object, fetch it into the primary without updating
   refs or `FETCH_HEAD`, then preview again.

   ```bash
   git fetch --no-write-fetch-head --no-tags --no-recurse-submodules origin '<verified-GitHub-merge-SHA>'
   ```

5. To remove the named checkouts, repeat the exact bindings with the
   reviewed digest. This discards the clone's private Git database and
   integrated local branch refs. It never deletes GitHub branches.

   ```bash
   /usr/bin/python3 -B -m tools.platform_task_clone_closeout "${bindings[@]}" \
     --apply --expected-digest '<64-lowercase-hex-preview-digest>'
   ```

   Require `closed` and confirm only the named checkouts and their
   `.cleanup` quarantine names are absent. Review retained siblings
   separately with their owners. Unknown files, extra registrations,
   custom hooks, active consumers, private metadata, locks, mounts,
   hardlinks and changed inventories block removal. Disposable dependency
   and build directories may contain symlink leaves. Their targets are
   never followed. On refusal or interruption preserve the original and
   `.cleanup` paths, including partial quarantines. Resolve ownership and
   restore any missing work from the verified primary before retrying with
   a fresh preview. Never sweep the parent or delete by prefix.

## Keep context small and current

### Reuse source worktrees and release artifacts

- Continue in the existing task worktree when one has been supplied and its
  owner is clear. Follow the single-checkout and temporary-worktree lifecycle
  above when selecting or closing it; do not create another repository copy
  just to build or inspect a release.
- The release builder defaults to the primary checkout's
  `platform/dist/releases`, including when invoked from a linked worktree.
  That is the source-artifact owner path shared with maintenance retention and
  the release-output flock; production CI's per-run output override stays
  isolated. Use `PLATFORM_RELEASE_OUTPUT_DIR` only for an
  intentionally isolated fixture or a separately owned build.
- Keep release archives and their checksum sidecars together under that owner
  path. Do not copy release bundles into worktree-local `dist/releases`,
  arbitrary `.git` directories or `/tmp` for convenience. Existing same-slug
  output remains immutable and the builder refuses collisions; artifact
  storage identity does not grant release/deployment authority.
- The existing maintenance retention owns old canonical source artifacts.
  Review its exact plan and preserve current/previous releases and all active
  work; do not add a second cleanup timer or broad temporary-file sweep.
- For production Python probes, use the approved wrapper or the exact approved
  interpreter with bytecode disabled (`-B` or `PYTHONDONTWRITEBYTECODE=1`).
  Never run a naked venv CLI against an immutable payload, and do not parallelize
  checks on one payload if any may write bytecode or caches.
- On a production-sharing checkout, an exact known own-site receipt or report
  may be inspected locally with a bounded read under its existing ownership and
  permissions. Check that evidence before proposing a new capture workflow;
  keep raw private output private. This read-only evidence path does not grant
  permission to mutate production: release, cleanup and deployment still use
  their documented workflows and locks.
- If a worktree-local test environment is missing, do not create another copy
  on a production-sharing filesystem. A focused hermetic test may use an
  existing approved environment only when its dependencies are already
  compatible; invoke its exact interpreter with bytecode disabled and do not
  install into or alter that environment. This supplements but never replaces
  required hash-locked CI gates; otherwise report `LOCAL GATE BLOCKED` and let
  CI run the required gate.

### Retained private operator inputs

- Before asking for `control_email` or another operator input the user has
  already provided, check the existing private
  `.local/private/operator-inputs.md` in the primary checkout. From a
  worktree, use `/root/old_sparky/.local/private/operator-inputs.md` or resolve
  the primary checkout through Git's common directory.
- If the requested value is present, use it without asking again. Read values
  without printing them; never copy them into Git, logs, artifacts or reports.
- In documents and handoffs, keep only the private-file pointer; never include
  the operator input value.

### Close task-owned generated artifacts

- For disposable task-local build, browser, test and source-copy output, run
  from the repository root through the scoped scratch owner:

  ```bash
  python3 platform/tools/platform_task_scratch.py -- <command> [arguments...]
  ```

  The helper creates one private `/tmp/oldsparky-task-*` directory, exports it
  as `TASK_OUTPUT_DIR` and `TMPDIR` (also `TMP`, `TEMP`), waits for the child
  process group, and verifies and removes that exact directory on normal exit,
  command failure or handled interrupt/termination. Configure build and test
  outputs explicitly under `$TASK_OUTPUT_DIR`; keep retained reports,
  credentials and private evidence at their existing owner paths outside it.
  Shared XDG/npm/pip caches and Playwright browsers remain shared by default.
  Add `--isolate-caches` for disposable XDG/npm/pip/Python bytecode caches and
  `--isolate-playwright-browsers` only when a disposable browser download is
  intended. `TMPDIR` does not redirect project output directories; configure
  those under `$TASK_OUTPUT_DIR` or run from a source copy there.
  Run commands that hand fixtures to another UID through their native runner
  outside the private 0700 root. Also use native owner workflows for privileged
  host/database operations and durable production QA/report output; these
  workflows have different identities and cleanup owners.
  Examples:

  ```bash
  python3 platform/tools/platform_task_scratch.py -- sh -c 'pytest --basetemp "$TASK_OUTPUT_DIR/test-results"'
  python3 platform/tools/platform_task_scratch.py -- sh -c 'cmake -S . -B "$TASK_OUTPUT_DIR/build" && cmake --build "$TASK_OUTPUT_DIR/build"'
  python3 platform/tools/platform_task_scratch.py -- sh -c 'mkdir "$TASK_OUTPUT_DIR/source" && git archive HEAD | tar --exclude=".env*" --exclude="*/.env*" -x -C "$TASK_OUTPUT_DIR/source"'
  ```

  The helper rejects Git metadata, `.env*`, cross-device/mounted paths,
  hardlinks, special files, active process references and changes to its closed
  inventory. Symlink leaves are unlinked without following their targets. A
  refusal prints the exact retained root; a successful child command then exits
  with cleanup status 125. If the child already failed, cleanup refusal is
  reported on stderr while its failure remains the exit status. SIGKILL, host
  failure and power loss can prevent finalization; report any known leftover
  root rather than deleting by prefix. Do not pass the private root to another
  UID.
- If a helper-created root remains after a crash or refusal, use its exact path
  and owner output. Confirm the child/consumer is stopped and inspect the
  contents before removing it. Do not create a second inventory or quarantine
  protocol for a root whose closed inventory was already managed by the helper.
  For an integrated independent clone use the
  [private clone procedure](#close-a-private-task-clone). Older scratch and
  other clones without helper ownership require owner review unless an
  existing private inventory binds the
  exact root, every descendant and retained evidence. Names, age, cache type
  and directory prefixes do not establish ownership. Shared-host legacy caches
  and worktrees use the separate [operator storage-retention procedure](operator-storage-retention-runbook.md).
  The only native WebKit exception is the exact stale-root policy in that
  procedure: it prunes its allowlisted regenerated payloads after identity,
  age and inactivity checks, while preserving the root, source and results.
- Each task owner closes its generated outputs and temporary copies after
  review and required gates finish. Confirm task-owned processes have exited
  and the helper completed cleanup (exit status 125 or a
  `task scratch cleanup refused` message identifies a retained root), then
  close any linked worktree with the exact branch-preserving procedure above.
  Do not remove another task's outputs or user data. If a task output must
  remain as evidence, move it to its existing durable owner path and record
  that path in the handoff before closing scratch.
- Preserve private reports, credentials, session/history databases, and other
  user-owned state. They are not disposable build artifacts. Do not create
  duplicate backups of caches or whole checkouts. Remove generated artifacts
  only through their documented owner lifecycle; if no safe owner procedure
  exists, leave the artifact and report its exact path and owner gap.
- In Codex state, never remove an active history database or its `-wal`/
  `-shm` companions. Free SQLite pages are reusable by the database and are
  not old history rows. Space reclamation must use an explicitly authorized,
  bounded SQLite maintenance procedure with lock-aware reads, short busy
  timeout, batch and WAL caps, a successful checkpoint, and a post-check; stop
  on contention or a failed bound. Never truncate a live WAL or run a full
  `VACUUM` as routine artifact cleanup.
- Keep one short active state in the task handoff: verified facts, source SHA,
  relevant run IDs, owners, blocker (if any) and the single next action. Link
  detailed evidence; do not paste the incident history into every handoff.
- Give each agent a compact task packet: objective, owned files/action, exact
  source SHA or current dirty-worktree status, constraints, evidence links,
  and expected report. Refer to prior context by file/section instead of
  repeating it.
- Before resuming work after capacity or interruption, inspect the current
  worktree/branch and active agent/run state. Continue from the latest proven
  checkpoint; do not replay deploy, backup, cleanup or another completed side
  effect. On a capacity error, save the checkpoint, verify live state, then
  send a focused follow-up to the matching agent when available. If a new
  agent is needed, pass only a compact task packet and evidence links. Use a
  short backoff before retrying; never run a rapid retry loop. Retry the
  requested model when the user explicitly requires that model. Otherwise
  refresh live capabilities and use only a reviewed, authorized fallback.
- Treat a failed default environment or workflow attempt as a checkpoint, not
  a reason to repeat a completed gate or create duplicate repositories or
  environments. Check for an existing permitted reuse route and continue from
  the failed stage.
- Assign one owner/poller to each CI run, production operation and live QA.
  Other agents can review saved evidence; they do not independently poll the
  same run or repeat the same production check.
- The orchestrator resumes from the latest proven state. Reopen hypotheses
  only when a new log, source diff, run result or live observation provides a
  signal.
- Before an expensive production-bound push, use the packaged-LiveQA import
  closure and test-catalog preflights in [test-suite governance](test-suite-governance.md)
  when those source families change. Run these cheap read-only checks even
  when a heavyweight local selector is `LOCAL GATE BLOCKED`; they supplement,
  never replace, the canonical selectors and exact-SHA CI. Classify the exact
  pending incremental range, then assess any non-deployable route against the
  authenticated active-production-baseline-to-target range in the
  [deployment runbook](deployment-runbook.md). The incremental route alone
  grants no deployment or no-op authority. Do not synthesize baseline proof
  locally or bypass the automatic reconciliation, backup, runtime-proof or
  artifact gates.

## Read and report narrowly

- Batch independent read-only lookups. Search with `rg`, then read only the
  relevant function, section or bounded line range. For long files, use
  headings and line numbers rather than loading the whole file.
- Separate committed-source claims from dirty-worktree claims: use
  `git show <exact-sha>:<path>` for CI/release attribution and `git diff` (or
  focused file reads) for uncommitted changes. Never attribute a dirty fix to
  a SHA that does not contain it.
- Bound command output to the needed lines/files and suppress routine noise;
  retain full test, CI, deploy and QA results in their evidence artifact.
- Keep reports to a few lines using **Fact / Evidence / Blocker / Next**.
  Label inference and unresolved cause as such; do not restate hypotheses
  without new evidence.

## Preserve quality and measure honestly

- For gates that import runtime dependencies, use the canonical hash-locked environment or let CI run them; do not rebuild a runtime one missing import at a time.
- Do not repeat an expensive local or CI gate without a new source, failed or
  inconclusive result, changed environment, or explicit required rerun. Do
  not omit required CI gates, independent review, rollback checks or production
  QA to save tokens.
- Before a heavy full suite, finish targeted tests and independent review for
  risky changes. A quiet wrapper's silence or a live process is not success:
  wait for its exit and inspect the retained failure log on nonzero status.
  After an interrupted build or browser run, verify owned processes and fixed
  ports are clear before starting another build.
- For a long gate that can outlive its interactive session, capture its actual
  exit code with one private detached supervisor around the unchanged canonical
  quiet-wrapper command. From the repository root, create a mode-0700 receipt
  directory and separate log/status files; have the supervisor write run ID,
  canonical command, UTC finish time and captured exit code to a mode-0600
  temporary status file, then atomically rename it. Poll that receipt, not the
  log or process list. If the session is lost without a receipt, mark the run
  incomplete, stop only its owned process group, and prove descendants, fixed
  ports and temporary artifacts are clear before one rerun.
  Example launcher:

  ```bash
  gate_id=web-hermetic
  run_id="${gate_id}-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  platform_dir="$(git rev-parse --show-toplevel)/platform"
  receipt_dir="$(mktemp -d /tmp/platform-gate.XXXXXX)"
  chmod 0700 "$receipt_dir"
  umask 077
  status_file="$receipt_dir/$run_id.status"
  log_file="$receipt_dir/$run_id.log"
  nohup setsid bash -c '
    platform_dir="$1"; gate_id="$2"; run_id="$3"; status_file="$4"; label="$5"
    set +e
    if cd "$platform_dir"; then
      ./tools/platform_run_quiet.sh "$label" -- ./.venv_platform/bin/python tools/platform_verify.py "$gate_id"
      rc=$?
    else
      rc=125
    fi
    finished_utc="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    umask 077
    printf "run_id=%s\ncommand=platform_run_quiet.sh -- .venv_platform/bin/python tools/platform_verify.py %s\nfinished_utc=%s\nexit_code=%s\n" \
      "$run_id" "$gate_id" "$finished_utc" "$rc" > "$status_file.tmp"
    mv "$status_file.tmp" "$status_file"
    exit "$rc"
  ' gate-supervisor "$platform_dir" "$gate_id" "$run_id" "$status_file" "$gate_id" \
    </dev/null >"$log_file" 2>&1 &
  supervisor_pid=$!
  printf 'supervisor_pid=%s\nreceipt_dir=%s\n' "$supervisor_pid" "$receipt_dir"
  ```
- For gates that import runtime dependencies, use the canonical locked
  environment or defer to CI. Do not rebuild the environment one missing
  import at a time.
- After renaming a helper or entrypoint, search all call sites with `rg` and
  cover the actual shell entry path in regression evidence.
- Split work by real ownership or risk (implementation, independent review,
  operations); use one agent for a simple bounded task. Do not impose an
  arbitrary task-size cap that hides a real blocker.
- Track token use only from [verified usage metadata](agent-model-routing.md#record-outcomes).
  Inspect that metadata alone. Otherwise report operational proxies such as
  repeated reads/tests/polls and handoff size. Compare before/after only when
  both were actually recorded; never invent savings percentages, token counts
  or cost. Do not claim a percentage reduction without comparable before/after
  usage measurements; until then, report process changes and counted proxies.

## Compact templates

**Task packet**

```text
Goal: <one outcome>
Scope/owner: <files or operation>
Source: <exact SHA, or dirty worktree>
Constraints/evidence: <short links or paths>
Return: <fact, evidence, blocker, next>
```

**Active state**

```text
State: <source SHA> | CI <run/attempt> | backup/deploy <IDs> | live <pointer/health>
Owners: <ops / core / QA>
Evidence: <paths; details live there>
Blocker: <observed fact or none>
Next: <one action — owner>
```

**Report**

```text
Fact: <what is established>
Evidence: <exact SHA/run/path and result>
Blocker: <specific observed condition, or none>
Next: <one action and owner>
```
