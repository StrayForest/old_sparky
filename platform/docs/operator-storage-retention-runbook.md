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
  `/tmp/oldsparky-p-candidate-c29` is always protected as the production
  host-tools provisioning source, including resolved-path and root-inode
  aliases.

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
