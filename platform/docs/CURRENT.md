# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-18

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production `current` is source
  `b79824db34b565c1a0ddb8de5f64fe1e7d11bc43`, release
  `gha-50232966983-1-b79824db34b5`. The successful actual-deployment receipt
  and exact bot status bind this source to run `50232966983/1` in
  `baseline-reconcile` mode. The last verified pre-deploy pointers were current
  P12 source `58834e2eb0c37330e61b5fdab78aac9f7a1d539e`, release
  `gha-49951423152-1-58834e2eb0c3`, and previous P9 source
  `7e816824bda2cbe713f047c9b6273a0f47d8a8c`, release
  `gha-49858464650-1-7e8168244bda`. P12 is the expected previous release after
  the successful install; its post-deploy pointer was not independently read.
  See the [deployment runbook](deployment-runbook.md).
- The b798 host-tools pin selects SHA
  `5bb288d96229b04415ebce99ecc2f91b137e5fb8`; its pin-file SHA-256 is
  `e7b84955f67e560889154a5c3f0c605a50800e64c8836447de88289909b3cc59`.
  The authenticated handoff binds manifest SHA-256
  `6693d9e3f203f104bb59bd858fb4143eb6f35c6f3e4a11d5a09ba74ef9186d8b` and
  capabilities SHA-256
  `aaa43e9d91ecc6a8d006396efeaa028e6a25422d4e12a4716efe069c70f6800b`; the
  host-capability preflight passed. Host-tools and application-release sources
  are separate identities. See the
  [host-tools provisioning ADR](adr/production-host-tools-provisioning.md),
  [release state machine](release-state-machine.md), and
  [deployment runbook](deployment-runbook.md).
- The checked-in release-retention target keeps the newest two releases in
  addition to `current`, `previous`, three required pins and the validated
  shared-venv origin. The successful b798 install used its candidate systemd
  unit source; no post-deploy unit readback or retention preview is recorded,
  so the effective installed count is not independently confirmed. See the
  [operations runbook](operations-runbook.md#retention-and-disk-safety).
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

- The b798 `baseline-reconcile` deployment succeeded, but its automatic
  `postdeploy-handoff` was skipped by mode and earns no Public QA credit. A
  separate read-only iPhone 13 WebKit smoke of `/profile/lisalexy` returned
  HTTP 200 and passed the profile layout and overflow assertions without page,
  console, CSP or network errors; this targeted smoke is not the full Public
  QA workflow.
  Public QA and UserQA remain open. Bundle freshness and the exact live QA
  roster have not been proven, so do not start fixture provisioning. Follow
  the [baseline-reconcile LiveQA handoff](liveqa-baseline-reconcile-handoff.md)
  after its exact-state preconditions are established.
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
