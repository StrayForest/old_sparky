# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-27

Read this page for the last verified production state and QA results. Use
the [freshness check](documentation-governance.md#checking-current-state) when
you need to verify the recorded observations.

## Release observations

| State | Observed on (UTC) | Source SHA | Exact reference | Result |
| --- | --- | --- | --- | --- |
| Observed dev head | 2026-12-26 | `c37db2320a4418f9c6effee6ac1560958c742d19` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-26 | `c37db2320a4418f9c6effee6ac1560958c742d19` | `gha-52013887828-1-c37db2320a44` | `opened_release_verified` |
| Production deploy | 2026-12-26 | `c37db2320a4418f9c6effee6ac1560958c742d19` | `52013887828/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-26 | `c37db2320a4418f9c6effee6ac1560958c742d19` | `52013887828/1 + 52015530268/1` | `success` |

The installed release includes [PR #429](https://github.com/StrayForest/old_sparky/pull/429)
and migration `20261226_0059`.
The [dev security and build checks](https://github.com/StrayForest/old_sparky/actions/runs/52012296326/attempts/1),
[backup](https://github.com/StrayForest/old_sparky/actions/runs/52013686877/attempts/1)
and [deployment](https://github.com/StrayForest/old_sparky/actions/runs/52013887828/attempts/1)
passed. The table records the workflow and `Deploy production` job conclusions
in that order. The previous release was `gha-51985195322-1-3ac56e9ba555`.

The installed `production-host-tools-v5` generation is
`4114b9641dc9dc285d496c1b00e916a42cb1805e`. The [full readiness check](../performance/README.md)
verified all 43 files in the pin closure. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

The [automatic sequencer](https://github.com/StrayForest/old_sparky/actions/runs/52015530268/attempts/1),
[Public QA](https://github.com/StrayForest/old_sparky/actions/runs/52015569281/attempts/1)
and [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/52016189441/attempts/1)
all passed on the installed source.

## Production tournament load

The [26 December 2026 UTC run](https://github.com/StrayForest/old_sparky/actions/runs/52018594555/attempts/1)
of `tournament-lifecycle-10k-v1` passed with 10,000 players in 20 tournaments,
61,743 HTTP requests, zero errors, no retries and no dropped work.
[Cleanup](performance-external-load-safety.md#tournament-lifecycle-host-contract)
passed. Compared with the [previous run](https://github.com/StrayForest/old_sparky/actions/runs/51989735364/attempts/1),
client p95 latency fell from 349.81 to 262.83 ms overall and from 10,335.79
to 10,052.20 ms for `assignment_lock`. The 20 locks averaged 7,151.93 ms in
the API, including 6,359.95 ms in SQL spans. Those spans include waits.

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
