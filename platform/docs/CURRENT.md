# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-15

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production serves source `1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c` in
  release `gha-49409072065-1-1b3b150bd0b6`. Exact-SHA Security
  `49398653773/1`, backup `49405373632`, AUTO `49401014228/2`, and preflight
  `49407023708` passed. The deploy child `49409072065/1` ended with
  `remote_failed_without_marker`, so GitHub recorded no successful deploy
  receipt. Independently verified host evidence shows this P opened and
  committed: the public gate opened at `2026-12-14 22:49:49 UTC` after close
  at `22:47:27 UTC`; all 14 host checks and 33 pre-open checks passed, `current`
  resolves to P, `previous` is e587, services are active, `GET /` returns 200,
  and no release transaction remains; the run's candidate diagnostic sidecars
  are absent. The workflow marker cause remains
  unresolved. Do not replay deployment, open/close the gate, or roll back this
  committed release. No production recovery is pending. Before a later release,
  the release owner should resolve the workflow marker discrepancy from any
  retained source-bound evidence; do not infer a cause from the live state.
- The separately installed shared host-tools generation is
  `968017b49ddbd8b7acef64ab3cb6a94fc18b2c98` (C968). P pins its exact
  43-member closure; the pin file SHA-256 is
  `65f0e6e0fa61afbfe5a31dd7e8df14e6e9bef360bf38af006e11a372cabaaeb1`. The
  host-tools generation and application release are separate identities. See
  the [host-tools provisioning ADR](adr/production-host-tools-provisioning.md),
  [release state machine](release-state-machine.md), and
  [deployment runbook](deployment-runbook.md).
- Installed release maintenance still keeps five newest releases, plus
  `current`, `previous`, its three required pins and the validated shared-venv
  origin. The reviewed source target reduces the newest-release count to two
  while preserving those additive protections; it is pending deployment and
  is not the installed production setting yet.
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

- For active P, CI passed all 10 target journeys, the E suite and compatibility
  checks. Host acceptance passed all 14 checks and the 33-check pre-open smoke;
  post-open host verification proves P serves with the public gate opened. The
  missing GitHub deploy receipt remains unresolved separately from this live
  host state.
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
