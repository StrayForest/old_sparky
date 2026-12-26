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
| Observed dev head | 2026-12-26 | `3ac56e9ba5555a54e1e24342d12e514900f13653` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-26 | `3ac56e9ba5555a54e1e24342d12e514900f13653` | `gha-51985195322-1-3ac56e9ba555` | `opened_release_verified` |
| Production deploy | 2026-12-26 | `3ac56e9ba5555a54e1e24342d12e514900f13653` | `51985195322/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-26 | `3ac56e9ba5555a54e1e24342d12e514900f13653` | `51985195322/1 + 51986985149/1` | `success` |

The installed release includes [PR #426](https://github.com/StrayForest/old_sparky/pull/426),
[PR #427](https://github.com/StrayForest/old_sparky/pull/427) and migration
`20261226_0059`. The [dev security and build checks](https://github.com/StrayForest/old_sparky/actions/runs/51983379643/attempts/1),
[backup](https://github.com/StrayForest/old_sparky/actions/runs/51984975811/attempts/1)
and [deployment](https://github.com/StrayForest/old_sparky/actions/runs/51985195322/attempts/1)
passed. The table records the workflow and `Deploy production` job conclusions
in that order. The previous release was `gha-51948424774-1-29bc4da7801b`.

The installed `production-host-tools-v5` generation is
`4114b9641dc9dc285d496c1b00e916a42cb1805e`. All 45 members verified. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

The [automatic sequencer](https://github.com/StrayForest/old_sparky/actions/runs/51986985149/attempts/1),
[Public QA](https://github.com/StrayForest/old_sparky/actions/runs/51987023793/attempts/1)
and [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/51987626638/attempts/1)
all passed on the installed source.

## Production tournament load

The [26 December 2026 UTC run](https://github.com/StrayForest/old_sparky/actions/runs/51989735364/attempts/1)
of `tournament-lifecycle-10k-v1` passed with 10,000 players in 20 tournaments,
61,751 HTTP requests and zero errors.
[Cleanup](performance-external-load-safety.md#tournament-lifecycle-host-contract)
passed. Compared with the [previous run](https://github.com/StrayForest/old_sparky/actions/runs/51953712249/attempts/1),
client p95 latency rose from 271.49 to 349.81 ms overall and from 7,731.19
to 10,335.79 ms for `assignment_lock`. Nginx p95 for the first profile read
(`teammate_profile`) rose from 75 to 132 ms. These two runs do not establish
the cause.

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
