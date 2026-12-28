# Platform documentation

- Status: Active
- Owner: Platform maintainers
- Last reviewed: 2026-12-19

Start with [`CURRENT.md`](CURRENT.md) for verified production state and open
gates. Then follow the route below to the owner document for the task. Open
deeper references only when the task needs them.

## Navigation tree

### Start and orient

| Task | Owner document |
| --- | --- |
| Current production state and open gates | [Current state](CURRENT.md) |
| Prioritized backlog | [Roadmap](platform-roadmap.md) |
| Local setup, verification, commit and push | [Development guide](development-guide.md) |
| Focused agent reads and handoffs | [Agent work protocol](agent-token-efficiency.md) |
| Project roles, task claims, review, branch assessment and cleanup queue | [Agent orchestration](agent-orchestration.md) |
| Model selection, evidence, escalation and rollback | [Agent model routing](agent-model-routing.md) |

### Understand the platform

| Task | Owner document |
| --- | --- |
| Components, data flow and trust boundaries | [Production architecture](production-architecture.md) |
| Product, role and workflow contracts | [Product reference](product-reference.md) |
| Admin console structure and metric definitions | [Admin console IA](admin-console-information-architecture.md) |
| UI system and responsive rules | [Visual theme](platform-visual-theme.md) |
| Deadlock patch translation / Valve glossary | [Patch translation](patch-translation.md) |
| Standing translation regression and warm-up procedure | [Patch translation QA](patch-translation.md#qa) |

### Change and verify

| Task | Owner document |
| --- | --- |
| Docs, AGENTS, ADR and skill maintenance | [Documentation governance](documentation-governance.md) |
| Test placement, gate ownership and CI/live runners | [Test-suite governance](test-suite-governance.md) |
| Automated authentication lifecycle coverage | [Auth lifecycle E2E](auth-lifecycle-e2e.md) |

### Release, recovery and data operations

| Task | Owner document |
| --- | --- |
| Normal production release and exceptional recovery paths | [Deployment runbook](deployment-runbook.md); [committed predecessor attestation](deployment-runbook-predecessor-attestation.md); [candidate LiveQA preflight diagnostics](liveqa-runtime-preflight-diagnostics.md) |
| Read-only release and post-deploy QA timing | [Test-suite governance](test-suite-governance.md) |
| Fixed P1 public-gate snippet repair | [P1 gate repair procedure](public-gate-snippet-repair.md) |
| Manual exact-ID patch-detail cache reparse | [Patch translation repair runbook](patch-translation-repair-runbook.md#manual-exact-id-repair) |
| Out-of-band host-tools generation provisioning | [Host-tools provisioning ADR](adr/production-host-tools-provisioning.md#one-time-operator-provisioning-out-of-band); [source-bound artifact verification](adr/production-host-tools-attestation-verification.md) |
| Exact LiveQA bytecode-only payload repair | [LiveQA payload integrity repair](liveqa-payload-repair-runbook.md) |
| Release transaction and recovery | [Release state machine](release-state-machine.md) |
| Production application rollback | [Production rollback runbook](production-rollback-runbook.md) |
| Production web/API/worker service recovery | [Service recovery](service-recovery-runbook.md) |
| Read-only production readiness, private verifier staging and post-deploy active-release verification | [Read-only production readiness](read-only-production-readiness.md#post-deployment-active-release-verification) |
| Backup or restore | [Backup and restore](backup-restore-runbook.md) |
| Keep-one verified backup retention | [Backup retention](backup-retention-protection.md) |
| Services, storage, media and performance | [Operations runbook](operations-runbook.md) |
| Host tmpfs allocation diagnosis | [Host tmpfs allocation diagnostic](host-tmpfs-allocation-diagnostic.md) |
| Host disk free-space thresholds | [Disk policy ADR](adr/disk-free-space-thresholds.md) and [operations](operations-runbook.md) |
| Shared-host task artifacts and temporary worktrees | [Operator storage-retention runbook](operator-storage-retention-runbook.md) |
| Exceptional fallback runtime-cache compaction | [Fallback cache compaction](fallback-runtime-cache-compaction-runbook.md) |
| Retained-load cleanup and hermetic web verification | [Retained-load and web verification](retained-load-and-web-verification.md) |
| Production SSR capacity diagnostic | [SSR capacity diagnostic](ssr-capacity-diagnostic-runbook.md) |
| External-load runner safety and evidence contract | [External-load execution safety](performance-external-load-safety.md) |
| Compare site and interface traffic around external SLO runs | [Origin traffic measurement](origin-traffic.md) |
| Authenticated HTML transport / TTFB hops | [Performance transport](performance-transport-runbook.md) |
| Load profiles and performance evidence | [`platform/performance/README.md`](../performance/README.md) |
| Full tournament lifecycle on a disposable Actions runner | [Isolated tournament load](isolated-tournament-load.md) |

### Validate and secure

| Task | Owner document |
| --- | --- |
| Security operations / CSP policy | [Security runbook](security-runbook.md) |
| CSP rollout / production browser and live-user QA | [CSP and live QA](csp-live-qa-runbook.md) |
| Historical LiveQA recovery after app-bearing baseline-reconcile | [Legacy baseline-reconcile LiveQA handoff](liveqa-baseline-reconcile-handoff.md) |
| Incident handling | [Incident response](incident-response.md) |
| Security findings and evidence | [Application security audit](application-security-audit.md) |
| Public QA recovery after pre-roster provisioning refusal | [Public QA recovery](csp-live-qa-failed-provision-recovery.md) |
| Remove exact LiveQA credential files after successful UserQA | [Post-UserQA cleanup](liveqa-post-userqa-cleanup.md) and [CSP/live QA](csp-live-qa-runbook.md) |
| Clean up an expired exact LiveQA bundle roster | [Stale LiveQA bundle recovery](liveqa-stale-bundle-recovery.md) |
| Missing or incompatible LiveQA engine provider | [Fail-closed recovery guidance](liveqa-provider-recovery.md) |
| External fixture credential transport | [Credential transport](fixture-credential-transport.md) |
| Cloudflare dashboard work | [Cloudflare checklist](cloudflare-production-checklist.md) |
| Locally installed Codex archived-session retention | [Codex archive-retention procedure](codex-archive-retention.md) |

### Accepted decisions and historical evidence

- Space-bounded release bootstrap: [subset extraction ADR](adr/release-bootstrap-subset-extraction.md).
- Candidate forward-migration safety: [candidate forward migration guard](adr/candidate-forward-migration-guard.md).
- Immutable retained-release recovery bootstrap: [recovery bootstrap ADR](adr/recovery-bootstrap-retained-abort.md), [first-install systemd ADR](adr/first-install-systemd-activation.md), and [deployment runbook](deployment-runbook.md#immutable-recovery-bootstrap).
- Prune one consumed quarantined candidate: [signed quarantine-pruning ADR](adr/quarantined-candidate-pruning.md) and [deployment runbook](deployment-runbook.md#immutable-recovery-bootstrap).
- Failed maintenance evidence and current-state acknowledgement: [host-local evidence ADR](adr/maintenance-failure-host-local-evidence.md) and [deployment runbook](deployment-runbook.md#immutable-recovery-bootstrap). The [encrypted transport ADR](adr/maintenance-failure-evidence-encryption.md) is historical.
- Report-only failed-deployment recovery: [recovery bootstrap ADR](adr/recovery-bootstrap-retained-abort.md#operator-recovery-deployment-for-a-report-only-invalid-marker) and [manual workflow fallback](deployment-runbook.md#manual-workflow-fallback).
- Digest-bound trusted LiveQA runtime generation: [current ADR](adr/trusted-live-qa-runtime-generation.md); the [secret-job artifact boundary ADR](adr/secret-job-artifact-boundary.md) is superseded history.
- Release-independent host-tools generations and trusted PR handoff: [host-tools provisioning ADR](adr/production-host-tools-provisioning.md).
- Trusted CI-handoff source/merge identity: [source-versus-tested merge identity](adr/production-host-tools-provisioning.md#closed-source-versus-tested-merge-identity).
- Private tournament bearer reads: [private bearer read boundary](adr/private-tournament-bearer-read-boundary.md).
- Ready Check / bracket boundary: [timing and bracket ADR](adr/ready-check-and-bracket-boundary.md).
- Admin participant management and global participation bans: [tournament participation ban ADR](adr/tournament-participation-ban.md).
- Public standalone Draft / Cloudflare edge boundary: [Draft edge ADR](adr/public-draft-edge-boundary.md), [completion without result links](adr/public-draft-completion-without-result-links.md) and [Draft without advertising](adr/public-draft-without-advertising.md).
- Standalone Draft implementation and Cloudflare deployment: [`platform_draft` README](../apps/platform_draft/README.md) and its [path-specific agent guide](../apps/platform_draft/AGENTS.md).
- Historical implementation context: [`archive/`](archive/).
- Exact 2026-10-15 LiveQA provider recovery evidence: [archived operator record](archive/liveqa-provider-recovery-2026-10-15.md).
- 2026-11-13 simplification and performance audit: [archived audit](archive/simplification-performance-audit-2026-11-13.md).

## Reading and ownership rules

- Read `CURRENT.md`, then at most the one or two owner documents relevant to the task.
- Use headings and bounded ranges for long runbooks and audits. Security, release and historical evidence are on-demand context.
- Do not duplicate current state across runbooks. Link back to its owner.
- Keep engineering documentation in English and product UI copy in Russian. Describe current behavior in present tense; do not append release diaries.
- Keep commands copyable and safe by default; mark mutations and operator gates. Refer to configuration names, never secret values or live personal data.
- Store detailed test, load and deploy output outside Git; record only the current conclusion and report location.
- Follow [documentation governance](documentation-governance.md) for instruction hierarchy, architecture-to-document ownership and maintenance.
- When deleting or renaming a document, update repository links in the same change and run the documentation and skill consistency check. That check validates structure and links; semantic synchronization is reviewed against the owner map in documentation governance.

From `platform/`, run the canonical documentation checks:

```bash
tools/platform_run_quiet.sh "Platform docs gate" -- .venv_platform/bin/python tools/platform_verify.py docs
tools/platform_run_quiet.sh "Platform verification contract gate" -- .venv_platform/bin/python tools/platform_verify.py verification-contract
```
