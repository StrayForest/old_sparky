# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-21

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- The active application release is source
  `07b25300a4a5b2bbb2bb1aa2ea6ab97158b41655`, deployed by run
  `50755181824/1` with accepted actual-deployment artifact `17419366381` and
  the normal success marker. Its previous release is
  `4bda2d61e23aa4a6f0a4ee267f62c39f6cb46d48`. The release's Alembic head is
  `20261220_0057`; exact baseline/candidate compatibility and deployment both
  passed. The installed shared host-tools pin is
  `b8d95133aa44eb9764ffe5cfd792ac25a47e5d9b`; host tools and application
  releases are separate identities. See the [host-tools provisioning ADR](adr/production-host-tools-provisioning.md),
  [release state machine](release-state-machine.md), and [deployment runbook](deployment-runbook.md).
- The P3 deployment admission gate remained closed for 140.764 seconds. The
  failed monitor result at 18:22:45 was not reused; a fresh success at 18:23:15
  preceded opening at 18:23:24. This confirms the controller's admission
  behavior; it is not QA evidence.
- The active release configures maintenance to keep the two newest releases,
  plus `current`, `previous`, the required static pins and the validated
  shared-venv origin. Those protections are additive; the deployment does not
  itself prove a retention sweep completed. See the [operations
  runbook](operations-runbook.md#retention-and-disk-safety).
- Installed-origin API acceptance for patch `1848664643342973` passed: the
  Russian patch detail returns 27 changes, with the leaderboard heading at
  index 21, its four descriptions at indexes 22–25, and the Beta Season 2
  announcement separately at index 26. This preserves the group through
  catalog-driven cached-detail reparsing and translation merge.
- The active source includes admin manual tournament fixtures from migration
  `20261115_0056_admin_tournament_test_fixtures.py` and reversible tournament
  participation bans plus audit actor provenance from migration
  `20261220_0057_tournament_participation_bans_and_audit_actor_kind.py`.
  Admins can create and resume a marked fixture, prepare synthetic participants,
  generate teams through the normal workflow and explicitly clean up only
  fixture-owned data. The session list refreshes on entry or when the admin
  selects “Обновить сессии”. See the [manual testing guide](admin-console-information-architecture.md#manual-testing)
  and [product contract](product-reference.md).
- Human Chrome and live Cloudflare challenge/scoring remain optional
  diagnostics; the CI Siteverify fixture does not establish production
  Cloudflare scoring.
- Historical timeout and uncredited-run detail is in the
  [closeout audit](archive/simplification-performance-audit-2026-11-13.md).
- Production backup, deployment and source-binding rules remain owned by the
  [deployment runbook](deployment-runbook.md) and
  [backup and restore runbook](backup-restore-runbook.md).

## QA and cleanup gates

- Automatic post-deploy QA for the active release completed successfully:
  sequencer `50757441855/1`, Public Live Launch Sanity `50757484570/1`, and
  authenticated UserQA `50758286074/1`. The sequencer validated both child
  receipts and successful UserQA cleanup for the exact active source. Public
  QA is unauthenticated and does not exercise auth or Turnstile. UserQA used
  synthetic player accounts and organizer/player browser contexts; it did not
  use an authenticated platform-admin account. See the [CSP/live QA runbook](csp-live-qa-runbook.md)
  and [post-UserQA cleanup procedure](liveqa-post-userqa-cleanup.md).
- The P3 timing CLI returned `run_timestamps_invalid` for AUTO
  `50519302296/2`: its `created_at` was one second later than `run_started_at`.
  A read-only exact-job fallback produced measurement-only durations from
  Security creation to deployment end at 49:14 and through the failed QA
  sequencer at 56:48. Both spans include the 23:04 interval from AUTO attempt
  1's last job to attempt 2's first job, which includes one-time operator
  provisioning and scheduling; neither was adjusted, and these are not
  normal-path benchmarks. Two earlier ordinary Security-to-deploy
  measurements were 30:32 and 30:35 on successful releases at earlier source
  SHAs. See [timing measurement guidance](test-suite-governance.md)
  for the invalid-timestamp fallback and its limits.
- After successful roster provisioning, the deployed release includes
  automatic exact cleanup for a confirmed terminal Public failure and
  preserves the fixed browser-output protocol.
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
- Failed-deploy host-state reconciliation:
  [read-only active-release verification](read-only-production-readiness.md#post-deployment-active-release-verification).
- Storage and backup policy: [operations](operations-runbook.md),
  [backup and restore](backup-restore-runbook.md), and
  [test-suite governance](test-suite-governance.md).
- Detailed performance, storage and historical measurements:
  [performance evidence](../performance/README.md) and the linked
  [archive](archive/).
- Historical release and storage-recovery decisions:
  [October 2026 checkpoints](archive/storage-release-checkpoints-2026-10.md).
- Prioritized engineering work: [platform roadmap](platform-roadmap.md).
