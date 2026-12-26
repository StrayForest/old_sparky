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
| Observed dev head | 2026-12-26 | `29bc4da7801b8fa2cdd3efee2bbef92bc18309ce` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-26 | `29bc4da7801b8fa2cdd3efee2bbef92bc18309ce` | `gha-51948424774-1-29bc4da7801b` | `opened_release_verified` |
| Production deploy | 2026-12-26 | `29bc4da7801b8fa2cdd3efee2bbef92bc18309ce` | `51948424774/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-26 | `29bc4da7801b8fa2cdd3efee2bbef92bc18309ce` | `51948424774/1 + 51949779057/1` | `failure` |

[PR #425](https://github.com/StrayForest/old_sparky/pull/425) passed
[PR checks](https://github.com/StrayForest/old_sparky/actions/runs/51944819871/attempts/1).
The [dev build](https://github.com/StrayForest/old_sparky/actions/runs/51946631279/attempts/1),
[backup probe](https://github.com/StrayForest/old_sparky/actions/runs/51948229959/attempts/1)
and [deployment](https://github.com/StrayForest/old_sparky/actions/runs/51948424774/attempts/1)
passed. The table records the workflow and `Deploy production` job conclusions
in that order. The previous release was `gha-51921532477-1-0ee6b7c1fef9`.

The installed `production-host-tools-v5` generation is
`4114b9641dc9dc285d496c1b00e916a42cb1805e`. All 45 members verified. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

The [automatic sequencer](https://github.com/StrayForest/old_sparky/actions/runs/51949779057/attempts/1)
failed. [Public QA](https://github.com/StrayForest/old_sparky/actions/runs/51949812232/attempts/1)
passed and [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/51950356614/attempts/1)
had one Playwright failure. Its cause is unverified.
Separate [Public QA](https://github.com/StrayForest/old_sparky/actions/runs/51951251729/attempts/1)
and [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/51951901810/attempts/1)
runs on the same source passed with verified cleanup. The automatic result
remains failed.

## Production tournament load

The [26 December 2026 UTC run](https://github.com/StrayForest/old_sparky/actions/runs/51953712249/attempts/1)
of `tournament-lifecycle-10k-v1` passed on the installed source with
20 tournaments of 500 players each.
[Cleanup](performance-external-load-safety.md#tournament-lifecycle-host-contract)
completed at 13:59:48 UTC.

Capacity at 70 Ready Check votes per second remains unverified.
The [higher-rate run](https://github.com/StrayForest/old_sparky/actions/runs/51131449106/attempts/1)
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
