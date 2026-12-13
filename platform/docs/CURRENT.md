# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-13

Read this page for live pins, pending release work, open QA gates and hard
operational limits. Product contracts, procedures and detailed run evidence
belong in the linked owner documents below.

## Live and pending state

- Production runs application source
  `e587696c3e320ae32484d5b3ba826b94745af5ec` in release
  `gha-46333083805-1-e587696c3e32`. Exact-SHA Security run `46331985220`,
  source-bound restore-verified backup `46332903980`, AUTO run
  `46332819070` and normal automatic deployment child `46333083805` passed.
  The previous application source is
  `a5886cd6c23818f587bfcaafb2a52c206139b595` in release
  `gha-46328727166-1-a5886cd6c238`. The separately installed shared
  host-tools generation remains
  `72fe25d48bb306daf8d7f3edca631d0bb1a336ea`; the host-tools pin and app
  release are separate identities.
- The unchanged production pin file SHA-256 is
  `bc2948d00b0cd40442a2d54abf80de089d69ce0f0ae4fb4efd2ee80fe45c5587`; it
  selects installed C2 and lists 15 source entries. Its installed manifest
  has 16 entries including metadata. The candidate host-tools closure has 43
  entries; that count does not describe the installed C2 pin.
- C29 `70a21e46f40cecc75afe9cbeefa62e3446862237` passed exact-SHA Security run
  `47004713871/1` (20 successful jobs, 4 skipped). Recovery-bootstrap producer
  `47006259115/1` and publisher `47006301268/1` authenticated a schema-2
  candidate-packaging skip receipt; no recovery bundle was published. AUTO
  `47006259129` stopped at host-tools pin resolution before readiness,
  backup verification or child dispatch because C29's host-tools closure does
  not match the still-active C2 pin. No production child, host-tools
  provisioning or application activation occurred.
- Current `dev` source P is
  `7495b25725439d8296b69d3c371600cd147971e4`; its exact-SHA Security run
  `49154334850/1` passed. P pins the exact 43-member host-tools closure from C
  `5220884a510582443bb06598c44489254d88d0a7`. The approved provisioner
  installed that generation and a fresh same-P preflight passed. The original
  AUTO run `49155417327/2` then dispatched child `49157682501/1`; the child
  stopped before gate close because its candidate receipt lacked the required
  source Security provenance digest. No public CLOSED receipt was written and
  the active application remains e587. The pending P workflow fix makes
  app-bearing baseline reconciliation validate and bind that digest. The
  last verified live E probe remains
  `2026-12-02T10:26:44Z`. See the [host-tools provisioning ADR](adr/production-host-tools-provisioning.md),
  [release state machine](release-state-machine.md), and
  [deployment runbook](deployment-runbook.md).
- For e587, push-to-production-workflow completion was 17:37 from the push
  command end and 17:52 from its start; the push command ended at 00:57:40Z and
  the child completed at 01:15:17Z. Security took 8:20, the Web DAG 5:41 and
  the production child 6:36. The deploy-only build and host-capability jobs
  overlapped for 1:39. The source-bound phase report was complete, including
  `pointer_activation` at 1.652 seconds. The public probe collected 13 samples
  per endpoint at a maximum 16.826-second gap; each endpoint returned HTTP
  200 six times and HTTP 502 seven times. The last paired success was at
  01:12:23.478Z and the next paired success at 01:14:24.151Z, a 120.673-second
  sampling bracket that includes the observed failures. This is sampled
  availability evidence, not an exact continuous downtime measurement. Do
  not claim zero downtime. The preceding a588 release measured Security at
  7:20, Web DAG at 6:47, child at 7:07 and build/host-capability overlap at
  1:50. See the [host-tools provisioning ADR](adr/production-host-tools-provisioning.md)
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

The records below describe the deployed e587 generation and its historical
post-deploy QA. They are not candidate-acceptance receipts for a future
release. Under the pending gate design, the exact target and original E
baseline are accepted in CI before host mutation; Public and UserQA remain
explicit diagnostics and do not gate or automatically follow publication.

- After successful roster provisioning, the deployed release includes
  automatic exact cleanup for a confirmed terminal Public failure and
  preserves the fixed browser-output protocol.
- The previous a588 QA cycle passed: ordered parent `46329435822`, public
  child `46329459696`, and UserQA `46330227802`. Fixture and post-UserQA
  credential cleanup completed. Storage apply `46330950951` removed four
  planned release candidates while retaining protected pointers and verifying
  the backup restore; post-apply diagnostics `46331243829` passed all nine
  health checks with zero remaining retention deletions.
- The current e587 automatic QA parent `46333755408` failed. Public child
  `46333784154` passed; UserQA `46334549743` failed in `live_user_journey` at
  its final browser-failure assertion after recording one aborted external
  Google Ads request during the bracket checkpoint. The sanitized evidence
  does not establish why that request was aborted. No API failure was recorded.
  The original attempt remains failed and earns no QA credit. Its exact
  cleanup receipt proves fixture absence. Fresh-marker Public run
  `46336198616` and separate exact-source UserQA run `46336946758` passed;
  UserQA reported complete coverage, zero failed tests and the expected
  marker binding. The validated browser-count marker digest was used for
  exact post-UserQA credential cleanup, and both documented root files are
  absent. Post-QA diagnostics `46337412644` passed all nine health checks and
  verified the backup restore. Its broad release preview listed four
  candidates, while the maintenance unit's effective plan applied one
  production-release deletion in `46337678072`; current and previous stayed
  protected. The preview count includes three service-pinned releases, so it
  is not the apply deletion count. Post-apply diagnostics `46338003949` passed
  all nine health checks; the effective maintenance dry-run showed zero
  further deletions. The broad preview still lists the three pinned releases.
  See the [CSP/live-QA runbook](csp-live-qa-runbook.md),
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
