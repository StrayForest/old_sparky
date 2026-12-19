# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-19

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- The active release is source `1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8`,
  slug `gha-50467095394-1-1e61fea42e5d`. Deploy run `50467095394/1` failed
  during `Run production preflight or deployment`; it produced no accepted
  actual-deployment receipt or QA authorization. A same-transaction operator
  resume completed its required guards. The subsequent read-only active
  release proof confirms 1e61 is current, f39 is previous, no transaction is
  pending, and systemd and HTTP health checks pass. This host-state proof does
  not change the failed workflow conclusion or grant deployment/QA credit. See
  the [deployment runbook](deployment-runbook.md) and [read-only active-release
  verification](read-only-production-readiness.md#post-deployment-active-release-verification).
- Candidate source `6f0a0b40b5dc2482147ef4ef521dccef0e55ff87` passed Security
  `50498615174/1`, but AUTO `50499942981/1` failed at `Resolve host-tools pin
  for exact tested source` on the stale pin, before child dispatch. No
  production action or QA authorization followed; this is not a release-success
  signal. The next reviewed pin must bind the exact C5 host-tools source and
  closure.
- The separately installed shared host-tools generation is
  `5bb288d96229b04415ebce99ecc2f91b137e5fb8`. The host-tools generation and
  application release are separate identities. See the [host-tools
  provisioning ADR](adr/production-host-tools-provisioning.md), [release state
  machine](release-state-machine.md), and [deployment runbook](deployment-runbook.md).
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

- Source `1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8` has no accepted workflow
  deployment receipt and no post-deploy QA credit; its failed workflow and
  same-transaction resume are described above. The previous source
  `9ba1ff0dd89f4bcd3dc12f8899d7b6b56f55bc25` had public live launch sanity
  `50436072593/1` pass. Its automatic UserQA parent `50436020575/1` and child
  `50436608456/1` failed: the fixed `live-user-journey.spec.ts` desktop
  run completed its one test and one attempt without timing out, but failed at
  the final `live-user CSP/page/request browser failures` assertion. The bound
  v3 evidence records three aborted external Google Ads POST fetches: player
  context at `registration` and `ready_check`, and organizer context at
  `bracket`; other browser-gate counts were zero and API failure evidence was
  unavailable. These checkpoints are observation windows, not proof of the
  requests' start or abort cause. Public/UserQA therefore remains open and earns
  no pass credit. Exact cleanup is confirmed: all seven absence counts are
  zero, and the matching QA state and browser-gate directories are absent.
  Follow the [CSP/live QA runbook](csp-live-qa-runbook.md) and [post-UserQA
  cleanup procedure](liveqa-post-userqa-cleanup.md) for subsequent QA work.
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
