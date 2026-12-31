# Fallback runtime cache compaction

- Status: Active operational procedure
- Owner: Platform release maintainers

This exceptional operation reclaims the unused full-Chromium subtree from the
fixed retained live-QA fallback cache while preserving its pinned sandbox
helper, headless shell, WebKit, ffmpeg and provenance contract. It is a
verify-existing backup operation, not scheduled maintenance or a general cache
prune.

## Admission

Use only the reviewed production backup workflow after its exact current-dev
security run and helper attestation succeed. Select `verify-existing` and the
explicit fallback-cache compaction option. Do not combine it with build-Node
cache eviction or create a new dump. The operation verifies the newest backup;
it never falls back to an older pair, rotates an archive or changes the restore
disk floor.

Before mutation, the workflow holds the canonical release, retained-load,
source/build and live-QA locks. The guard validates the fixed cache against
source `4a04b2dffaf0d02c2d3910e7ba28dca9b89de209`, its immutable manifest and
the closed 4a provenance tuple: the pinned Node archive, package-lock SHA256
`bbfe1a66cc39665cffac0b59672877716f53785b92dbb09ff921a2627300f92f`, browser
manifest SHA256 `ee39bc924bc3d1bd895626c2910f1292d109bbfeeb5abd113acb45e1951cc942`,
and exact sandbox-helper identity. Ordinary runtime-cache preparation remains
bound to the current trusted checkout's package lock. The compaction path uses
the fixed 4a tuple only for this fixed legacy cache; it does not accept caller-
selected commits or hashes. It records a root-private, source/run/bundle-bound
intent containing a bounded inventory of the original Chromium subtree. The
current validator preserves the 4a cache's content, permission, and provenance
predicates; this operation does not stage or execute a second legacy helper.

## Transaction and recovery

The transaction renames the original subtree to a fixed sibling, installs only
the validated sandbox helper, updates only the tree digest in the manifest,
then checks the existing cache contract and runs isolated sandboxed Chromium
headless-shell and WebKit probes. Both systemd scopes must be collected and the
live-QA service must be idle before a durable validated receipt is written.
Only then may it remove the inventory-bound original subtree and write the
completion receipt.

Resume is explicit and binds the prior run, attempt, exact source SHA and
attested bundle SHA. Before the validated phase, recovery restores the original
subtree and exact manifest bytes. After validation, it verifies the compacted
cache and resumes deletion only for entries in the recorded inventory; unknown
or changed entries stop recovery and preserve remaining bytes. Receipts are
durable and phase-specific. Any incomplete or ambiguous state blocks QA and
backup verification until reviewed recovery succeeds.

The operation changes no backup bytes or completion time. After compaction,
run the ordinary guarded newest-backup verification and use its sampled disk
floor result; the size of the current database or dump is not a restore peak
bound. A disk-floor failure remains a failure and does not authorize a retry
without new measured headroom.

## Recover the fallback marker

Only the production operator may run the
[one-time fallback helper](../tools/platform_live_qa_fallback_marker_recovery.py).
This procedure expires on any binding change. It permits one no-replace
rename of the exact empty file below into private quarantine. Preserve all
cache permissions, the manifest, installed releases, LiveQA generations and
provider. Do not run compaction, retention apply, browser probes, provisioning
or a service restart. Use a [private browser cache](development-guide.md#task-copies-and-temporary-output)
for local diagnostics.

### Confirm the exact failure and source

Require [storage diagnostics 53003663693/1](https://github.com/StrayForest/old_sparky/actions/runs/53003663693/attempts/1)
with all nine health checks passing and retention blocked. Verify the
following private operator evidence against the reviewed helper pins.

- Current `gha-52938785432-1-a51c4186b0f2` and previous
  `gha-52866726200-1-b5465bfc6dfa` retain their exact release receipts.
  Active LiveQA points to `releases/a51c4186b0f26fdbf9be3986e9a6df3ff1a90441`
  with manifest SHA-256 `f4f5a1fa5f565ffe2f737e7da9a1e8a0793f3fe1db33f63265f8d6150e715aa4`.
- Require completed [post-UserQA cleanup](liveqa-post-userqa-cleanup.md).
  Both `csp-live-qa.json` and `platform_live_qa_mailbox_helper.py` must be
  absent from the trusted root. A remaining file, dangling link or access
  error blocks recovery. The installer still verifies the mailbox helper
  inside the immutable payload. Do not recreate either trusted-root file.
- The only difference in the retained cache is
  `/var/lib/oldsparky-liveqa/runtime-4a04b2dffaf0d02c2d3910e7ba28dca9b89de209/browsers/chromium_headless_shell-1228/DEPENDENCIES_VALIDATED`.
  Require device 2049, cache inode 767248, parent inode 1051697 and file
  inode 1021954. The file is a single-link root-owned regular file with
  mode `0644`, size zero and identical modification and change time
  `1798734253933577864` ns.
- Require the immutable `.manifest.json` SHA-256
  `9afe108308d8afb21dd33e21bc1c415ce23e27c238c6a649e2d6c9dc7f7bb1e6`.
  The ordinary tree digest is `673579361a27177375084b00e7c5822bfae7a041dc02e8e29192bc2b92b7f4e7`.
  Excluding only that file from the manifest comparison restores the exact
  original `2b625977e052170e78525177778f44a5afdd1155e1e4a63b666d3effeeecfa10`.

Require independent review of the exact published PR head **E**, successful
`Platform security and build` for the tested source and the
[trusted read-only pre-merge result](deployment-runbook.md#preconditions)
with `status=ready`, `github_write_performed=false` and the exact head **E**,
base **B** and tested merge **M**. Wait for the release owner to publish
**E** through the [guarded exact-base fast-forward](development-guide.md#release-pre-push-publication).
Never execute unmerged code. Keep the automatic release chain intact.
Require an idle window with no active or pending backup, maintenance,
compaction, deployment, recovery, load, QA or local browser consumer.

### Stage the reviewed helper and check

From the repository root in a private root shell, set `REVIEWED_SHA` to **E**,
`TESTED_SHA` to **M** and `TOOL_SHA256` to the independently verified SHA-256
of the reviewed helper blob. Keep this shell open. The only staging writes
create a new root-private directory and one digest-named file.

```bash
set -euo pipefail
umask 077
[[ "$REVIEWED_SHA" =~ ^[0-9a-f]{40}$ && "$TESTED_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$TOOL_SHA256" =~ ^[0-9a-f]{64}$ ]]
relative=platform/tools/platform_live_qa_fallback_marker_recovery.py
test "$(git rev-parse --verify "$REVIEWED_SHA^{commit}")" = "$REVIEWED_SHA"
test "$(git rev-parse --verify "$TESTED_SHA^{commit}")" = "$TESTED_SHA"
test "$(git rev-parse "$REVIEWED_SHA^{tree}")" = "$(git rev-parse "$TESTED_SHA^{tree}")"
test "$(git ls-tree "$REVIEWED_SHA" -- "$relative" | cut -d' ' -f1,2)" = "100644 blob"
test "$(git ls-remote --exit-code origin refs/heads/dev | cut -f1)" = "$REVIEWED_SHA"
private=/root/.oldsparky/fallback-marker-53003663693-1
tool="$private/platform_live_qa_fallback_marker_recovery-$TOOL_SHA256.py"
/usr/bin/python3 -I -B - "$REVIEWED_SHA" "$relative" "$tool" "$TOOL_SHA256" <<'PY'
import hashlib, os, stat, subprocess, sys
from pathlib import Path
commit, relative, target, digest = sys.argv[1:]
tool = Path(target)
for path in (Path("/root"), tool.parent.parent):
    m = path.lstat()
    if m.st_mode != stat.S_IFDIR | 0o700 or m.st_uid or m.st_gid:
        raise SystemExit("unsafe parent")
raw = subprocess.check_output(["git", "cat-file", "blob", f"{commit}:{relative}"])
if not raw or len(raw) > 1024**2 or hashlib.sha256(raw).hexdigest() != digest:
    raise SystemExit("unreviewed helper")
tool.parent.mkdir(mode=0o700)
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

Recheck the installed lock entrypoint, source and staged bytes immediately
before both invocations. The release supervisor acquires the release lock.
The helper takes the existing retained-load, build and LiveQA locks in order
without waiting. It revalidates the protected pointers, active payload,
marker, consumers, permissions, provenance and tree digests. The check makes
no cache changes.

```bash
active=a51c4186b0f26fdbf9be3986e9a6df3ff1a90441
app=/opt/oldsparky/platform
installed="$app/releases/gha-52938785432-1-a51c4186b0f2"
verify_fallback_tool() {
  test "$(git ls-remote --exit-code origin refs/heads/dev | cut -f1)" = "$REVIEWED_SHA"
  test "$(readlink -f "$app/current")" = "$installed"
  test "$(stat -c '%u:%g:%a:%h' "$tool")" = 0:0:500:1
  test "$(sha256sum "$tool" | cut -d' ' -f1)" = "$TOOL_SHA256"
  test "$(stat -c '%u:%g:%a:%h' /run/lock/oldsparky-platform-release.lock)" = 0:0:600:1
  for name in platform_release_lock_exec.sh platform_release_lock.sh; do
    test "$(stat -c '%u:%g:%a:%h' "$installed/tools/$name")" = 0:0:755:1
  done
  test "$(sha256sum "$installed/tools/platform_release_lock_exec.sh" | cut -d' ' -f1)" = dc3f4b9d85810a0526797d09431582e86f9e2ca2456a889cf6634a8be16dcc30
  test "$(sha256sum "$installed/tools/platform_release_lock.sh" | cut -d' ' -f1)" = 48f214bcb5ecc2ce843ba8290cbf11daa001e6b2265f0b1ffed020af2f1f1307
}
locked=(env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin "$installed/tools/platform_release_lock_exec.sh"
        --app-dir "$app" --expected-sha "$active" -- /usr/bin/python3 -I -B "$tool")
verify_fallback_tool
"${locked[@]}" check
```

Require exit zero with `FALLBACK_MARKER diagnostics=53003663693/1 status=eligible plan_sha256=<digest>`.
Preserve the output privately. Require separate independent operator review
of the digest, eligibility evidence, exact staged bytes and idle window
before copying the approved digest to `PLAN_SHA256`. Keep review evidence
outside the staging directory.

### Quarantine once and verify

The apply command recomputes the plan under the same locks. After the
rename it synchronizes both directories, runs the installed guard's full
legacy fallback validation and verifies that the ordinary retention preview
retains this cache.

```bash
[[ "$PLAN_SHA256" =~ ^[0-9a-f]{64}$ ]]
verify_fallback_tool
"${locked[@]}" apply "$PLAN_SHA256"
```

Require exit zero with `FALLBACK_MARKER diagnostics=53003663693/1 status=quarantined`.
Verify that the original file is absent and the same empty inode remains
at `$private/53003663693-1.DEPENDENCIES_VALIDATED`. Preserve the staged
helper and quarantine for operator review. Run the
[read-only storage diagnostics](operations-runbook.md#retention-and-disk-safety)
against the exact active source and require nine passing health checks,
successful installed-unit retention preview and unchanged protected pointers.
Use the [deployment runbook](deployment-runbook.md#preconditions) for any
remaining release failure. This operation grants no backup, deployment or
QA credit.

On `refused stage=<stage>`, changed identity, interruption, missing success or failed
diagnostics, stop and retain all evidence for operator reconciliation.
`rolled_back` means that a failed postcheck reversed the rename without
overwriting anything. `recovery_required` means restoration could not be
proved. Keep both paths untouched. Never retry, manually move, unlink,
overwrite or alter permissions.
