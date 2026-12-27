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
| Observed dev head | 2026-12-27 | `299e03755bcb9fc82dfec6eea76088ffd39a54fe` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-27 | `299e03755bcb9fc82dfec6eea76088ffd39a54fe` | `gha-52139880431-1-299e03755bcb` | `opened_release_verified` |
| Production deploy | 2026-12-27 | `299e03755bcb9fc82dfec6eea76088ffd39a54fe` | `52139880431/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-27 | `299e03755bcb9fc82dfec6eea76088ffd39a54fe` | `52139880431/1 + 52141390407/1` | `success` |

The installed release includes [#435](https://github.com/StrayForest/old_sparky/pull/435),
[#436](https://github.com/StrayForest/old_sparky/pull/436),
[#437](https://github.com/StrayForest/old_sparky/pull/437),
[#438](https://github.com/StrayForest/old_sparky/pull/438)
and [#439](https://github.com/StrayForest/old_sparky/pull/439).
The [dev security and build checks](https://github.com/StrayForest/old_sparky/actions/runs/52138116347/attempts/1),
[automatic deployment trigger](https://github.com/StrayForest/old_sparky/actions/runs/52139598193/attempts/1),
[restore-verified backup](https://github.com/StrayForest/old_sparky/actions/runs/52139631662/attempts/1)
and [deployment](https://github.com/StrayForest/old_sparky/actions/runs/52139880431/attempts/1)
passed. The deploy row records the workflow and `Deploy production` job
conclusions in that order. The database head remains `20261226_0059`.

The active release and its predecessor `gha-52126093117-1-4875e61183f0` pin
the same [`production-host-tools-v5` generation](adr/production-host-tools-provisioning.md),
`cc04d802d9b4f8de2414790bf3c222f5c9a1cfd2`. The [FULL readiness check](../performance/README.md#current-11-profile-production-matrix)
at 18:29:14 UTC verified the 43 runtime files. The open gate matched the
approved [Nginx configuration](production-architecture.md#loopback-http) on 1.24.0.

## QA and cleanup gates

The [automatic sequencer](https://github.com/StrayForest/old_sparky/actions/runs/52141390407/attempts/1)
passed on the installed source. [Public QA](https://github.com/StrayForest/old_sparky/actions/runs/52141424686/attempts/1)
recorded 56 passes, 10 skips and no failures, flaky tests or interruptions.
[UserQA](https://github.com/StrayForest/old_sparky/actions/runs/52142056514/attempts/1)
passed its full journey. All seven cleanup counters were zero.

## Production tournament load

On 27 December 2026 UTC, `tournament-lifecycle-10k-v1` completed all 20
tournaments on #439. All 10,000 synthetic players joined and voted yes.
The 1,280 teams completed 1,260 matches and 8,960 commitments
were released. All 61,740 requests succeeded without retries or overloads.
[Cleanup](performance-external-load-safety.md#tournament-lifecycle-host-contract)
removed the marker, 10,000 users and 20 tournaments, preserved the control
account and verified zero residual rows. All 20,140 expected cache keys were absent.

| Metric (times in ms) | [26 Dec #429](https://github.com/StrayForest/old_sparky/actions/runs/52018594555/attempts/1) | [27 Dec #439](https://github.com/StrayForest/old_sparky/actions/runs/52153861372/attempts/1) |
| --- | ---: | ---: |
| HTTP requests (including polls) | 61,743 (23) | 61,740 (20) |
| Client HTTP mean | 193.58 | 253.31 |
| Client HTTP p95 / p99 | 262.83 / 335.86 | 322.14 / 398.75 |
| `registration_join` p95 / p99 | 288.23 / 370.37 | 335.26 / 372.87 |
| `assignment_publish` p95 / p99 | 3,450.33 / 3,467.66 | 1,643.54 / 1,690.24 |
| `assignment_lock` p95 | 10,052.20 | 4,058.00 |
| Mean API time (timed requests) | 37.093 (61,722) | 27.945 (61,721) |
| Mean API / SQL time per lock, including waits (20 locks) | 7,151.93 / 6,359.95 | 2,759.43 / 2,344.32 |
| Site-wide Nginx request time, mean / p95 / p99 | 38.32 / 78 / 142 | 29.26 / 56 / 89 |

The #429 report did not retain Nginx log bracketing metadata. For #439,
separate regional probes outside the comparison windows supplied the later
log entries needed to verify coverage.

Publication and lock times fell while overall and join HTTP tails rose.
Both clients used the same connection policy. The [traffic measurements](origin-traffic.md)
do not isolate the cause. Log rotation left about 31 seconds uncovered by
supplemental alerts on #439. The [first run](https://github.com/StrayForest/old_sparky/actions/runs/52066559286/attempts/1)
and [control](https://github.com/StrayForest/old_sparky/actions/runs/52073443098/attempts/1)
earlier that day measured [#433](https://github.com/StrayForest/old_sparky/pull/433).

## Ready Check and authenticated reads

These separate production runs on #439 measure the indicated profiles.
The [11-profile matrix](../performance/README.md#current-11-profile-production-matrix)
retains its own acceptance results.

| Profile | Successful primary actions / offered | Retries | HTTP p95 / p99 (ms) |
| --- | ---: | ---: | ---: |
| [`ready-vote-slo-v2`](https://github.com/StrayForest/old_sparky/actions/runs/52143660374/attempts/1) | 500 / 500 | 0 | 274.40 / 440.98 |
| [`read-mix-human-v2`](https://github.com/StrayForest/old_sparky/actions/runs/52144674946/attempts/1) | 500 / 500 | 0 | 273.17 / 620.83 |
| [`ready-vote-capacity-ramp-v2`](https://github.com/StrayForest/old_sparky/actions/runs/52145721732/attempts/1) | 10,500 / 10,500 | 0 | 262.29 / 317.68 |
| [`ready-vote-saturation-ramp-v4`](https://github.com/StrayForest/old_sparky/actions/runs/52148187062/attempts/1) | 15,078 / 15,300 | 2,788 | 291.64 / 487.47 |
| [`ready-vote-transport-pair-v1`](https://github.com/StrayForest/old_sparky/actions/runs/52150834746/attempts/1) | 8,400 / 8,400 | 0 | 288.23 / 373.13 |

The 20–80 votes/s ramp completed all seven stages. At a target of 80/s
for 30 seconds, all 2,400 votes succeeded at 79.41 successful votes/s
with HTTP p95/p99 of 270.68/344.29 ms. The 120–135/s stress ramp returned
3,010 HTTP 503s and 222 final failures. Logical p95/p99 including retries
reached 870.66/1,646.64 ms. At 130/s the two cores averaged 90.20% and
90.88% CPU and both peaked at 100%. These short runs establish no
sustained rate guarantee.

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
