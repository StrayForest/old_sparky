# Agent token-efficient work protocol

- Status: Active working reference
- Owner: Platform maintainers
- Last reviewed: 2026-10-25

Use this protocol to reduce repeated context and tool output while preserving
required evidence, review, safety checks and release gates.

## Orchestrator and delegation

- Use one canonical checkout at `/root/old_sparky` and the latest approved
  `dev` baseline as the task source. Do not revive superseded non-main task
  branches or preserve abandoned task changes unless the user explicitly asks
  to retain them. Never make a second checkout or archive copy as a safety
  backup.
- Use one code executor by default. Add a second agent only for a concrete,
  independent read-only review or task that cannot safely be serialized; do
  not use parallel workers merely to increase throughput. The primary
  coordinates only: it assigns repository inspection, edits, checks and
  operational work to a `gpt-6-luna` executor, states the owned scope and
  reports results. It does not inspect or edit implementation files or run
  repository checks. Keep implementation ownership explicit and avoid
  overlapping edits.
- A linked worktree is temporary and requires a concrete isolation need. Its
  owner records exact path, branch, purpose and the task-close cleanup action
  before creation and locks it with
  `git worktree lock <path> --reason <task-id>` while task-owned work is active.
  Do not create a worktree for routine review, context
  separation or as a backup. At close, integrate the intended result into the
  canonical branch, verify the exact worktree is inactive, unlock it with
  `git worktree unlock <path>` and remove that exact path with
  `git worktree remove <path>`. Do not use `--force`, broad globs or
  `git worktree prune`. Preserve unrelated user files and untracked
  inputs; do not generalize permission to discard one task's superseded work
  into permission to remove other unowned work.
- For closed P/C candidate worktrees under `/tmp`, use the exact linked
  worktree closeout above after the branch commit is integrated into the
  locally available `refs/remotes/origin/dev`. If that ref is absent or the
  ancestry check fails, keep the worktree and report it for owner review.
  `/tmp/oldsparky-p-candidate-c29` is a protected host-tools provisioning
  source and must never be removed through task cleanup. The daily operator
  retention timer also handles only registered, unlocked, inactive,
  integrated candidates containing the runbook's exact generated outputs;
  unknown ignored files remain for owner review.
  For manual closeout, first confirm the exact branch/path is registered,
  inactive and clean under the runbook's generated-path rules, then require
  `git -C /root/old_sparky merge-base --is-ancestor refs/heads/<exact-branch> refs/remotes/origin/dev`.
  If the exact worktree is locked, unlock it with
  `git -C /root/old_sparky worktree unlock <exact-path>`, then remove only
  that path with
  `git -C /root/old_sparky worktree remove <exact-path>`; confirm the branch
  remains with
  `git -C /root/old_sparky show-ref --verify refs/heads/<exact-branch>`.
- Set reasoning effort to `low` for bounded research or mechanical work,
  `medium` for related multi-file changes or behavioral reasoning, and `high`
  for security, data integrity, release/recovery or broad cross-module work.
  Use a higher effort only when the risk or dependencies need it.
- Give each agent one clear owner scope and only the task-relevant context.
  Parallelize independent work within available capacity. Prefer assigning
  related follow-up work to an existing idle Luna agent with useful context.
- When an agent fails or is interrupted, resume the same objective with a Luna
  agent from the latest checkpoint. Pass the error, current worktree/branch,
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

- For new task-local build, browser, test and temporary-copy work, run the
  command from the repository root through the scoped scratch owner:

  ```bash
  python3 platform/tools/platform_task_scratch.py -- <command> [arguments...]
  ```

  It creates one private `/tmp/oldsparky-task-*` directory, exports it as
  `TASK_OUTPUT_DIR` and `TMPDIR` (also `TMP`, `TEMP`), waits for the child
  process group, and closes that exact directory on normal exit, command
  failure, or handled interrupt/termination. Configure build and test outputs
  explicitly under `$TASK_OUTPUT_DIR`; keep retained reports, credentials and
  private evidence at their existing owner paths outside it. Existing shared
  XDG/npm/pip caches and Playwright browser installs remain in use by default.
  Add `--isolate-caches` to put XDG, npm, pip and Python bytecode caches in the
  task directory. Add `--isolate-playwright-browsers` only when a disposable
  browser install is intended; that option may download browser binaries.
  `TMPDIR` does not redirect build tools' normal project output directories;
  configure those under `$TASK_OUTPUT_DIR` or run them from a disposable
  source copy there.
  Run commands that deliberately hand fixtures or work to another UID through
  their native documented runner outside the private 0700 scratch root; that
  root cannot be traversed by the delegated UID. Use the scratch helper for
  temporary project-local output owned by the invoking task, not when the
  harness requires cross-UID access.
  Examples:

  ```bash
  python3 platform/tools/platform_task_scratch.py -- sh -c 'pytest --basetemp "$TASK_OUTPUT_DIR/test-results"'
  python3 platform/tools/platform_task_scratch.py -- sh -c 'cmake -S . -B "$TASK_OUTPUT_DIR/build" && cmake --build "$TASK_OUTPUT_DIR/build"'
  python3 platform/tools/platform_task_scratch.py -- sh -c 'mkdir "$TASK_OUTPUT_DIR/source" && git archive HEAD | tar --exclude=".env*" --exclude="*/.env*" -x -C "$TASK_OUTPUT_DIR/source"'
  ```

  The helper removes symlink leaves without following them. It refuses a
  replaced root, mount, shared hard link, special file, `.env*` path, any Git
  metadata (including clean clones), same-owner active process reference, or
  changed closed inventory. An unprivileged process check uses the scratch
  owner's real, effective, saved and filesystem UIDs; the private 0700 root
  prevents unrelated UIDs from traversing it. An invocation as root scans all
  UID identities and refuses incomplete process references. An unprivileged
  helper does not inspect foreign-UID process references. Do not pass the root
  to another UID. If a privileged or cross-UID process may retain a passed cwd
  or file descriptor, keep the root and use its native privileged lifecycle to
  prove the consumer stopped before owner closeout. Git clones may contain
  ignored user files, stashes or unique refs
  even when their status is clean; inspect and remove those only
  through an exact owner procedure. A refused root remains for its owner to
  inspect. SIGKILL, host failure and power loss cannot run finalization; do not
  broaden cleanup to compensate. A linked worktree remains governed by the
  exact lock, integrate, unlock and remove lifecycle above.
- For legacy agent scratch created before this helper, clean only a root or
  subtree already bound by the owner's existing private inventory. The closed
  inventory must identify every descendant's device, inode, owner, mode, link
  count, size and modification time, record evidence digests, and mark retained
  evidence. Check for active consumers, verify no dirty clone or linked
  worktree, then quarantine and recheck that exact root before removal. If the
  inventory is absent or stale, the root mixes unknown files with evidence, or
  any consumer remains, leave it and report the owner gap. Apply the same rule
  to old clones: verify local refs, stashes, `.env*` files, ignored files and
  active consumers, and remove only the exact disposable clone root. Names,
  age, cache type and directory prefixes do not establish ownership. This is
  a manual owner closeout, not a timer or a broad collector.
- Each task owner tracks the exact generated files, directories, processes and
  ports it creates. Keep output in a named task-owned location; do not scatter
  outputs through the checkout, `/tmp` or Codex private state.
- After the task and its required review/gates finish, confirm owned processes
  have exited and no active task still uses the output. Use the owner-approved
  cleanup procedure for the exact generated paths, then verify those paths are
  absent. Do not use broad recursive deletion or clean another task's outputs.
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
- For task-local scratch under `/tmp` or a checkout `.tmp` path, use only the
  exact paths in that task's existing private inventory; names or prefixes do
  not establish ownership. The inventory must bind each removable root or
  subtree to device/inode, owner, mode and a closed descendant inventory with
  each entry's identity, owner, mode, link count and size/mtime; record
  evidence digests and mark retained evidence.
  Never create a per-run path diary to authorize deletion; if the task has no adequate inventory,
  leave the scratch and report the gap.
- Clean only after the owning executor, review and required gates finish. Check
  `/proc` cwd, executable and open descriptors for consumers beneath each
  exact path; never kill a consumer to make cleanup pass. Recheck the closed
  inventory and root identity immediately before cleanup, refusing owner,
  mode, inode, mount, symlink, hardlink, size/mtime or evidence-digest drift.
- Move one exact disposable root/subtree to a unique sibling quarantine with
  an atomic collision-safe no-replace rename on the same filesystem. Before
  removal, recheck the root and the full closed descendant inventory there,
  including identities, modes, links, size/mtime and evidence digests. On any
  mismatch, restore only when the original path is vacant; otherwise leave
  both paths and stop.
  Never glob, sweep by prefix, cross filesystems or remove a mixed scratch root
  that contains retained evidence. Preserve forensic evidence at its existing
  private owner path with its recorded digest; verify cleaned paths are absent.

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
  send a focused follow-up to the same Luna agent when available. If a new
  agent is needed, pass only a compact task packet and evidence links. Use a
  short backoff before retrying; never run a rapid retry loop. Retry the
  requested model when it recovers; do not switch this task to another model
  or provider unless the user changes that constraint.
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
- Track token use only when session `token_count` usage metadata is available;
  inspect that metadata alone. Otherwise report operational proxies such as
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
