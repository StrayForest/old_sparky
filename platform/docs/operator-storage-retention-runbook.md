# Shared-host operator storage retention

- Status: Active operational procedure
- Owner: Production operator
- Last reviewed: 2026-12-15

The standalone `deadlock-operator-storage-retention.timer` runs
`deadlock-operator-storage-retention.service` daily at 07:00, after backup and
platform maintenance. The service is separate from backup creation and
verified-pair rotation. The normal reviewed release path installs both units
through `platform_install_systemd_units.sh` under `/etc/systemd/system`. On a
first install, that installer enables and starts the timer at
`systemd-activation-pending`; the deploy flow reasserts and verifies its
enabled/active state at `nginx-pending`. On upgrades, the deploy flow enables,
starts and verifies it at `nginx-pending`. Both phases run while public routing
is closed and before private host proof and gate opening. This is a host-level
maintenance timer, separate from application services and outside the
seven-unit first-install baseline and release rollback receipt; application
rollback does not disable or restore its state. Its unit files are shared-host
configuration, so use the reviewed release procedure for updates. The timer is
re-enabled if an operator disabled it; other timer states are left unchanged.
Retried deployment phases safely repeat the same operation. The implementation
owner is
[`platform_operator_storage_retention.py`](../tools/platform_operator_storage_retention.py).

The tool accepts no root or path overrides. A bare invocation is a read-only
preview; the systemd service passes `--apply`. Preview and apply output contain
only fixed category labels, candidate/removed counts, blocked/busy counts,
reclaimable bytes and a closed status/reason. Output never includes paths,
basenames, process details, arguments, environment values or report contents.
The preview is a category-level capacity check, not a per-file deletion plan.

The daily apply may also remove a stale failed release upload under `/tmp`,
but only when its canonical run/attempt directory has the exact dispatcher
owner marker and exact four-entry layout: marker, `gha-<run>-<attempt>-<12
hex>.tar.gz`, matching `.sha256`, and `RELEASE.provenance.json`. Provenance
must be schema 1 and bind the archive digest, filename and full 40-character
source commit; the slug suffix must match that commit. The directory must be
root-owned mode 0700 on the root-owned sticky `/tmp` filesystem. The ownership
marker is root-owned mode 0600; the archive, checksum sidecar and provenance
are root-owned regular mode 0644, same-device and single-link, matching the
SCP producer. The archive is capped at 2 GiB, the checksum at 256 bytes and
provenance at 16 KiB; each read is bounded and bound to a stable no-follow
file identity. The directory and every member's modification and change times
must be at least 24 hours old; this prevents refreshing or backdating only the
directory timestamp to make a recent payload eligible. The tree must be
unmounted and not referenced by a process at preview and again immediately
before removal. Unknown files or invalid markers are skipped and never
adopted. This policy applies only to release-upload directories; it does not
authorize cleanup of arbitrary `/tmp` paths.

## Task-owned worktree closeout

This daily retention job is a backstop for eligible inactive worktrees; it is
not the task closeout procedure. The timer only removes worktrees whose branch
is already integrated into the locally available `origin/dev`. Task owners
must close their own temporary worktree when local work is complete, including
when its published PR is still open. Use the exact branch-preserving closeout
in the [agent work protocol](agent-token-efficiency.md#orchestrator-and-delegation),
which verifies the live remote branch and does not require merge into `dev`.
Do not wait for this timer to reclaim a completed task copy, and do not broaden
the timer's integrated-worktree eligibility.

## One-time C29 source worktree lifecycle

### Temporary C29 source worktree

`/tmp/oldsparky-p-candidate-c29` is a just-in-time managed source worktree for
the authorized owner performing this one-time operator provisioning. It is not
a standing checkout, backup or general task workspace. Use the canonical
primary checkout and its task branch for ordinary repository work; use
`git show` or task scratch for diagnostics that need no Git metadata. Create
C29 only when the exact verified **P** is ready and the owner is about to run
the route (a) helper. Do not retain it for another provisioning attempt or
another task.

Before creation, set `TARGET_SHA` to the verified **P** and `GH` to the pinned,
prepared CLI. Require canonical primary `HEAD`, local `origin/dev`, and the
authoritative GitHub `dev` ref to equal that exact **P**. The C29 filesystem
path and its predicted Git admin path must both be absent (including dangling
symlinks), the path must not already be registered, and no competing
provisioning owner or consumer may be active. A failed check or native add
refusal aborts; never reuse, replace or overwrite an existing path or admin
directory.

```bash
set -euo pipefail
SOURCE_ROOT=/root/old_sparky
C29_ROOT=/tmp/oldsparky-p-candidate-c29
TARGET_SHA=<40-lowercase-hex-P>
GH=<absolute-path-to-prepared-pinned-gh>
COMMON_DIR="$(git -C "$SOURCE_ROOT" rev-parse --path-format=absolute --git-common-dir)"
C29_ADMIN="$COMMON_DIR/worktrees/oldsparky-p-candidate-c29"
test ! -L /tmp && test "$(/usr/bin/stat -c '%u:%a:%F' /tmp)" = "0:1777:directory"
test "$(git -C "$SOURCE_ROOT" rev-parse HEAD)" = "$TARGET_SHA"
test "$(git -C "$SOURCE_ROOT" rev-parse origin/dev)" = "$TARGET_SHA"
test "$("$GH" api repos/StrayForest/old_sparky/git/ref/heads/dev --jq 'select(.ref == "refs/heads/dev" and .object.type == "commit") | .object.sha')" = "$TARGET_SHA"
test ! -e "$C29_ROOT" && test ! -L "$C29_ROOT"
test ! -e "$C29_ADMIN" && test ! -L "$C29_ADMIN"
/usr/bin/python3.12 -I -B - "$SOURCE_ROOT" "$C29_ROOT" <<'PY'
import os
import subprocess
import sys

source, candidate = sys.argv[1:]
result = subprocess.run(
    ["git", "-C", source, "worktree", "list", "--porcelain", "-z"],
    check=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
)
candidate_path = os.fsencode(os.path.normpath(candidate))
for field in result.stdout.split(b"\0"):
    if field.startswith(b"worktree "):
        path = os.fsencode(os.path.normpath(os.fsdecode(field[9:])))
        if path == candidate_path:
            raise SystemExit("C29 path is already registered")
PY
git -C "$SOURCE_ROOT" worktree add --detach "$C29_ROOT" "$TARGET_SHA"
test "$(git -C "$C29_ROOT" rev-parse HEAD)" = "$TARGET_SHA"
test "$(git -C "$C29_ROOT" rev-parse origin/dev)" = "$TARGET_SHA"
test "$(git -C "$C29_ROOT" rev-parse --path-format=absolute --git-common-dir)" = "$COMMON_DIR"
test "$(git -C "$C29_ROOT" rev-parse --absolute-git-dir)" = "$C29_ADMIN"
C29_ROOT_ID="$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ROOT")"
C29_ADMIN_ID="$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ADMIN")"
COMMON_DIR_ID="$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$COMMON_DIR")"
C29_GIT_FILE_ID="$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ROOT/.git")"
C29_COMMONDIR_FILE_ID="$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ADMIN/commondir")"
C29_BACKPOINTER_FILE_ID="$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ADMIN/gitdir")"
test "$(/usr/bin/stat -c '%u' "$C29_ROOT")" = 0
test "$(/usr/bin/stat -c '%u' "$C29_ADMIN")" = 0
test "$((8#$(/usr/bin/stat -c '%a' "$C29_ROOT") & 0022))" -eq 0
test "$((8#$(/usr/bin/stat -c '%a' "$C29_ADMIN") & 0022))" -eq 0
```

Keep the captured root/admin/common directory and `.git`/`commondir`/backpointer
file identities in the authorized operator change record. Then run the
provisioning helper with `--managed-worktree`; its
validation binds the registered path, non-symlink `.git` file, admin directory,
`commondir`, backpointer and common directory before and under lock, and checks
root ownership and non-writable descendants. Continue only if those exact
identities and all **P** checks pass. If any post-add check or helper preflight
fails, stop and preserve the exact copy and metadata for owner review; do not
retry, replace or remove it automatically. The helper is the final authority;
the manual preflight does not replace its identity validation.

After the helper has returned and all consumers have exited, either remove the
copy immediately after successful provisioning or explicitly retire it. Keep
the creation **P**, but do not require the old worktree's shared `origin/dev`
to still equal **P** at later retirement. Recheck the exact registered path,
captured root/admin/common identity, ownership and modes, `HEAD`, common
directory and admin path. Require clean tracked/untracked status and a clean
`git clean -ndx` dry run before removal. `git clean` has no `-z` option; do
not use or document `git clean -ndx -z`. Capture status with
`git status --porcelain=v1 -z --untracked-files=all` when a NUL-delimited
machine-readable status is needed. The clean dry-run inventory is
line-oriented and must be captured privately and reviewed without splitting
or rewriting paths; ambiguous output blocks removal. If the private dry-run
inventory contains only exact, owner-verified regenerated caches
(`__pycache__` directories under `platform/` or regular `*.tsbuildinfo`
files), the authorized owner may remove only the exact reviewed paths with
`git clean -fdx -- <exact-path>`, then repeat identity and dry-run checks.
Treat the exact repository-root `platform/.ruff_cache` separately: verify its
real directory identity, owner, mode, non-symlink status, ignore rule and
regenerated-only contents against a fresh private inventory. Preserve it when
those checks do not prove the entire exact cache safe to discard. Do not treat
the name alone as an allowance or clean a parent path or glob. Any other
ignored or user data is preserved and blocks removal.

For a legacy pre-JIT C29 worktree that has no creation-time **P** or admin
receipt, do not infer ownership from its name, contents, branch, or mere Git
registration. Retirement requires one unique, authorized owner record created
before any inspection that can lead to deletion. Bind it to the exact operator
decision/change ID, owner, canonical path, expected target SHA, and trusted
historical evidence for both the root path/inode and the P archive or equivalent
source attestation used to create this instance. Create this owner record
before inspecting the candidate for retirement. Once authorized, record the
current root, admin directory, common Git directory, `.git`, `commondir`, and
backpointer identity fingerprints and file contents as expected values. If the
historical binding cannot be established, or another owner/process may act on
the instance, preserve it and escalate. Do not manufacture a creation receipt
after the fact. No provisioning helper may be
started against a legacy instance as part of retirement.

Immediately before native removal, perform two complete, fresh verification
rounds, with no intervening work or delay. Each round must independently
reconfirm the unique owner record and exact registered path, current root/admin/
common identities and ownership/modes, target `HEAD`, `.git`/`commondir`/
backpointer fingerprints and their contents, registration uniqueness, clean
tracked/untracked status, reviewed clean dry-run inventory, no process
references, and no mount at or below either the root or admin path. The second
round must obtain current values from the filesystem and Git again rather than
reusing the first round's captured outputs. Any changed or unknown value aborts
retirement. Do not use a helper, automated cleanup, force removal, or a bypass;
do not reuse the path or admin record after retirement.

Because C29 shares the repository's common Git directory, the strict
single-worktree context check must remain blocked while C29 is registered. Do
not remove or bypass C29 to make that check pass. Run strict mode from the
primary only after the authorized owner has removed C29; while it remains,
record the expected aggregate inventory and exact owner.

Only the authorized owner of the unique operator change ID may retire C29; the
ID records ownership and is not a lock. Do not start a second provisioning or
retirement process, or admit another consumer, while removal checks run. Require
that the provisioning helper has returned and the owner confirms no consumer
remains. If exclusive ownership cannot be assured, stop and preserve C29. Keep
the operator shell outside C29. The checks below use Git metadata, `stat`,
`lsof`, `findmnt` and isolated inline standard-library code; they do not execute
Python from the worktree. If any identity, process, mount, source, ownership or
data check is uncertain, leave C29 untouched for owner review. Remove only
through native Git, without force; the daily retention tool must continue to
exclude C29:

```bash
set -euo pipefail
SOURCE_ROOT=/root/old_sparky
C29_ROOT=/tmp/oldsparky-p-candidate-c29
TARGET_SHA=<40-lowercase-hex-P>
COMMON_DIR=<captured-absolute-common-git-directory>
C29_ADMIN=<captured-absolute-admin-directory>
C29_ROOT_ID='<captured-device:inode:uid:mode:links>'
C29_ADMIN_ID='<captured-device:inode:uid:mode:links>'
COMMON_DIR_ID='<captured-device:inode:uid:mode:links>'
C29_GIT_FILE_ID='<captured-device:inode:uid:mode:links>'
C29_COMMONDIR_FILE_ID='<captured-device:inode:uid:mode:links>'
C29_BACKPOINTER_FILE_ID='<captured-device:inode:uid:mode:links>'
C29_COMMONDIR_CONTENT='<captured-commondir-file-content>'
C29_BACKPOINTER_CONTENT='<captured-gitdir-file-content>'
cd "$SOURCE_ROOT"
umask 077
private_inventory_files=()
cleanup_private_inventory() {
  local private_path
  for private_path in "${private_inventory_files[@]}"; do
    case "$private_path" in
      /run/oldsparky-c29-clean.*|/run/oldsparky-c29-status.*|/run/oldsparky-c29-process.*|/run/oldsparky-c29-process-error.*)
        /usr/bin/rm -f -- "$private_path"
        ;;
      *) return 1 ;;
    esac
  done
}
trap cleanup_private_inventory EXIT
for verification_round in 1 2; do
test "$(git -C "$C29_ROOT" rev-parse HEAD)" = "$TARGET_SHA"
test "$(git -C "$C29_ROOT" rev-parse --path-format=absolute --git-common-dir)" = "$COMMON_DIR"
test "$(git -C "$C29_ROOT" rev-parse --absolute-git-dir)" = "$C29_ADMIN"
test ! -L "$C29_ROOT" && test -d "$C29_ROOT"
test ! -L "$C29_ADMIN" && test -d "$C29_ADMIN"
test ! -L "$COMMON_DIR" && test -d "$COMMON_DIR"
test ! -L "$C29_ROOT/.git" && test -f "$C29_ROOT/.git"
test ! -L "$C29_ADMIN/commondir" && test -f "$C29_ADMIN/commondir"
test ! -L "$C29_ADMIN/gitdir" && test -f "$C29_ADMIN/gitdir"
test "$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ROOT")" = "$C29_ROOT_ID"
test "$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ADMIN")" = "$C29_ADMIN_ID"
test "$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$COMMON_DIR")" = "$COMMON_DIR_ID"
test "$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ROOT/.git")" = "$C29_GIT_FILE_ID"
test "$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ADMIN/commondir")" = "$C29_COMMONDIR_FILE_ID"
test "$(/usr/bin/stat -c '%d:%i:%u:%a:%h' "$C29_ADMIN/gitdir")" = "$C29_BACKPOINTER_FILE_ID"
test "$(<"$C29_ADMIN/commondir")" = "$C29_COMMONDIR_CONTENT"
test "$(<"$C29_ADMIN/gitdir")" = "$C29_BACKPOINTER_CONTENT"
status_inventory="$(mktemp /run/oldsparky-c29-status.XXXXXX)"
private_inventory_files+=("$status_inventory")
git -C "$C29_ROOT" status --porcelain=v1 -z --untracked-files=all > "$status_inventory"
test ! -s "$status_inventory"
cache_inventory="$(mktemp /run/oldsparky-c29-clean.XXXXXX)"
private_inventory_files+=("$cache_inventory")
git -C "$C29_ROOT" clean -ndx > "$cache_inventory"
test ! -s "$cache_inventory"
/usr/bin/python3.12 -I -B - "$SOURCE_ROOT" "$C29_ROOT" <<'PY'
import os
import subprocess
import sys

source, candidate = sys.argv[1:]
result = subprocess.run(
    ["git", "-C", source, "worktree", "list", "--porcelain", "-z"],
    check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
)
matches = [
    os.path.normpath(os.fsdecode(field[9:]))
    for field in result.stdout.split(b"\0")
    if field.startswith(b"worktree ")
    and os.path.normpath(os.fsdecode(field[9:])) == os.path.normpath(candidate)
]
if len(matches) != 1:
    raise SystemExit("C29 registration is missing or ambiguous")
PY
for process_path in "$C29_ROOT" "$C29_ADMIN"; do
  process_inventory="$(mktemp /run/oldsparky-c29-process.XXXXXX)"
  private_inventory_files+=("$process_inventory")
  process_errors="$(mktemp /run/oldsparky-c29-process-error.XXXXXX)"
  private_inventory_files+=("$process_errors")
  set +e
  /usr/bin/lsof -nP -t +D "$process_path" > "$process_inventory" 2> "$process_errors"
  process_status=$?
  set -e
  test "$process_status" -eq 1
  test ! -s "$process_inventory" && test ! -s "$process_errors"
done
if /usr/bin/findmnt -rn -o TARGET | /usr/bin/awk -v candidate="$C29_ROOT" -v admin="$C29_ADMIN" '
  $0 == candidate || index($0, candidate "/") == 1 ||
  $0 == admin || index($0, admin "/") == 1 { found = 1 }
  END { if (found) exit 1; exit 0 }
'; then
  :
else
  exit 1
fi
done
git -C "$SOURCE_ROOT" worktree remove "$C29_ROOT"
```

Do not pass `--force`, use a retention sweep, or remove a similarly named
directory. A failed native removal is a stop condition; keep the exact copy and
request owner review rather than broadening cleanup.

## Exact cleanup scope

The implementation allowlist contains only:

- Direct `.git/codex-performance-YYYYMMDD` directories whose date is more
  than 14 days old.
- `/root/.npm/_cacache` and `/root/.npm/_npx`.
- These exact `/root/.cache` children: `ms-playwright`, `pip`, `pip-audit`,
  `gh`, `mesa_shader_cache`, `gstreamer-1.0`,
  `python-entrypoints` and `Microsoft`.
- `/root/.cache/oldsparky` is excluded because it may hold required installed
  verification tools such as the attested actionlint executable. Retain the
  current exact tool version until its verified replacement is installed;
  downloading caches and installed toolchains have different owners.
- Inactive VS Code `Stable-<40 lowercase hex>` and
  `Insiders-<40 lowercase hex>` server generations.
- `/tmp/oldsparky-web-hermetic.*` directories whose modification time is more
  than 24 hours old.
- Inactive direct `/tmp/oldsparky-native-webkit.<suffix>` roots, where
  `<suffix>` is exactly eight ASCII alphanumeric characters. The root must be a
  real directory owned by UID 65534 (`nobody`) with mode `0700`, and every
  entry's newest `mtime` or `ctime` in a no-follow scan of the environment
  must be more than 24 hours old. The root must have no process references.
  Descendant ownership may be UID 0 or 65534 during the age scan. A candidate
  must contain all four exact regenerated payloads: `browsers/`, `npm-cache/`,
  `web/node_modules/`, and `bin-node`; `web/` must be a real UID-65534
  directory, and `bin-node` a single-link regular executable file. The tool
  removes only these payloads. Every deleted entry must be UID 65534, on the
  same device, not mounted, and free of hardlinks and special files. Relative
  symlinks are accepted only when their lexical target stays within the same
  payload, and removal never follows them. Root-level and other `web/` content
  (including source, tests, configuration and results) is preserved; any
  recent unique content blocks the entire candidate. Preview binds the root
  identity and each payload metadata fingerprint; apply rechecks age, process
  references, root/layout and complete payload fingerprints before removal.
  Apply moves selected payloads through the exact root-owned mode-0700 sibling
  `/tmp/.oldsparky-native-webkit-retention-<pid>-<root-inode>` on the same
  device, using anchored no-follow paths. Quarantine entries `0`–`3` map in
  allowlist order to `browsers`, `npm-cache`, `web/node_modules`, and
  `bin-node`. After each atomic rename, it rechecks the moved payload's bound
  identity and fingerprint before deletion. On mismatch or deletion failure,
  apply fails closed and leaves the nonempty root-owned quarantine outside the
  normal candidate allowlist. A changed payload remains in quarantine for
  operator review; the tool never restores it to or overwrites the original
  name. There is no automatic resume. Do not retry apply or manually move or
  remove quarantined data. Preserve it for operator review; use only the
  operator channel and an exact identity inventory to bind the environment,
  quarantine and payload before any recovery decision. If any identity is
  ambiguous, leave all paths untouched and escalate to the storage-retention
  owner. Never remove the environment root or broaden the payload allowlist.
- Git-registered, root-owned, attached linked worktrees under
  `/root/old_sparky-*`, `/root/oldsparky-worktrees/`,
  `/root/.codex/worktrees/`, `/dev/shm/oldsparky-*`, and the exact temporary
  candidate names `/tmp/oldsparky-c-candidate`,
  `/tmp/oldsparky-p-candidate`, `/tmp/oldsparky-p-candidate-c6` and
  `/tmp/oldsparky-p-candidate-c9`. No additional suffix shape is accepted.
  Discovery never treats an unregistered directory as a worktree candidate.
  The canonical checkout subtree is excluded from worktree discovery, and
  `/tmp/oldsparky-p-candidate-c29` is always excluded from automatic cleanup,
  including resolved-path and root-inode aliases. It is an operator-created,
  short-lived host-tools provisioning worktree, not a standing retention
  candidate. Only the authorized provisioning owner may create it at the exact
  verified source SHA immediately before the one-time provisioning action and
  remove it after use or explicit retirement. Removal requires the exact
  registered path and unchanged Git/admin-path identity, confirmed source and
  clean state, no active consumers or retained data, and plain
  `git -C /root/old_sparky worktree remove /tmp/oldsparky-p-candidate-c29`
  without `--force`. The automatic retention tool must continue to protect the
  path; the provisioning and removal lifecycle is owned by the
  [host-tools provisioning ADR](adr/production-host-tools-provisioning.md).

The primary `/root/old_sparky` checkout is never eligible. A linked worktree
is eligible only when unlocked, inactive, attached to a local branch, and
clean except for these exact ignored generated paths:
`platform/.venv_platform`, `platform/.cache/platform-ci-venv`,
`platform/apps/platform_web/node_modules`, `platform/apps/platform_web/.next`,
`platform/apps/platform_web/test-results` and
`platform/apps/platform_web/playwright-report`, `platform/.ruff_cache`, any
`__pycache__` subtree under `platform/`, and regular `*.tsbuildinfo` files
under `platform/`. A collapsed ignored `platform/.cache/` entry is accepted
only when its sole child is `platform-ci-venv`. These paths are disposable
generated dependencies, caches or test outputs in a closed temporary
worktree; matching names elsewhere are not eligible. The candidate tree must
also contain no nested Git metadata, unsafe external symlinks, special files
or mount crossings. The only `.env*` exception is the exact tracked template
`platform/.env.platform.example`: it must exist as a regular, single-link,
owner-matched mode-`0644` file, have mode `100644` in both the bound commit
tree and index, and its raw bytes must hash to that same blob. The index entry
must match the bound commit; missing, untracked, staged, modified,
mode-changed, symlinked or other `.env*` paths make the worktree ineligible.
Actual `.env` files and credentials remain protected. Mount-point checks use
`/proc/self/mountinfo` and reject same-filesystem bind mounts. Symlinks inside
an exact disposable generated root (such as a venv interpreter link) are
inventoried and unlinked without following their targets; external symlinks
in source paths are rejected. Apply rechecks the generated roots against their
preview inventories before removing them. The canonical checkout and its
ignored data are never scanned.

Before a linked worktree is eligible, its attached branch must point at the
same commit as the worktree `HEAD`, and that commit must be an ancestor of the
locally available `refs/remotes/origin/dev`. The timer does not fetch. A
missing target ref or unpublished branch is skipped and reported as
`unintegrated_worktrees`; refresh refs only through the documented Git
workflow. The source branch ref is preserved when the worktree is removed.
The tool removes an eligible closed worktree without force and preserves its
branch ref. Dirty, untracked, unknown ignored data, detached worktrees and
Git-locked worktrees are skipped. Task owners lock active temporary worktrees
with `git worktree lock <path> --reason <task-id>`; unlock only after the
result is integrated and the task is closed. Never use a full checkout copy
as a backup or add targets through wildcard discovery.

Every candidate must be root-owned, a real directory and identity-stable.
Targets with an open file, working directory, executable or mapped-file
reference are skipped. npm caches are also protected while a relevant npm/Node
process is active. A nonzero result or validation/deletion failure stops the
service and records bounded status/reason fields; do not retry blindly or
delete a busy target manually. The tool never touches actual `.env` files,
credentials, reports, Codex history, branch refs, arbitrary ignored files or
unlisted caches. It accepts the exact tracked `.env.platform.example` only
after the bound-tree and index checks above; native worktree removal then
removes the containing temporary checkout. Add a new category only by
changing its owner implementation and focused tests; do not create a second
timer. Native WebKit scratch cleanup retains its root and all non-allowlisted
children; it does not use task-scratch cleanup or the production release/backup
retention path.

## Preview and verification

Check the installed timer and run the read-only preview from the active
release:

```bash
systemctl show deadlock-operator-storage-retention.timer \
  --property=ActiveState,UnitFileState,NextElapseUSecRealtime --no-pager
/usr/bin/python3 -I -B \
  /opt/oldsparky/platform/current/tools/platform_operator_storage_retention.py
```

Review preview counts and reclaimable bytes by category. The daily service is
the only routine apply path; confirm its systemd result and bounded
status/reason journal fields after the scheduled run. If the timer is inactive,
units missing, output categories unexpected, or the service exits nonzero,
preserve the safe evidence and repair the implementation or unit through a
reviewed release. Do not manually run `--apply`, remove a busy target or
assume an unlisted path is disposable.
