# ADR: Release-independent production host-tools generations

Status: accepted for the host-capability gate

Run IDs, pins, receipts and `active`/`current` labels in checkpoint paragraphs are historical; [`CURRENT.md`](../CURRENT.md) owns the installed generation and pin.

## Decision

The PR candidate is evidence-only. Production uses the normal auto-parent bundle after successful push Security and source-bound backup for the final merged `dev` SHA and exact Security run/attempt.

Reviewed C `0150268ba93eaeb1358bb9c8399c643c7cda021c` adds backward-compatible optional fresh-venv evidence validation; pin P `cfde473dd2d5192b7845623e81ec46877890d6ae` records its exact 15-member closure. Exact-P2 `b0538937fde0029a854d2ab65d67b4a42354ad26` Security `39567825253/1` passed; preflight `39569921744/1` published the signed bundle before its expected missing-generation refusal. Approved root-console provisioning verified its provenance, atomically published all 17 immutable members and passed installed self-test; receipt SHA-256 is `654f5a4c1d7f7b7ed951ec0bf8802e78cc033dc05cdf824af5232acf9eff4eb4`. Repeat exact-P2 preflight `39570359528/1` passed immutable capabilities and production preflight. C4 remained preserved at that checkpoint; application activation required the subsequent exact-source release chain. The bounded authenticated-HTML diagnostic then used source **C** `4ba220032cb1fba23a8b40c39258efb8dafa1a9c` and pin-only **P** `2f95edfc7b3e30d6758e74b913f6da9172564a45`; P selected C and recorded the exact modes/digests of the unchanged 15-member, four-component v4 closure, with only the dispatcher digest changed in that generation. C rejected duplicate correlation-authority headers and aligned typed coverage evidence; the dispatcher accepted the exact producer-approved CPU category enum union while rejecting unknown labels. Correlation and QA parsing remained sealed in the pinned plan with no extra helper dependency. Earlier run `40952242703` on superseded source `4617e3b377dc98d9b2284ef0764b8e9a570d25e2` passed host-tools preflight, web-quality and web-hermetic but recorded a backend DB-free failure before it was superseded. That result is historical; see [PR #331](https://github.com/StrayForest/old_sparky/pull/331) for hosted-check status at the time. These source commits were not installation evidence; only the provisioned generation recorded in `CURRENT.md` establishes current installation state.

Production deployment control is a release-independent, host-provisioned generation at `/opt/oldsparky/platform/shared/host-tools/<HOST_TOOLS_SHA>/`.

The application release SHA (`TARGET_SHA`) and host-control generation SHA (`HOST_TOOLS_SHA`) are separate
contracts. The repository-owned bounded pin at
[`platform/contracts/host_tools_pin.json`](../../contracts/host_tools_pin.json) is the only source for
`HOST_TOOLS_SHA`. The retained-load export-authority bump uses **C**
`47551d9c9278da79234314aade6aa1ce55d7f979` and pin commit **P** `b806ff4f141b29d2d970ada36b2e3521cd2ce1e9`;
the pin records C's exact 14-member closure. Root provisioning and the exact-P preflight/reconcile remain
pending the reviewed merge and are required before the capability is used. Pin-only P
`01cb972cd6370490031625a2ec4aff973c5c5564` selects cleanup transport generation C
`b98e54f0a3f90dfb1b34883c0aa9334222b3ac49`. Its 15-member closure includes the dispatcher and input guard; pin
resolution does not prove provisioning. Follow-up stdin-boundary and cleanup-ownership correction uses **C**
`9b9c0317776b8e788d916b2eb5d4d7ac9cb71af8`; its pin update records the same 14-member closure with the exact
changed dispatcher and input-guard digests. Exact-P preflight and root provisioning remain required before
that generation is used. The sudo-policy denial compatibility correction uses **C**
`f997be4747f70631b79439d02deffd1160bea149` and pin commit **P** `246184a12e19fcb2b9e3aabf2cd7d767a08d2214`; P
records C's exact 14-member closure. Its retained-load executor accepts only status 0 or 1 paired with the
exact single ASCII denial line for the fixed artifact account and local host. Granted privilege output, extra
output, other statuses and check errors remain fail-closed. Exact-P provisioning and the installed generation
self-test are required before this generation is used. The deploy-supervisor inventory alignment uses **C**
`53e99544da7a98e14909f4cd17737cb76e176d22` and pin commit **P** `626d7c03a79b0a5bff46185bdf4398d547c055a3`; P
records C's exact 14-member closure. C includes `platform_retained_load_export_executor.py` in both the
supervisor's exact manifest inventory and its root-owned helper metadata checks, matching the dispatcher and
signed bundle. Exact-P provisioning and the installed generation self-test are required before this generation
is used. The safe-environment interpreter metadata correction uses **C**
`b186fbd177ab82330c1ec001d96a2d40474f9552` and pin commit **P** `4c954d02494f2f25a9da112bf26e8c02ef6636a2`; P
records C's exact 14-member closure. The fixed production venv Python path is a root-owned, single-link
symlink that must resolve to `/usr/bin/python3.12`. The validator checks the resolved interpreter as a regular
root-owned, single-link file with no group/world write or set-id bits; it does not treat Linux symlink mode
`0777` as target write permission. The exact manifest-bound payload, source, approved-tool, script and
runtime-ancestry checks remain required. Provisioning and the installed-generation self-test are required
before this generation is used. The active application release and production health are owned by
[`CURRENT.md`](../CURRENT.md); this ADR does not duplicate those changing facts. The retained-export
pin-comparison correction uses **C** `97f90674ccc45d6e223ee2793ed3f3c46d928fff` and pin-only **P**
`ef48bd2b6b354a95094dd51260397759b4342445`. P binds the exact 14-member C closure. The pin records source Git
modes (`0644` or `0755`); the builder normalizes installed tool files to `0555`, with `capabilities.txt` and
`manifest.json` at `0444`. Compare the closed path set and each digest by exact relative path, and validate
source and installed modes against their separate contracts instead of comparing those mode values directly.
The next dispatcher correction uses **C** `bc1c731454f9f34c1fac8d50ba66960cfe1bf1b7` and pin-only **P**
`a0a3390e9d52c5080c9c4d46fba4643e0201f08b`. P records C's exact 14-member closure; the external cleanup and
export-removal branches forward the validated `load_run_id` and `cleanup_run_id` fields instead of reading an
absent `run_id`. The reviewed source pin is not proof of installation: the verified production app is
`01bde73dffe2c7532be97f6c14c07f32e0f41b90` and the installed host generation remains
`b186fbd177ab82330c1ec001d96a2d40474f9552` until signed-artifact provisioning and the installed-generation
self-test for C complete. The live-launch status and bounded-collection correction uses **C**
`f8909e185fd5120606d43a675ce146287be3b10f` and pin-only **P** `6e877addc8b49880c6b83f7c56d93e6454db4da5`. P
records C's exact 14-member closure. The dispatcher accepts only the fixed SHA-bound live-launch status record
from the installed supervisor; it does not forward child output. The supervisor treats `oldsparky-platform` as
the required live-QA identity while keeping the legacy `oldsparky` name in collision checks. The bounded
collector limits both retained status bytes and total stream bytes, and verifies process group closure before
reporting completion. Signed provisioning and the installed-generation self-test for C are required before
this generation is used. The compact Live QA runtime and shared-venv verifier candidate uses **C**
`032f3879876ab9501b36336219e4d09b95db26b0` and pin-only **P** `55f52c871055b75847b9b884e168d01c8385b5bc` with
the exact canonical 14-member closure. Exact-P full CI and out-of-band provisioning remain pending; this
source pin does not establish that the generation is installed or active in production. The complete-archive,
space-bounded bootstrap extraction follow-up uses **C2** `382e2b93a69e0352a70feea474f33559f34d28b0` and
pin-only **P3** `13e635a7d8cb1c5d5c00bbcffca34af1f547e28f`, with the exact ordered 14-member closure. Exact-P
full CI, signed provisioning and the installed self-test remain required; these source commits do not
establish production installation or activation. Source generation **T**
`532fd2ecefd53d19e7099f0cb9076c19fb0644dc` adds the separate, disabled-by-default SSR heap metrics selector to
web runtime rendering and the static-8 diagnostic profile. It emits only bounded numeric RSS/V8 heap/GC
samples; it does not change request behavior, admission, resource budgets or production service state. The
prior source generation adds a closed pre-supervisor `dispatch` result to the existing source-bound
live-launch status parser; it does not loosen the supervisor's failure-stage allowlist. Source generation
**R** `3bde55d29ab7e7b1102b0f1f36608f7ffd4a73ab` makes the production supervisor select the heap-metrics key
whenever it applies a managed runtime profile. The static-8 profile therefore enables the reviewed sampler,
while baseline and other profiles explicitly write their reviewed false value. Baseline rollback selects the
same key and clears the diagnostic setting. Pin-only commit **S** selects R and records its exact ordered
14-member closure; it does not change the installed host generation. The earlier immutable generation
`f5365c6a56a7e8dad21054e8ae69e0001914adae` remains a separate historical pin; that historical pin does not
establish its continued presence or which generation is active. The installed-generation manifest verifier and
the production retention ledger are the authorities for that state. The bounded `host-capabilities` self-test
for the new generation must still include `release_baseline=1`, `retained_load_export_cleanup=1`,
`retained_load_source_binding=1`, and `python_bytecode_disabled=1` before the active app may accept a
runner/app source mismatch. This pin is source provenance, not installation evidence: the new generation still
requires ordinary exact-S full-CI, preflight source/artifact verification, and approved out-of-band root
provisioning and self-test at
`/opt/oldsparky/platform/shared/host-tools/3bde55d29ab7e7b1102b0f1f36608f7ffd4a73ab`. Do not infer that the
new generation or final pin-bearing application SHA is installed from this repository value. The bounded
LiveQA count protocol and authenticated-read-admission candidate use source **C**
`bbd7fd6f46dfbd21c3dfd6b1b27f6409c580196e`; its pin-only child selects C and updates exactly the dispatcher
and shared-environment config digests in the 14-member closure. The selected 24x8 profile keeps the existing
32-slot admitted-plus-waiting envelope and temporarily enables only the bounded numeric heap sampler. Exact-C
CI, signed provisioning and installed self-test are still required; this source pin does not prove activation.
The fixed-enum early Live User QA failure-boundary diagnostics use source **C**
`a45d5e9cd42b7a738cea76ee8e3dc411d79b36c3` and pin-only **P** `e8557e430958019941f6482975cdbde4223e28a8`; only
`platform_workflow_remote_dispatch.py` changes within the 15-member host-tools closure, and exact-P full CI,
signed preflight, out-of-band provisioning and installed-generation self-test remain required. The
release-diagnostics and test-impact preflight update uses **C** `d33abd32194074d8331ea19bc9c77523afbdf688` and
pin-only **P** `25a0a65d9cd20fd0da3f95b5f3920314cdd9dc48`; its 15-member closure changes only the dispatcher
and supervisor, adding closed venv-policy stages and stable recovery workflow-identity validation. Exact-P
full CI, signed preflight, provisioning and installed self-test remain required; neither commit proves
installation. The pin records the expected repository, exact lowercase commit and a closure baseline of paths,
source modes and digests. The resolver requires that commit to be a reachable ancestor of the reviewed
application target. There is no `current` or application-SHA fallback.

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
sudo fallback. The secret-free `build-host-tools` job publishes the exact
pinned bundle as a GitHub Actions artifact. The environment-approved
`host-capability-preflight` performs full artifact validation before release
build/preflight work: exact artifact ID/name/source/run/attempt, API size and
digest, closed outer ZIP, closed inner inventory and manifest, and successful
exact builder job/steps. The outer Actions artifact digest authenticates the
downloaded ZIP container; the inner bundle is independently verified against
**C**'s source bytes and modes selected by the exact **P** pin. The manifest is
checked as data, not used as the source of trust. Before the first host write,
the production consumer rebinds the closed handoff, re-fetches exact artifact
metadata, and repeats the source/content checks. A missing or mismatched attempt
field in nested artifact metadata is resolved only through the authoritative
`/actions/runs/<run_id>/attempts/<run_attempt>` jobs API; no Sigstore lookup is
part of this normal production artifact proof.

The runner-side installed-generation verifier checks all contract members with
two bounded read-only SSH calls: one fixed `/usr/bin/stat` invocation and one
fixed `/usr/bin/sha256sum` invocation. Each receives the allowlisted paths in
the exact `files.sha256` order, followed by the same independent manifest and
capabilities rechecks performed by the prior verifier. Metadata output
includes each path; digest output includes each digest and path. Both outputs
must match the complete expected byte sequence, including row order and
count. Each command keeps a 60-second timeout and a 16 KiB stdout cap, and
failures retain the `member_metadata` or `member_digest` stage. The closed
inventory, capability self-test and unchanged lock-held final verification
still run afterward; that final verification independently checks every
member, root data file, inventory and dispatcher capability while holding the
canonical release and LiveQA locks. The batch reduces SSH session setup while
preserving exact-path and anti-drift checks; it does not change the missing
generation fallback eligibility. For the v5 layout (43 tools and two root
data files), a successful no-contention readiness check uses 9 authenticated
SSH command sessions after host-key scanning, down from 99 with per-member
pre-lock checks; lock contention adds only the existing lock-final retries.

The secret-free candidate release build may run in parallel with this host
capability gate after its own source and proof prerequisites. Production waits
for both the immutable artifact build and successful host capability preflight
before transfer or install, then revalidates the exact API/source-bound
artifact. The consumer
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

The [candidate workflow](../../../.github/workflows/platform-host-tools-candidate.yml) consumes a successful PR
`Platform security and build` attempt via `workflow_run` on trusted `dev` with read and scoped provenance
attestation permissions. It has no secrets, production environment, status or deployment writes.
Only immutable default-branch commit **T** supplies validators, sibling helpers and the bundle builder.
Isolated `python -I -B` treats PR head **E** as data.

Except for the [source proof](#non-activating-v5-source-proof), resolve the pin in **E** with trusted tools.
Require the exact closure, digests and strict ancestors base and **C**. Reject malformed, ambiguous or unrelated histories.
Even after merging `dev`, only `C ∈ reachable(E) \ reachable(base)` qualifies for review evidence.
A generation reachable from the base returns `eligible=false` without an artifact.

Attest the deterministic inner bundle before upload. Bind both names to the PR, **C**, **E**, run and attempt.
Read back each ZIP, checking bounded metadata, digest and exactly one member. The bounded mode-0600 evidence
JSON records `deployable: false`. Production workflows consume neither candidate prefix.

### Non-activating v5 source proof

Land the verifier on `dev` first. Leave the pin, workflows and verifier unchanged in a
separate same-repository PR using one [classifier](../../tools/platform_ci_classifier.py) set.

- Dispatcher proof requires the parser, input guard, remote dispatcher and both tests
  in `HOST_TOOLS_C_PR_REQUIRED`. Only `HOST_TOOLS_C_PR_COMPANIONS` may accompany them.
- Parser proof requires exactly `HOST_TOOLS_C_PR_SYSTEMD` comprising `platform/tools/platform_release_systemd_state.py`,
  `platform/tests/test_platform_release_systemd_state.py` and [the deployment runbook](../deployment-runbook.md).
- Deployment smoke proof requires exactly `HOST_TOOLS_C_PR_DEPLOY_SMOKE` comprising `platform/tools/platform_deploy_smoke_impl.py`,
  `platform/tests/test_platform_deploy_smoke.py`, `platform/tools/platform_test_catalog.py` and [the deployment runbook](../deployment-runbook.md).
  Keep the verifier and pin in separate PRs. The proof grants no activation authority for the cumulative range.

Require full Security on **M**, independent review of **E**, identical trees and an event base
matching the immutable `dev` classifier commit preceding **E**. Only base tools recompute the
route digest, verify the unchanged pin against the generation and base, and check all 43 files.
The candidate workflow verifies the complete Security attempt and repeats the proof on **E**
against the authenticated merge tree without generation output, artifacts or attestation.
Stop on mismatch. If `dev` advances, refresh, retest and review the new head.

Require full push Security on **C**. AUTO may back up then refuse the old pin before dispatch.
Verify no host or app mutation. Follow [provisioning](#one-time-operator-provisioning-out-of-band) for separate **P**.
Classify the full range from the active release, including permitted [activation companions](#intentional-host-tools-bump-lifecycle) outside the closure.

- Only the dispatcher proof has the original verifier-plus-**C** source-only exception.
  Its **C** plus **P** requires runtime checks, installed-generation proof and app activation.
- Parser **C** plus pin-only **P** after verifier activation requires authenticated recovery-only
  reconciliation. Verify the app retains its old pin. Including the external-load workflow's pin
  check and its tests in **P** requires full Security, installed-generation proof and normal app
  activation. A range still containing the runtime-sensitive baseline fix also requires runtime checks.

**Block external load** until the exact `dev` pin resolves to the same installed generation as the
[active app pin](../read-only-production-readiness.md). The [external-load workflow](../../../.github/workflows/platform-production-external-load.yml)
must verify matching pins before fixture setup. [Export cleanup](../../tools/platform_workflow_remote_dispatch.py)
checks again. After a no-op with different pins, wait for app activation carrying **P** and recheck before dispatch.

### Closed source-versus-tested merge identity

Bind canonical repository, workflow ID/name/path, run ID/attempt/conclusion,
PR number, repositories, refs, base SHA and `workflow_run.head_sha` (**E**) across
the event, exact-attempt API response including `pull_requests`, and current PR.
Require non-null `merge_commit_sha` (**M**), one `GET /git/matching-refs/pull/<N>/merge`
result, and `GET /commits/<M>` with matching ref, tree and ordered parents
`[base, E]`. Reject missing, stale or substituted data without a head fallback.

Require the summary's `tested_sha` and classifier target to equal **M**. Verify the
closed route manifest against the summary digest and check any split provenance
fields against the complete immutable context. Bind job and artifact identities
to the exact attempt, **E**, source ref and workflow. Commit status is advisory.
Before attestation and again before upload, reread the exact and latest runs,
PR, merge ref and commit. Reject any context change. Production push and deployment
authority remains with the separate classifier and release contract.

## One-time operator provisioning (out of band)

The maintained [`platform_host_tools_provision_operator.py`](../../tools/platform_host_tools_provision_operator.py)
supports **route (a) only**, using a read-only `mode=preflight` producer at
current merged `dev` **P**. It refuses AUTO-parent and deployment-child
artifacts; routes (b)/(c) remain separate contracts. Workflows never install.

### Temporary C29 source worktree

`/tmp/oldsparky-p-candidate-c29` is an owner-only route (a) worktree created
just in time at verified **P**. It remains excluded from automated retention.
The [C29 lifecycle runbook](../operator-storage-retention-runbook.md#one-time-c29-source-worktree-lifecycle)
defines exact preflight, setup, helper, retirement and abort steps; preserve
identity validation and use native Git without force.

Prepare official isolated GitHub CLI v2.105.0 per the
[artifact verification procedure](production-host-tools-attestation-verification.md),
and keep its private directory/cleanup trap active through the command. The
helper enforces version/path and uses it for authenticated GitHub API reads and
artifact download; do not use `gh` from `PATH`.

Required inputs: root-owned canonical `/root/old_sparky` or explicitly selected managed worktree `/tmp/oldsparky-p-candidate-c29`, with `HEAD`, `origin/dev` and authoritative GitHub `dev` equal **P** (resolver derives **C**); exact successful Security **P** run/attempt; and exact production `workflow_dispatch` at **P** with dispatch-input artifact proving `mode=preflight` and Security identity, plus both artifact IDs. Tracked changes fail; untracked paths are ignored. Before pin resolution or bundle loading, the helper binds the operator, pin resolver, bundle verifier and `platform/contracts/host_tools_pin.json` to **P**'s tree bytes/modes, root-owned file identities, fixed non-writable parents and no-follow reads. Managed mode requires the exact registered path plus `--managed-worktree`; it checks the root-owned non-symlink `.git` file, admin directory, `commondir`, backpointer and common directory, rechecking device/inode identity before and under lock. `/tmp` is the only writable ancestor (root-owned `01777`); descendants are root-owned and group/other non-writable. No arbitrary source root is accepted. Missing or substituted paths fail even if Git hides them. Require the exact preflight run/attempt, dispatch-input and bundle artifact API records, successful builder job/steps, outer digest, and independent **P**-pin-to-**C** member/source/mode comparison. The only failed job/step pair may be `Verify immutable production host capabilities` / `Validate root SSH identity and installed generation` (API-redacted label: `Validate *** SSH identity and installed generation`). Fetch only its unique positive `steps[].number` log as plain text with pinned CLI API `2026-03-10`, into private `0600` output capped at 2 MiB (`--allow-escape-sequences` only for this capture). Require the exact missing-**C** diagnostic followed by terminal 10 outside echoed source; any extra error, skip, missing log or ambiguous binding aborts.

After install, a fresh same-**P** preflight must pass fully, including installed host capability.

Use that preflight's bundle name `platform-host-tools-bundle-<run-id>-<attempt>`
and input name `platform-production-deploy-input-<run-id>-<attempt>`. The helper
rechecks the exact run/attempt, successful builder and sole eligible missing-**C**
failure; authenticates both artifact API records and outer ZIP digests; resolves
**C** again from **P**; and checks the v5 inventory, member bytes and modes
against that source. It does not use a self-declared manifest or a Sigstore
lookup as provenance. Do not manually extract, substitute a PR candidate or
print logs.

Run this from the prepared verifier shell as root, filling the run/attempt and
artifact IDs from the exact API records and using an operator change identifier
that contains no secret or personal data:

```bash
set -euo pipefail
SOURCE_ROOT=/tmp/oldsparky-p-candidate-c29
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
test "$("$GH" api repos/StrayForest/old_sparky/git/ref/heads/dev --jq 'select(.ref == "refs/heads/dev" and .object.type == "commit") | .object.sha')" = "$TARGET_SHA"
/usr/bin/python3.12 -I -B \
  "$SOURCE_ROOT/platform/tools/platform_host_tools_provision_operator.py" provision \
  --target-sha "$TARGET_SHA" --source-root "$SOURCE_ROOT" --managed-worktree --gh "$GH" \
  --security-run-id "$SECURITY_RUN_ID" --security-run-attempt "$SECURITY_RUN_ATTEMPT" \
  --preflight-run-id "$PREFLIGHT_RUN_ID" --preflight-run-attempt "$PREFLIGHT_RUN_ATTEMPT" \
  --bundle-artifact-id "$BUNDLE_ARTIFACT_ID" \
  --dispatch-input-artifact-id "$DISPATCH_INPUT_ARTIFACT_ID" \
  --operator-change-id "$OPERATOR_CHANGE_ID"
```

Before locking, bind active release source (ancestor of **P**) and the app pin
at exact mode `0644`; verify the pin via `platform_host_tools_pin.validate_release_pin`
and the pinned active v4 or v5 generation, including exact pin closure, member
digests, modes and lock helper. Run only its lock helper, never `current/tools`.
Under lock it rechecks the snapshot and validates release/service/disk/source, `dev` and
**P**→**C**; any unsupported version or drift fails closed before publication. Every release-state read enforces the configured free-space reserve; before/after and under-lock comparisons bind current and previous slugs, active source SHA, old-generation inode and required reserve, ignoring only observed `available_bytes` because filesystem accounting can change between adjacent read-only snapshots. A later snapshot below reserve still aborts before account, LiveQA, stage, receipt or publication changes; identity or reserve changes remain a closed refusal.
It accepts a valid `oldsparky-load-artifacts` account or creates both user and group when absent; partial/invalid accounts abort, and only the old generation's bound `owner` command runs.

It verifies exact 45-member v5 inventory/modes/digests, stages root-owned bytes
without execution and publishes by no-replace rename. Only the fixed installed
`host-capabilities` command runs afterward, with isolated Python and bytecode
disabled. The previous generation and `current` stay unchanged. Post-rename,
self-test or receipt failure quarantines only the proven new inode/tree; if
identity is uncertain, it stops without deleting that path.

Success prints generation inode, receipt path and SHA-256. The root-only receipt is
`/root/.oldsparky/host-tools-provision-<preflight-run-id>-<attempt>/provisioning-receipt.json`.
It binds active source/pin/lock identity, Security and preflight runs,
builder/failed job IDs, artifact ID/name/API digest, outer and inner ZIP
digests, source SHA, manifest and `missing_generation_step_sha256`, self-test
and published inode; its digest is separate, not self-referential. Temporary downloads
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
A range containing application changes proceeds only when the cumulative route is full, deployable and non-fallback, with
exact-target runtime gates when required. Immediately before protected release work, the
pinned supervisor rereads and compares the complete baseline tuple while
holding both production locks. **P** remains the application target and
`HOST_TOOLS_SHA=C` names the bytes at the immutable generation path; never
require `TARGET_SHA == HOST_TOOLS_SHA` or treat the CI artifact as deployment
authority. The one closed-preimage incident exception and its fixed P-only proof contract are documented in the [committed predecessor procedure](../deployment-runbook-predecessor-attestation.md).

## C2 to v5 candidate-controller bootstrap

`validate-c-bootstrap` verifies the active pin and exact 43-member C bundle without live-E/SSH; it emits no authority.
The C2 pin has 15 source entries; the installed manifest has 16 including metadata. All eight Security gates apply.
The flat-Alembic C route requires the exact `platform_release_deploy.sh`, `platform_run_alembic.sh`,
and `platform_runtime_common.sh` trio; partial or unrelated-controller ranges remain runtime-sensitive.
The controller preflight validates flat C helpers and runtime context only; candidate migration helpers remain regular source-bound release files, validated in the authenticated target archive before quiescence and rechecked under the staged candidate after transaction and pointer identities are bound.

The sole web exception is `platform/apps/platform_web/package-lock.json`,
admitted only beside a genuine C host-tools source member in an otherwise
closed C/docs/approved-companion range. It verifies immutable Git blobs:

- Lock SHA-256: `1cc9b72de6e8bc978aae575c5c8f171da2613422fc048e31a8aff6ef1cc5c835`
  → `21a28e76f4d9b1916532853568613393769f8ee65c0ae1a9f5e392e596a54f1f`.
- Base and target `package.json` SHA-256:
  `706893652085c101d89720cf68aee9b1b2d42462607a61948b8a624edf4577f5`.

Audit: 42 approved lint-fix records are dev-only and do not intersect 112
non-lint direct-root closure records; all 61 runtime records and root metadata remain
unchanged. Full `npm audit`, including dev dependencies, reports zero findings.
The lock is outside the installed 43-tool closure. Only these digests qualify;
lock-only, `package.json`, app and P changes keep ordinary classification.
AUTO refusal before dispatch must leave app/host state unchanged; do not force
a no-op. Follow exact-P full Security,
signed preflight, eligible terminal missing-C refusal, C2 provisioning, fresh
preflight and AUTO retry in the
[deployment runbook](../deployment-runbook.md#normal-production-deploy-through-github-actions).
A source pin or passing CI does not prove installation.

## Intentional host-tools bump lifecycle

C2's v4 closure has 15 source files and 17 packaged members, including its
manifest and capabilities. Its CPU control is `platform_cpu_diagnostic_plan.py`
with capability `cpu_diagnostic_plan_control=1`.
For a closure change, create C then descendant P, which pins C's exact files,
modes and digests. Never self-pin P; follow the verified procedure below.

Historical C/P checkpoint details are omitted; `CURRENT.md` owns installed-state
evidence. Apply each future closure change with the C → P procedure below.

1. Commit **C** changes the host-control closure. Push **C** to `dev`;
   its exact-SHA full `Platform security and build` push run must pass before
   creating **P**. PR/`workflow_dispatch` runs do not qualify; the installed pin cannot authorize **C**, so deployment remains blocked.
2. After **C**'s exact-SHA full `Platform security and build` push run on
   `dev` succeeds, create pin-only **P** as its descendant. P updates
   `host_tools_sha` to **C** and records exact closure paths, modes and
   digests. P may carry scoped activation, acceptance, test and documentation
   companions but cannot change pinned host-tool source bytes. The pin is the
   C source of truth; record the C/P pair in the signed receipt and
   `CURRENT.md`. Run
   `tests.test_platform_host_tools_bundle.HostToolsBundleTests.test_host_tools_provisioning_adr_matches_enforced_generation_pin`
   against P; the host-control closure must match **C** byte for byte.
3. Require full CI success for exact merged **P**, then use the documented
   read-only `mode=preflight` run at **P** to produce the source-bound
   `build-host-tools` bundle. Verify its exact workflow run/attempt, successful
   builder job, artifact ID/name/API digest, inner manifest and closure against
   the **P**-pinned **C** source and modes. The sole
   eligible pre-install failure is that gate's exact missing-**C** refusal
   before build, transaction, transfer or protected write; every other failure
   is ineligible. The source/API-bound bundle is evidence for provisioning, not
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

For route (b), pre-child fallback applies only if the qualified GitHub API/artifact/source verifier is unavailable at its fixed window and other source/backup checks passed. Identity, digest, manifest, mode or source mismatches are hard refusals, not fallback conditions. Cancel that exact AUTO run before child dispatch; confirm terminal cancellation, no child, app/host write, pending transaction or competitor, and discard its bundle. Continue via route (a) on current **P**, with successful exact Security and read-only `mode=preflight` builder/API/source evidence and verified bindings. After **C** provisioning/self-test, require fresh passing same-**P** preflight including installed host capability.
The missing-**C** retry applies only to a sole read-only generation-gate failure
before writes. AUTO returns terminal exit 10 immediately only when authenticated
`test -d /opt/oldsparky/platform/shared/host-tools/<C>` returns 1, with exact
diagnostic `Exact host-tools generation is not installed yet.`; other SSH or
non-1 results fail. Installed-generation metadata, member digest, capability
and self-test checks remain strict; canonical-lock contention retains its
1,800-second retry budget. Only the original AUTO attempt (attempt 1) qualifies.
Authenticate its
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
child/partial jobs or manually dispatch `mode=deploy`. If the rerun acceptance
is uncertain, hash-bind its private marker/log; never reuse the spent wrapper.
Reconcile AUTO metadata/jobs and attempt 2, all-ref AUTO/deploy/backup, and exact-P
child/transaction state in two complete snapshots at least 60 seconds apart. A
reviewed fresh one-shot may send the documented all-jobs rerun only if both show
attempt 1 remains latest terminal failure, attempt 2 is absent, no queued/active
competitor, child or transaction exists, and original source/backup/provisioning/
preflight/current-release guards still pass. Otherwise stop and reconcile.

This avoids self-referential merge-SHA pins and ensures the reviewed generation
is built from reviewed source, verified against GitHub artifact API metadata and
the independent pin, provisioned and tested before use. Never pin a mutable branch,
copy a generation, upload an installer, self-install from CI, bypass baseline
proof or manually dispatch normal deployment. Repeat **C → P**, signed
source/API-verified provisioning and automatic reconcile for the next intentional bump.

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
At that historical point, the pinned dispatcher/supervisor route included the bounded A↔B runtime-profile workflow. The then-current pin-only change refreshed the exact 15-member v4 closure; it did not establish installation. Exact-target CI, the API/source-bound host-tools artifact, approved provisioning and installed-generation self-test remained required before using that route.
## Current pin verification and provisioning
Ordinary deployable routes strictly resolve
`platform/contracts/host_tools_pin.json` from the exact checkout with
`/usr/bin/python3.12 -I platform/tools/platform_host_tools_pin.py resolve --source-root "$PWD" --target-sha "$TARGET_SHA" --expected-repository StrayForest/old_sparky`.
Record the resolver-selected source in the operation receipts. Closed C ranges
use `validate-c-bootstrap`;
in C/R overlap, R takes precedence only when the exact publisher is present and
the entire set is recovery-only. The publisher is read-only and outside the
installed 43-tool closure; P activation workflow and pin stay outside C.
Push validation binds immutable pin records and the exact bundle without SHA
output, activation authority or live E/SSH. The [closed v5 PR proof](#non-activating-v5-source-proof)
also grants no activation authority. Other routes use strict resolution.
If installed C2 cannot resolve the bundle, AUTO may refuse before dispatch;
verify no app or host mutation. Follow the deployment runbook's exact-P
preflight, eligible missing-C refusal, provisioning, fresh preflight and retry.
`CURRENT.md` owns the installed active generation.
