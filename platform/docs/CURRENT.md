# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-22

Read this page for the last verified production state and QA results. Use
the [freshness check](documentation-governance.md#checking-current-state) when
you need to verify the recorded observations.

## Release observations

| State | Observed on (UTC) | Source SHA | Exact reference | Result |
| --- | --- | --- | --- | --- |
| Observed dev head | 2026-12-22 | `6d616a8cd665a5a97cc5a7d0b654487f66261a16` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-22 | `6d616a8cd665a5a97cc5a7d0b654487f66261a16` | `gha-51156876373-1-6d616a8cd665` | `opened_release_verified` |
| Production deploy | 2026-12-22 | `6d616a8cd665a5a97cc5a7d0b654487f66261a16` | `51156876373/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-22 | `6d616a8cd665a5a97cc5a7d0b654487f66261a16` | `51156876373/1 + 51161338248/1` | `success` |

[Security and build](https://github.com/StrayForest/old_sparky/actions/runs/51153664826/attempts/1)
and [auto-deploy](https://github.com/StrayForest/old_sparky/actions/runs/51156462344/attempts/1)
passed. The [backup restore check](https://github.com/StrayForest/old_sparky/actions/runs/51156547580/attempts/1)
verified 39 tables. The [production deployment](https://github.com/StrayForest/old_sparky/actions/runs/51156876373/attempts/1)
issued actual-deployment receipt `17589702993`. The table records the workflow
and `Deploy production` job conclusions in that order. The previous release
was `1b53b7ffa857aa0528e2695981e314ae606ca75e`.

The installed `production-host-tools-v5` generation is
`4114b9641dc9dc285d496c1b00e916a42cb1805e`. All 45 members verified. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

- The [automatic QA sequencer](https://github.com/StrayForest/old_sparky/actions/runs/51161338248/attempts/1)
  confirmed [Public QA](https://github.com/StrayForest/old_sparky/actions/runs/51161423121/attempts/1)
  and [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/51162544967/attempts/1)
  passed. UserQA report `17589928714` recorded zero residuals for all seven
  cleanup counts. Credential removal was verified.
- The [Cloudflare workflow](https://github.com/StrayForest/old_sparky/actions/runs/51156462233/attempts/1)
  passed. The HTTPS homepage returned 200.

## Production tournament load

The [22 December 2026 UTC run](https://github.com/StrayForest/old_sparky/actions/runs/51165401350/attempts/1)
completed all 36 phases for 10,000 players in 20 tournaments and decided
all 1,260 matches. The client made 61,916 HTTPS requests with at most
32 in flight, zero errors and zero retries. Setup created synthetic
accounts through SQL. The test covered
tournament registration through the finals and excluded browser signup.
[Cleanup](performance-external-load-safety.md#tournament-lifecycle-host-contract)
verified zero residual fixture rows and zero remaining cache keys out of
20,140 checked.

The client targeted 30 Ready Check votes per second. Capacity at 70 votes
per second remains unverified. The [higher-rate run](https://github.com/StrayForest/old_sparky/actions/runs/51131449106/attempts/1)
received one HTTP 503 after 201 accepted votes.

## Owner references

- Platform maintainers own the [time-limited Pillow exception and upgrade](application-security-audit.md#cve-2026-137940--pillow-upgrade-due-january-3-2027).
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
