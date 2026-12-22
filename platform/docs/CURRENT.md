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
| Observed dev head | 2026-12-22 | `5a778763040d546eb6a1f0ae3a47e7c79f6d634f` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-22 | `5a778763040d546eb6a1f0ae3a47e7c79f6d634f` | `gha-51014647293-1-5a778763040d` | `opened_release_verified` |
| Production deploy | 2026-12-22 | `5a778763040d546eb6a1f0ae3a47e7c79f6d634f` | `51014647293/1` | `success/success` |
| Automatic post-deploy LiveQA | 2026-12-22 | `5a778763040d546eb6a1f0ae3a47e7c79f6d634f` | `51014647293/1 + 51016790526/1` | `success` |

[Security and build](https://github.com/StrayForest/old_sparky/actions/runs/51011806775/attempts/1),
[auto-deploy](https://github.com/StrayForest/old_sparky/actions/runs/51014249204/attempts/1)
and the [restore-verified backup](https://github.com/StrayForest/old_sparky/actions/runs/51014307352/attempts/1)
passed. The [production deployment](https://github.com/StrayForest/old_sparky/actions/runs/51014647293/attempts/1)
installed the release above, confirmed by actual-deployment receipt
`17529407273`. The table records the workflow and `Deploy production` job
conclusions in that order.

The separately verified host-tools generation is
`b8d95133aa44eb9764ffe5cfd792ac25a47e5d9b`. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

- The [automatic QA sequencer](https://github.com/StrayForest/old_sparky/actions/runs/51016790526/attempts/1)
  confirmed [live launch sanity](https://github.com/StrayForest/old_sparky/actions/runs/51016882012),
  [UserQA](https://github.com/StrayForest/old_sparky/actions/runs/51018060751)
  and the required cleanup check all passed.
- The [Cloudflare workflow](https://github.com/StrayForest/old_sparky/actions/runs/51014249257)
  passed. The HTTPS homepage returned 200.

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
