# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-26

Read this page for the last verified production state and QA results. Use
the [freshness check](documentation-governance.md#checking-current-state) when
you need to verify the recorded observations.

## Release observations

| State | Observed on (UTC) | Source SHA | Exact reference | Result |
| --- | --- | --- | --- | --- |
| Observed dev head | 2026-12-26 | `ec2aec5cdae3729d76dc47b0d877ec613a0c8957` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-26 | `ec2aec5cdae3729d76dc47b0d877ec613a0c8957` | `gha-51291740980-1-ec2aec5cdae3` | `opened_release_verified` |
| Production deploy | 2026-12-23 | `ec2aec5cdae3729d76dc47b0d877ec613a0c8957` | `51291740980/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-23 | `ec2aec5cdae3729d76dc47b0d877ec613a0c8957` | `51291740980/1 + 51294099589/1` | `success` |

[Security and build](https://github.com/StrayForest/old_sparky/actions/runs/51289032822/attempts/1),
[auto-deploy](https://github.com/StrayForest/old_sparky/actions/runs/51291338837/attempts/1)
and the [backup restore check](https://github.com/StrayForest/old_sparky/actions/runs/51291405641/attempts/1)
passed. The [production deployment](https://github.com/StrayForest/old_sparky/actions/runs/51291740980/attempts/1)
issued actual-deployment receipt `17646650051`. The table records the workflow
and `Deploy production` job conclusions in that order. The previous release
was `6d616a8cd665a5a97cc5a7d0b654487f66261a16`.

The installed `production-host-tools-v5` generation is
`4114b9641dc9dc285d496c1b00e916a42cb1805e`. All 45 members verified. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

The [automatic QA sequencer](https://github.com/StrayForest/old_sparky/actions/runs/51294099589/attempts/1)
confirmed [Public QA](https://github.com/StrayForest/old_sparky/actions/runs/51294177061/attempts/1)
and [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/51295211934/attempts/1)
passed on 23 December 2026 UTC.

## Production tournament load

The [23 December 2026 UTC run](https://github.com/StrayForest/old_sparky/actions/runs/51298192779/attempts/1)
of `tournament-lifecycle-10k-v1` completed all 36 phases for 10,000 players
in 20 tournaments and decided all 1,260 matches. The client made 61,815
HTTPS requests with at most 32 in flight, zero errors and zero retries.
The 95th percentile of HTTP latency was 319.883 ms. Setup created synthetic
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
