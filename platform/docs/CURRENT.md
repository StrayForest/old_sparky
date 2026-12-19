# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-19

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production is deployed from source
  `ec10540784e47c176ce9d0ade73fdd29567ef5c5`, release
  `gha-50424074697-1-ec10540784e4`. The normal release sequence passed exact-SHA
  Security `50422118378/1`, backup `50423668809/1` (artifact
  `17281974179`), AUTO `50423631187`, host-predecessor proof and E/P sealing,
  and Deploy production `50424074697/1`. The validated mode-`deploy` receipt
  binds that run and source; `platform-production-deploy` is successful. The
  earlier `3d318f1f` deployment attempt remains failed at handoff-output
  validation and earns no deploy-success or QA credit. Its failure is not
  rewritten by the later successful `ec105` release. See the
  [incident-specific baseline attribution](deployment-runbook.md#exact-3d-failed-handoff-baseline-attribution)
  and [read-only active-release verification](read-only-production-readiness.md#post-deployment-active-release-verification).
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

- For source `ec10540784e47c176ce9d0ade73fdd29567ef5c5`, public live launch
  sanity `50425699366` passed. Automatic UserQA parent `50425656298` and child
  `50426256396/1` failed: the fixed `live-user-journey.spec.ts` desktop run
  completed its one test and one attempt without timing out, but exited 1 with
  `failure_origin=unclassified`. The bound v3 evidence locates the failed
  assertion at `tests/smoke/live-user-journey.spec.ts:403:80`: one aborted
  external Google Ads POST fetch from the player context was recorded at the
  `ready_check` checkpoint; other browser-gate event counts were zero and API
  failure evidence was unavailable. This narrows the symptom but does not
  identify the action that caused the request to abort. Public/UserQA therefore
  remains open and earns no pass credit. Runner SSH-material removal passed.
  The exact QA state and browser gate are absent, but no cleanup-absence receipt
  bound to this run's source, app, marker and gate exists, so database cleanup
  remains unconfirmed. Post-success credential-file cleanup was not run. Follow
  the [CSP/live QA runbook](csp-live-qa-runbook.md) and [post-UserQA cleanup
  procedure](liveqa-post-userqa-cleanup.md) before further cleanup or QA work.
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
