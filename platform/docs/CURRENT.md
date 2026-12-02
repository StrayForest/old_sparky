# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-02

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
- Production remains app source `e587696c3e320ae32484d5b3ba826b94745af5ec`
  with installed host-tools generation
  `72fe25d48bb306daf8d7f3edca631d0bb1a336ea`. The unchanged production pin
  file SHA-256 is
  `bc2948d00b0cd40442a2d54abf80de089d69ce0f0ae4fb4efd2ee80fe45c5587`; it
  selects installed C2 and lists 15 source entries. The installed manifest has
  16 entries including metadata. The candidate C bundle has 43 entries; that
  count does not describe the installed C2 pin. Held P source
  `fe3bd8bef16adf8cec6d4582c6721cc3d9239cd5` has pin-file SHA-256
  `aabea94ecedb08a93294008fb6447e6ecc0d761569f4f6038198b73d9a52c0fc`, which
  selects C16 `62bad1fb17e9d49e20ecf94b86c126c278f2dc6e` and its 43-entry
  closure. P remains unpublished; no provisioning or app activation occurred.
- Candidate C19 `34c9c500ac2276903233a9fb13e980865bc67082` failed exact-SHA
  `Platform security and build` run `46894369100` (13:42:29–14:02:47 UTC,
  December 2; 20m18s). Of 24 jobs, 16 passed, 4 skipped and 4 failed. The
  DB-free contour reported 736 tests with 2 route-assertion failures; recovery
  boundaries reported 93 tests, 5 failures and 0 errors. Backend aggregate and
  status failures were consequent. Web-hermetic, including authentication,
  passed. The apt job ran 13:44:44–14:00:30 (15m46s); the auth-browser job ran
  14:00:30–14:02:11.
  AUTO `46898126470`, recovery producer `46898126821` and publisher
  `46898141996` were skipped; no receipts were produced. C19 is not qualified.
  C20 restores the reviewed classifier rule: overlapping C/R changes stay C
  unless the exact recovery publisher is present and the entire changed set is
  recovery-only. Exact-SHA Security run `46904099229` failed on December 2
  (14:34:08–14:47:32 UTC; 13m24s): 16 jobs passed, 4 skipped and 4 failed.
  DB-free ran 736 tests with one owner-document literal failure; recovery
  boundaries ran 93 tests with 5 failures. The recovery diagnostic identified
  the copied host-smoke launcher replacing the prepared shared Python before
  transaction binding; the C20 attempt did not pass recovery. Web-hermetic,
  including authentication, passed; WebKit dependency installation took
  49 seconds. AUTO `46906754836`, recovery producer `46906754541` and publisher
  `46906774196` were skipped, with no receipts. C20 is not qualified.
  The exact-content lock companion and its successful C19 preflight remain
  unchanged in C20.
- C21 aligns rollback's read-only C selector with the readable regular 0444
  runtime helper while preserving Python sibling authority, and supplies the
  validated candidate root to Nginx restore. Its fixture preserves and hashes
  the real typed C helper, keeps E/snapshot launchers separate, and validates
  the E source inventory and P/E Nginx inputs with isolated systemd/Nginx
  stubs. Independent typed review approved the combined source changes.
  Python-quality and verification-contract (85 tests) passed locally; web
  inputs are unchanged. Hosted C21 Security has not run, so no recovery pass or
  C21 qualification is claimed. Production and P remain unchanged. See the
  [host-tools provisioning ADR](adr/production-host-tools-provisioning.md).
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
