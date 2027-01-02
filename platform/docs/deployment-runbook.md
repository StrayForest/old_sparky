# Platform deployment runbook

- Status: Active how-to
- Owner: Production operator
- Last reviewed: 2027-01-01

Use this document for the normal immutable release path. CSP mode changes and production browser/live-user evidence are intentionally isolated in [`csp-live-qa-runbook.md`](csp-live-qa-runbook.md); do not load that document for routine releases.

## Preconditions

1. Before merging a PR to `dev`, run the root-owned trusted pre-merge command
   from the Git common directory against its exact head:

   ```bash
   sudo -n /usr/bin/python3.12 -I -B \
     /root/old_sparky/.git/oldsparky-release-prepush/platform_release_premerge.py \
     --pull-request '<PR_NUMBER>' --candidate-sha '<PR_HEAD_SHA>'
   ```

   Read-only mode uses `/usr/bin/gh` for bounded API reads. It checks the installed pin/validator, current `dev`, open PR, exact **E**/**B**/**M** graph, successful Security attempt/status, classifier, route, gates and jobs. For `pull_request` Security success, the trusted `workflow_run` finalizer posts `platform-security-build` at original PR head **E** (`workflow_run.head_sha`), bound to the exact run and attempt; the tested merge **M** remains the classifier and artifact source. A standard PR summary must bind **E**, **M** and that exact run/attempt, use `proof_mode=standard` and `baseline_guard_result=skipped`, and contain `reused_source_security` with `run_id=null`, `run_attempt=null`, `validated_by_baseline_guard=false` (literal Boolean) and `gates=[]`. Fail closed on any mismatch; do not substitute a status at **M** or interpret the null reuse object as baseline proof. The separate baseline-runtime summary keeps its existing provenance contract. PR code stays data-only. Require `status=ready`, exact **E**/**M**, successful Security and `github_write_performed=false`.
   The pre-push hook binds the ticket's `dev` base to the remote old SHA and pushed candidate, then runs the bounded compatibility probe. A missing/pending matching archive-retention companion is allowed; ambiguity refuses. Keep this probe read-only; `--merge` refuses because the merge API cannot atomically bind the reviewed base SHA. Use the guarded exact-base fast-forward after review; never retry ambiguous merges or use an admin bypass.
   Check the exact attempt’s Security jobs against the authenticated route. Expect 22 jobs for docs-only or out-of-scope and 23 for web-only PRs. Full PRs require 26 jobs with four privileged and two web smoke shards. Follow the [matrix checks](test-suite-governance.md). Each disabled matrix must appear once as a completed, skipped job with no steps and the literal suffix `(${{ matrix.shard }})`. Reject any expanded shards alongside it. Require every named shard of each enabled matrix to succeed. Web verification also requires successful build, core and aggregate jobs. Stop on any mismatch, `trusted_security_validator_load_failed` or rejected summary. Verify installed files against the reviewed source SHA and manifest, repair and reinstall only through the documented procedure, then rerun the exact PR and head check. If the exact run/attempt status at **E** is absent or mismatched, stop and repair the source-bound validator. Never copy or substitute a status at **M**.
   Pre-merge and pre-push check metadata and bounded host compatibility only; neither executes candidate code or tests. The exact-SHA `Platform security and build` result is the full-suite authority consumed by AUTO. Require it once for the target; do not duplicate locally or rerun without changed inputs.
2. Start from a clean reviewed commit. For `security_route_class=docs-only`, also run the [docs-only precheck](#docs-only-precheck) before merging. Release metadata records the exact GitHub target SHA.
3. For release-sensitive source, use the root-owned [pre-push procedure](development-guide.md#release-pre-push-publication) with `--publish` and the current remote `dev` SHA.
   The hook checks the actual old SHA. Stop and review any stale base or compatibility refusal before retrying.
   Ordinary app releases require exact-SHA Security and a full deployable, non-fallback classifier. Follow the documented recovery, bootstrap, candidate or docs route for other changes.
4. For host-tools changes, finish C full CI, pin in reviewed P, then pass exact-P Security and read-only `mode=preflight` before AUTO. Provision only after authenticated missing-C refusal. Otherwise verify the installed pin.
5. AUTO starts or reuses one `operation=create` backup per exact Security run, attempt and target SHA. Never dispatch a duplicate.
   Only a strict docs-only no-op may skip the restore-verified receipt. AUTO dispatches the child after both parallel backup and host-tools readiness checks pass.
   A separate probe-gated [operator create](backup-restore-runbook.md#local-verified-backup) grants diagnostics only.
   During AUTO's bounded missing-C wait, its source-bound create still requires backup runtime and all tuple, slot and helper checks. Provision only after [terminal refusal](adr/production-host-tools-provisioning.md#intentional-host-tools-bump-lifecycle).
6. Confirm disk and pointers. The child proves E-to-P compatibility before mutation. After required candidate acceptance, automatic deploy and app-bearing reconcile require the exact [Cloudflare maintenance checklist](cloudflare-production-checklist.md#temporary-deployment-maintenance) route and visitor 503 before the production job. Confirm cover again at handoff. Require successful Public QA, UserQA and cleanup for that release before automatic removal. An open origin or green deployment alone does not reopen public access. The supervisor waits 120 seconds for the canonical lock. A status-73 `release_supervise` marker is ambiguous. Never infer contention, retry or deploy manually.

For a cancelled pre-deploy child, prove no production job started and cleanup passed, verify `dev` and baseline, then rerun full Security (`gh run rerun <RUN_ID>`, never `--failed`) and bind a fresh backup.
Never rerun AUTO or its child. Uncertain writes or ownership require [backup recovery](backup-restore-runbook.md#local-verified-backup).
An AUTO backup-API failure spends its binding. Retain terminal evidence, prove no child, write or slot owner, fix the cause and start a fresh reviewed sequence.

### Docs-only precheck

Set `B` and `E` to the full `base_sha` and `source_head_sha` from the exact trusted `ready` result above. Set `X` to the installed `app_target_sha` verified by fresh [read-only readiness](read-only-production-readiness.md) with `status=ready`. Never infer it from `CURRENT.md`, the verifier SHA or a prior receipt. Candidate-packaging and recovery-bootstrap no-ops both leave the installed baseline and the complete X-to-E range intact.
Run at the root of a clean trusted checkout of current `dev` at B with refreshed `origin/dev` and all three commits available. Treat E only as Git data. Never load PR code.

```bash
set -euo pipefail
test "$(git rev-parse --show-toplevel)" = "$PWD"
test "$(git rev-parse --is-shallow-repository)" = false
test "$(git rev-parse HEAD)" = "$B"
test "$(git rev-parse refs/remotes/origin/dev)" = "$B"
dirty=$(git --no-optional-locks status --porcelain -z --untracked-files=all --ignored=matching | wc -c)
test "$dirty" -eq 0
/usr/bin/python3.12 -I -S -B - "$B" "$E" "$X" <<'PY'
import re, subprocess, sys
B, E, X = sys.argv[1:]
if not all(re.fullmatch("[0-9a-f]{40}", s) for s in (B, E, X)):
    raise SystemExit("invalid commit")
def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args]).decode("utf-8")
git("merge-base", "--is-ancestor", B, E)
history = git("rev-list", "--first-parent", "--max-count=8193", E).splitlines()
if len(history) > 8192 or history[:1] != [E] or X not in history:
    raise SystemExit("unverified baseline ancestry")
def paths(base, *flags):
    return git("diff", "--name-only", "-z", *flags, "--no-ext-diff", "--no-textconv", base, E, "--").split("\0")[:-1]
sys.path.insert(0, "platform")
from tools.platform_ci_classifier import classify
from tools.platform_deploy_baseline import classify_cumulative_baseline, validate_cumulative_reconcile_route
inc = classify(paths(B), event="push", branch="dev", target_sha=E)
route = classify_cumulative_baseline(inc, paths(X, "--no-renames"), expected_target_sha=E)
if inc["class"] != "docs-only" or validate_cumulative_reconcile_route(route) != {"no_op": True, "runtime_required": False}:
    raise SystemExit("stop docs-only merge")
print("docs-only ranges verified")
PY
```

Require exit 0 and `docs-only ranges verified`. Stop on missing evidence, drift or any other route. The child repeats the authoritative checks. If the range is ineligible, use a separate, justified reviewed change through the applicable normal route with all required gates, source-bound backup and proofs. Never substitute a baseline, add dummy changes, retry an unchanged rejection or dispatch manually.

### Stale pull request snapshots

If the same-repository PR merge tree differs from the event, stop. Set `pr`, `run` and `attempt` to the PR number and failed Security run and attempt numbers.
Set `M` to the job's full `TARGET_SHA`. Compare these authenticated read-only results with its `PR_BASE_SHA` and `PR_HEAD_SHA`.

```bash
repo=repos/StrayForest/old_sparky
gh api "$repo/git/ref/heads/dev" --jq .object.sha
gh api "$repo/pulls/$pr" --jq '[.state,.base.repo.full_name,.base.ref,.base.sha,.head.repo.full_name,.head.ref,.head.sha,.merge_commit_sha]'
gh api "$repo/actions/runs/$run/attempts/$attempt" --jq '[.event,.path,.head_sha,[.pull_requests[] | [.number,.base.sha,.head.sha]]]'
gh api "$repo/git/matching-refs/pull/$pr/merge" --jq '.[] | [.ref,.object.sha]'
gh api "$repo/git/commits/$M" --jq '[.sha,[.parents[].sha]]'
```

Require an open same-repository PR to `dev`, one matching `pull_request` association for `.github/workflows/platform-security.yml`, current `dev` **B**, reviewed head **E**, and the exact merge ref **M** with ordered parents **[B, E]**.
If a ref moved, reassess and review the new source. Stop on missing or ambiguous evidence. A rerun cannot repair a stale event.
If the PR still reports an old base while **M** has current parents, close the stale PR with a supersession note and preserve its branch.
[Publish a genuine reviewed correction](development-guide.md#release-pre-push-publication) to that topic without force against current **B**, then open one replacement PR to `dev`.
Recheck the new graph, require independent review, unique successful Security evidence for the new head and the trusted pre-merge check above.

## Normal production deploy through GitHub Actions

1. For a reviewed push to `dev`, `Platform security and build` publishes the `platform-security-build` status and exact classifier artifact with schema/version, target SHA, expected gates and digest.
2. `Platform production auto-deploy` receives the completed workflow event only for a push to `dev`.
3. AUTO validates that exact run's classifier schema, digest, target SHA and non-fallback route before using its `deployable` bit. Candidate-packaging and recovery-bootstrap changes alone grant no deploy authority. Reconciliation permits an app release only for a cumulative deployable full route with every canonical gate, no fallback, a source-bound backup and any required exact-target runtime proof.
   Every deployable full `dev` push runs the exact-source release-runtime fixture. The production child runs the full `platform_build_release.sh` build once after proofs. Security runs that builder only for sensitive/fallback routes and authenticated baseline-runtime proof.
   A storage no-op requires authenticated recovery input and a range wholly in the closed recovery,
   storage and docs sets; it changes no classifier field and authorizes no app
   work. Other ranges need normal release checks. Recovery-bootstrap no-ops may keep `runtime_sensitive=true` in the canonical full-CI manifest; `runtime_required=false` means no app release is needed, and all Security gates still apply. Changes to `platform_production_deploy_supervisor.sh` require a deployable full route and exact-target release, not the recovery-bootstrap no-op. The gate re-reads current `dev` HEAD and refuses a stale successful CI result. Before production credentials are supplied, the job validates the required freshness guard staged from the host-tools SHA authenticated by preflight; missing or partial staging fails with a bounded pre-SSH diagnostic. The separate optional availability probe is staged from the trusted default-classifier SHA, and starts only when its ready, source, path, mode and digest bindings match. Cleanup removes only the exact run-owned staging directory, including after staging or activation failure. Both host-effect steps recheck the required guard path, mode, digest and source binding before any API read or host access. The post-deploy QA sequencer runs from its exact `dev` workflow SHA with isolated Python startup. Its read-only `branches/dev` request uses curl's native `--retry 3 --retry-delay 1 --retry-max-time 15 --connect-timeout 5 --max-time 10` policy: at most three retries for timeouts and HTTP 408, 429, 500, 502, 503, 504, 522 or 524, with a 10-second cap per transfer and no new retry after the 15-second retry window; an already-started transfer can run to its 10-second cap. It does not retry all errors, follow redirects or accept a fallback SHA. A response that remains unavailable fails the AUTO gate; a returned SHA must still exactly match the tested target.
   [`platform_workflow_provenance.py`](../tools/platform_workflow_provenance.py) checks the source run and both status snapshots for exact repository/workflow/run attempt, SHA, event, branch, conclusion, trusted actor, description and attempt URL. The gate retains each raw row and full `creator` from GitHub's paginated [commit statuses](https://docs.github.com/en/rest/commits/statuses#list-commit-statuses-for-a-reference) (`/commits/{sha}/statuses`). It requires `platform-security-build=success` and skips a SHA reporting `platform-production-deploy=success` only with the matching successful deployment attempt's exact bot-authored marker.
   Before child dispatch, the guard revalidates the exact Security run/attempt/source and requires complete, terminal, source-bound pages from that attempt's [workflow-jobs endpoint](https://docs.github.com/en/rest/actions/workflow-jobs), with valid start/completion times. The backup run must have the exact Security ID/attempt/SHA title, start after that Security run began, and preserve its own creation→workflow→job timestamp order. The backup workflow independently waits for Security success and rechecks current `dev` before staging or SSH; it then proves the successful restore-verified receipt. Missing, malformed or incomplete Security or backup jobs abort. `updated_at` remains only a consistency upper bound; event `workflow_run.completed_at` is never a fallback.
   After exact-source routing and host-tools artifact checks, AUTO alone starts or reuses one required `operation=create` producer per Security run/attempt/SHA. Follow the [production backup procedure](backup-restore-runbook.md#production-backup-for-a-normal-release) to verify it. Never race AUTO, redispatch or clear the shared slot. Stop on a missing, failed, cancelled, duplicate or ambiguous producer or a failed or skipped required proof.
   Backup proof and installed host-tools readiness run in parallel. AUTO sets `authorization_probe_before_create=false`. A separately authorized probe-gated operator backup can finish before provisioning using the installed generation and the same source, lock, health and restore checks. It grants no provisioning authority. Dispatch requires both applicable proofs and revalidates current `dev`, exact Security run/attempt/SHA and backup.
4. AUTO dispatches `mode=deploy` for deployable full routes and `mode=baseline-reconcile` for validated candidate-packaging, recovery-bootstrap-only or docs-only incremental routes. Never dispatch either manually. All full reconciliation routes require source-bound backup. The child authenticates the cumulative route before deciding between a permitted no-op and an app release.
   The production workflow authenticates source/caller, the cumulative range, and the active baseline's latest bot-authored deploy marker, attempt URL and successful exact `Deploy production` job. Legacy slugs require root validation, GitHub attempt 1 and passing exact checks. Unknown formats, reruns and ambiguity fail closed.
   Only a strict docs-only route permits AUTO to skip backup and set `no_backup_noop_only`. The child requires both the incremental and full active-app-to-target manifests to have `class=docs-only`, `fallback=false`, exact `docs` and `verification-contract` gates, reason `strict platform/docs-only change` and canonical route paths only under `platform/docs/`. Require `cumulative_no_op=true` and `runtime_required=false` or fail before build/receipt. The recovery-bootstrap skip receipt is separate from the authenticated no-op receipt for the unchanged app.
   `platform/docs/deployment-runbook.md` is itself an exact recovery-bootstrap member, so policy edits use full-gate baseline reconciliation with a source-bound backup; the strict docs-only no-backup route does not apply. The family also includes `platform/tools/platform_cpu_diagnostic_pair.py` as a runner-side diagnostic entry point; it is not imported by application packages. `.agents/skills/platform-storage-retention/SKILL.md` is an approved companion only when a recovery-bootstrap trigger is also present; by itself it stays in the storage-operations route. The exact project-guidance/runtime plus recovery-tooling union has priority over the overlapping recovery-only and storage-recovery family predicates, and requires the same source-bound backup plus baseline-runtime proof. The authenticated no-op applies only when every cumulative changed path remains in a closed family or its named companions/documentation. A cumulative range may also combine only the exact project-guidance/runtime, recovery-bootstrap and candidate-packaging sets plus documentation in the [route table](test-suite-governance.md#ci-route-and-release-authority); this no-op keeps `runtime_sensitive=true` and requires the exact baseline-runtime proof, source-bound backup and baseline-runtime proof receipt. Unknown paths still fail closed, and app/runtime changes use the deployable release route.
   The initial schema-1 `mode=preflight` handoff is a non-executable bootstrap; the shared CI builder accepts only that closed schema, revalidating exact target, classifier attempt, runtime profile, compression, source-bound release slug and artifact path before producing a candidate archive. That archive grants no deployment authority.
   Eligible normal routes set `reuse_required`; the composite fetches only `platform-release-reuse-<classifier_run_id>-<attempt>` from that exact Security run/attempt and verifies API identity/digest before opening. Before any privileged copy of the reuse input, the runner validates the complete canonical archive, checksum, release-identity scan and source-bound manifest against the exact target checkout, then binds SHA-256 for archive/checksum/manifest; all three hashes must match after the root-owned copy, and the root builder independently revalidates before extraction.
   The builder uses a unique mode-0700 `.build-stage.*` directory and checks its full path contains neither source nor target slug/ref; cleanup removes only the exact created directory identity. It leaves generated Next files unchanged, creates fresh per-dispatch `RELEASE.json` identity, and runs `archive-reuse-equivalence` on the canonical member inventory before publication/deploy authorization. The inventory compares exact validated paths and bytes; it normalizes only `RELEASE.json` identity values and a redundant per-member PAX `path` equal to that validated name (or that name plus one trailing slash for a directory). Global and all other PAX metadata remain exact, and Security never repacks a target.
   The input-only Security ZIP contains a max-2-GiB runtime archive plus checksum/manifest, uses `compression-level: 0` and retains 14 days; its outer container allows 64 MiB overhead. Each dispatch publishes a fresh production artifact (14 days, 2,000,000,000-byte outer cap). The sealed E/P bundle preserves each archive's 2,000,000,000-byte cap, caps inputs at 4,000,000,000 bytes plus a 32-KiB origins descriptor and the outer ZIP at 4,000,098,304 bytes (64 KiB overhead), and retains one day without extra compression. Plan about 8 GB (7.5 GiB) per eligible run across those three artifacts plus source-container overhead and small sidecars; check exact metadata, repeated pushes accumulate within TTL, quota/upload failure stays closed, and no host cleanup applies.
   Missing/expired/malformed/mismatched source stops that attempt without fallback. Only while its SHA is still the eligible current `dev` target, rerun the original push Security attempt with `gh run rerun <SECURITY_RUN_ID> --repo StrayForest/old_sparky` (all jobs, not `--failed`) and let AUTO's normal `workflow_run` gate decide; never use Security `workflow_dispatch` or manually dispatch production, and otherwise follow the existing release route. A production run started from `b79824db34b565c1a0ddb8de5f64fe1e7d11bc43` keeps the old full builder and emits no reuse artifact; the first reviewed `dev` push is self-hosting because its exact `release-runtime-real` workflow and local composite action at `github.workflow_sha` require `GITHUB_SHA == TARGET_SHA` and checkout the payload at exactly `TARGET_SHA`. AUTO still dispatches with `ref=dev`; old runs may finish old code, while the new chain consumes only the new exact run/attempt artifact. No manual production edit is needed.
   Production promotes the handoff to `mode=deploy` only after exact source-Security validation, any route-required baseline runtime proof, and required target/baseline candidate and compatibility receipts pass. The target receipt's outer release-artifact digest accepts a bare lowercase 64-hex value or exactly one `sha256:` prefix, then is canonicalized and compared with the receipt. This is separate from the receipt ZIP digest and inner archive digest. Receipt ZIP `artifact-digest` outputs may also be bare lowercase 64-hex or exactly one `sha256:` prefix. The workflow compares each with authenticated artifact metadata and passes the canonical `sha256:<hex>` form to the remote envelope; malformed or mismatched values fail before artifact preparation. For the actual-deployment receipt upload, pinned `upload-artifact` v6 returns bare lowercase hex; production accepts that or one `sha256:` prefix, normalizes to `sha256:<hex>`, and passes all six validated receipt fields to `postdeploy-handoff`. The sequencer checks the exact run/attempt artifact ID, API digest, downloaded ZIP hash and canonical receipt before QA. Malformed outputs fail before the production success marker; no-op and recovery paths do not emit this handoff.
   The strict pinned input guard rejects deploy payloads missing the complete candidate-gate envelope.
5. After dispatch and classifier validation, `build-host-tools` resolves
   exact-source `host_tools_pin.json`, validates
   ancestry/closure and creates the pinned handoff using full history without
   persisted credentials. The environment-approved `host-capability-preflight`
   connects by SSH to verify the exact installed host-tools generation,
   metadata, capabilities and member digests; it is read-only and does not
   transfer the app artifact or write app state. This no-domain host check is
   not application HTTPS/SNI or public-edge acceptance, and a mismatch blocks
   production writes. Source C and its CI do not install C; installed C2
   remains authoritative until the documented C→P provisioning flow completes.
   P pins exact C and builds the source-bound v5 bundle (43 tool files, 45 installed
   members; see the host-tools ADR). Exact-P preflight verifies artifact and
   generation; dispatchers use `/usr/bin/python3.12 -I -B`.
   Host bundle/source bind to `HOST_TOOLS_SHA`; app artifact, provenance,
   migration and receipt bind to `TARGET_SHA`. Read GitHub attempt and artifact metadata as strict UTF-8 JSON. Commit messages may contain Unicode. Reject malformed responses before upload and preserve the canonical ASCII encoding of local handoffs and receipts. Use bounded canonical verification for API artifact ID/name/run/source/digest and downloaded size. An artifact-list `workflow_run.run_attempt` may be absent or null. Require exact name, run ID and head SHA, match any non-null attempt and verify the source attempt independently through GitHub's attempt endpoint.
   If the shared installed-generation verifier reports a nonzero SSH check,
   retain its closed `HOST_TOOLS_VERIFY schema=1 status=failed` line. Its
   `stage` identifies the fixed check (`host_identity`, `generation_presence`,
   `generation_symlink`, `generation_metadata`, `member_metadata`,
   `member_digest`, `inventory`, `capability_self_test` or
   `locked_final_check`). The current member metadata and digest stages each
   cover the complete ordered member batch, including the repeated manifest
   and capabilities checks. `root_digest` and `root_metadata` are historical
   stage names from earlier exact-SHA workflow versions. `ssh_exit_code` is the
   bounded SSH process status, not raw remote output. Status 255 can represent
   SSH transport failure as well as a command exit, so the code alone does not
   prove which occurred. A signal termination reports only its bounded signal
   number. The verifier emits no host, path, argv, stderr or secret data. Use
   the stage to identify the failed check in the existing approved bounded
   host-tools verification evidence. Do not manually rerun a remote command,
   run the runner-side verifier on the host, weaken the contract, change retry
   behavior, or treat the diagnostic as authorization to provision or deploy; the automatic release chain remains the only normal deployment path.
   For installer/evidence/validator changes, **C** is the committed closure;
   P pins that exact C. Before provisioning, require exact-P Security, signed
   preflight and terminal AUTO missing-C refusal. Provision only from that P
   artifact/run/attempt; pass fresh same-P preflight before AUTO retry. If
   strict reuse cannot deploy, withhold backup and follow the host-tools ADR;
   a pin/bundle is not installation proof.
6. Deploy-only builds start after dispatch and classifier validation. Recovery and reconciliation builds also require an authenticated route and any required runtime proof. After host preflight and route validation, isolated target and baseline runners verify the checkout and workflow against the exact reviewed target and prepare PostgreSQL, Redis, Python, Node.js, Playwright and NSS independently of the build. They share only the lockfile-keyed npm download cache. Each runs `npm ci` and uses private browser paths. No-ops skip acceptance. On app-bearing reconciliation, `runtime_required` controls only baseline-runtime proof.
   After the build, `validate-security-provenance` authenticates the exact source Security snapshots. Read-only `seal-candidate-acceptance-inputs` verifies original target and active-baseline artifacts, closed archives, checksums, manifests and source/run origins. It normalizes the builder's bare SHA-256 to `sha256:<hex>` and publishes one attempt-bound ZIP containing only E/P archives and canonical `origins.json`. Its four `Sealed` step names bind the handoff and candidate artifact IDs and digests, the origins file SHA-256 and the Security snapshot digest.
   Each runner waits up to 140 minutes for the exact run-attempt Jobs API to confirm the successful build, provenance, sealer and unique output steps. Missing terminal evidence, failure or ambiguous identities stop acceptance. Before starting journeys, each runner checks the exact handoff ID, API size and digest, run/attempt/head SHA and raw ZIP hash, then the closed members, authenticated origins and release manifests. The handoff digest may be bare or prefixed. Baseline also revalidates the original artifacts and proves migration compatibility. The required aggregate compares both results against direct sealer and Security outputs before production can consume the exact source-bound receipts.

   Baseline compatibility accepts an exact same-head inventory with its existing single E run, or one exact additive direct-child migration. For that migration route, E first passes all ten journeys on E's own head, P applies its migration to that same disposable database, and the same E archive then passes all ten journeys and cleanup on P's head without running E Alembic. The baseline job keeps one PostgreSQL service for the full E→P→E sequence and uses separate Redis 7 services for the initial and preserved E runs, bound to loopback ports 6379 and 6380 respectively. Both Redis services use DB 15 for the application, with Celery broker and result databases 14 and 13 on the selected phase service; the second service preserves the empty-Redis cold-start check without flushing or scanning the first. The runtime proof is a local runner output bound to the exact baseline gate receipt, P archive and migration heads, job PostgreSQL service, database OID and second E report/cleanup; it is consumed by `platform_candidate_baseline.py --runtime-proof` and is not published as a separate artifact or accepted as a workflow input. Production promotion requires the proof validated inside the baseline compatibility receipt. Multiple heads, rewritten revisions, non-direct changes, a changed database binding or incomplete cleanup stop the route before promotion.
   The E baseline-gate receipt records exactly five journey counts (`total`, `passed`, `failed`, `skipped`, `flaky`) and requires `flaky=0`. The embedded runtime proof records the four deterministic counts it can establish (`total`, `passed`, `failed`, `skipped`); it must not be normalized into or substituted for the gate receipt.
   Before transfer or DB/host writes, require exact target and baseline receipts, all ten target journeys, and the baseline compatibility receipt. For identical E/P Alembic inventories, the baseline receipt proves one E run on the shared head. For a single direct P child, require the bound runtime proof showing E on E's head, P's migration on that same database, then E's ten journeys and cleanup on P's head without E running Alembic. Both routes require fixture absence; the runner has no production credentials. C stores root-owned mode-0600 receipts at
   `shared/candidate-acceptance/<slug>/<receipt_sha256>.json`; moved `dev`
   aborts. Pre-journey failures emit only closed `stage`/`reason` codes; use them with the exact attempt-bound job to identify the precondition. See [test-suite governance](test-suite-governance.md) for bindings and privacy rules.

   If original E `e587696c3e320ae32484d5b3ba826b94745af5ec` has expired, acceptance can use only its pinned prior GitHub chain while GitHub retains the pre-expiry artifacts.
   The verifier checks the original producer and prior jobs, exact artifact IDs/digests, closed ZIPs, receipts and unchanged E manifest; it reruns baseline journeys. On the baseline job's second check, the current handoff must carry the exact pinned E origin and archive bytes. Its new P origin is checked separately against the current run's GitHub artifact metadata; the pinned chain independently checks its earlier P receipt and artifacts.
   A 404 only selects this full chain after recorded expiry and grants no authority alone; errors, missing artifacts or mismatches fail closed. Local ZIPs never authorize.

The baseline candidate-acceptance job explicitly removes every fixed file it creates in its runner-temporary root, including the local runtime sidecar `runtime-compatibility.json`; it deletes manifest-named archives and generated child directories, then requires the root to be absent.

### Recovery-bootstrap baseline reconciliation

This automatic-only route binds exact source/caller attempts, pinned baseline and first-parent `dev` ancestry. Bootstrap-only is a no-op. Deployable routes
require canonical gates and any target runtime proof. The locked supervisor
rechecks identity, pending state and `dev` before work or writes. Never dispatch
its proof manually; see the [baseline-reconcile ADR](adr/recovery-bootstrap-retained-abort.md#authenticated-baseline-reconciliation-for-bootstrap-only-source-ranges)
for route and finalizer rules.

### Non-deployable pull-request host-tools candidate

The trusted `Platform host-tools candidate` workflow is evidence-only for an
open, non-draft same-repository PR targeting `dev`. It runs validators from
trusted `dev`, treats PR head **E** only as data, and emits a closed,
non-deployable artifact only for a novel pinned generation **C**. Production
does not consume its artifact prefix. Never use it to dispatch, provision or
deploy; see the [trusted PR candidate contract](adr/production-host-tools-provisioning.md#trusted-pull-request-candidate-handoff)
for the exact source, ancestry, artifact and refusal rules.

The trusted finalizer sets status only for the exact attempt. If absent, inspect
that run after five minutes; an authorized maintainer may post failure only.
Never post success manually.

The internal `baseline-runtime` proof binds status to the latest attempt; never
post it manually ([baseline-reconcile ADR](adr/recovery-bootstrap-retained-abort.md#authenticated-baseline-reconciliation-for-bootstrap-only-source-ranges)).

The dispatch guard validates closed inputs before host access and SSH handoff;
unknown or leftover exports fail closed.

Production SSH requires pinned host keys; fresh scans and `known_hosts` share
a fail-closed parser with no TOFU fallback. See the [security runbook](security-runbook.md).

Do not manually dispatch normal deployment. Monitor the exact target SHA:

```bash
gh run list --repo StrayForest/old_sparky --branch dev --limit 10
gh run watch <run-id> --repo StrayForest/old_sparky --exit-status
```

Bind the release and wheelhouse to the exact commit, GitHub artifact identity, digest and downloaded bytes before transfer. Use only reviewed `HOST_TOOLS_SHA` for host control. In `Revalidate host-tools contract before production side effects`, require the downloaded handoff’s `source_ref=refs/heads/dev` and `source_digest=target_sha=TARGET_SHA`. Before replacing that file, match its SHA-256 to the JSON member extracted from the separately authenticated ZIP. Verify the full producer and tool contract. Stop on missing, duplicate or mismatched evidence. Never reconstruct missing proof from a job output. Record run URL/ID, target SHA, release slug, smoke result and host-tools SHA in the receipt. The VPS validates the artifact without checking out source or resolving dependencies. Before quiescing services, the supervisor extracts the authenticated artifact to `/tmp/old-sparky-release-bootstrap.<six-characters>/<release-slug>` and passes that release to the host-tools deploy child as `--bootstrap-release`. The child validates its canonical path, ownership and artifact identity before proceeding. Rejection leaves the public gate and active release untouched.

For a failed candidate gate, inspect only `/var/tmp/oldsparky-release-diagnostics/<run-id>-<attempt>/candidate.json` and `candidate.stderr`. Bind the metadata to the exact child run/attempt/source/slug and require `capture_state=complete`, `stderr_truncated=false`, and at most 65,536 stored stderr bytes before interpreting it. The closed `RELEASE_DEPLOY_DIAG` stages are `archive_checksum`, `acceptance_binding`, `quiet_preflight`, `public_gate_close`, and `health_monitor`; the latter phases are `admission_state`, `preopen_baseline`, `preopen_start`, or `preopen_proof`. `public_gate_close` phases are `tool_missing_or_unsafe`, `transaction_parse`, `gate_receipt_parse`, `close`, `bind`, or `verify`; the opt-in `RELEASE_GATE_DIAG` phase further identifies the helper boundary (`close_precondition`, `transaction_precondition`, `close_receipt_parse`, `close_transaction_binding`, `active_vhost_validation`, `nginx_generation_inventory`, `close_intent_write`, `snippet_write`, `maintenance_vhost_write`, `nginx_config_test`, `maintenance_dump_check`, `nginx_generation_replace`, `closed_generation_verify`, `closed_receipt_write`, `verify_closed_precondition`, or `verify_closed_generation`). These markers identify where the check failed, not whether partial gate changes occurred. `RELEASE_GATE_PRIVATE_DETAIL` contains a bounded base64 detail captured only in the root-owned, mode-0600 host diagnostic file; decode it only from that exact private capture and never copy it to a public job log or report. Missing, duplicate, malformed or truncated diagnostics remain unknown; preserve host-local files privately and do not infer mutation state from a missing marker. Do not replay `close` or `verify-closed` manually; follow the transaction recovery procedure for the recorded phase and verify current gate/systemd state using its read-only checks. Candidate-stage phases are `stage_candidate_precondition`, `stage_candidate_binding`, `stage_candidate_acceptance`, `stage_candidate_config`, `stage_nginx_config_test`, `stage_nginx_effective_dump`, `stage_nginx_reload`, `stage_nginx_worker_drain`, `stage_closed_origin_probe`, `stage_private_origin_probe`, and `stage_receipt_write`; they appear only in the bound root-owned capture. Missing phase means unknown: preserve the transaction and do not replay `stage-candidate-public` or `verify-closed`. Rollback `prepared` accepts a candidate vhost only after exact forward receipt/journal, P acceptance/release, rendered/installed Nginx files and closed gate revalidate; otherwise maintenance checks remain.

When a new install begins with the prior release's `opened` or `baseline-restored` gate receipt, the guarded state machine revalidates that receipt and closes the gate for the current transaction before binding the close to `.release-operation.json`. A matching `closing` receipt resumes that close; a `closed` receipt proceeds to exact transaction binding and verification. Unknown receipt states fail closed. Do not manually edit the receipt or gate snippet.
If that close refuses before changing the opened receipt, the current process may discard only its newly created `quiesce-pending` record after it revalidates the open receipt, snippet and vhost identities, unchanged pointers, empty systemd job queue, and the captured active/enabled service and timer snapshot. This path does not restart services. A resumed record or any changed gate, marker, pointer, job queue or runtime snapshot uses ordinary retained-state recovery; preserve its receipts and follow the recovery procedure below.

Archives may carry `deploy/python-venv-policy.json` with `require_proven_reuse`
or explicit `require_fresh_venv`. Reuse proof/space refusal aborts before
replacement; fresh venv is only for a reviewed dependency change, with bounded
builder/wheelhouse evidence and no reuse fallback. Preserve the base free-space
floor plus measured allocations; never override thresholds or prune manually.
For a capacity refusal, use the exact-target storage diagnostics and reviewed
cleanup procedure in the [operations runbook](operations-runbook.md#retention-and-disk-safety).
Fresh install disables pip cache, puts `TMPDIR` inside the new venv, caps actual venv allocation at builder allocation plus 128 MiB and rechecks the base floor before transaction exchange. The old venv and rollback snapshot remain protected through activation.
Missing policy retains legacy behavior only for historical artifacts; neither explicit policy falls back after proof or capacity failure. Strict reuse follows a bounded, cycle-checked unchanged-release chain when no origin receipt exists, then writes an exclusive root-owned mode-`0600` receipt binding releases, shared-venv device/inode, freeze, wheelhouse and activation digests; later unchanged releases validate it without retaining the origin.

The production Alembic wrapper allows only `upgrade head`; its candidate-bound
revision check and repair path are read-only until their receipt-bound phase.
The migration guard validates authenticated candidate helpers and source files
before quiescence. It repairs only the reviewed partial-0051 states and never
downgrades. See the [migration guard ADR](adr/candidate-forward-migration-guard.md).

Migration is bounded to 300 seconds overall, with 30-second database command,
connect, statement and lock limits. A timeout retains `migration-pending`;
inspect and resume or abort through the release state machine, never retry or
downgrade.

The read-only health gate has a 55-second probe budget inside `TimeoutStartSec=90s`; timeout is failure, never readiness. Before quiescing an existing release, the lock-held admission check waits up to 100 seconds for an active monitor and requires its latest invocation to have succeeded, the timer to be enabled and waiting, and no queued monitor/timer job. Failure aborts before gate closure; a clean first install skips admission because its captured systemd baseline is inactive and disabled. After host smoke, with the gate closed, the controller waits up to 205 seconds for a settled monitor/timer state, binding `LastTriggerUSecMonotonic` and `NextElapseUSecMonotonic`. This budget covers the 10-second near window, 30-second randomized delay, 15-second accuracy, 90-second unit timeout and 60-second margin. It waits for a tick due within 10 seconds or already triggered but not yet started, and reuses only a successful timer run whose invocation began after smoke. A failed invocation started before the smoke boundary may be followed by the required fresh check; a failed invocation started after that boundary is fatal. Otherwise the controller performs exactly one bounded `systemctl start deadlock-health-monitor.service`, then verifies a new invocation ID and monotonic start/exit times, success status, idle service, active timer, empty relevant job queue and unchanged last-trigger value. A changed trigger or ambiguous overlap fails closed, even after a successful long-running check. This conservative rule may retain a deployment when a timer tick overlaps the explicit check. There is no automatic second start in the same controller execution. After correcting the cause, an operator may use the existing documented same-transaction `--resume` procedure, which still runs ordinary strict gate validation. Resume with an already-open receipt skips this extra start and uses the ordinary `open` path, which repeats runtime/proof validation and re-closes on failure. Never reset the service result, restart the service or timer, or invoke the helper directly. Failures expose only the fixed `health_monitor` diagnostic phase.

For `preopen_baseline`, inspect `LC_ALL=C systemctl show --all deadlock-health-monitor.timer --no-pager --property=LastTriggerUSecMonotonic,NextElapseUSecMonotonic`. Each value must be `0` or a duration in strictly descending units. Only the final component may have a fraction, with 1–6 digits for seconds or 1–3 for milliseconds. For example, `613.921ms` is exactly 613,921 microseconds. `NextElapseUSecMonotonic=infinity` can occur transiently while the timer is active/running and the service is activating/start. The pinned controller rejects it and retains the transaction. Let the invocation settle naturally. Require a successful idle service, active/waiting timer, finite trigger and next elapse and no queued jobs before considering the documented same-operation resume with every eligibility check repeated. Stop on malformed values or excess precision and retain the transaction for diagnosis. Never round a timestamp or retry the monitor to obtain a different reading.

Read `LC_ALL=C systemctl list-jobs --no-pager --all` as a complete table. The terminal count (including `1 jobs listed.`) must match every row. Unrelated jobs do not block monitor admission, but protected recovery still requires an empty queue. Stop on malformed or incomplete output and on any unresolved job for the monitored service or timer. Never cancel jobs to obtain admission.

### Manual workflow fallback

`Platform production deploy` keeps `workflow_dispatch` for diagnosis or a reviewed current `dev` HEAD; it is not the normal release path.
`mode=deploy` requires exact-SHA security success and a deployable classifier; provide its
source `run_id`/`run_attempt`. `mode=baseline-reconcile` is automatic-only;
`mode=preflight` performs no install.

`mode=recovery-deploy` is a separate operator exception for exact failed
attempt **R.A** proven by its bounded private plain-text job log to be the report-only invalid-marker case. Dispatch
against current reviewed **T** with exact failed and successful source-security
run/attempt pairs and `report_only_confirmation=RECOVERY_DEPLOY_REPORT_ONLY_INVALID_MARKER`.
All full security jobs, both real runtime jobs, the closed bootstrap classifier,
cumulative no-op check, **S11** baseline and lock-held tuple recheck are required.
It performs a fresh ordinary **T** build/install; only new **T** success is green and **R** remains
failed. Never rerun **R** or invoke an installer.
See the [recovery-bootstrap ADR](adr/recovery-bootstrap-retained-abort.md#operator-recovery-deployment-for-a-report-only-invalid-marker)
for the exact evidence and tuple contract.

For a host-tools closure change, require exact-C full Security. The fixed predecessor exception uses the [committed predecessor procedure](deployment-runbook-predecessor-attestation.md#c-bootstrap-context). C's AUTO may
terminally refuse strict old-pin resolution before dispatch; verify no mutation
and never force a no-op. On P, require exact Security and a separate
   `mode=preflight` that builds C. Verify its exact run/attempt, successful builder
   job and steps, artifact API identity and outer digest, then compare the closed
   inner bundle's bytes and modes with C selected by exact P. Let the original AUTO finish only
with the authenticated missing-C host-readiness refusal; its backup must pass
and no child, transfer, write, live waiter or transaction may remain. Provision
using only that exact P artifact/run/attempt, require fresh same-P preflight,
then retry all jobs once on the original AUTO. Revalidate Security and backup; never provision from AUTO or while active. The
[host-tools ADR](adr/production-host-tools-provisioning.md) defines the exact
artifact and failure evidence. Never rerun a child or manually deploy. For an
uncertain rerun request, retain its marker/log and follow the ADR's two-snapshot
procedure. Do not run `platform_build_release.sh` or `platform_release_deploy.sh` directly for a normal release.
They are workflow implementation details; direct server execution is limited
to recovery or rollback required by the assigned task. Do not request separate
approval; retain all source, receipt, lock, health and evidence guards below.

### Legacy renderer transition

Pre-install supervisor, candidate and nested Alembic checks accept the verify-only
`--allow-legacy-api-web-transport` flag only for the exact former API bytes
with canonical `fetch|node`; ownership, mode, links, parser, web and worker
checks stay strict. It never writes. Installer regenerates envs; post-smoke stays strict.

### Service preflight recovery

Use this only if `deadlock-web` is unhealthy or exceeded the unchanged 1 GiB
post-QA memory guard. The locked workflow refuses pending work, restarts only
web and verifies HTTP 200. Do not weaken the guard or run an installer; follow
the [service recovery runbook](service-recovery-runbook.md) for proof details.

```bash
gh workflow run platform-production-service-recovery.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f confirmation=RECOVER-DEADLOCK-WEB
```

After recovery, deploy the same reviewed `dev` SHA with this explicit fallback
and its exact successful Security run/attempt:

```bash
gh workflow run platform-production-deploy.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f mode=deploy \
  -f runtime_profile=ready-vote-static-8 \
  -f classifier_run_id=<SECURITY_RUN_ID> \
  -f classifier_run_attempt=<SECURITY_RUN_ATTEMPT>
```

The workflow rechecks run identity and commit status. Web recovery does not
change the active release, data or Nginx; use its bounded failure marker with
the receipt/journal. For API/worker recovery, follow the [service recovery runbook](service-recovery-runbook.md);
for LiveQA bytecode drift, use [payload repair](liveqa-payload-repair-runbook.md).
New releases still need automatic deployment, backup and candidate acceptance.

## Release state, activation and recovery

The installed C host-tools generation owns dispatch, routing, install and
rollback; the app archive supplies no controller scripts. P supplies separate
target and E receipts; C rejects deployment before host mutation until they are
present and validated. C stores them under
`shared/candidate-acceptance/<slug>/<receipt_sha256>.json` as root-owned
mode-0600 files. The trusted workflow binds the original baseline through
`PLATFORM_BASELINE_SOURCE_SHA`, `PLATFORM_BASELINE_ARTIFACT_SHA256`,
`PLATFORM_BASELINE_CI_RECEIPT_PATH` and
`PLATFORM_BASELINE_CI_RECEIPT_SHA256`.

After P activates the acceptance path and the verified C generation is
provisioned, C records the transaction and closes Nginx under
`/run/lock/oldsparky-platform-release.lock`. It proves the gate is closed and
old workers drained before quiescing or changing venvs, pointers or static
assets. A failed close may leave an unused snippet while E still serves;
retain state and use the recovery workflow. Do not edit Nginx files manually.
The E-to-P compatibility gate accepts identical Alembic inventories or one
direct additive P revision whose parent is E's head and whose existing E
revision bytes are unchanged. For a direct child, the isolated baseline job
proves E on E's schema, applies P's exact migration in the same disposable
database, and reruns the E application on P's schema with E migrations
disabled. It binds the database service, name, schema and OID across both E
runs and the migration, and requires cleanup after each run. Missing, multiple,
rewritten, non-direct or divergent revisions fail closed. A fresh database is
not rollback evidence.

C stages the archive, starts the actual API/web/worker and required timers with
final production settings behind the closed gate, then validates and reloads
the installed Nginx config while closed. Its readonly private Host/SNI probes
at `127.0.0.1:8443` cover API live/ready/fixed root and bounded nonhydrated web
root/static content; final service settings, worker ping, timers and closed
gate are bound to the same transaction. C opens only the fixed gate snippet
after all checks. Success requires the exact final line
`RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment release_slug=<exact-slug> source_sha=<exact-full-SHA>`
and independently verified root-owned mode-0600 opened
`.release-public-gate.json`, `.candidate-host-gate.json` and CI receipt tuple.
The opened receipt pins the host-proof SHA; rotations remain at
`shared/candidate-host-evidence/<sha>.json` or
`shared/baseline-current-host-evidence/<sha>.json`, resolved only by that SHA.
The supervisor performs no legacy profile/restart/health mutations after that
marker. Any missing, failed, skipped or malformed proof retains recovery state
and leaves the origin closed. If close cannot be reproved after a failed
open/reclose, C stops only its dedicated `nginx.service` and verifies public
listeners absent.
Failed-open recovery persists root-owned `shared/.release-public-gate-reclose.json` before changing the snippet; it binds the closed Nginx generation to the unchanged gate receipt. Recovery validates it; never edit or remove the marker.

Production takes release before retained-load; storage follows the same order. Rollback and recovery hold release through restoration/readiness. Unit-file preparation does not activate services or timers; initial-install activation is a separate receipt-bound step behind the closed gate. Never print service environments or secrets.

If candidate activation fails, the workflow retains the receipt and records read-only filesystem, inode, mount and API sandbox facts, a sanitized systemd snapshot, and the last three minutes of API, worker and web journals.
If no complete `RELEASE_DEPLOY` marker is accepted, it emits `RELEASE_REMOTE_DIAGNOSTIC` for `pre_ssh_dev_head`, `remote_dispatch` or `marker_validation`. One exact diagnostic preserves its closed reason (`missing_marker`, `invalid_marker` or `oversized_marker`), child/dispatcher exits, observed bytes (513 means at least 513), and runner stdout/stderr counts. A transport drop before any marker can instead report `stage=remote_dispatch reason=transport_lost_without_marker`; `ssh_rc=255` with zero stdout does not establish whether the remote command stopped, committed or left a pending transaction. Malformed/duplicate diagnostics map to `remote_failed_without_marker` or `marker_missing_or_invalid`; freshness errors map to `dev_head_probe_failed` or `dev_head_mismatch`. Child output/stderr stays private; `ssh_rc` is local SSH/timeout status or `unavailable` before SSH. Valid deployment markers remain authoritative.

For `mode=deploy` only, a missing remote marker may trigger the read-only `host-verify-opened-release` check when the dispatcher emitted exactly one canonical `RELEASE_REMOTE_DIAGNOSTIC` for `missing_marker` with zero observed child bytes, no stderr and a matching nonzero dispatcher/SSH exit, or SSH returned `255` with zero stdout and no remote diagnostic. In the latter transport case, bounded nonempty stderr stays only in the mode-0600 job-local temporary file and does not authorize or prevent the check. The single mutating SSH command sends server-alive probes every 15 seconds and tolerates 12 unanswered replies (about 180 seconds), under its existing 2100-second timeout; this only reduces brief transport failures. The workflow never repeats `production-deploy`.

The host independently verifies the current deploy and classifier runs and attempts, release source, slug and `RELEASE.json` digest, candidate artifact and acceptance receipt, baseline release and receipts, and compatibility digest.
Under nonblocking shared release and retained-load locks, it checks current/previous pointers, pending markers, opened gate and host proof, systemd configuration and runtime, and bounded API live, API ready and web-root health. It rechecks pointers and pending markers before returning.
Only the exact bounded success line for this run, attempt, slug and source qualifies. After successful cleanup, the workflow records `reconciled` and uploads the closed actual-deployment receipt and separate reconciliation evidence.

This path rejects explicit `RELEASE_DEPLOY status=failed`, invalid/duplicate markers, malformed/oversized proof, failed host checks and arbitrary opaque stdout. SSH exit `1` with `122` unclassified stdout bytes does not qualify even if a later live query appears healthy. The deployment remains failed: do not retry the child, call an installer, infer success from the current pointer or publish a success receipt. Preserve the exact workflow attempt; use [read-only active-release verification](read-only-production-readiness.md#post-deployment-active-release-verification) only with its supported authenticated inputs. A verifier refusal `active_release_gate_projection_binding_invalid` intentionally combines a gate that is not open with a candidate source/path mismatch; it does not identify which predicate failed. Keep the active release and gate state unresolved until receipt-bound recovery or another supported observation proves them. Availability-probe samples are time-specific HTTP observations and do not replace release-phase evidence or prove deployment completion.

For unresolved transport, retain only the exact deploy run/attempt and failed job/step, accepted marker or remote diagnostic, and API-verified identity, size and digest for deploy-input, host-tools and timing artifacts; verify those bindings before opening artifacts. Keep timing `external_availability` separate from `release_phases`: missing phases and HTTP samples do not establish release state. Never infer pointer, gate, process or rollback state from SSH 255 or workflow conclusion, and keep the combined gate-binding refusal unresolved. Use the [bounded state projection](read-only-production-readiness.md#unresolved-transport-bounded-state-projection) only as an observation. Resume only after the durable `host-smoke-passed` transaction, closed gate and exact receipts are independently proven, using the same-operation high-level `--resume` below; do not start a new install or use generic recovery.

The historical P deployment `49409072065/1` (source `1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c`, release `gha-49409072065-1-1b3b150bd0b6`, baseline E `e587696c3e320ae32484d5b3ba826b94745af5ec`) is a separate fixed incident: SSH exit `1` and 122 opaque stdout bytes fail the automatic recovery allowlist, and its GitHub conclusion remains failed. Its exact `host-active-predecessor-proof` attests only that the fixed P release is the committed host predecessor with reviewed retained evidence; it does not reconstruct the missing closed-receipt preimage or change that conclusion. Follow the [committed predecessor attestation](deployment-runbook-predecessor-attestation.md) only for that P tuple.

### Exact 3d failed-handoff baseline attribution

Only a fresh normal AUTO `mode=deploy` child may materialize baseline input from exact failed deploy `50394990144/1`, source `3d318f1f52e6f8b8bc0134d33690259881d620fe`, release `gha-50394990144-1-3d318f1f52e6`, whose sole failed step was `Validate actual-deployment handoff outputs`. It requires the exact current active-release host proof (healthy, no pending operation, no write), the current child’s bound Security/AUTO/backup tuple, and original deployment receipt, host-tools and release artifacts; the sealer rechecks failed job/step, API artifact identity, archive digest and `RELEASE.json` against that proof. The old run remains failed and earns no deploy-success or QA credit; any missing, expired or mismatched evidence stops without fallback. To continue, use the reviewed normal `dev` push and allow its exact Security→AUTO→backup→child chain; never manually dispatch production. This exception does not apply to reconcile, recovery or another predecessor.

### Exact f39 recovered-deploy baseline attribution

Only a fresh normal AUTO `mode=deploy` child with the exact active f39 identity may materialize the original baseline from failed deploy `50444038280/1`, source `f39fc992c2b7279b4debf162111f9e2db16dad27`, release `gha-50444038280-1-f39fc992c2b7`. Host preflight runs the pinned installed read-only verifier and binds current f39, previous `9ba1ff0dd89f4bcd3dc12f8899d7b6b56f55bc25`, open gate, healthy services and no pending write to the failed producer evidence. The sealed proof binds the exact failed `Deploy production` job and sole failed `Run production preflight or deployment` step, current child Security/AUTO/backup tuple, old release artifact, target/baseline acceptance artifacts, candidate and host-tools handoffs, and absence of an actual-deployment receipt. The sealer authenticates that proof for the current child, then checks the exact release artifact ID/digest, closed archive and `RELEASE.json` hashes before accepting it as baseline input. The old run remains failed and earns no deploy-success or QA credit. Any missing, expired or mismatched proof/artifact stops without fallback. Continue only through a reviewed `dev` push and its normal exact-SHA Security→AUTO→backup→child chain; never manually dispatch production or apply this attribution to reconcile, recovery or another predecessor.

### Exact 1e61 recovered-deploy baseline attribution

Only a fresh normal AUTO `mode=deploy` child may materialize baseline input from failed deploy `50467095394/1`, source `1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8`, release `gha-50467095394-1-1e61fea42e5d`, whose sole failed step was `Run production preflight or deployment`. Host preflight must use the exact current reviewed C host-tools verifier and prove active 1e61, previous f39, healthy services and no pending write; it must not require the historical active 1e61 release to have been installed with C. The incident proof keeps the old 5bb application host-tools pin separate and composes the exact nested f39 baseline proof. The sealed proof binds the failed `Deploy production` job, current consumer target/Security/AUTO/backup tuple, host verifier generation, nested f39 proof and original release, acceptance, backup and host-tools artifact identities. The sealer rechecks the exact job and sole failed step, artifact API identities, archive and `RELEASE.json` hashes, and absence of an actual-deployment receipt before using 1e61 only as baseline input. The original run remains failed and earns no deployment-success or QA credit. Missing, expired or mismatched evidence stops without fallback. Continue only through a reviewed `dev` push and its ordinary exact-SHA Security→AUTO→backup→child chain; this attribution is deploy-only and does not apply to reconciliation, recovery or another predecessor.

### Recovered 4ed, c7, a8b, 2a9 and 893 deployment baselines

Only a new automatic `mode=deploy` child after a reviewed `dev` push, exact-SHA Security, AUTO and a source-bound restore-verified backup may use one of these [fixed profiles](../tools/platform_incident_deploy_baseline.py). Require the exact first-parent source and active release, successful immutable build and acceptance, and the sole failure at step 26 of the indicated deployment job. The workflow runs the pinned read-only verifier afresh to confirm an open gate, the previous release, matching manifests and receipts, healthy services and no pending transaction. Before ordinary acceptance the sealer authenticates this attempt’s proof, the original jobs and artifacts, skipped QA, absence of deployment-success receipts and the archive and manifest digests. Stop on any mismatch or expired evidence. The workflow removes temporary proofs on exit. Never retry the original deployment or dispatch manually. The failed run receives no deployment or QA credit.

- **4ed** requires source `4ed8305f2ac9cbb49a105ba18439971bf7450a9c`, active `gha-50900925906-1-4ed8305f2ac9`, deployment `50900925906/1`, job `157125803064` and archive `17479589395`.
- **c7** requires source `c7ecad385add59c2fcad73e4f60d3a9904c072d7`, active `gha-52040346712-1-c7ecad385add`, previous `gha-52013887828-1-c37db2320a44`, Security `52038948425/1`, AUTO `52040122715/1`, backup `52040162737/1`, deployment `52040346712/1`, job `160909901509` and archive `17948730257`. Required evidence expired at `2026-12-28T01:49:49Z`.
- **a8b** requires source `a8b599d7ce5c342b7433d5d9e35b3835e6631f9f`, active `gha-52417854640-1-a8b599d7ce5c`, previous `gha-52374502110-1-933a445325a9`, Security `52415998278/1`, AUTO `52417549376/1`, backup `52417592898/1`, deployment `52417854640/1`, job `162149383796` and archive `18100544651`. The complete verifier result must match the recovered operation. The first required artifact expires at `2026-12-30T00:33:50Z`.
- **2a9** requires source `2a9e17dd6d5cb24e3deec6b252908b00443d576f`, active `gha-52730588491-1-2a9e17dd6d5c`, previous `gha-52642119062-1-f8eedbd95c48`, Security `52728920801/1` (26 jobs), AUTO `52730158911/1`, backup `52730250406/1`, deployment `52730588491/1`, job `163207624151` and archive `18231683674`. Require the complete verifier output for the recovered operation and all eight original deployment artifacts. The target gate uses schema 1. Both the previous release gate and migration proof use schema 2 and must bind the same test database and the single direct child `20261228_0060` → `20261228_0061`. The deployment input expires first at `2026-12-31T10:26:24Z`.
- **893** requires source `893d65cb1f03e6910fecfe8bf4f4a5d5349da545`, active `gha-53134487318-1-893d65cb1f03`, previous `gha-53058530331-1-6fe4d7017c3e`, Security `53133496583/1` (26 jobs), AUTO `53134283959/1`, backup `53134320830/1`, deployment `53134487318/1`, job `164540286990` and archive `18399521966`. Require the complete read-only verifier result for the recovered operation, all eight original deployment artifacts and all 20 jobs, including successful maintenance route guard `164540183087`. Both acceptance receipts and the compatibility proof use schema 1. Require the same 63 Alembic revisions at `20261231_0062` in both releases. The first required deployment artifact expires at `2027-01-02T11:51:48Z`.

#### Public fixtures during retained maintenance

The 80-minute production job uploads the verified archive once with a 1200-second deadline. Preparation, provenance and checksum each have 300 seconds. On timeout (exit 124), confirm the deployment step was skipped and the prior release is still active. Keep [maintenance](cloudflare-production-checklist.md#temporary-deployment-maintenance) in place. Never reuse partial uploads, retry manually or bypass the Worker.
For installed `gha-53270184348-1-75f96f00966b`, [verify unchanged cover](cloudflare-production-checklist.md#verify-and-recover), terminal successful deployment `53270184348/1`, failed sequencer `53271352760/1` and no active QA children. Confirm `53274755443/1` failed both candidate jobs before production mutation. Only attempt 1 of the automatic `mode=deploy` successor after reviewed `dev` merge, exact-SHA Security, AUTO and verified backup qualifies. Both jobs must derive first parent `43a80b0511078639d18a9fa8aedf1fe5f2dffd0e` from the target and verify sealed archive origins against the [pinned installed baseline](../tools/platform_candidate_acceptance.py), new deployment and served role.
Fetch the live patch index first. HTTP 200 requires all four live details. Only the exact maintenance JSON, headers and HTTP 503 owner `53270184348.1.75f96f00966be913eb0dae949021d099e9050e87` before `2027-01-02T17:41:47Z` permit the [captured index and four details](../tests/fixtures/r893-public-content/patch-index.json). Require both live PNGs and reproduce both historical public manifest digests from `53174942996/1` receipt artifacts `18416341069` and `18415828735` before writing fresh manifests for this run and served source. On expiry or mismatch stop, retain cover and check [fetch diagnostics](test-suite-governance.md#candidate-public-fixture-verification). Require all journeys, workspace cleanup and release gates, then [automatic QA and cleanup](csp-live-qa-runbook.md#automatic-post-deployment-qa-and-explicit-diagnostics) before reopening.

### P9 predecessor-only baseline materialization

Only the P12 workflow may materialize baseline evidence for exact failed P9 run `49858464650/1`, source `7e8168244bda2cbe713f047c9b6273a0f47d8a8c`, release `gha-49858464650-1-7e8168244bda`, its exact `RELEASE.json` digest, and `Deploy production` job `153646334832` with sole failed step `Run production preflight or deployment`.
Require exact P9 release artifact `17028336865`, deploy-input bootstrap `17028182894`, C17 host-tools bundle/handoff `17025984752`/`17029655204`, candidate receipt `17030025837`, and baseline receipt/compatibility artifact `17028747946`, each with fixed name, API digest, size, source, run and attempt. Authenticate candidate-acceptance-inputs artifact `17030030827` by exact API metadata only; do not download its 148 MB archive. Require the reviewed C17 P9 no-write proof and an independent authenticated current C19 `host-release-baseline` check for exact source, slug, manifest, links, active pointers and `pending=false`.
The C17 proof attests only its read-only check; C19 proves current host state. P9 remains failed and this grants baseline materialization only, without deploy-success status, actual-deployment receipt, deployment or host write. Later candidates still require normal exact Security, source-bound backup, host preflight, acceptance and install proofs. P1 remains bound to its exact tuple; a partial P1 match is not P9. Missing or mismatched evidence fails closed. Never invoke the workflow-only verifier directly or infer deployment success from either read-only result.

On every exit, the workflow removes the transient deploy input, remote stdout and stderr logs, reconciliation logs and SSH material. Never upload raw failed or invalid proof bytes or copy them into a public log.

### Operator read-only active-release verification

Use [post-deployment active-release verification](read-only-production-readiness.md#post-deployment-active-release-verification) for exact inputs, commands, success fields and stop conditions. The query never changes the deployment conclusion or authorizes a retry. The fixed P incident requires its separate [predecessor attestation](deployment-runbook-predecessor-attestation.md).

Use [phase-specific recovery](release-state-machine.md). An ERR/TERM/INT after the snapshot may restore the old runtime and only services that were active before quiesce, but it retains the migration receipt and never performs an Alembic downgrade.
Abort restores units and Nginx without an unconditional restart, then checks only services that were active before quiesce. Intentionally inactive services and timers remain stopped. A pointer, identity, restart or readiness mismatch retains the receipt for another guarded attempt.

An interrupted pre-promotion install uses the signed immutable recovery workflow `.github/workflows/platform-production-release-recover.yml`. Ordinary `recover_pending` restores the exact v1/v2 service/timer snapshot only when the candidate is absent or empty. The workflow also has a default-off `source_bound_liveqa_reuse` option for the reviewed exact source-9ce artifact tuple. Enable it only when that original artifact and both required attestations are independently bound. The locked host proof can skip runtime reconciliation only when the existing `current` release and LiveQA payload match the archive-derived map; refusal or timeout stops recovery before the old installer. Leave the option off for ordinary recovery, and do not treat proof success as attribution of an earlier failure. For the protected activation-pending recovery path, the migration preauthorization reads `PLATFORM_DATABASE_URL` from the fixed API service-selected `/opt/oldsparky/platform/shared/env/api.env` using the pinned safe environment parser, no-follow file opens and stable root-owned `platform`-group mode-0640 file identity checks; it ignores an inherited `PLATFORM_DATABASE_URL` and never logs environment values. For future installs, generated bytecode caches are omitted only from configured `SOURCE_TREES` copying; `liveqa-runtime` copying and exact payload-manifest verification remain unchanged. This forward policy does not modify the old source-9ce repair path. After the recorded systemd state is restored, the runtime wrapper polls each snapshot-active API and web readiness endpoint (`http://127.0.0.1:8010/api/v1/health/ready` and `http://127.0.0.1:3000/`) for at most 30 attempts, using `curl --fail --max-time 5` and a one-second delay between failed attempts. This tolerates `Type=simple` start-to-listener delays without restarting services or weakening the HTTP success predicate. Exhaustion emits one final `readiness_internal` or `readiness_public` failure marker for the failed endpoint and retains the pending receipt for review. Any Cloudflare failed-oneshot exception remains a fixed branch inside the signed `recover_pending` helper: it is eligible only for the reviewed 9ce/f115 install/rollback receipt pair and invocation-bound `pending_operation` exit-75 evidence, with empty process/job state and a timer window beyond the recovery timeout. The helper must match its independently derived event ID to the wrapper's precomputed transaction/receipt/invocation binding before any write or action. It writes one root-owned no-overwrite event record containing a fresh attempt nonce before stopping only `deadlock-cloudflare-ips.timer`; it may issue one fixed `reset-failed deadlock-cloudflare-ips.service`, never starts the service, and relies on ordinary receipt restoration to rearm the timer. The EXIT path may compensate only against that record and the same attempt nonce. Any missing or changed binding aborts with receipts retained. This source correction does not establish why the original transaction remained pending and is not an instruction for manual systemctl operations.
Before provisioning or another release, inspect `.release-operation.json` separately from venv transaction sidecars: healthy services and an unchanged venv do not prove this receipt is absent; populated `quiesce-pending` requires the signed quarantine path below.
The separate `quarantine_populated_quiesce` capability requires the recovery workflow to validate the exact failed deploy run, attempt, workflow, `dev` ref, source SHA and failed job before deriving the candidate slug from that tuple.
Under the release lock, the host binds the pending-receipt digest and pointer identities, then moves the root-owned candidate with same-filesystem no-replace semantics into private quarantine.
The candidate remains untrusted evidence: recovery never executes or deletes it and does not claim signed-artifact equivalence.
After snapshot restoration/readiness verification, it consumes only the matching quiesce receipt; the inspect action supports a bound retry after that receipt is consumed. Mismatches retain receipts and candidate bytes.
Quarantine preserves storage use. A later, separate `prune_quarantined_candidate` recovery action may remove only the exact candidate whose original receipt is `receipt_consumed`; use the signed workflow and its exact failed-deployment tuple, never a caller-supplied slug or direct helper invocation. The action binds the immutable original receipt digest and F candidate identity to a new U cleanup run/bundle intent, checks current/previous releases and the protected LiveQA provider closure under both canonical locks, and requires no pending release sidecars/jobs plus stable service, Nginx and readiness checks. It stages the candidate by same-filesystem no-replace rename, rechecks its root-owned no-follow tree snapshot and mount boundaries, then deletes only that staged inode. The old quarantine receipt remains unchanged; a durable U-bound deleted intent makes exact replay a no-op, while an interrupted deletion resumes only that same staged inode. Any identity, provider, tree, pointer or health mismatch retains the remaining evidence for a later exact retry. See the [quarantine-pruning decision](adr/quarantined-candidate-pruning.md). Never invoke recovery helpers directly or normal deploy.

Generic recovery refuses migration-uncertain phases; resume forward first. The
rollback CLI cannot convert pointer phases into a rollback transaction.
`--abort-retained` requires a supported topology, a verified transaction-bound closed gate, and operator confirmation of `MIGRATION_NOT_REVERSED` plus compatibility review.
At or after `host-smoke-passed`, or if open state is ambiguous, abort refuses before runtime restoration; retain and resume the same transaction.
A current-only host without a previous pointer is unsupported for migration-uncertain abort. Invoke only the verified immutable helper:

```bash
/opt/oldsparky/platform/releases/<candidate-slug>/tools/platform_release_deploy.sh \
  --abort-retained \
  --confirm-migration-not-reversed \
  --app-dir /opt/oldsparky/platform
```

It restores only services recorded active before quiesce; failures retain the
receipt. After pointer rollback never select helpers through `current/tools`
or the restored release. If the transaction-bound helper cannot be verified,
leave the receipt retained and use the documented immutable recovery entrypoint.
Its bundle carries the verified C installers/renderer/smoke helpers; authenticated release `deploy/systemd` and `deploy/nginx` files are inputs only.

Rollback has a separate root-owned
`shared/.release-systemd-state.json` receipt. Before switching pointers it
records the exact active (`active|inactive`) and enablement
(`enabled|disabled|static`) state of every unit owned by the platform unit
installer. The transaction and systemd receipts share one immutable
`operation_id` and bind both canonical release paths/inode identities before
any runtime helper, systemd operation or receipt clear. The systemd receipt
also carries digest manifests for both rollback targets' live-QA runtime data.
Recovery uses the immutable C helper with operation ID and exact target bindings. M8 rollback reconcile binds
`--transaction-source-release` to `current_before` and restores `previous_before`.
Retained-install `recovery-check` and following rollback reconcile bind it to journal candidate; target remains `current_before`. Receipts remain on failure.
Recovery restores only that closed owned set, first without `--now` enablement
and then to the recorded active state; an unsupported or malformed state fails
closed. `--no-restart` installs the files with activation disabled and verifies
the recorded active state without starting units. The receipt is removed only
after the rollback transaction has completed successfully. When a rollback
filesystem restore completes before its runtime restore, the immutable
transaction records `filesystem-restored-runtime-pending`; retries replay the
bound runtime/systemd restore before advancing to `recovery-restored`, so a
crash in that window cannot skip runtime repair. A legacy v2
`install`/`recovery-restored` receipt with no operation ID is recoverable only
when the systemd receipt is absent and the candidate is inactive; that bridge
performs receipt cleanup only and never executes retained release helpers.

The legacy production release-abort workflow is only a compatibility bridge.
It accepts the exact operation-less v2 `install`/`recovery-restored` receipt,
requires a missing systemd receipt, inactive candidate and absent peer, and
uses the supplied installed recovery-generation SHA. It performs receipt-owned
cleanup only; it never parses an operation-ID receipt and never executes a
retained release's deploy, runtime or systemd helper. Operation-ID receipts use
the immutable recovery-bootstrap workflow below. A malformed, mismatched or
systemd-paired receipt remains retained.

## Immutable recovery bootstrap

Use the manual **Platform production recovery bootstrap abort** workflow only
after reviewing the retained receipt and confirming that the migration was
not reversed. Supply the exact successful security run ID/attempt, the exact
completed recovery-build producer run ID/attempt, and the exact completed
publisher run ID/attempt; then type `ABORT-RECOVERY-BOOTSTRAP-RETAINED-ONLY`.
The workflow validates those exact attempts, route artifact, schema-3 evidence,
bundle digest and builder/API/source evidence before it reads `PROD_SSH_*` secrets or
opens SSH. The bundle source SHA **A**, producer workflow SHA **B**, and
publisher workflow SHA **C** are separate bindings: attestation uses **B**,
while the evidence and inner bundle name bind **A**, **P**, and **C**. The
publisher's outer artifact name includes its exact **C** run/attempt; its
positive API artifact ID and digest are carried in schema-3 evidence and are
checked against the downloaded outer ZIP. A rerun is
selected only by its supplied ID and attempt; a latest-by-SHA match is never
accepted. The downloaded bundle is re-hashed and re-stat'ed immediately before
transfer; publisher evidence also carries the producer artifact API digest,
which is checked before the publisher extracts the bundle member. It transfers
no source checkout to the host. GitHub's certificate
`runInvocationURI` is scoped to the run and attempt, not an individual job; the
workflow therefore binds the numeric producer and publisher job IDs selected
from their exact attempt jobs APIs into the closed evidence artifact and
rejects any evidence/API pairing drift before accepting the attestation.
After upload, publisher C reads the complete artifact inventory at most six times (two-second intervals; five-second request cap), waiting only for a valid complete page without the exact C artifact; HTTP/auth, malformed/incomplete, duplicate/expired, and name/run/SHA/digest failures reject immediately, while final absence fails closed before evidence or host changes. The release-recover transfer records the device/inode of its fresh root-owned mode-`0700` host staging directory and rechecks that identity and exact metadata before bundle acceptance and cleanup. Acceptance requires a root-owned mode-`0600`, single-link regular bundle with the attested digest; cleanup unlinks only the fixed `bundle.zip` path in that bound directory, then removes the directory only if empty.

The six operator inputs are the exact `security_run_id/security_run_attempt`, `recovery_run_id/recovery_run_attempt`, and `publisher_run_id/publisher_run_attempt` pairs. Attempt-job IDs and artifact digests are API-bound; missing, duplicate, expired or mismatched rows fail before SSH or host mutation. A skipped `Trusted dev immutable release runtime` source job is accepted only for an exact digest-valid deployable, non-fallback, runtime-insensitive full `push` route to `dev`; `Conditional release runtime fixture` and all other source gates must succeed. This source-job skip never substitutes for the separately authenticated exact-target `baseline-runtime` proof, which must pass both fresh runtime gates. Recovery-bootstrap routes retain their separate nondeployable conditional-job rule.

The host installs verified bundles as immutable generations. Normal recovery invokes `platform_recover_pending.sh`; abort invokes `platform_abort_retained_only.sh`. For pre-managed-LiveQA targets missing old helpers, use the guarded fallback in the [recovery ADR](adr/recovery-bootstrap-retained-abort.md). Both retain unsafe receipts and never downgrade or run `systemctl` manually.

The signed `.github/workflows/platform-production-recovery-bootstrap-abort.yml` offers `capture_maintenance_failure` and `reset_maintenance_failed`; use exact successful Security, recovery-build and publisher run/attempt pairs on `dev`, with confirmations `CAPTURE-MAINTENANCE-FAILURE` and `ACKNOWLEDGE-MAINTENANCE-CURRENT-STATE`. Never invoke its host helper directly. Ordinary capture accepts only `idle` or validated `recovery_restored`; P12 additionally requires current `gha-49951423152-1-58834e2eb0c3`/`58834e2eb0c37330e61b5fdab78aac9f7a1d539e`, previous `gha-49858464650-1-7e8168244bda`/`7e8168244bda2cbe713f047c9b6273a0f47d8a8c`, sidecar SHA-256 `7592bf30f522dd5ad0cdcc8dba0a99a73c16f4e31e16aa924dda307a93f11487`, install operation `4dd02fa0361349498db4239059a2a7c6`, and separate gate operation `bb80a1d6b8b925d5d1f9454991e9e392`. Any other marker, pointer, sidecar, receipt, unit, job or cgroup state blocks.

Capture using the exact successful producer pairs: `gh workflow run platform-production-recovery-bootstrap-abort.yml --repo StrayForest/old_sparky --ref dev -f action=capture_maintenance_failure -f security_run_id='<security-run-id>' -f security_run_attempt='<security-attempt>' -f recovery_run_id='<recovery-build-run-id>' -f recovery_run_attempt='<recovery-build-attempt>' -f publisher_run_id='<publisher-run-id>' -f publisher_run_attempt='<publisher-attempt>' -f confirmation=CAPTURE-MAINTENANCE-FAILURE`.

Capture keeps bounded evidence in a root-owned private directory; raw evidence/output stay on host. P12 host evidence is schema 3; its closed artifact is schema 2 with fixed sidecar digest and `timer_catchup_guard=passed`. Require failed service exit 1, no process/jobs/cgroup members, and an active/waiting/enabled timer. Bind exact P12 timer/service paths and digests, no drop-ins, `NeedDaemonReload=no`, one `*-*-* 04:15:00` event, `Persistent=yes`, 30m randomization, 1m accuracy, absent `TimersMonotonic`, and `NextElapseUSecMonotonic=0`; require >600s realtime headroom and recheck the same deadline/config at reset. Missing/invalid evidence stops.

Reset requires the exact successful capture run ID/attempt as well as current Security, producer and publisher pairs. Take capture ID/attempt from the dispatch’s exact workflow URL, never by title/latest SHA. Dispatch: `gh workflow run platform-production-recovery-bootstrap-abort.yml --repo StrayForest/old_sparky --ref dev -f action=reset_maintenance_failed -f security_run_id='<security-run-id>' -f security_run_attempt='<security-attempt>' -f recovery_run_id='<recovery-build-run-id>' -f recovery_run_attempt='<recovery-build-attempt>' -f publisher_run_id='<publisher-run-id>' -f publisher_run_attempt='<publisher-attempt>' -f capture_run_id='<capture-run-id>' -f capture_run_attempt='<capture-attempt>' -f confirmation=ACKNOWLEDGE-MAINTENANCE-CURRENT-STATE`.

Before SSH, validate exact capture run/artifact/API digest, one-member ZIP, closed schema and evidence digest. Under canonical locks revalidate P12/P9, sidecar, unit, idle jobs/cgroup and unchanged timer deadline. Reset only with `systemctl reset-failed deadlock-maintenance.service`; leave the active timer untouched and never start maintenance. Durable exact acknowledgement handles interrupted responses; unconfirmed `reset_pending` refuses retry. On failure, read only the sanitized `MAINTENANCE_RESET` marker: `stage`/`error_code` identify the guard and `acknowledgement_may_exist`, `acknowledgement_write_started` and `reset_command_started` report closed booleans or `unknown`. A missing marker is `remote_transport` with unknown effects; preserve evidence and do not infer completion or retry an uncertain reset. Success binds P12, sidecar digest and timer guard, acknowledges only systemd failure metadata, keeps cause unknown and sidecar present, and does not authorize `--apply`.

For an operation-ID v2 `install` receipt from a pre-managed-LiveQA release, recovery requires no paired systemd receipt, exact transaction pointers/identities, and both old-release inputs absent:
`tools/platform_live_qa_runtime_install.py` and `liveqa-runtime/`. Partial payloads fail closed.
Immutable recovery prepares old unit/Nginx files without reconcile and restores the recorded service/timer state.
`legacy-services-restored` is written only after state checks and a bounded 30-second
API/web readiness wait; retries recheck readiness before cleanup. Shared QA remains untouched.
On `quiesce_recovery/systemd_state` failure, a paired closed `RECOVERY_CHECK` label identifies the failed guard without helper stderr; retain the receipt and do not retry or clear it manually.

The normal systemd installer uses the same crash discipline for retired unit
cleanup: it persists an fsynced, root-owned file/digest/state record before
the first stop or disable. After the new unit set and reload verify, it marks
that record `phase=cleanup-pending` before deleting any backup. If a process
dies during an unlink, directory removal, or final record removal, the next
retry validates only the identity-bound remaining paths and converges cleanup;
it never adopts an unknown backup or clears an unsafe record.

For first installs without `current`, select only the exact root-owned immutable recovery generation bound to supplied security/recovery evidence; never resolve helpers from a missing release. Staged receipts require the full transaction-bound `systemd_state_before` snapshot. Before the open-attempt boundary, restore baseline only if the exact transaction-bound closed receipt proves the gate closed; stale or incomplete evidence remains without systemd mutation. At `host-smoke-passed`, continue only through same-operation high-level `--resume` from the immutable host-tools generation whose SHA matches the candidate's `contracts/host_tools_pin.json`, under the canonical release lock; the controller re-reads the transaction and revalidates that pinned generation. An exact transaction-bound `closed` receipt with a closed gate permits its guarded open attempt, while `opened` must bind operation, candidate and persisted host-proof digest. The helper also revalidates candidate systemd/unit configuration, stage, proof, Nginx config and pointer topology (`current` is candidate; `previous` is `current_before`, or `previous_before` when no `current_before` exists). Candidate slug is the transaction `candidate_release` basename; candidate CI is `shared/candidate-acceptance/<candidate-slug>/<candidate_ci_receipt_sha256>.json`; baseline CI is `shared/candidate-acceptance/<basename(current_before)>/<baseline_ci_receipt_sha256>.json`; compatibility is `shared/baseline-compatibility/<same-baseline-slug>/<baseline_compatibility_receipt_sha256>.json`. Each must be root-owned, singly-linked regular `0600`, satisfy its schema and source/artifact/run bindings, and match the transaction digest and required content fields at its canonical path. `--resume` reads candidate fields and baseline CI digest from the transaction and requires only the three baseline environment values shown below. Any candidate-gate or recovery failure retains the transaction for diagnosis; do not restore baseline, rewind, abort, start a separate install or run generic `recover_pending`. `nginx-applied`, `smoke-passed` and `activation-committed` resume forward through activation/receipt cleanup. Direct Python helpers use `/usr/bin/python3.12 -I -B`; direct `--resume` sets `PYTHONDONTWRITEBYTECODE=1` for shared-venv dynamic imports:

```bash
sudo -n /usr/bin/env PYTHONDONTWRITEBYTECODE=1 \
  PLATFORM_BASELINE_CI_RECEIPT_PATH='/opt/oldsparky/platform/shared/candidate-acceptance/<baseline-slug>/<baseline_ci_receipt_sha256>.json' \
  PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH='/opt/oldsparky/platform/shared/baseline-compatibility/<baseline-slug>/<baseline_compatibility_receipt_sha256>.json' \
  PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256='<transaction-baseline_compatibility_receipt_sha256>' \
  '/opt/oldsparky/platform/shared/host-tools/<candidate-host_tools_sha>/platform_release_deploy.sh' --resume --app-dir /opt/oldsparky/platform
```

The signed supervisor exports `PYTHONDONTWRITEBYTECODE=1`; the operation-less v1/v2 bridge is a systemd-free no-op only for an all-inactive first-install snapshot. Current-only recovery needs a complete pre-quiesce snapshot and resumes from `filesystem-restored-services-pending`; partial snapshots remain before any systemd call.

After same-operation high-level `platform_release_deploy.sh --resume` completes P12 activation/receipt cleanup, retain current=P12 and previous=P9 evidence. Original P12 deploy `49951423152/1` remains failed, with no actual-deployment success receipt; automatic post-deploy QA was skipped. The exact signed `Platform production release recovery` action may then archive the orphaned sidecar, fixed to P12 run/source/slug, install operation `4dd02fa0361349498db4239059a2a7c6`, pre-resume transaction digest `ca7017db7ef1b055b8a22709cc067af360e025f75f325ad16d9ae397f1bf9b35`, sidecar SHA-256 `7592bf30f522dd5ad0cdcc8dba0a99a73c16f4e31e16aa924dda307a93f11487`, and separate gate operation `bb80a1d6b8b925d5d1f9454991e9e392`.

These distinct operation IDs are independently checked. Dispatch only the signed workflow with exact successful Security, recovery-build and publisher run/attempt pairs: `gh workflow run platform-production-release-recover.yml --repo StrayForest/old_sparky --ref dev -f recovery_action=retire_committed_systemd_sidecar -f security_run_id='<security-run-id>' -f security_run_attempt='<security-run-attempt>' -f recovery_run_id='<recovery-build-run-id>' -f recovery_run_attempt='<recovery-build-run-attempt>' -f publisher_run_id='<publisher-run-id>' -f publisher_run_attempt='<publisher-run-attempt>' -f confirmation=RETIRE-P12-COMMITTED-SYSTEMD-SIDECAR`.

The workflow authenticates the exact failed P12 run, complete attempt job inventory, single permitted failed deploy step, fixed artifact metadata/digests and absence of an actual-deployment artifact. It validates P12 release/candidate receipt and P9 baseline compatibility before SSH, then checks opened gate, runtime health, pointers and no competing operations under canonical locks. The host archives only the exact root-owned sidecar by no-replace rename and writes a durable disposition; it changes no service, database, pointer or gate state. Accept one closed marker with `status=archived write_performed=true` or exact replay `status=already_archived write_performed=false`, plus `platform-p12-sidecar-disposition-<recovery-run>-<attempt>`. Its receipt sets `workflow_conclusion_attested=false`: it does not change the original deploy conclusion, create a deploy-success receipt or trigger QA. Any refusal/ambiguous write retains evidence; do not retry with different inputs or manipulate the sidecar. The baseline proof records authenticated recovery-job step start/completion times, fixed C19 opened-gate, Nginx/systemd/loopback/public-health checks, and receipt/artifact digests; `archived` records before/after checks, replay one current check.

For recovery-only source changes, let AUTO run the authenticated `baseline-reconcile` path after exact-SHA Security and the required source-bound backup and baseline-runtime proof. It must validate the complete cumulative route and active baseline before recording the recovery-bootstrap no-op receipt. That no-op does not rebuild or deploy the application, create an actual-deployment receipt, or dispatch post-deploy QA; it is separate from the signed sidecar-disposition receipt. A change outside the closed recovery-bootstrap family uses its normal route and gates. This runbook is itself in the recovery-bootstrap family, so editing it requires the full recovery-bootstrap checks, source-bound backup and required baseline-runtime proof; the strict docs-only no-backup route does not apply. Only the exact three reviewed retained operation records admitted by the signed action are inert; their pinned bytes and identities must match, their candidate/current-before/previous-before release directories, peer venv and candidate snapshot must be absent and distinct from live current/previous, and the canonical shared venv may remain. They stay in place. Any other operation marker blocks the action.

Draft publication and public convergence are separate checks: a successful Worker publish does not prove that every edge serves the new asset. The build job passes the upload actions' artifact IDs and binds the bundle manifest to the target SHA and build run/attempt; the release job consumes those IDs instead of reconstructing names from its own attempt, which can differ after a rerun. Smoke polls a bounded number of times for HTTP 200 and the exact expected body hash, recording response-specific cache/edge headers on mismatch; a `HIT` header alone does not establish stale content. If artifact lookup fails before any Cloudflare write, verify the source and absence of an active run, then use one canonical fresh dispatch to rebuild and publish; do not rerun failed jobs against attempt-derived names or substitute artifacts.

## Smoke

For the current stage, require a schema-3 host proof (`.candidate-host-gate.json`). Match `candidate_unit_config_policy` to the stage and revalidate `candidate_unit_config_sha256` against the final systemd configuration. The public gate receipt (`.release-public-gate.json`) uses schema 2.
Verify the embedded schema-1 `preopen_deploy_smoke` receipt against `preopen_deploy_smoke_sha256`. Require all 33 check IDs in order and every check true for identity, settings, services, DB `SELECT 1`, private TLS API and web probes, headers and CSP. Verify `maintenance_all_routes_closed` and `public_candidate_unreachable` in the outer host proof.
Host smoke and the public GET monitor require the exact document CSP and reject the retired advertising loader.
Only host smoke uses the predecessor's pinned CSP and root script digests when the current pointer and manifest identify `gha-52332024955-1-313b4f702248` at `313b4f702248f8d320fb0f47cb156c45ff048826`. Require the matching rollback target or the saved `current_before` of an install in `recovery-restored`. A mismatch fails smoke.
Bind `https://old-sparky.com:8443` to `127.0.0.1`, its certificate and readiness digest. Read requested systemd fields with `show --all`; missing fields fail closed.
Match `PLATFORM_ENV_FILE`, `PLATFORM_SHARED_DIR` and `PLATFORM_RUNTIME_SERVICE` in unit/process env (web also `NODE_ENV=production`); allow no env-file directives/drop-ins. API/worker cwd must be candidate root and web cwd candidate `.next/standalone/server.js`'s directory. Any `DropInPaths` is drift: abort; correct only with unchanged effective `MemoryMax=1G` before/after.
The renderer accepts one exact 18-directive source block and changes only `satisfy any` to `satisfy all`; the gate rejects extras/server-level `auth_request`, leaves source vhost bytes unchanged, and binds API live/ready/fixed-root, bounded web/static, worker readiness, final config and timers in the receipt.

After open, public-edge GETs and worker drains are monitors; they do not replace pre-open proof or prove completion. Cloudflare may serve old bytes during cache convergence; drain is cleanup and replay cannot claim completion. Rollback checks belong to [production rollback](production-rollback-runbook.md#preflight-and-smoke).
Require the exact final marker only after host proof, gate opening and commit: `RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment release_slug=<exact-slug> source_sha=<exact-full-SHA>`.

See the [fixed P1 public-gate snippet repair procedure](public-gate-snippet-repair.md).

## Nginx-only changes

Nginx routing belongs to fixed C. Before stopping, C binds the dedicated no-drop-in unit, cgroup-v2 root and slice/group inodes, and complete master/worker PID-start-time set; unsupported or changing identity aborts. After stop, empty `ControlGroup` is accepted only against that snapshot, with the old group absent or same-inode and empty, recorded processes gone, and 80/443/8443 listeners absent. C repeats these checks before closed config and 503 probes. Resume requires matching transaction/quiesce receipts; legacy receipts cannot prove an inactive unit, so retain them and use signed recovery. Never infer identity, edit Nginx files, remove receipts, or run the archive installer. Candidate config opens after exact host proof; use the automatic release chain and [rollback runbook](production-rollback-runbook.md).

## Rollback

Use the [production rollback runbook](production-rollback-runbook.md) for the local-first host check, database compatibility review, guarded dry run/apply, interrupted-transaction recovery, post-rollback smoke and source-control revert. Rollback changes application pointers only; it does not downgrade Alembic. Never bypass a missing or mismatched rollback receipt, dependency-freeze proof, lock or target identity.

Only a successful exact-SHA Security run for current `dev` deploys automatically; stale successes are ignored, and failed or missing gates stop before production effects.

## Special release contours (open only when applicable)

- CSP candidate/enforcement, candidate browser suite, production browser/UserQA, Turnstile, AppArmor Chromium sandbox and post-open CSP observation: [`csp-live-qa-runbook.md`](csp-live-qa-runbook.md).
- Live public browser workflows follow [`test-suite-governance.md`](test-suite-governance.md). Use the dedicated server wrapper over SSH; never run production Playwright on GitHub. CI and live-QA builders share pinned browser archives; update mirrors only after exact size/SHA-256 match and preserve redirect/hash checks.
- Backup/restore: [`backup-restore-runbook.md`](backup-restore-runbook.md).
- Security policy and CSP ownership: [`security-runbook.md`](security-runbook.md).
- Incident response: [`incident-response.md`](incident-response.md).
