# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-11-30

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production runs application source
  `a5886cd6c23818f587bfcaafb2a52c206139b595` in release
  `gha-46328727166-1-a5886cd6c238`. Exact-SHA Security run `46327655593`,
  source-bound restore-verified backup `46328571381`, AUTO run
  `46328405775` and normal automatic deployment child `46328727166` passed.
  The previous application source is
  `0745f3932d5a15b23e54e22756b7c7ab74d80b5e` in release
  `gha-46322127422-1-0745f3932d5a`. The separately installed shared
  host-tools generation remains
  `72fe25d48bb306daf8d7f3edca631d0bb1a336ea`; the host-tools pin and app
  release are separate identities.
- The normal release measured push-to-child completion at 17:44–17:51,
  depending on the push command boundary; Security was 7:20, the Web DAG was
  6:47 and the deploy child was 7:07. The deploy-only build and host-capability
  jobs overlapped for 1:50. The source-bound phase report passed but was
  partial: `pointer_activation` has a start and no end, so its duration is
  unavailable. The public probe collected 13 samples per endpoint at a
  maximum 18.434-second gap and observed HTTP 502 responses on both the web
  and public API endpoints. It later observed successful responses again;
  these samples do not establish an exact continuous outage interval. Do not
  claim zero downtime. See the [host-tools provisioning ADR](adr/production-host-tools-provisioning.md)
  and [deployment runbook](deployment-runbook.md) for source-bound procedures.
- Installed-origin API acceptance for patch `1848664643342973` passed: the
  Russian patch detail returns 27 changes, with the leaderboard heading at
  index 21, its four descriptions at indexes 22–25, and the Beta Season 2
  announcement separately at index 26. This preserves the group through
  catalog-driven cached-detail reparsing and translation merge.
- The active source includes admin manual tournament fixtures and migration
  `20261115_0056_admin_tournament_test_fixtures.py`. Admins can create and
  resume a marked fixture, prepare synthetic participants, generate teams
  through the normal workflow and explicitly clean up only fixture-owned data.
  The session list refreshes on entry or when the admin selects
  “Обновить сессии”. See the [manual testing guide](admin-console-information-architecture.md#manual-testing)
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

- After successful roster provisioning, the deployed release includes
  automatic exact cleanup for a confirmed terminal Public failure and
  preserves the fixed browser-output protocol.
- Post-deploy QA for current source
  `a5886cd6c23818f587bfcaafb2a52c206139b595` passed: ordered QA parent
  `46329435822`, public child/live-launch sanity `46329459696`, and exact-source
  UserQA `46330227802`. Exact fixture cleanup completed. The post-UserQA
  credential-file cleanup removed only the two documented root files using
  the validated `browser_counts.marker_sha256` binding. Pre-apply storage
  diagnostics `46330611496` passed all nine health checks and showed four
  planned release removals. Bounded maintenance apply `46330950951` completed
  successfully, removed those four release candidates, retained both
  protected pointers, and verified the backup restore. Post-apply diagnostics
  `46331243829` passed all nine health checks; current and previous releases
  remain `a5886cd6c238` and `0745f3932d5a`. The exact installed-unit retention
  preview is `status=ok`, `mode=dry-run`, with zero remaining deletions; the
  live-QA cache preview also has zero candidates. See the [CSP/live-QA runbook](csp-live-qa-runbook.md),
  [post-UserQA cleanup procedure](liveqa-post-userqa-cleanup.md), and
  [operations runbook](operations-runbook.md#retention-and-disk-safety).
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
