# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-11-30

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production runs application source
  `0745f3932d5a15b23e54e22756b7c7ab74d80b5e` in release
  `gha-46322127422-1-0745f3932d5a`. Exact-SHA Security run `46321161956`,
  source-bound restore-verified backup `46321957498`, AUTO run
  `46321901977` and deployment/baseline-reconcile child `46322127422` passed.
  The previous application source was
  `4badd9f20cce103a56cacc6cb80e64d678a812b2` in release
  `gha-46312698104-1-4badd9f20cce`. The separately installed shared
  host-tools generation is `72fe25d48bb306daf8d7f3edca631d0bb1a336ea`; the
  host-tools pin and app release are separate identities. This
  baseline-reconcile run did not emit the runner-side phase/availability
  artifact, so its phase durations and public availability interval are
  unavailable. Do not interpret that as zero downtime. The telemetry mode
  coverage is being corrected before the next measured release. See the
  [host-tools provisioning ADR](adr/production-host-tools-provisioning.md) and
  [deployment runbook](deployment-runbook.md) for their source-bound procedures.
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
  `0745f3932d5a15b23e54e22756b7c7ab74d80b5e` passed: standalone Public QA
  `46323522370`, UserQA `46324303772`, and live launch sanity passed. Exact
  UserQA fixture cleanup completed, and the post-UserQA credential-file
  cleanup removed only the two documented root files. Read-only storage
  diagnostics `46324659879` confirmed the active source, all nine health
  checks, a restore-verified backup and an `ok` installed-unit retention
  preview with zero eligible release candidates. The generic inventory's six
  release records were retained, not deletion candidates; no retention apply
  was needed. See the [CSP/live-QA runbook](csp-live-qa-runbook.md) and
  [post-UserQA cleanup procedure](liveqa-post-userqa-cleanup.md).
- The pre-apply storage diagnostic `46273039188` was bound to active source
  `0f4033caf489a9c5a4c696092bc896c6b7e8aa70` and previous source
  `63eca86b8a723942470240414ff3b4edb8c0793f`; health was `ok` across all nine
  checks and the release lock was clear. Retention apply `46273803803` passed
  with active/previous unchanged and `protected_plus_latest_verified`; it
  removed two old release candidates and no QA runtime, source or transient
  candidates. A new backup passed checksum, Alembic and restore verification
  across 39 tables. Free space after apply is 14,431,109,120 bytes (63.9%
  used). Post-apply diagnostic `46274030944` passed all nine health checks;
  the release lock is clear with zero holders. The new backup is 0.021 hours
  old. Installed-unit retention preview is `status=ok`, `mode=dry-run`, with
  zero candidates in each deletion category. The maintenance timer is active,
  waiting and enabled. See the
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
