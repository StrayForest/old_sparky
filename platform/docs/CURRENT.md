# Platform current state

- Status: Active source of current production state
- Owner: Platform maintainers
- Last reviewed: 2026-12-22

Read this page for the last verified production state and open QA gates. Use
the [freshness check](documentation-governance.md#checking-current-state) when
you need to verify the recorded observations.

## Release observations

| State | Observed on (UTC) | Source SHA | Exact reference | Result |
| --- | --- | --- | --- | --- |
| Observed dev head | 2026-12-22 | `37fd200f16bcb37547cb61e4afa5aca5d0322838` | `refs/heads/dev` | `observed` |
| Installed release | 2026-12-22 | `4ed8305f2ac9cbb49a105ba18439971bf7450a9c` | `gha-50900925906-1-4ed8305f2ac9` | `opened_release_verified` |
| Production deploy | 2026-12-22 | `37fd200f16bcb37547cb61e4afa5aca5d0322838` | `50936087845/1` | `failure/failure` |
| Automatic post-deploy LiveQA | 2026-12-22 | `37fd200f16bcb37547cb61e4afa5aca5d0322838` | `50936087845/1` | `skipped` |

The production deploy result records the workflow and `Deploy production` job
conclusions in that order. The [dev deployment](https://github.com/StrayForest/old_sparky/actions/runs/50936087845/attempts/1)
passed baseline verification, candidate acceptance and compatibility checks.
The [deploy job](https://github.com/StrayForest/old_sparky/actions/runs/50936087845/job/157244248877)
failed at step 23 while decoding UTF-8 GitHub attempt metadata as ASCII.
It skipped installation and produced no actual-deployment receipt.

The [read-only host check](https://github.com/StrayForest/old_sparky/actions/runs/50936087845/job/157240514770)
verified the open release restored by same-operation recovery using `--resume`.
Its [original deployment](https://github.com/StrayForest/old_sparky/actions/runs/50900925906/attempts/1)
remains failed with no success receipt or automatic QA credit. The
[deployment runbook](deployment-runbook.md) limits use of that recovered
baseline proof to a fresh `mode=deploy` child. Ordinary `baseline-reconcile`
still requires a successful deployment marker for this release.

The previous application source is `99d93803cbbd370121f53623c991989f1baa56d1`.
The separately verified host-tools generation is
`b8d95133aa44eb9764ffe5cfd792ac25a47e5d9b`. See the
[host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

## QA and cleanup gates

- The [proposed metadata fix](https://github.com/StrayForest/old_sparky/pull/406)
  remains blocked. Its [security check](https://github.com/StrayForest/old_sparky/actions/runs/50938442149/job/157248492392)
  failed when `pip-audit` reported `CVE-2026-137940` for Pillow 13.0.0.
- Public HTTPS requests to `/` and `/api/v1/stats/overview` returned 200 on
  2026-12-22. These diagnostics do not establish user-journey or launch-QA
  success.
- The preceding [UserQA run](https://github.com/StrayForest/old_sparky/actions/runs/50523785538/attempts/1)
  failed on the `live-desktop` bracket-link assertion. Its exact absence
  receipt confirmed cleanup. Launch UserQA remains open. See the
  [CSP/live QA runbook](csp-live-qa-runbook.md) and [post-UserQA cleanup
  procedure](liveqa-post-userqa-cleanup.md).

## Owner references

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
