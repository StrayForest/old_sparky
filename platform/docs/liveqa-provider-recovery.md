# Missing or incompatible LiveQA engine provider

- Status: Active fail-closed operator guidance
- Owner: Production operator and platform release maintainers
- Last reviewed: 2026-12-28

The immutable provider is bound to the exact application source and runtime
manifest. A missing, stale or incompatible provider fails closed; that failure
earns no LiveQA credit and does not authorize release or pointer changes. Follow
the [CSP/live QA runbook](csp-live-qa-runbook.md) for the exact failed gate,
source and cleanup checks. For a candidate deployment failure, use the
[deployment runbook](deployment-runbook.md#release-state-activation-and-recovery)
and preserve its exact transaction and artifact bindings.

Do not install, copy or replace a provider from a checkout, temporary project
copy, prior task artifact or another release. The checked-in `provider-recover`
command is pinned to one historical source SHA and runtime-manifest digest; its
completed invocation is preserved as the
[2026-10-15 recovery record](archive/liveqa-provider-recovery-2026-10-15.md)
and is not a general repair path.

Before a new provider-only recovery can be considered, the production operator
and release maintainers must bind a reviewed procedure to the exact active
application SHA, failed workflow/run attempt, authenticated runtime artifact
and manifest, and the current/previous/active consumer identities. The
procedure must use a supported source-bound helper under the canonical release
lock and verify all protected consumers before and after publication. If the
current source does not provide that exact path, stop with the failure
preserved and route a reviewed forward correction through the normal
[GitHub Actions release chain](deployment-runbook.md#normal-production-deploy-through-github-actions).

## One empty Playwright marker for deployment 52717976876/1

Only the production operator may run the [marker helper](../tools/platform_live_qa_marker_recovery.py).
The only permitted mutation to the provider
is a no-replace rename of the incidental empty file
`provider-runtime/browsers/chromium_headless_shell-1228/DEPENDENCIES_VALIDATED`.
Do not install an engine, change permissions, rerun preflight, or change a
pointer. This exception expires on any binding change.

### Confirm eligibility

Verify the [failed preflight marker](liveqa-runtime-preflight-diagnostics.md)
from child `52717976876/1`, job `163160637942`, AUTO `52717639504` and
successful backup `52717701874`. Require exactly one
`runtime_preflight_provider_tree` failure before quiescence. Match each
successful Security attempt to the production child that produced the
authenticated release ZIP and its source-bound metadata. The candidate
child failed preflight after publishing the ZIP. Keep artifact contents private.

| Role | Source | Security attempt | Production child attempt | Artifact ID | ZIP SHA-256 |
| --- | --- | --- | --- | --- | --- |
| Failed candidate | `63b2c8c0d76519c738a9d2c629cb178305220ddc` | `52716392536/1` | `52717976876/1` | `18227331137` | `b8dc25037b0d604c0212ec795841d9e31fa6997a2adb70d21cdb79bd52d5dd59` |
| Current and active | `f8eedbd95c4807eda83e13f25cec26b3b0b6754b` | `52640628009/1` | `52642119062/1` | `18194928136` | `62c2c39cb550abd6829f0e23a2643220c587f5701f67c01e49da4d46209edad4` |
| Previous | `8c6dae45dcd00374552e821f1026824141f77a09` | `52631711539/1` | `52633773472/1` | `18192371569` | `82c4ddb8d657f8fa75df4690dd24bf6aed0c0954aa12f2e216142e7d65339c27` |

Require all three `liveqa-runtime/runtime-manifest.json` SHA-256 values to
equal `1832525c2ae98adade9a22abc120d9a96569ba098231e163d5fa0f3a8fa6f19d`.
The shared provider `9eff2ad90050888577625555c95440a3f310eed9` owns an older
suite. Require its installed `runtime/runtime-manifest.json` SHA-256 to equal
`920db5d7433fd7e3cee0fee166b8302e4886aca00132da6c65621acb4fc95fe5`.
Only `suite_files` and `suite_tree_sha256` differ. Match all 808 engine
files, the package lock and 18 declared aliases across all four manifests. Confirm
the marker is the only delta, a root-owned regular file with one link,
mode `0644`, size zero and identical mtime and ctime of
`1798619418958945910` ns. Verify the current release's lock executor
and lock helper bytes and modes against the authenticated current artifact.
Require completed QA cleanup, no pending release or QA operation and no
local browser consumer. Keep the retained bundle closed. Follow the
[local cache rule](development-guide.md#task-copies-and-temporary-output)
for every diagnostic.

### Stage the reviewed helper and check

Before staging, require independent review of the exact published PR head
**E**, successful exact-attempt `Platform security and build` and the
[trusted read-only pre-merge check](deployment-runbook.md#preconditions)
with `status=ready`, `github_write_performed=false` and the exact head **E**,
base **B** and tested merge **M**. In a private root shell at the repository
root, set `REVIEWED_SHA` to `source_head_sha` (**E**), `TESTED_SHA` to
`tested_merge_sha` (**M**) and `TOOL_SHA256` to the independently verified
SHA-256 of the reviewed helper blob. Require identical Git trees. Stage
one exclusive data copy outside the releases and LiveQA tree. Keep this
shell open.

```bash
set -euo pipefail
umask 077
[[ "$REVIEWED_SHA" =~ ^[0-9a-f]{40}$ && "$TESTED_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$TOOL_SHA256" =~ ^[0-9a-f]{64}$ ]]
relative=platform/tools/platform_live_qa_marker_recovery.py
test "$(git rev-parse --verify "$REVIEWED_SHA^{commit}")" = "$REVIEWED_SHA"
test "$(git rev-parse --verify "$TESTED_SHA^{commit}")" = "$TESTED_SHA"
test "$(git rev-parse "$REVIEWED_SHA^{tree}")" = "$(git rev-parse "$TESTED_SHA^{tree}")"
test "$(git ls-tree "$REVIEWED_SHA" -- "$relative" | cut -d' ' -f1,2)" = "100644 blob"
private=/root/.oldsparky/provider-recovery-tools
tool="$private/platform_live_qa_marker_recovery-$TOOL_SHA256.py"
/usr/bin/python3 -I -B - "$REVIEWED_SHA" "$relative" "$tool" "$TOOL_SHA256" <<'PY'
import hashlib, os, stat, subprocess, sys
from pathlib import Path
commit, relative, target, digest = sys.argv[1:]
tool = Path(target)
for path in (Path("/root"), tool.parent.parent, tool.parent):
    if path == tool.parent:
        path.mkdir(mode=0o700, exist_ok=True)
    m = path.lstat()
    if m.st_mode != stat.S_IFDIR | 0o700 or m.st_uid or m.st_gid:
        raise SystemExit("unsafe staging directory")
raw = subprocess.check_output(["git", "cat-file", "blob", f"{commit}:{relative}"])
if not raw or len(raw) > 1024**2 or hashlib.sha256(raw).hexdigest() != digest:
    raise SystemExit("unreviewed helper")
fd = os.open(tool, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o500)
with os.fdopen(fd, "wb") as stream:
    stream.write(raw)
    stream.flush()
    os.fsync(stream.fileno())
    m = tool.lstat()
    if (not os.path.samestat(m, os.fstat(stream.fileno())) or m.st_uid or m.st_gid
            or m.st_mode != stat.S_IFREG | 0o500 or m.st_nlink != 1
            or m.st_size != len(raw) or tool.read_bytes() != raw):
        raise SystemExit("staged helper mismatch")
PY
```

Wait for the release owner to complete the
[guarded exact-base fast-forward](development-guide.md#release-pre-push-publication)
of **E** to `dev`. Never execute PR code before this step, even for
`check`. Reconfirm the remote head, staged identity and eligibility before
each invocation. Keep the automatic release chain intact. The check acquires
the release lock then the QA machine lock and leaves the provider unchanged.

```bash
verify_staged_marker_helper() {
  test "$(git ls-remote --exit-code origin refs/heads/dev | cut -f1)" = "$REVIEWED_SHA"
  test "$(stat -c '%u:%g:%a:%h' "$tool")" = 0:0:500:1
  test "$(sha256sum "$tool" | cut -d' ' -f1)" = "$TOOL_SHA256"
}
verify_staged_marker_helper
active=f8eedbd95c4807eda83e13f25cec26b3b0b6754b
app=/opt/oldsparky/platform
locked=("$app/current/tools/platform_release_lock_exec.sh" --app-dir "$app"
        --expected-sha "$active" -- /usr/bin/python3 -I -B "$tool")
"${locked[@]}" check
```

Require exit zero and `PROVIDER_MARKER deploy=52717976876/1 status=eligible plan_sha256=<digest>`.
Require a separate private operator verification of the eligible plan,
bindings and evidence before copying that digest into `PLAN_SHA256`.
The helper loads only hash-pinned installed Python sources, checks both
release receipts, all protected payloads and active entrypoints, and binds
the plan to their identities and the exact marker. No credential content
is read.

### Apply once

This command moves the file into private quarantine on the same filesystem.
It repeats eligibility under both locks and runs full provider validation
without omissions after the rename.

```bash
[[ "$PLAN_SHA256" =~ ^[0-9a-f]{64}$ ]]
verify_staged_marker_helper
"${locked[@]}" apply "$PLAN_SHA256"
```

Require exit zero and `PROVIDER_MARKER deploy=52717976876/1 status=quarantined`.
Confirm the original path is absent, the same empty file is retained as
`$private/52717976876-1.DEPENDENCIES_VALIDATED`, and the protected pointers
and provider bytes still match. Preserve the digest-named helper, private
plan evidence and quarantine for operator review. Remove only task-owned
temporary copies. Continue through the normal automatic release chain.
Only that chain can establish deployment and QA success.

On refusal, interruption or missing success output, stop. A postcheck failure
attempts to restore the same file without replacing anything. `rolled_back`
means the rename was reversed. `recovery_required` means restoration could
not be proved. Preserve both locations and all evidence, reconcile the exact
state under operator review and never retry, overwrite or unlink manually.
