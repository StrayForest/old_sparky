# ADR: Release-independent production host-tools generations

Status: accepted for the host-capability gate

Run IDs, pins, receipts and `active`/`current` labels in checkpoint paragraphs are historical; [`CURRENT.md`](../CURRENT.md) owns the installed generation and pin.

## Decision

The PR candidate is evidence-only. Production uses the normal auto-parent bundle after successful push Security and source-bound backup for the final merged `dev` SHA and exact Security run/attempt.

Reviewed C `0150268ba93eaeb1358bb9c8399c643c7cda021c` adds backward-compatible optional fresh-venv evidence validation; pin P `cfde473dd2d5192b7845623e81ec46877890d6ae` records its exact 15-member closure. Exact-P2 `b0538937fde0029a854d2ab65d67b4a42354ad26` Security `39567825253/1` passed; preflight `39569921744/1` published the signed bundle before its expected missing-generation refusal. Approved root-console provisioning verified its provenance, atomically published all 17 immutable members and passed installed self-test; receipt SHA-256 is `654f5a4c1d7f7b7ed951ec0bf8802e78cc033dc05cdf824af5232acf9eff4eb4`. Repeat exact-P2 preflight `39570359528/1` passed immutable capabilities and production preflight. C4 remained preserved at that checkpoint; application activation required the subsequent exact-source release chain. The bounded authenticated-HTML diagnostic then used source **C** `4ba220032cb1fba23a8b40c39258efb8dafa1a9c` and pin-only **P** `2f95edfc7b3e30d6758e74b913f6da9172564a45`; P selected C and recorded the exact modes/digests of the unchanged 15-member, four-component v4 closure, with only the dispatcher digest changed in that generation. C rejected duplicate correlation-authority headers and aligned typed coverage evidence; the dispatcher accepted the exact producer-approved CPU category enum union while rejecting unknown labels. Correlation and QA parsing remained sealed in the pinned plan with no extra helper dependency. Earlier run `40952242703` on superseded source `4617e3b377dc98d9b2284ef0764b8e9a570d25e2` passed host-tools preflight, web-quality and web-hermetic but recorded a backend DB-free failure before it was superseded. That result is historical; see [PR #331](https://github.com/StrayForest/old_sparky/pull/331) for hosted-check status at the time. These source commits were not installation evidence; only the provisioned generation recorded in `CURRENT.md` establishes current installation state.

Production deployment control is a release-independent, host-provisioned generation at `/opt/oldsparky/platform/shared/host-tools/<HOST_TOOLS_SHA>/`.

The application release SHA (`TARGET_SHA`) and host-control generation SHA (`HOST_TOOLS_SHA`) are separate contracts. The repository-owned bounded pin at
[`platform/contracts/host_tools_pin.json`](../../contracts/host_tools_pin.json)
is the only source for `HOST_TOOLS_SHA`.
The retained-load export-authority bump uses **C**
`47551d9c9278da79234314aade6aa1ce55d7f979` and pin commit **P**
`b806ff4f141b29d2d970ada36b2e3521cd2ce1e9`; the pin records C's exact
14-member closure. Root provisioning and the exact-P preflight/reconcile remain pending the reviewed merge and are required before the capability is used.
Pin-only P `01cb972cd6370490031625a2ec4aff973c5c5564` selects cleanup transport
generation C `b98e54f0a3f90dfb1b34883c0aa9334222b3ac49`. Its 15-member closure
includes the dispatcher and input guard; pin resolution does not prove provisioning.
Follow-up stdin-boundary and cleanup-ownership correction uses **C**
`9b9c0317776b8e788d916b2eb5d4d7ac9cb71af8`; its pin update records the same 14-member
closure with the exact changed dispatcher and input-guard digests. Exact-P preflight
and root provisioning remain required before that generation is used. The sudo-policy denial compatibility correction uses **C**
`f997be4747f70631b79439d02deffd1160bea149` and pin commit **P**
`246184a12e19fcb2b9e3aabf2cd7d767a08d2214`; P records C's exact 14-member
closure. Its retained-load executor accepts only status 0 or 1 paired with the
exact single ASCII denial line for the fixed artifact account and local host.
Granted privilege output, extra output, other statuses and check errors remain
fail-closed. Exact-P provisioning and the installed generation self-test are
required before this generation is used. The deploy-supervisor inventory alignment uses **C**
`53e99544da7a98e14909f4cd17737cb76e176d22` and pin commit **P**
`626d7c03a79b0a5bff46185bdf4398d547c055a3`; P records C's exact 14-member
closure. C includes `platform_retained_load_export_executor.py` in both the
supervisor's exact manifest inventory and its root-owned helper metadata
checks, matching the dispatcher and signed bundle. Exact-P provisioning and
the installed generation self-test are required before this generation is
used. The
safe-environment interpreter metadata correction uses **C**
`b186fbd177ab82330c1ec001d96a2d40474f9552` and pin commit **P**
`4c954d02494f2f25a9da112bf26e8c02ef6636a2`; P records C's exact 14-member
closure. The fixed production venv Python path is a root-owned, single-link
symlink that must resolve to `/usr/bin/python3.12`. The validator checks the
resolved interpreter as a regular root-owned, single-link file with no
group/world write or set-id bits; it does not treat Linux symlink mode `0777`
as target write permission. The exact manifest-bound payload, source,
approved-tool, script and runtime-ancestry checks remain required. Provisioning
and the installed-generation self-test are required before this generation is
used. The active application release and production health are owned by
[`CURRENT.md`](../CURRENT.md); this ADR does not duplicate those changing facts.
The retained-export pin-comparison correction uses **C**
`97f90674ccc45d6e223ee2793ed3f3c46d928fff` and pin-only **P**
`ef48bd2b6b354a95094dd51260397759b4342445`. P binds the exact 14-member C
closure. The pin records source Git modes (`0644` or `0755`); the builder
normalizes installed tool files to `0555`, with `capabilities.txt` and
`manifest.json` at `0444`. Compare the closed path set and each digest by exact
relative path, and validate source and installed modes against their separate
contracts instead of comparing those mode values directly. The next dispatcher
correction uses **C** `bc1c731454f9f34c1fac8d50ba66960cfe1bf1b7` and pin-only
**P** `a0a3390e9d52c5080c9c4d46fba4643e0201f08b`. P records C's exact
14-member closure; the external cleanup and export-removal branches forward
the validated `load_run_id` and `cleanup_run_id` fields instead of reading an
absent `run_id`. The reviewed source pin is not proof of installation: the
verified production app is `01bde73dffe2c7532be97f6c14c07f32e0f41b90` and the
installed host generation remains
`b186fbd177ab82330c1ec001d96a2d40474f9552` until signed-artifact provisioning
and the installed-generation self-test for C complete.
The live-launch status and bounded-collection correction uses **C**
`f8909e185fd5120606d43a675ce146287be3b10f` and pin-only **P**
`6e877addc8b49880c6b83f7c56d93e6454db4da5`. P records C's exact 14-member
closure. The dispatcher accepts only the fixed SHA-bound live-launch status
record from the installed supervisor; it does not forward child output. The
supervisor treats `oldsparky-platform` as the required live-QA identity while
keeping the legacy `oldsparky` name in collision checks. The bounded collector
limits both retained status bytes and total stream bytes, and verifies process
group closure before reporting completion. Signed provisioning and the
installed-generation self-test for C are required before this generation is
used.
The compact Live QA runtime and shared-venv verifier candidate uses **C**
`032f3879876ab9501b36336219e4d09b95db26b0` and pin-only **P**
`55f52c871055b75847b9b884e168d01c8385b5bc` with the exact canonical 14-member closure. Exact-P full CI and
out-of-band provisioning remain pending; this source pin does not establish
that the generation is installed or active in production.
The complete-archive, space-bounded bootstrap extraction follow-up uses **C2**
`382e2b93a69e0352a70feea474f33559f34d28b0` and pin-only **P3**
`13e635a7d8cb1c5d5c00bbcffca34af1f547e28f`, with the exact ordered
14-member closure. Exact-P full CI, signed provisioning and the installed
self-test remain required; these source commits do not establish production
installation or activation.
Source generation **T** `532fd2ecefd53d19e7099f0cb9076c19fb0644dc` adds the
separate, disabled-by-default SSR heap metrics selector to web runtime
rendering and the static-8 diagnostic profile. It emits only bounded numeric
RSS/V8 heap/GC samples; it does not change request behavior, admission,
resource budgets or production service state. The prior source generation
adds a closed pre-supervisor `dispatch` result to the existing source-bound
live-launch status parser; it does not loosen the supervisor's failure-stage
allowlist. Source generation **R**
`3bde55d29ab7e7b1102b0f1f36608f7ffd4a73ab` makes the production supervisor
select the heap-metrics key whenever it applies a managed runtime profile.
The static-8 profile therefore enables the reviewed sampler, while baseline
and other profiles explicitly write their reviewed false value. Baseline
rollback selects the same key and clears the diagnostic setting. Pin-only
commit **S** selects R and records its exact ordered 14-member closure; it
does not change the installed host generation. The earlier immutable generation
`f5365c6a56a7e8dad21054e8ae69e0001914adae` remains a separate historical pin;
that historical pin does not establish its continued presence or which
generation is active. Native installed-generation attestation and the
production retention ledger are the authorities for that state. The
bounded `host-capabilities` self-test for the new generation must still include
`release_baseline=1`, `retained_load_export_cleanup=1`,
`retained_load_source_binding=1`, and `python_bytecode_disabled=1` before the
active app may accept a runner/app source mismatch. This pin is source
provenance, not installation evidence: the new generation still requires
ordinary exact-S full-CI/preflight attestation and approved out-of-band root
provisioning and self-test at
`/opt/oldsparky/platform/shared/host-tools/3bde55d29ab7e7b1102b0f1f36608f7ffd4a73ab`.
Do not infer that the new generation or final pin-bearing application SHA is
installed from this repository value.
The bounded LiveQA count protocol and authenticated-read-admission candidate
use source **C** `bbd7fd6f46dfbd21c3dfd6b1b27f6409c580196e`; its pin-only child
selects C and updates exactly the dispatcher and shared-environment config
digests in the 14-member closure. The selected 24x8 profile keeps the existing
32-slot admitted-plus-waiting envelope and temporarily enables only the
bounded numeric heap sampler. Exact-C CI, signed provisioning and installed
self-test are still required; this source pin does not prove activation. The fixed-enum early Live User QA failure-boundary diagnostics use source **C** `a45d5e9cd42b7a738cea76ee8e3dc411d79b36c3` and pin-only **P** `e8557e430958019941f6482975cdbde4223e28a8`; only `platform_workflow_remote_dispatch.py` changes within the 15-member host-tools closure, and exact-P full CI, signed preflight, out-of-band provisioning and installed-generation self-test remain required. The release-diagnostics and test-impact preflight update uses **C** `d33abd32194074d8331ea19bc9c77523afbdf688` and pin-only **P** `25a0a65d9cd20fd0da3f95b5f3920314cdd9dc48`; its 15-member closure changes only the dispatcher and supervisor, adding closed venv-policy stages and stable recovery workflow-identity validation. Exact-P full CI, signed preflight, provisioning and installed self-test remain required; neither commit proves installation.
The pin records the
expected repository, exact lowercase commit and a closure baseline of paths,
source modes and digests. The resolver requires that commit to be a reachable
ancestor of the reviewed application target. There is no `current` or
application-SHA fallback.

The generation directory is `root:root`, regular, link-count 2 and mode
`0555`.  Every member is a root-owned regular file with link-count 1 and mode
`0555` (the manifest and capability data are still non-executable `0444`
content contracts). The manifest binds source SHA, toolset, closure,
capabilities, POSIX paths, numeric modes and SHA-256 digests. Its
`files.modes` sidecar uses octal `stat -c %a` text (`444`/`555`) with exactly
two spaces between mode and path. Its three components are explicit:

- `prepare_artifact`: the fixed dispatcher, input guard and artifact-directory
helper;
- `production_deploy_control`: the supervisor, release lock/preflight,
  standalone artifact validator, safe-environment/render helpers,
  edge-policy/update helpers and shared-environment/storage evidence
  configuration.

Application runtime files, current-release run wrappers and the candidate
release deploy closure are not host-tools members. Release installation,
transaction recovery, wheelhouse validation, deploy smoke and backup/restore
drill helpers remain candidate/runtime or operator-owned tools and are never
substituted into the trusted generation. The retained-load export executor is
a narrow exception: it is part of the immutable host generation because it
removes only two exact, closed export roots after the workflow has copied and
validated them.

Only exact v3 (14), v4 (15) and v5 (43) ordered layouts are accepted, with
closed component/capability contracts; literal parsing never imports code.
v5 support does not prove installation.

## Workflow boundary

`Platform production deploy` resolves the pin from the exact target checkout,
then checks out the pinned `HOST_TOOLS_SHA` and runs that pinned bundle helper
on a secret-free runner. The bundle manifest/source/generation are therefore
bound to `HOST_TOOLS_SHA`; the artifact API envelope remains bound to the
workflow's application `TARGET_SHA`. The environment-approved capability job
downloads the exact artifact ID and digest, verifies the closed manifest
offline, and checks the already-installed `HOST_TOOLS_SHA` generation. It does
not upload, install or execute any bundle member and it does not check out
candidate source. The remote checks
use only fixed absolute `/usr/bin/id`, `/usr/bin/stat`, `/usr/bin/sha256sum`,
`/usr/bin/test`, `/usr/bin/find` and `/usr/bin/base64` operations against the
exact generation path. The SSH
identity invariant is explicit: the configured deployment identity must
return `id -u == 0`; a non-root identity is a closed failure, not an implicit
sudo fallback. The secret-free `build-host-tools` job publishes and attests
the exact pinned bundle. The environment-approved `host-capability-preflight`
performs full artifact validation before release build/preflight work:
bounded ID/name/source/digest/size, archive/member, inner-bundle attestation,
and exact successful builder run/attempt checks. Before the first host write,
the production consumer independently rebinds the closed handoff and
revalidates its signed artifact. Since nested `workflow_run.run_attempt` may
be absent, the capability gate binds the exact attempt using the authoritative
`/actions/runs/<run_id>/attempts/<run_attempt>` jobs API and attestation
invocation URI; the builder does not repeat that artifact/API fetch.

The secret-free candidate release build may run in parallel with this host
capability gate after its own source and proof prerequisites. Production waits
for both the immutable artifact build and successful host capability preflight
before transfer or install, then revalidates the signed artifact. The consumer
invokes only the exact immutable dispatcher path with `/usr/bin/python3.12 -I -B`.
Toolset v3 publishes the explicit `python_bytecode_disabled` capability and
the `retained_load_export_cleanup` capability. The
reviewed baseline-capable generation also publishes `release_baseline=1` and
provides the fixed `host-release-baseline` command. That query is root-only and
read-only; it validates the current release receipt with the pinned artifact
validator, rejects an active release/systemd transaction, and emits only the
bounded source/release/pointer identity tuple used by the deployment
supervisor's under-lock recheck. It does not read or execute application code.
For the retained-load capability, the fixed dispatcher accepts marker and
export-removal commands only from its exact immutable host-tools generation,
only when the active release's `TARGET_SHA` matches the closed request and the
release's pin names that same generation and closure. It then validates the
dedicated export account and invokes only the bundled executor through the
fixed `setpriv` command with a closed two-run-ID input. The candidate
application dispatcher cannot create the completion marker or remove these
exports. Fixture setup and database cleanup continue through the current
application dispatcher and retain their exact target/current-release checks.
The dispatcher also rejects a host-generation invocation that omits `-B`
before loading its sibling guard, so a failed caller cannot leave a truncated
`__pycache__` member in the generation:

`/opt/oldsparky/platform/shared/host-tools/<HOST_TOOLS_SHA>/platform_workflow_remote_dispatch.py`

There is no mutable `current/tools` fallback, self-installer, SCP of host
tools, `bash -s`, heredoc remote program or candidate-code execution in the
secret-bearing job.  External-load and retained-cleanup workflows remain
fail-closed on their existing trusted boundaries until they receive an
equivalent reviewed generation capability; this ADR does not silently broaden
those workflows.

## Trusted pull-request candidate handoff

The default-branch [`platform-host-tools-candidate.yml`](../../../.github/workflows/platform-host-tools-candidate.yml)
workflow is a non-deployable `workflow_run` consumer of a successful canonical
`Platform security and build` pull-request run.  Its job runs only from the
trusted `dev` workflow context, has read-only repository/action/pull-request
permissions plus the narrowly scoped provenance-attestation permissions, and
receives no secrets, status/deployment write permission or production
environment approval.

The workflow resolves an immutable trusted default-branch commit **T** and
executes only validators and the deterministic bundle builder from **T**. Its
isolated `python -I -B` invocations load the candidate validator's sibling
bundle helper by the validator's trusted `__file__` path; they never add the
candidate checkout to `sys.path` or import candidate code. It checks the exact
workflow ID/name/path, run ID/attempt/conclusion/head and canonical repository,
then re-reads the same run attempt (including its canonical `pull_requests`
payload) and pull request before attestation and again before artifact upload.
The pull request checkout **E** is data only: it is never imported, compiled,
interpreted or executed. The trusted pin parser resolves host-tools generation
**C** from **E**. A strict-ancestor **C** that is already reachable from the
current PR base is a valid existing generation and completes as `eligible=false`
without building, attesting or uploading an artifact. A novel
`C ∈ reachable(E) \ reachable(base)` is `eligible=true` and may produce the
review artifact. This deliberately accepts a PR branch that merge-syncs
current `dev` before introducing **C**; the merge-sync makes the base reachable
from **E**, while **C** remains reachable only from the PR head. Malformed,
unrelated or otherwise ambiguous pin history fails closed. The exact fixed
closure and its digests remain required.

The inner deterministic bundle is attested before upload.  Candidate and
evidence artifact names bind the pull request, **C**, **E**, security run and
attempt; each uploaded ZIP is read back through bounded metadata/digest checks
and a closed one-member archive check.  The resulting evidence JSON is
mode-0600, size-bounded and explicitly `deployable: false`.  Production
workflows do not consume either candidate prefix, so this handoff can only
produce review evidence; it cannot dispatch, provision, install or deploy.

### Closed source-versus-tested merge identity

The handoff keeps the PR source head **E** separate from the tested synthetic
merge **M**.  The triggering `workflow_run` snapshot records the exact
canonical workflow, run ID, run attempt, PR number, base ref/SHA and source
head/ref; for a `pull_request` run, `workflow_run.head_sha` is the source head
**E**.  The exact-attempt run API response and its embedded PR snapshot must
agree with that event and with the current PR response.  The current PR's
non-null `merge_commit_sha` establishes **M** only after the singular
`GET /git/matching-refs/pull/<N>/merge` response and `GET /commits/<M>` response
confirm the same merge ref, a valid tree and exactly two ordered parents
`[base, E]`.  Missing, null, stale, substituted or raced values are closed
failures; no source-head fallback is permitted.

The serialized context includes the source/base repositories and refs, **E**,
**M**, merge ref, tree and ordered parents.  The security summary's
`tested_sha` must equal **M**.  If a producer adds split source/base/tree/parent
provenance, the consumer accepts only one documented closed shape and compares
every field exactly.  The classifier route artifact is an additional
defense-in-depth check: its target must be **M**, its manifest must be closed,
and its digest must equal the summary's manifest digest.  The exact-attempt
jobs response and artifact metadata must bind every supplied row identity
(`run_id`, `run_attempt`, source head **E**, source head ref and workflow name)
to the same run; commit-status metadata is advisory and is not treated as
producer authority.

Before either attestation or upload, the workflow fetches the exact run and
latest run snapshot, PR, merge ref and commit again and compares the complete
immutable context.  This catches synchronize, base/head/merge-ref/tree and
rerun races.  These checks apply to the candidate `pull_request`/
`deployable=false` path only; production push/deploy authority remains the
separate classifier and release contract.

## One-time operator provisioning (out of band)

The maintained [`platform_host_tools_provision_operator.py`](../../tools/platform_host_tools_provision_operator.py)
supports **route (a) only**, using a read-only `mode=preflight` producer at
current merged `dev` **P**. It refuses AUTO-parent and deployment-child
artifacts; routes (b)/(c) remain separate contracts. Workflows never install.

Prepare official isolated GitHub CLI v2.105.0 per the
[attestation procedure](production-host-tools-attestation-verification.md), and
keep its private directory/cleanup trap active through the command. The helper
enforces version/path and runs verification; do not use `gh` from `PATH`.

Required inputs: root-owned canonical `/root/old_sparky` where `HEAD`,
`origin/dev` and authoritative GitHub `dev` equal **P** (resolver derives
**C**); exact successful Security **P** run/attempt; and exact production
`workflow_dispatch` at **P**, with dispatch-input artifact proving
`mode=preflight` and Security identity, plus both artifact IDs. Any tracked
change reported by Git fails; untracked paths are ignored. After startup and
before pin resolution or bundle loading, the helper binds the operator, pin
resolver, bundle verifier and `platform/contracts/host_tools_pin.json` to **P**'s
tree bytes/modes, root-owned regular-file identities, fixed non-writable
parents and no-follow stable reads. Missing or substituted paths fail even if
Git hides them. Builder, bundle upload, attestation and dispatch validation
must succeed. The sole failed job/step pair may be `Verify immutable production
host capabilities` / `Validate root SSH identity and installed generation`; the
API may redact the label only as `Validate *** SSH identity and installed generation`.
Use its unique positive `steps[].number` to fetch only per-step plain text with
pinned CLI API version `2026-03-10`, into private `0600` output capped at 2 MiB
(`--allow-escape-sequences` only for that file capture). Require the exact
missing-**C** diagnostic followed by terminal 10 outside echoed source; any
extra error, skip, missing log or ambiguous binding aborts.

After install, a fresh same-**P** preflight must pass fully, including installed host capability.

Use that preflight's bundle name `platform-host-tools-bundle-<run-id>-<attempt>`
and input name `platform-production-deploy-input-<run-id>-<attempt>`. The helper
rechecks API metadata, digests, run binding, Sigstore and v5 inventory. Do not
manually extract, substitute a PR candidate or print logs.

Run this from the prepared verifier shell as root, filling the run/attempt and
artifact IDs from the exact API records and using an operator change identifier
that contains no secret or personal data:

```bash
set -euo pipefail
SOURCE_ROOT=/root/old_sparky
TARGET_SHA=<40-lowercase-hex-P>
SECURITY_RUN_ID=<exact-security-run-id>
SECURITY_RUN_ATTEMPT=<exact-security-run-attempt>
PREFLIGHT_RUN_ID=<exact-failed-preflight-run-id>
PREFLIGHT_RUN_ATTEMPT=<exact-preflight-attempt>
BUNDLE_ARTIFACT_ID=<exact-bundle-artifact-id>
DISPATCH_INPUT_ARTIFACT_ID=<exact-dispatch-input-artifact-id>
OPERATOR_CHANGE_ID=<approved-change-id>
test "$(git -C "$SOURCE_ROOT" rev-parse HEAD)" = "$TARGET_SHA"
test "$(git -C "$SOURCE_ROOT" rev-parse origin/dev)" = "$TARGET_SHA"
test -z "$(/usr/bin/git -C "$SOURCE_ROOT" status --porcelain=v1 --untracked-files=no)"
test "$("$GH" api repos/StrayForest/old_sparky/commits/dev --jq .sha)" = "$TARGET_SHA"
/usr/bin/python3.12 -I -B \
  "$SOURCE_ROOT/platform/tools/platform_host_tools_provision_operator.py" provision \
  --target-sha "$TARGET_SHA" --source-root "$SOURCE_ROOT" --gh "$GH" \
  --security-run-id "$SECURITY_RUN_ID" --security-run-attempt "$SECURITY_RUN_ATTEMPT" \
  --preflight-run-id "$PREFLIGHT_RUN_ID" --preflight-run-attempt "$PREFLIGHT_RUN_ATTEMPT" \
  --bundle-artifact-id "$BUNDLE_ARTIFACT_ID" \
  --dispatch-input-artifact-id "$DISPATCH_INPUT_ARTIFACT_ID" \
  --operator-change-id "$OPERATOR_CHANGE_ID"
```

Before locking, bind active release source (ancestor of **P**) and the app pin
at exact mode `0644`; verify the pin via `platform_host_tools_pin.validate_release_pin`
and active v4 generation via `platform_host_tools_bundle.verify_installed_generation`,
including all digests. Run only that generation's lock helper, never `current/tools`.
Under lock it rechecks the snapshot and validates release/service/disk/source, `dev` and
**P**→**C**; active v3 or any drift fails closed before publication.
It accepts a valid `oldsparky-load-artifacts` account or creates both user and group when absent; partial/invalid accounts abort, and only the old generation's bound `owner` command runs.

It verifies exact 45-member v5 inventory/modes/digests, stages root-owned bytes
without execution and publishes by no-replace rename. Only the fixed installed
`host-capabilities` command runs afterward, with isolated Python and bytecode
disabled. The previous generation and `current` stay unchanged. Post-rename,
self-test or receipt failure quarantines only the proven new inode/tree; if
identity is uncertain, it stops without deleting that path.

Success prints generation inode, receipt path and SHA-256. The root-only receipt is
`/root/.oldsparky/host-tools-provision-<preflight-run-id>-<attempt>/provisioning-receipt.json`.
It binds active source/pin/lock identity, producer runs and artifacts,
outer/inner/attestation/manifest and `missing_generation_step_sha256` digests,
self-test and published inode; its digest is separate, not self-referential. Temporary downloads
and logs are removed. Before rename, inspect only fixed stage/receipt paths
before a new authorized attempt. On uncertain post-rename identity, stop and
use release recovery; never glob-delete or change permissions to retry.

After success, require fresh `mode=preflight` at **P** to pass before the
separate automatic baseline-reconcile/deploy route; provisioning never dispatches or activates an app release.

Host-control-only cumulative ranges are non-deployable alone. The automatic
chain may route the exact recovery-bootstrap-only range through
`mode=baseline-reconcile`; never dispatch it manually. The production workflow authenticates the exact
source-CI and automatic caller attempts, reads the installed host baseline
through the pinned generation, verifies successful deployment proof for the
baseline source using its unique latest bot-authored deploy marker, canonical
attempt URL and successful exact `Deploy production` job. One baseline-only
compatibility adapter accepts the historical root-validated slug
`gha-<run_id>-1-<UTC build timestamp>` with a bare run URL only when both carry
the same run ID and the current GitHub run API still reports attempt 1. The
exact attempt-1 run, source, bot status, workflow and successful job checks
remain mandatory; unknown slugs, reruns, incomplete pages or ambiguous proof
fail closed. New status markers use exact attempt URLs. It then checks
first-parent ancestry to **P** and reclassifies the complete range with the
trusted classifier. A pure bootstrap range is a verified no-op. The
authenticated baseline helper may also report operational no-action when the
incoming route is recovery-bootstrap-only and the storage-triggered cumulative
range stays within the exact recovery, storage and docs sets. It preserves the
manifest and baseline; no app build, activation or marker occurs.
A range containing application changes proceeds
only when the cumulative route is full, deployable and non-fallback, with exact-target
runtime gates when required. Immediately before protected release work, the
pinned supervisor rereads and compares the complete baseline tuple while
holding both production locks. **P** remains the application target and
`HOST_TOOLS_SHA=C` names the bytes at the immutable generation path; never
require `TARGET_SHA == HOST_TOOLS_SHA` or treat the CI artifact as deployment
authority.

## C2 to v5 candidate-controller bootstrap

The C-only `validate-c-bootstrap` route parses the immutable active pin's
bundle declaration, verifies its declared closure against those Git blobs, and
checks the target's exact 43-tool v5 closure; it needs no live-E/SSH access and emits no
SHA or activation authority.
Other routes retain strict `resolve`; full gates always run. C's AUTO may
terminally refuse strict resolution before dispatch and must leave app/host
state unchanged; do not force a no-op. Then exact-P Security, signed preflight,
the terminal missing-C readiness refusal, C2-mediated provisioning, fresh P
preflight and the original AUTO retry follow the
[deployment runbook](../deployment-runbook.md#normal-production-deploy-through-github-actions).
A source pin or passing C CI does not prove installation.

## Intentional host-tools bump lifecycle

The active v4 closure has 15 source files in four components (17 packaged
members including manifest and capabilities). Its CPU component contains only
`platform_cpu_diagnostic_plan.py` and capability `cpu_diagnostic_plan_control=1`.
The historical bumps below require exact-SHA CI, signed preflight, provisioning
and installed self-test; source selection alone never proves installation.
Changes to any member of the host-control closure, its closure declaration or
the bundle helper must be handled as a reviewed **C → P** source sequence,
never by pinning the commit that carries the pin itself:

The 2026-10-09 performance candidate uses source commit
`93f8a8e0f7a2cb32d2444e2d69ae5c09ba669dee` as **C**. Its host-tools closure
delta is limited to `platform_configure_shared_env.py` and
`platform_validate_release_artifact.py`; the application and browser-runtime
changes remain outside that 14-member closure. The pin-bearing **P** records
the raw SHA-256 digests and Git modes of all 14 files from **C**. This source
identity alone does not establish installation or deployment.

The follow-on CPU diagnostic controller uses source **C** `80af72d5fec4c868897baf3cd0172af1c17b3fa6` and pin-only **E** `4af43c5afd84af29bd40d91e9e3002ab540142c5`; E selects the exact 15-member, four-component v4 closure and records its source modes and digests. This does not establish installation: verified T at `7e5769ba3f8596cb9950735f3685835013eb1085` still used v3; exact-SHA CI, approved provisioning and a post-provision capability check remain required.

The source-quality correction **C2** `7c4a4b43434b3d104c060778583f44d0bb22e682`, descended from **E**, changes only the dispatcher and CPU-plan controller bytes; the 15-member v4 layout and capabilities are unchanged. Pin-only **E2** `801e785840adce76528389e47cd22cfa9c6b62d5` names C2 and records its exact closure digests. Neither commit proves C2 provisioned or installed.

The capability-order compatibility correction uses **C3** `16eee656fbca10c485728b34b8490917b4de64a2`, descended from **E2**; it changes only the v4 capability tuple order accepted by the trusted builder, leaving the 15-member closure, capability set and component groups unchanged. Pin-only **E3** `dfb291ca0ca31e001aecc58f2c75e4e06eddf26b` names C3 and records its closure digests; resolver selection does not prove provisioning or installation.

Source **C4** `6d9f593e2214dacfda55d119b2090e7264ef1ab7` adds external-load cleanup diagnostics/finalization; its only 15-member host-tools closure change is `platform_workflow_remote_dispatch.py`. Pin-only **P4** `2082b89780e7990bace7f5b00a60382b89971a8f` selects C4 with the exact closure digest. Exact-P CI, read-only preflight/signed bundle, approved provisioning and installed self-test remain required; neither SHA proves installation.

The bounded SSR follow-up uses source **C5** `d2afef17db081bf435514fa59b6e1d1b3e41c838`: it bounds server-side read-only workspace/auth requests, adds sampled admission-shed aggregates and their public projection, and restores the SSR workspace-error flag with `authenticated-read-admission-24x8`. Its only host-tools change is the supervisor restore selector; the other 14 pinned helpers, modes, v4 layout and capability contract are unchanged. Pin-only **P5** `a2e8dfaa16962074c59047428d22ed2f823cd521` selects C5 and records that supervisor digest. CI, signed artifact verification, approved provisioning and deployment remain separate required evidence.

The populated-quiesce follow-up uses **C6** `af425b0500d72fd7dbd9a1a48fd35c5d37a59b48` and pin-only **P6** `112653973b37e38e06293c8c4cde8ab2854062a4`; it changes dispatcher/supervisor, preserves signed populated candidates, and still aborts on empty-only mismatch. The START/DONE barrier uses **C7** `56036d18604df69da2f8ac79ce7196142a803a0f` and **P7** `c5f80abdc41ac012ec97cf305c01340cfa4aec09`. Each requires its exact CI, signed preflight, approved provisioning and installed self-test; neither pin proves installation.

The CPU diagnostic evidence follow-up uses **C8** `f0f4b460ea56075febab9b53ce42c21d776d6675` and **P8** `cf90411596ae4cca7a810727d74740d4437b64d5`. Cleanup compatibility is **C9** `c47001f296857f2c64c44336bdeb777a289048d0` / **P9** `5af9efb79796fd4a22398f6047919f5923637804`, retaining plan refusal and complete fallback rows. Transport propagation is **C10** `ce3b53b995ba046e4e1b2f64c61fbcfa39308732` / **P10** `6bcb428a56a7c66f836d0c00286d29cac328fd93`; it adds the web auth-transport selector to the renderer.

The bounded memory-observer and typed-handoff correction uses **C11** `d6ba6ce0826242047494919ba3faf50274f09e7a` and pin-only **P11** `9c0838086d4415ff8cb443312f8edc2381b9bf44`. C11 changes only the dispatcher in the 15-member closure; P11 updates that digest and `host_tools_sha`, while retaining C10's renderer digest. Relative to P9, the cumulative closure changes only the renderer and dispatcher. C11 bounds memory-watch duration/output, fixes row framing and cleanup projection, and adds typed mode binding plus bounded failure evidence without granting diagnostic credit. Exact-P11 CI, signed preflight, approved provisioning and installed self-test remain required; source pins do not prove provisioning or active host behavior.

The SSR memory-row framing correction uses **C12** `fd190e146c81cd90e361dbdc64eaca50c4271de5` and pin-only **P12** `4e7534a6960919706b9df4c5c221948a0a4ff888`. C12 changes only the dispatcher within the 15-member closure: it validates and strips the fixed helper row prefix before parsing, while malformed rows remain fail-closed. P12 changes only that member digest and `host_tools_sha`; the exact 15-member closure and C10 renderer digest remain. C12/P12 select source only and do not establish installation or active host behavior; exact-P12 CI, signed preflight, approved provisioning and installed self-test are still required.

The bounded SSR memory-watch lead heartbeat uses **C13** `eaac4337dab1ab75ce50eb160fafb37007630e3d` and pin-only **P13** `1449b0c18937bd6ebf81a641e0dd59e8eb5802a6`. C13 keeps the 250ms guard cadence through the pre-OFF lead; P13 updates only the CPU-plan digest and `host_tools_sha` in the unchanged 15-member closure. Source selection does not prove installation or active host behavior; exact-P13 CI, signed preflight, approved provisioning and installed self-test remain required.

The bounded cleanup-failure diagnostics use source **C14** `314afc65d3c3d8ef88e3a9f3f60501c6af10e976`; pin-only **P14** `97fdac9212892c4e03290013687807b506ecc833` selects C14 and records its exact 15-member closure. Follow-on source **Q** `9a31db68f70d38fb80d5c52b831a74ec142db894`, descended from C14 before P14, retries the SSR control read only for a securely verified atomic-replacement race; it does not change the pinned host-tools closure. The unavailable memory-row defaults use source **C15** `c2aa9d69bda7aea4ccfc6e2a8a05e7769ece9d96`; pin-only **P15** `8799396cd21e1388d4bcd8c1f82afb2840e191b7` records C15's exact 15-member v4 closure, changing only the CPU diagnostic plan digest and `host_tools_sha`. This selects source only and does not prove installation: production runs application source M `f48d0c53bfd6617e07f8d1c0020d769338ec9c51` with installed host generation C14. Exact-P15 CI, signed preflight, approved provisioning and installed self-test remain required before C15 is used.

1. Commit **C** changes the host-control closure. The previously installed pin
   cannot authorize the modified closure, so ordinary deployment remains
   blocked.
2. Commit **P**, descended from **C** in the same reviewed change, updates the
   host pin: `host_tools_sha` selects **C** and the exact closure baseline
   records its paths, modes and digests. The pin/resolver is the C source of
   truth; record the actual C/P pair in the signed receipt and verified
   `CURRENT.md`, not in this generic procedure. Run
   `tests.test_platform_host_tools_bundle.HostToolsBundleTests.test_host_tools_provisioning_adr_matches_enforced_generation_pin`
   against P; the host-control closure must match **C** byte for byte.
3. Require full CI success for exact merged **P**, then use the documented
   read-only `mode=preflight` run at **P** to produce the signed
   `build-host-tools` bundle. Verify its exact workflow run/attempt, successful
   builder job, artifact ID/name/digest, inner manifest and closure. The sole
   eligible pre-install failure is that gate's exact missing-**C** refusal
   before build, transaction, transfer or protected write; every other failure
   is ineligible. The signed bundle is evidence for provisioning, not
   deployment authority; the pull-request candidate artifact is not the source.
4. Provision and self-test `/opt/oldsparky/platform/shared/host-tools/<C>/`
   through the approved root-only console or host-image authority. Record **P**
   as `TARGET_SHA` and **C** as `HOST_TOOLS_SHA`; preserve both identities and
   the artifact provenance in the receipt.
   As part of this trusted provisioning operation, create the dedicated
   `oldsparky-load-artifacts` system user and same-named primary group only if
   absent. It must have a unique nonzero UID/GID, no supplementary groups, home
   `/nonexistent`, shell `/usr/sbin/nologin`, a locked password, no sudo rule,
   and no collision with API, web, worker or live-QA identities. If an entry
   exists but violates that contract, provisioning stops for operator review;
   it must not change or repurpose the existing account. The app, workflow and
   bundled executor never create or repair this account. For a wholly absent
   account and group, the trusted root operator may create them with:

   ```sh
   /usr/sbin/groupadd --system oldsparky-load-artifacts
   /usr/sbin/useradd --system --gid oldsparky-load-artifacts --no-create-home \
     --home-dir /nonexistent --shell /usr/sbin/nologin oldsparky-load-artifacts
   /usr/sbin/passwd --lock oldsparky-load-artifacts
   ```

   If either name already exists, or a command stops partway through, stop and
   inspect the exact account state instead of retrying or repairing it
   automatically. Verify the resulting contract using the bundled `owner`
   command and retain only its success status in the root provisioning
   receipt. The later `host-capabilities` check must also pass before any
   retained-load workflow uses this capability.
5. Activate the bootstrap-only range through the authenticated automatic
   baseline-reconcile path. Its exact full-CI and runtime proofs, current
   deployed-source proof, cumulative classifier result and lock-held host
   recheck remain mandatory.

For route (b), the pre-child fallback applies only if the official verifier
is unavailable at its fixed window and all other source/backup checks passed.
Cancel that exact AUTO run before child dispatch; confirm terminal cancellation, no child, app/host write, pending transaction or competing operation, and discard its bundle. Continue only through route (a) on current **P**, with
successful exact Security and read-only `mode=preflight` builder/attestation
evidence and verified bindings. After provisioning/self-testing **C**, require
fresh successful same-**P** preflight including installed host capability.
The missing-**C** retry applies only to a sole read-only generation-gate failure
before writes. It includes terminal AUTO `host-readiness` exit 10 after its
1,800-second wait, with exact `Exact host-tools generation is not installed yet.`
output. Only the original AUTO attempt (attempt 1) qualifies. Authenticate its
completed run and exact-attempt `/actions/runs/{id}/attempts/{attempt}/jobs` API records;
require repository `StrayForest/old_sparky`, workflow path
`.github/workflows/platform-production-autodeploy.yml`, event `workflow_run`, branch
`dev`, head **P** and matching attempt. `dispatch` and `backup-proof` must succeed;
only the named `host-readiness` installed-generation verifier may fail, and
`dispatch-production` must be skipped. Fetch only its log by exact job ID/positive
step number; require the exact diagnostic and terminal exit 10, reject any other
failed or ambiguous record. No child, transfer, app/host write, pending transaction,
live waiter or lock may exist. Other errors/timeouts are ineligible.

Require current **P**, exact successful current-P Security, unchanged app tuple,
no competitor, and the still-unexpired backup proof bound to that Security run,
attempt and SHA. Provision only from a separate failed exact-P `mode=preflight`
artifact whose sole eligible failure is missing **C**, via route (a); then get a
fresh passing same-P preflight. The 9,000-second backup deadline is API polling,
not age; artifacts expire after 7 days. If expired or revalidation fails, stop
and start a new exact-P Security attempt through the normal chain. Otherwise
rerun **all jobs once** on the terminal AUTO run; `backup-proof` revalidates the
existing backup only. Verify the new attempt and fresh child; never rerun
child/partial jobs or manually dispatch `mode=deploy`.

This avoids self-referential merge-SHA pins and ensures the reviewed generation
is built, attested, provisioned and tested before use. Never pin a mutable branch,
copy a generation, upload an installer, self-install from CI, bypass baseline
proof or manually dispatch normal deployment. Repeat **C → P**, signed
provisioning and automatic reconcile for the next intentional bump.

## Runner and active-application source binding

A successful cumulative baseline-reconcile may be a verified no-op when the
new runner commit changes only an explicitly approved, non-deployable
host-tools or recovery-evidence path family. Such a run must not create an
application release just to make the runner SHA equal the already-active
application SHA. Instead, the normal deploy workflow publishes one
authenticated no-op source receipt. It binds the runner SHA and exact deploy,
security and auto-deploy run/attempts to the canonical cumulative no-op
manifest, artifact ID/name/digest, and the complete active-release baseline
tuple. The receipt is evidence of the already-active source; it grants no
provisioning or deployment authority.

Load and live-QA workflows keep the checked-out runner SHA as their source and
`target_sha`. They derive a separate application target only from the
validated receipt’s `baseline_identity.source_sha`; there is no caller-supplied
target override. Same-source runs continue to use the existing schema without
a receipt. For a verified no-op mismatch, C2 receives the runner SHA plus one
closed nested `source_binding` object. The immutable C2 guard validates that
object and the source relationship, and the active fixture/cleanup helper
re-reads the complete nine-field release tuple while holding the retained-load
lock. It refuses before publishing readiness or performing database/browser
work if the tuple or installed capability differs. Finalization and export
cleanup repeat the tuple check before touching release state. Reports retain
both runner and application identities and the canonical binding digest, so
candidate, origin, evaluator and sanitized evidence cannot conflate them.

Delegated binding preserves the immutable host-tools pin: the provider is
verified against its manifest/provenance, and installed C2/P must include the
app-side capability before accepting runner/application mismatch.

## Consequences

Source **C** `5849001b78aed824527f474c4c3586108019c402` updates the 15-member v4 pin with the dispatcher’s bounded Python-helper launch and export-removal status protocol. Application workflow and CPU-pair changes remain app-side. This is provenance, not installation proof; production requires exact-target CI, signed preflight/provenance, approved provisioning and installed self-test. The host-control trust boundary is independent of application releases and cannot be repaired by candidate code in a secret-bearing job. A host image or operator must provision each reviewed generation before deployment; this is the rollback/supply-chain trade-off for preventing candidate source from becoming production authority.

Source **C** `c635240ba9e146e12e1d3a4d43c65224bf87553e` adds bounded private public-browser failure reports and makes validated failed counts fail the outer launch even when Playwright exits zero. Pin-only **P** `e78b290344d288ae9b137390871b3d28187ade09` records its exact 15-member closure, including dispatcher SHA-256 `5d62f944185af3926705b563844ff819268cf7827ca9d7cb5b01398a8da12da6`. Exact-P CI, signed preflight, approved provisioning and installed self-test remain required. At PR preparation on 2026-10-20, installed **C** was `5849001b78aed824527f474c4c3586108019c402` per CURRENT; this is historical state, not activation proof.
The current pinned dispatcher/supervisor route includes the bounded A↔B runtime-profile workflow. The pin-only change refreshes the exact 15-member v4 closure; it does not establish installation. Exact-target CI, the signed host-tools artifact, approved provisioning and installed-generation self-test remain required before using the route.
## Current pin verification and provisioning
Ordinary deployable routes strictly resolve `platform/contracts/host_tools_pin.json` from the exact checkout with `/usr/bin/python3.12 -I platform/tools/platform_host_tools_pin.py resolve --source-root "$PWD" --target-sha "$TARGET_SHA" --expected-repository StrayForest/old_sparky`. Record the resolver-selected source in the operation receipts. The classifier selects the guarded candidate-source bootstrap only when the complete change set matches the closed C host-tools provisioning family plus docs, including when those paths also overlap the recovery-bootstrap family. The exact recovery-bootstrap publisher workflow is an artifact-only C route companion when at least one host-tools source member is present. It keeps its recovery-bootstrap identity and exact publisher-SHA checkout, has read-only contents/actions permissions, and is not part of the installed 43-tool closure; publisher-only changes retain their recovery-bootstrap route. P activation workflow and pin paths remain outside the C family. This companion does not change the operator command, pin contract or installed tool list. That preflight runs `validate-c-bootstrap` against immutable C2 pin records and the exact candidate closure; it emits no SHA, grants no activation authority, and has no live E or SSH dependency. Recovery-bootstrap changes outside the exact C host-tools family and every ordinary deployable route keep strict resolution. AUTO also keeps strict resolution and may terminate before dispatch when the installed C2 pin cannot resolve the candidate closure; verify no application or host mutation. Follow the deployment runbook’s exact-P preflight, eligible missing-C refusal, C2-mediated provisioning, fresh preflight and AUTO retry sequence. `CURRENT.md` owns the installed active generation.
