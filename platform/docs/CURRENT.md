# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-11-29

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production runs application source
  `69836f68e9f260e0a786a04cbb534ff13c5af191` in automatic release
  `gha-46190522765-1-69836f68e9f2` (deployment `46190522765/1`). The verified
  previous application source is
  `446b032fdd000660c9c457c151be9518a86803be`. The separately installed
  shared host-tools generation is `b655b2969c70e8787805d98ebb61a8a3e6a7bd74`;
  it is a distinct identity from the application release.
- Release `69836f…` contains the patch parser, translation and renderer fixes.
  Screenshot review covered all six audited patch pages. The source-bound
  exact-six translation check `46192785264/1` passed with 639 segments checked,
  zero provider calls or failures, and six cache no-ops.
- Follow-up commit `e2921e435c3a96f3bba345829782c0d220dd06a0` changes only the
  Live User QA test contract. Its CI run `46194587174/1` passed, but deployment
  child `46196125827/1` failed before activation at candidate
  `liveqa_runtime/runtime_prepare` (exit status 1). The exact candidate failure
  cause was not retained. Commit `e2921e…` is not active; production remains on
  `69836f…` and is healthy. The normal deployment `mode=preflight` validates
  the active baseline, not candidate runtime preparation, so it does not clear
  this blocker. Do not claim deployment or post-fix User QA completion until a
  candidate-specific safe readiness path and a successful automatic release
  are available. See the [deployment runbook](deployment-runbook.md).
- The six-page audit and exact-six translation repair are complete. Current
  production content diagnostics are not: run `46193679538/1` failed in
  `public_content_sample` without an accepted diagnostic sample. A subsequent
  one-read-per-ID probe returned HTTP 200 for all four current home patches,
  but that probe does not satisfy the canonical repeated-read, cache and
  metadata diagnostic.
- The latest bounded maintenance apply `46197681709/1` passed: 11 old release
  directories were removed and six retained; the verified backup pair and
  current/previous release pointers were preserved. It deleted no live QA
  runtime cache or source release artifacts. Post-maintenance health
  `46197926547/1` passed all nine checks, with no release lock, the maintenance
  timer restored and enabled, and 13,947,637,760 bytes free (65.11% used).
- Production backup, deployment and source-binding rules remain owned by the
  [deployment runbook](deployment-runbook.md) and
  [backup and restore runbook](backup-restore-runbook.md).

## QA and cleanup gates

- Automatic Public QA for source `69836f…`, deployment parent
  `46191217238/1` and exact Public child `46191239873/1` passed: 56 passed,
  10 skipped, 66 total, and zero failed, flaky, timed-out or interrupted
  attempts. See the [CSP/live-QA runbook](csp-live-qa-runbook.md).
- UserQA child `46191881734/1` failed at the guest-score `toBeDisabled()`
  assertion after the result POST returned HTTP 200. This was the old test
  expectation for a completed match. The test-only correction is in `e2921e…`,
  but that commit did not activate, and no post-correction UserQA has passed.
  Cleanup after the failed UserQA was verified: all seven residual-artifact
  counts were zero. Overall UserQA is not passed.
- The canonical current-four content diagnostic remains an open gate. The
  one-read probe's four HTTP 200 results are informational only and do not
  replace the failed diagnostic run's repeated cache and metadata checks.
- Release readiness is not fully closed: candidate runtime preparation for
  `e2921e…` failed before activation and the exact cause is unknown. The current
  production release remains active and passed post-maintenance health checks.
  Keep the unresolved candidate-readiness and post-correction UserQA gates
  visible; do not report overall QA as green. See the
  [deployment runbook](deployment-runbook.md) and
  [CSP/live-QA runbook](csp-live-qa-runbook.md).
- The 11-cell production matrix is complete, but cell 9 failed its stress
  contract with unknown capacity attribution; no server capacity ceiling is
  certified. Cell 7's client/origin request join remains unresolved. A recent
  SSR composite recovered bounded profile attribution, but its workflow report
  remains incomplete and receives no capacity or SLO credit. Another SSR
  diagnostic has one unexplained ON response disconnect. These findings do not
  establish a production capacity limit or a root cause. Use the
  [performance matrix](../performance/README.md#current-11-profile-production-matrix)
  and [SSR diagnostic runbook](ssr-capacity-diagnostic-runbook.md) for scoped
  evidence and procedures; no matrix rerun is pending.

## Hard operational limits

- Preserve at least `max(5 GiB, ceil(10% of total disk))` free space. Include
  backup, restore-image, scratch and temporary allocations when admitting a
  production operation. See the [disk free-space policy](adr/disk-free-space-thresholds.md)
  and [operations runbook](operations-runbook.md).
- Keep local linked-worktree release builds in the shared canonical
  `platform/dist/releases` owner path; production CI keeps its per-run output
  override. Installer retention removes unreferenced runtime extras while
  preserving current, previous and recursive references. Daily maintenance
  owns browser-cache cleanup, not provider-payload pruning.
- GitHub Actions is the release authority. Deploy only through the successful
  exact-SHA Security and automatic production chain on `dev`; do not call
  release installers directly or dispatch the normal deployment manually.
  Rollback switches application releases and does not downgrade Alembic.
  See the [deployment runbook](deployment-runbook.md) and
  [release state machine](release-state-machine.md).
- Platform data uses `platformdb`, schema `platform`; do not touch the retired
  legacy bot or `sparkydb`. Preserve authorization, lock, restore and
  provenance checks. See [production architecture](production-architecture.md)
  and [product reference](product-reference.md).
- Operator inputs remain in
  `/root/old_sparky/.local/private/operator-inputs.md`; never put their values,
  private reports or live personal data in source, logs or artifacts.

## Owner references

- Current product and workflow contracts: [product reference](product-reference.md).
- Release, recovery and retained-load procedures: [deployment runbook](deployment-runbook.md),
  [service recovery](service-recovery-runbook.md), and
  [retained-load cleanup](retained-load-and-web-verification.md).
- Storage and backup policy: [operations](operations-runbook.md),
  [backup and restore](backup-restore-runbook.md), and
  [test-suite governance](test-suite-governance.md).
- Detailed performance, storage and historical measurements:
  [performance evidence](../performance/README.md) and the linked
  [archive](archive/).
- Historical release and storage-recovery decisions:
  [October 2026 checkpoints](archive/storage-release-checkpoints-2026-10.md).
- Prioritized engineering work: [platform roadmap](platform-roadmap.md).
