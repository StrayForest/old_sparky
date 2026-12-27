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
| Observed dev head | 2026-12-27 | `8df72b2db5828c379f1192f12805690b48ec53b9` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-27 | `8df72b2db5828c379f1192f12805690b48ec53b9` | `gha-52059829879-1-8df72b2db582` | `opened_release_verified` |
| Production deploy | 2026-12-27 | `8df72b2db5828c379f1192f12805690b48ec53b9` | `52059829879/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-27 | `8df72b2db5828c379f1192f12805690b48ec53b9` | `52059829879/1 + 52061033424/1` | `success` |

The installed release includes [PR #430](https://github.com/StrayForest/old_sparky/pull/430),
[#431](https://github.com/StrayForest/old_sparky/pull/431),
[#432](https://github.com/StrayForest/old_sparky/pull/432)
and [#433](https://github.com/StrayForest/old_sparky/pull/433).
The database remains at migration `20261226_0059`.
The [dev security and build checks](https://github.com/StrayForest/old_sparky/actions/runs/52057720471/attempts/1),
[automatic deployment trigger](https://github.com/StrayForest/old_sparky/actions/runs/52058916841/attempts/2),
[backup](https://github.com/StrayForest/old_sparky/actions/runs/52058953001/attempts/1)
and [deployment](https://github.com/StrayForest/old_sparky/actions/runs/52059829879/attempts/1)
passed. The table records the workflow and `Deploy production` job conclusions
in that order. The previous release was `gha-52050046830-1-ad1485cc648b`.

The installed `production-host-tools-v5` generation is
`cc04d802d9b4f8de2414790bf3c222f5c9a1cfd2`. At 05:54:05 UTC the
[full readiness check](../performance/README.md) verified all 43 files in
the pin closure. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

The [automatic sequencer](https://github.com/StrayForest/old_sparky/actions/runs/52061033424/attempts/1),
[Public QA](https://github.com/StrayForest/old_sparky/actions/runs/52061065878/attempts/1),
[UserQA](https://github.com/StrayForest/old_sparky/actions/runs/52061587887/attempts/1)
and cleanup all passed on the installed source.

## Production tournament load

On 27 December 2026 UTC both `tournament-lifecycle-10k-v1` runs on the
installed source returned `STRESS BEHAVIOR PASS`. Each completed 20
tournaments with 10,000 players, zero errors, no retries and no dropped
work. The workflow observer and [cleanup checks](performance-external-load-safety.md#tournament-lifecycle-host-contract)
passed in both runs. Only `assignment_poll` counts differed across runs.

| Metric | [26 Dec baseline](https://github.com/StrayForest/old_sparky/actions/runs/52018594555/attempts/1) | [27 Dec first](https://github.com/StrayForest/old_sparky/actions/runs/52066559286/attempts/1) | [27 Dec control](https://github.com/StrayForest/old_sparky/actions/runs/52073443098/attempts/1) |
| --- | ---: | ---: | ---: |
| HTTP requests (including polls) | 61,743 (23) | 61,744 (24) | 61,750 (30) |
| Overall client p95 (ms) | 262.83 | 261.33 | 258.14 |
| Overall client p99 (ms) | 335.86 | 395.49 | 377.40 |
| `registration_join` client p99 (ms) | 370.37 | 496.17 | 505.34 |
| `assignment_publish` client p95 (ms) | 3,450.33 | 3,780.34 | 4,965.69 |
| `assignment_publish` client p99 (ms) | 3,467.66 | 3,871.61 | 5,098.73 |
| `assignment_lock` client p95 (ms) | 10,052.20 | 4,826.00 | 6,886.52 |
| Mean API time per lock (ms, 20 locks) | 7,151.93 | 3,495.26 | 5,117.84 |
| Mean SQL time per lock including waits (ms) | 6,359.95 | 2,806.23 | 4,206.92 |

Both runs had lower lock p95 but higher overall, join and publication p99
than the baseline. The [supplemental alert monitor](origin-traffic.md)
reread the full Nginx log in the first run and read new records incrementally
in the control. Log rotation interrupted only the control's supplemental
coverage from 07:26:03 to 07:29:13 UTC. The runs do not isolate the cause
of the latency differences.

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
