# Platform backup and restore runbook

- Status: Active how-to
- Owner: Production operator
- Last reviewed: 2026-12-29

## Ephemeral synthetic restore diagnostic

The privileged Security contour creates a fixed PG16 custom archive containing 4,096 rows with 8,192-byte search payloads (32 MiB total), a `pg_trgm` GIN index, and the synthetic Alembic marker, then runs three serial restores inside the verified scratch unit. The [test-suite governance](test-suite-governance.md) owns fixture generation, per-phase equivalence checks, runner preflight and the sanitized success metrics artifact. A standard Security `workflow_dispatch` on a non-`dev` branch may select exactly one backend, `tmpfs_v1` (default) or `disk_ext4_image_v1`; push, pull-request, `dev` and non-standard dispatch paths are forced to `tmpfs_v1`. Run and review the backends as separate dispatches, with cleanup, health, storage and fresh resource admission between them; never chain into disk after a failed tmpfs result. Compare fixture identity, PostgreSQL version, arm definitions and per-arm logical hashes, not archive hashes. The report separates `restore_platform` and `restore_public`: cluster-wide WAL counters bracket each `pg_restore` command, with the after-snapshot taken only after sessions in that exact restore database exit; command and precheck-through-postcheck elapsed times are distinct, cgroup peak is reset per command, and the selected filesystem's high-water and capacity are reported under backend-specific fields. This early result is diagnostic-only and does not replace the required full `dev` gate. It does not change production restore settings or prove production capacity. On failure, sibling `synthetic-restore-diagnostic-failure.json` retains the selected backend, fixed unit status, bounded stderr byte/hash metadata, and a bounded exact-unit journal projection containing only closed reason/namespace/errno/target enums; raw journal messages are never exported. Capture requests a bounded-time `journalctl --sync` before querying the exact generated unit; separate sync and query statuses distinguish sync from a query stream read fully under byte/line caps, not a complete causal trace. A failed synthetic unit is retained through evidence capture, then stopped, reset if still loaded, and required to become `not-found` before mount cleanup. `unknown` is not a cause and the failure artifact contains no successful three-arm metrics. Before the synthetic unit starts, the root GitHub-hosted test provisions only missing directories from its fixed `InaccessiblePaths=` target set as root-owned mode `0700`, records their inode identities, and removes only those still-empty created directories after exact unit unload. Existing targets are left untouched; an unexpected symlink, unsafe parent, changed identity, or non-empty created directory fails closed. This ephemeral runner fixture keeps the mandatory namespace protections active without creating paths on production hosts.

## Local verified backup

`platform_backup_restore_drill.py` is the only DB-backup owner. It dumps `platformdb.platform` plus `public.alembic_version`, writes a private checksum
manifest, and verifies the dump by restoring it into a disposable PostgreSQL 16 cluster. The cluster runs in a private 512 MiB tmpfs inside a transient
systemd unit capped at 640 MiB memory with swap disabled. It has no network access, cannot see production PostgreSQL data/socket paths or shared
credentials, and runs `pg_restore` as the `postgres` OS user. The root-owned
archive is opened and hash-pinned, then exposed read-only; `pg_restore` reads
that seekable file descriptor from standard input and restores tablespaces
inside the private cluster. SQL restore and validation use a passwordless
`platform_user` role created only in that disposable cluster; its separate
`postgres` admin connection creates and drops the temporary database.
Production PostgreSQL is never used as the restore target. The disposable cluster is stopped and its unit and mount are confirmed gone before a verified
backup pair is published. Every backup-creating path retains exactly one newest restore-verified pair after the new archive passes checksum, isolated restore and Alembic verification. Backup-only rotates backup pairs while skipping release, build, browser, screenshot and live-QA retention. Verify-existing mode restores the newest current pair but never prunes. The fixed manifest is now an audit input; its former named-pair exemptions have been retired. See [backup retention](backup-retention-protection.md) and verify the exact installed unit before a production operation.

The `Platform production backup` workflow requires its pinned evidence formatter to preserve producer mode (`backup-only` for create, `verify-existing-backup-only` for verify-existing); the source-bound validator checks mode, health and backup identity before publishing. On summary failure, inspect that exact attempt and stop; do not repeat create. The failure marker contains a fixed reason code, never report content.

The lock-aware storage-maintenance path calls backup creation and freshness
verification in-process, avoiding a second Python interpreter during the
memory-intensive restore drill. The standalone helper CLI remains available
for local diagnostics and checks. Do not run its mutating mode directly on the
production host because it does not acquire the host-wide operation locks.
Create production backups through the source-bound GitHub Actions procedure in
[Production backup for a normal release](#production-backup-for-a-normal-release).
The candidate unit pins `disk_ext4_image_v1`; other CLI/workflow defaults stay
`tmpfs_v1` (verify/probe use tmpfs). This unit changes only after paired
synthetic proof and exact Security, source-bound backup, and deployment gates.
A read-only preview creates no image or backup. The hosted disk diagnostic
creates only missing fixed image-parent directories, then removes only its
empty directories after verified unit, mount and loop teardown.

The drill checks disk availability before starting `pg_dump` and monitors the root
filesystem while dump and restore children run. Its stop threshold is the larger
of the independent 5 GiB absolute floor or rounded-up 10% capacity, plus the 256 MiB lead margin.
During isolated restore it also checks that the effective tmpfs remains exactly
512 MiB with at least 64 MiB free, the unit stays below its 640 MiB memory cap
with at least 32 MiB headroom, swap remains disabled, and host `MemAvailable`
stays at or above 1 GiB. It stops and reaps only the owned transient unit on a
failed or unavailable sample. The monitor is sampled, so these margins are
early-stop bounds rather than guarantees against a single allocation burst.
A below-threshold refusal remains fail-closed. New private failure receipts may
also report a closed `scratch_cleanup_status` value (`confirmed`, `failed`, or
`unknown`) from the existing final cleanup checks. This optional field is not
retroactive for older receipts and does not change the cleanup action or public
workflow summary.
A below-threshold host-memory guard retains a private closed schema-2
diagnostic with the sampled `MemAvailable`, unchanged 1 GiB threshold and the
source guard site. The sites distinguish parent checks before archive open,
before unit launch, during parent polling, and after worker cleanup from worker
checks after START/before archive open, after `initdb`, after PostgreSQL start,
during the repeated `pg_restore` resource callback, and after restore/before
PostgreSQL stop. The parent-poll site identifies only the parent check; the
`pg_restore` site does not distinguish callback subphases. Worker diagnostics
cross the helper boundary only in one bounded private frame matched against
the helper's complete closed failure JSON report. In private-diagnostics mode,
captured child output remains on the private stderr stream so it cannot forge
or prefix the helper's stdout report. A missing,
duplicate, truncated or malformed frame, or a frame that does not match the
closed worker failure report, leaves the site unavailable. The sample
identifies a guard observation, not its cause or sustained headroom.
The legacy schema-1 admission receipt and its bounded best-effort RSS samples
remain accepted unchanged. These diagnostics never change the 1 GiB guard and
are excluded from public workflow output and artifacts.

The current source candidate sets `shared_buffers=16MB` for the isolated
PostgreSQL 16 cluster through [`initdb --set`](https://www.postgresql.org/docs/16/app-initdb.html)
and the matching `pg_ctl` startup option. A controlled PG16 startup
measurement found lower fixed main shared-memory use at this setting; it does
not prove that a full restore will pass the memory guard. Durability,
authentication, confinement and resource guards remain unchanged. An earlier
paired 32 MiB candidate was reverted to 64 MiB after its backup attempt failed
the unchanged reserve guard without completing restore/Alembic verification.
That failure neither measured a saving nor established a cause. This 16 MiB
setting applies only to the scratch restore cluster and does not change
production PostgreSQL settings. See the [performance checkpoint](../performance/README.md#backup-and-restore-follow-up-2026-10-15)
for the measured fixed shared-memory delta and its limitations. Future attempts
retain the 1 GiB host guard and full restore/Alembic checks.

Two source-bound backup attempts on 2026-10-15 failed the 1 GiB reserve guard;
the second used the paired 32 MiB candidate before it was reverted. Neither is
a restore/Alembic pass, and no causal comparison or memory-saving result was
established. Keep the reserve and all restore checks unchanged; see the [performance
checkpoint](../performance/README.md#backup-and-restore-follow-up-2026-10-15)
for the observed failures and their limits.

A third bound create, run `38722295410` attempt 1, also failed the unchanged
guard during `restore_platform`: `MemAvailable` was 1,066,323,968 bytes, a
7,417,856-byte deficit. Scratch cleanup was confirmed; restore/Alembic
completion remains UNKNOWN, no backup pair was produced, and automatic
deployment did not run. Security run `38671815760` attempt 2 passed all 18
jobs for source `16d956c63c1b0360d147b7916c9e513fe9b4876c` (16 success, 2
expected skips). The 20 prior backup pairs and four protected roots remain
preserved. These observations do not establish a restore-memory cause or
change the 1 GiB guard.

Run `38738894181/1` failed `parent_active_poll` by 10,694,656 bytes; the last sample was 9.76 seconds after restore start.
It showed nine 16 MiB WAL segments (150,994,944 bytes) and 157,286,400 allocated bytes under `base`, not an atomic peak or proof WAL alone caused failure.
Cleanup was confirmed; restore/Alembic remain UNKNOWN, no pair was produced, and the PostgreSQL patch version is unknown.
Run `38759048702/1` failed in `public_summary`; see the [performance checkpoint](../performance/README.md#backup-and-restore-follow-up-2026-10-15) for inventory and evidence limits.

The un-deployed scratch-only candidate sets `max_wal_size=64MB` and `min_wal_size=32MB` (PostgreSQL 16 defaults: 1 GB and 80 MB).
Max is a soft checkpoint threshold; min is a recycling floor, not a storage cap ([PostgreSQL WAL settings](https://www.postgresql.org/docs/16/runtime-config-wal.html)).
Durability settings, the 1 GiB guard and existing limits stay unchanged; more checkpoint I/O/CPU is possible. This is a hypothesis,
not a verified memory fix or passing restore.

For a private failure during the parent active-poll guard, the root-private
failure receipt may also contain the optional closed
`scratch_resource_attribution` schema-1 object. Its controller and worker RSS
values are identity-bound role observations; `cgroup.memory_current_bytes`
and the `memory.stat` fields are aggregate unit-cgroup readings and must not be
added to the role RSS values or described as process ownership. The monotonic
sample offset locates this observation relative to unit launch, not the exact
guard decision. An `unknown` status records a missing, malformed, capped or
identity-unstable sample. Neither status changes the original guard failure,
establishes an OOM cause, proves sustained memory headroom or permits backup
admission. The object remains private and is not copied to public workflow
summaries or artifacts.

The same private receipt may carry `scratch_phase_attribution` schema 1 for a
parent active-poll reserve refusal. Its bounded ordered events identify
`archive_verify`, `initdb`, `postgres_start`, both schema restores, and
`alembic_verify`; they are event history, not an instantaneous phase or a
physical-memory peak. Worker-relative phase offsets and controller-relative
guard/drain offsets have separate origins and must not be compared as one
clock; each event's `worker_offset_ms` uses only the worker-local origin.
On refusal the controller freezes only the stderr prefix immediately
available from its already-nonblocking pipe before stopping the unit. A
missing, truncated, mixed, malformed, or incomplete prefix is recorded as
`unknown`; it never changes the original guard, cleanup result, or admission
threshold. This sibling remains private and is excluded from public summaries.

A failed or unavailable disk, memory or mount sample stops the drill; it does
not rotate or remove any retained backup. A failed isolated restore or
pre-publication inventory check leaves the existing backup inventory
unchanged. Rotation starts only after restore and Alembic verification
succeed. If rotation fails partway through, the newly verified pair remains
and the operation reports failure; already removed historical pairs are not
transactionally restored.

The transient restore unit must reach an active state with its process and
control group verified within 30 seconds. While the launcher is running,
`loaded`/`not-found` units may remain `inactive` only without a process
identity; an `activating` unit may expose a preliminary identity, which is not
accepted until the active-state checks complete. A failed unit result or
launcher exit fails closed. If
confinement verification fails after the unit starts, the private diagnostic
records only closed error and errno fields plus bounded output hashes; raw
launcher output stays in the root-only workflow capture.
The worker creates each PostgreSQL data/socket directory, fixes its `0700`
mode while it still owns the path, then transfers ownership to PostgreSQL.
This keeps the unit's narrow capability set and avoids requiring
`CAP_FOWNER` after ownership changes.
The worker waits on its stdin pipe before inspecting the scratch mount, archive,
resource state or PostgreSQL. The parent releases the fixed `START` token only
after two consecutive checks bind the same active unit invocation, PID, process
start time, cgroup, pinned interpreter inode and cgroup limits. After restore,
Alembic and table checks, the worker flushes one bounded result frame and waits
for `DONE` without touching scratch resources. The parent accepts only that
complete strict frame, repeats the full live identity and resource checks, then
sends `DONE` under the existing runtime deadline. It requires the launcher to
exit successfully and the final stdout bytes to match the authorized frame
exactly. Any identity change, malformed/extra output, missing token, early
launcher exit or timeout stops and reaps the exact unit without accepting a
result. The private schema-2 diagnostic may include a closed lifecycle-only
snapshot taken before unit stop; it preserves the original failure snapshot
and never affects success classification. In schema 2, the START/DONE token
booleans mean the complete fixed token was written to the private pipe; they
do not mean the worker received or accepted it. `false` means a complete write
was not confirmed and does not assert that no prefix byte arrived. A late
complete write is recorded truthfully but still fails the deadline and cannot
authorize result acceptance. Existing schema-1 diagnostics remain valid under
their original closed schema.
If the unit reaches verified confinement and the restore command then exits
unsuccessfully, the failure report records a separate closed
`unit_exited_after_confinement` phase with the final unit state and bounded
output hashes. This remains a failed restore; the diagnostic does not change
the admission limits, confinement checks or backup publication rules.

Keep this backup budget separate from the release installer budget. The
release coexistence reserve covers release staging and is not backup capacity.
Backup creation writes a temporary dump on the backup filesystem. Unless
dump-only mode is explicitly selected by an approved workflow, it restores the
dump in the bounded tmpfs cluster before publishing the archive and metadata.
The restore does not allocate a second production database or copy the archive
into tmpfs. The tmpfs and systemd cgroup are jointly bounded; if either limit
or the host-memory reserve is unavailable, verification fails without
publishing a pair.

After `pg_dump` succeeds, the drill opens the temporary dump without following
symlinks, verifies its recorded inode and effective-UID-owned mode-`0600`
regular-file identity (root in production), and fsyncs that file before
restore admission or publication. It rechecks the open file and path identity
after the sync. This also applies to approved dump-only creation. An open,
identity or fsync failure aborts the operation; cleanup removes only the exact
unpublished temporary inode. The later backup-directory fsync protects the
published names and does not replace the dump-file sync.

After publishing both the dump and metadata entries, the drill fsyncs the
backup directory before rotation or success. If that directory sync fails, it
removes only the exact newly published inodes and leaves pre-existing pairs
untouched; failure to confirm that rollback is reported as an integrity error.

Backup-only performs the common keep-one rotation after the new pair has
passed isolated restore and Alembic verification; it skips other retention
categories. The `--backup-keep` option accepts only `1`. The fixed private
manifest is retained as an audit input for the source-bound workflow, but
listed pairs receive no retention exemption. Verify the exact installed unit
and source-bound workflow before operation.

The pair inventory is checked before DB work and again before publication;
each pair's identity and sidecar claims are rechecked before unlink. The
private proof records the latest selected pair and each removed pair's
pre-delete identities, sidecar claims, reason and falsey restore-status class
where applicable. It does not hash dump payloads. Drift fails closed, but
pruning that already began is not transactional. Public
summaries omit manifest names, paths and proof digests.

## Production backup for a normal release

For a normal reviewed `dev` release, AUTO starts one source-bound `create` after exact Security success
when closed-route policy requires it; the producer keeps production environment/shared concurrency,
while AUTO has no production environment/secrets and holds no slot while waiting.
At entry AUTO suppresses authenticated active/success same-SHA runs; its final per-SHA lock
rechecks after backup, sends one `2022-11-28` POST with `return_run_details`, and binds the returned
child ID to exact workflow/ref/SHA. It waits 90 seconds for exact-SHA list visibility; no POST retry.

1. Retain the exact Security run/attempt/SHA; route and host-tools gates decide deployment and backup, with only strict docs-only no-op exempt.
2. If pinned host tools change, finish ADR **C→P**: exact-P full CI, source/API-bound `mode=preflight`, route-(a) provisioning/self-test and fresh exact-P capability preflight. The AUTO-parent bundle is not route-(a) input; otherwise verify installed generation.
3. After route validation, AUTO reuses one exact active/successful producer or sends one fixed `workflow_dispatch` (`operation=create`, exact Security ID/attempt/SHA, `ref=dev`), then confirms exact title/source. API uncertainty is never retried; failed, cancelled, rerun, duplicate, stale or malformed producers stop before deployment. Require `security_started <= created_at <= run_started_at <= backup_job.started_at`; do not start a competing create or clear the shared slot.
4. The independent proof job requires exact Security success, create-only receipt, archive identity, restore/Alembic and keep-one proofs. Never create a second backup for the same Security run/attempt/SHA.

If the backup producer is missing/ambiguous, AUTO times out or `dev` moved, follow [deployment recovery](deployment-runbook.md#preconditions); never manually deploy or create another producer for that attempt. On dispatch-visibility timeout, use AUTO summary's numeric child run ID to verify that exact run's SHA; if no ID was returned, paginate the exact-SHA production run list. Do not resend until read-only evidence proves that no child was accepted.

Run through GitHub Actions only. Within the backup job's 120-minute deadline, Security completion polling has 30 minutes, attempt-job stabilization 15 minutes and SSH 60 minutes. Malformed pages, changed job sets or identity drift stop the operation.

The [AUTO backup guard](../tools/platform_backup_success_guard.py) keeps every completion and every ordinary start within the current Security run. Executed jobs must finish after or at their start. Only [known skipped jobs without execution](test-suite-governance.md) may report inverted times.
Only one `Dispatch exact baseline proof finalizer` may report a later start. Its completed, skipped row must match the exact `Platform security and build` push on `dev`, run, attempt and SHA, with `steps=[]`, `labels=["ubuntu-latest"]` and explicit null `runner_id`, `runner_name`, `runner_group_id` and `runner_group_name`. Its completion must equal the aggregate run's `updated_at`.
After jobs settle, only this case needs one authenticated `GET /repos/StrayForest/old_sparky/actions/runs/{run_id}/attempts/{attempt}` within the existing deadline. Its `updated_at` must equal that start. Both successful records must match on run, attempt, workflow ID and path, run number, check suite, repository and head repository names and IDs, push event, branch, SHA, head commit, creation and run start times. Stop on missing evidence or drift, including a changed aggregate update before create dispatch. Never add clock tolerance or extend the aggregate bound.

Before SSH inputs or helper staging, the backup workflow authenticates the exact `StrayForest/old_sparky` Security run/attempt through GitHub API: successful `push` of `.github/workflows/platform-security.yml` on `dev`, `head_sha` equal to dispatch SHA and current `dev`, with settled attempt jobs and successful `Verification contract`. It selects one unexpired `platform-backup-verifier-<run-id>-<attempt>` artifact and checks API ID, size and SHA-256 digest. The downloaded outer ZIP must match digest/size before opening and contain exactly one safe regular member, `platform-backup-verifier.zip`.

For `operation=create`, a second exact-source guard fully paginates producer discovery and refuses SSH input on another producer, rerun, failure/cancellation or identity mismatch for this Security ID/attempt/SHA. API errors/rate limits fail closed without redispatch; other operations keep their paths.

The inner helper ZIP is separate from the Actions outer ZIP. Its closed inventory is eight fixed helper files plus `manifest.json`, which declares repository/source SHA, paths, modes, sizes and hashes. The consumer checks members against the manifest and independently compares all eight bytes and modes with the clean exact-source checkout. Recalculating the manifest cannot authorize substituted helpers. Nothing is extracted or executed before validation. The outer API digest authenticates only the container.

After staging, an `always()` finalizer removes any leftover run-specific helper
bundle before deleting the SSH material. Transfer, the remote backup operation,
and cleanup serialize on a dedicated helper-stage lock. The finalizer waits for
that lock before acquiring the canonical release and retained-load lock prefix,
then validates the exact run/attempt path, root-owned directory identity, and
any staged bundle/helper manifest before removal. The stage lock remains held
through bundle streaming and by the operation wrapper until its child exits, so
cleanup cannot race a live transfer or helper process after SSH cancellation.
An already-absent stage is a successful cleanup. The finalizer has a 60-second
SSH wall-clock limit and keepalives. If a lock remains busy or any stage
identity/content differs, cleanup fails closed and leaves the unexpected stage
for investigation rather than unlinking it.

The isolated restore helper converts SIGINT and SIGTERM into its rollback and
unit-reap path, including a bounded attempt to stop and reap the systemd
launcher before removing the private mountpoint. SIGKILL or a host/kernel crash
cannot run Python cleanup; the transient unit's runtime cap bounds the scratch
cluster, and any remaining mountpoint requires operator inspection before a
later attempt.

Example, with values copied from the exact security run on the current `dev`
SHA:

```bash
SECURITY_RUN_ID=EXACT_SECURITY_RUN_ID
SECURITY_RUN_ATTEMPT=EXACT_RUN_ATTEMPT
SOURCE_SHA=EXACT_40_HEX_DEV_SHA
gh workflow run platform-production-backup.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f operation=create \
  -f security_run_id="$SECURITY_RUN_ID" \
  -f security_run_attempt="$SECURITY_RUN_ATTEMPT" \
  -f source_sha="$SOURCE_SHA"
```

Do not dispatch another production operation while this proof is pending. The backup invokes the
lock-aware backup-only mode and acquires locks in the fixed order
release -> retained-load -> build -> live-QA. Backup-only does not apply
production-release, source-artifact, transient-browser or live-QA retention.
The workflow verifies the source-bound keep-one retention proof and that the
new archive is restore/Alembic/checksum/freshness verified. Its
fixed success marker records the exact workflow source SHA, GitHub artifact API
identity and outer digest, source-bound helper bundle digest, and hashes of the
staged storage-maintenance and backup-drill helpers.
The workflow compares the bounded public keep-one projection with the raw
archive identity before it emits the receipt; the public artifact contains no
private retention proof, paths or proof digests. Failure diagnostics stay in
a root-private file and are not copied to the public artifact. Backup-only
rotates the archive set to the new verified pair while skipping other
retention categories. Verify-existing-only restores and checks the sole
retained pair without pruning. Full maintenance uses the same keep-one backup
rotation before applying its non-backup release,
source-artifact, transient and live-QA retention.

### Pre-archive authorization probe

Use the `authorization-probe` operation to exercise the source-bound scratch
authorization boundary without creating or restore-verifying a backup. It
requires the exact successful Security run ID, attempt and source SHA for the
current `dev` head, and uses the same verified source-bound staged helper
bundle. The probe
takes the canonical lock order (release, retained-load, build-output,
live-QA), applies the existing transient-unit limits and START/DONE identity
checks, then checks the scratch mount, cgroup limits and the 1 GiB host-memory
reserve.

The helper exits before opening or binding an archive, loading the database
environment, invoking PostgreSQL tools or `runuser`, creating a database,
running Alembic, reading or writing backup metadata, changing pointers, or
pruning files. It has no installed-helper fallback. Its separately typed
`authorization_probe` result proves only that the pre-archive authorization
path completed. It cannot satisfy backup, restore, freshness or deployment
evidence, and the auto-deploy workflow does not accept it as a backup receipt.

The workflow writes a closed root-private receipt named
`authorization-probe-<workflow-run-id>-<attempt>.json` directly under the
canonical shared directory. It binds the workflow and Security run IDs and
attempts, source SHA, helper-bundle digest, probe status, cleanup status and an
optional closed first-fault projection. The workflow uses the existing
no-follow shared-directory identity check, creates the receipt without
overwrite, verifies its root-owned mode-`0600` file identity, and syncs the
file and directory. Before that final commit, it keeps only the same bound,
closed projection in a distinct `authorization_probe_pending` file named
`authorization-probe-<workflow-run-id>-<attempt>.pending.json`. That custody
record carries `status=pending` and a separate `probe_status` outcome; it is not
a completed probe receipt or backup/deployment proof. Raw helper report and
stderr are removed only after the pending projection is verified;
the pending file is removed by identity only after the final receipt is
durable. If pending custody cannot be committed, the existing mode-`0600`
temporary report and capture remain for immediate host triage; the operation
fails with evidence `UNKNOWN`. If the final write fails, the pending
projection remains for triage and the operation fails with evidence `UNKNOWN`.
The final receipt is not
uploaded as a workflow artifact. A collision, unsafe directory, failed
cleanup, or receipt write/sync failure cannot produce a successful probe.
The probe does not prune or rotate receipts.

Every failed or unclassified probe also attempts a separate root-private
`authorization_probe_diagnostic` record, bound to the same workflow, Security,
source and helper-bundle identities. It retains only a fixed stage, wrapper
exit status when observed, cleanup status, and first-fault/host-memory values
after their JSON and canonical stderr frames validate together. This record is
diagnostic only; it is not a completed probe, backup, restore or deployment
receipt. The workflow commits it before deleting temporary captures. If that
commit cannot be verified, the operation remains `UNKNOWN` and temporary
evidence is retained where custody permits. No raw report or stderr is stored
in either shared receipt or uploaded as an artifact.

Dispatch it from reviewed `dev` with the exact Security run ID/attempt and
source SHA:

```bash
SECURITY_RUN_ID=EXACT_SECURITY_RUN_ID
SECURITY_RUN_ATTEMPT=EXACT_RUN_ATTEMPT
SOURCE_SHA=EXACT_40_HEX_DEV_SHA
gh workflow run platform-production-backup.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f operation=authorization-probe \
  -f security_run_id="$SECURITY_RUN_ID" \
  -f security_run_attempt="$SECURITY_RUN_ATTEMPT" \
  -f source_sha="$SOURCE_SHA"
```

The probe-gated create is an explicit operator diagnostic, not part of AUTO's
fixed create payload; AUTO sets `authorization_probe_before_create=false`.
When a probe-gated create is specifically required, dispatch one canonical
`create` run while that exact Security run is in progress or after it succeeds
and set `authorization_probe_before_create=true`. The create run reserves the existing
`platform-production-deploy` concurrency group while it waits for the exact
Security attempt to complete successfully and validates the GitHub API artifact
identity/digest and exact-source helper bundle. No production SSH or helper
staging runs before those checks pass. The workflow then runs the isolated probe first and
requires its durable, closed receipt to report `completed` with confirmed
cleanup and matching workflow/Security/source/bundle bindings. Only after that
receipt passes does the same reserved run start a second remote operation. It
rechecks the current `dev` SHA, staged bundle identity, source and host guards,
then reacquires the canonical locks before the normal create path. Probe
failure, unknown status, incomplete cleanup, missing/mismatched receipt or a
receipt collision stops the run before backup creation and before any
source-bound backup success receipt can be emitted. If AUTO discovers this
exact producer, it reuses it and accepts only its final create-only
restore-verified receipt; the probe receipt never authorizes a deployment
child.

The option defaults to `false` and is valid only with `operation=create`.
With it disabled, create and verify-existing retain their normal single-call
behavior. A standalone `authorization-probe` remains diagnostic-only: it does
not reserve a create run or provide a backup receipt for auto-deploy.

A completed probe cannot diagnose or reclassify an earlier failed backup. If
the retained evidence does not identify the cause or restore progress, that
attempt remains `UNKNOWN`.

AUTO first starts or reuses this exact create run, then its independent proof
job waits for completion before it dispatches a deployment child. The proof
accepts one completed-success backup run
whose workflow, source Security run ID and attempt, source SHA, `dev` ref,
backup run attempt, production-job start time, artifact API digest and closed
receipt all agree. Require `security_started <= created_at <= run_started_at
<= backup_job.started_at`. The create may start during or after Security
success, within AUTO's bounded proof wait; it still waits for exact Security
success and current `dev` before staging or SSH. The receipt
upload step additionally requires the named SSH cleanup step to finish
successfully; job-level success alone is not sufficient. The receipt is
uploaded only after the remote operation, cleanup and final acceptance
succeed. Missing, expired, duplicate, stale, malformed or mismatched evidence,
an API/ZIP digest mismatch, or a polling deadline causes the auto-deploy job to
fail before its only deployment-dispatch request. The existing age-limited
backup preflight remains an additional check; it does not replace this
source-bound proof. The auto-deploy workflow has no fallback to an older backup
and does not dispatch a manual-deployment path.

The source-bound candidate title is the exact `run-name` emitted by
`platform-production-backup.yml`, including the operation label, Security run
ID and attempt, and source SHA. A title mismatch is treated as a missing exact
candidate; the guard does not infer identity from a similar title. Run discovery completes every page, continues after short nonempty pages, and requires unique run IDs to match stable `total_count`; premature empty, overfull, changed-total, malformed/duplicate IDs or page-bound exhaustion fail closed. A complete zero-count response remains an ordinary poll sample under the existing deadline.

When the source-bound scratch restore service exits before its confinement can
be verified, the explicit private-diagnostics path records only a closed unit
phase/state/result/status summary and bounded stream byte counts and hashes in
the private report. Bounded launcher output is retained with the run-bound
private failure capture. It may support later diagnosis but does not establish
a cause on its own. The first-fault projection is retained only when the
closed helper field exactly matches its bounded private frame; otherwise the
cause remains unknown. The schema-2 host-memory guard summary is retained in
the root-private failure receipt only when its closed report value and
canonical stderr frame agree and its first-fault frame is valid. A malformed,
missing, one-sided or mismatched guard report/frame makes the report
unclassified and retains no typed diagnostic projections. This receipt is
diagnostic only; it does not change the failed operation result. Raw report,
stderr, message, traceback, path, PID, argv, environment and archive details
never enter the shared failure receipt or public workflow artifact. Invalid or
oversized diagnostic data fails closed and cannot make a failed restore pass.

After launch, the transient unit must reach `ActiveState=active` with a verified
PID, executable, cgroup and confinement sample within 30 seconds. During that
startup window, only loaded/not-found units reporting inactive, activating or
active are eligible for polling, and only while the launcher remains live.
Inactive or active states must not report a PID or cgroup; an activating state
may have preliminary identity, which is not accepted as confinement. A failed
unit result, launcher exit or unknown/partial identity fails closed. Worker
output is never accepted as restore success unless an active confinement sample
was observed.

### Re-verify the newest existing backup

When the newest archive is present but its restore verification is missing or failed, use the workflow's
`verify-existing` operation. It selects only the newest sidecar, validates that archive and metadata, and runs the
same isolated-cluster restore/Alembic/table checks. It never falls back to an older pair, creates a dump, rotates
pairs, or changes archive bytes. On success it updates only the selected sidecar's restore-verification fields;
the original completion time remains the age reference. Failure leaves that pair unchanged. The restore monitor
samples free space and terminates its owned child at the configured floor plus lead margin; the lead is not a
hard bound on a single write burst.

The workflow offers an explicit `evict_build_node_cache` opt-in only with `verify-existing`, when the validated
disposable builder cache is the remaining storage constraint. While holding release, retained-load, build-output
and live-QA locks, the helper validates the pinned cache manifest/tree, checks process references, records durable
intent, and removes only the exact pinned build-Node cache. It records a completion receipt before the restore
drill. The cache is regenerable from its pinned archive. Failure after intent or during removal stops for operator
review without starting restore or altering a backup pair; this never evicts the separate live-QA runtime cache.

When an existing-backup restore stops, its root-private receipt records the closed phase/reason, free-space
measurement and threshold, temporary-database creation and drop outcome. It records catalog-confirmed absence only
after checking the exact drill database through the scratch admin connection. Missing evidence stays unknown; the
receipt excludes database names, raw command output, exception text and credentials.

A failed create can stop at the disk guard during base admission, fixed scratch-image reservation/allocation, or `pg_dump`; its private receipt records only a closed phase/reason and available/required bytes, never raw output. Scratch-image phases are `scratch_image_admission` and `scratch_image_postallocation`.
It does not change the guard or preservation policy. Compare receipt bytes; retry only after headroom and health checks pass.
Use the storage-retention preview and exact-candidate cleanup; preserve `current`, `previous` and protected releases. Keep exactly the newest backup pair only after its dump checksum, isolated restore and Alembic revision verify successfully. The lock-aware rotation removes former pairs, including entries from the retired protected-backup manifest, after the new verified pair is safely published. Never unlink backup files by hand, use broad globs, or lower the storage guard.
Start one source-bound create for the exact-SHA Security run while it is in progress or after it succeeds; the create workflow waits for that exact success. If either run fails, fix the cause, start fresh Security, then bind one new create; never duplicate or rebind a completed attempt.

For a failed create, run the read-only storage diagnostics workflow with that backup's exact run ID, attempt and
source SHA plus the SHA currently deployed. It reads only the fixed `backup-failure-<run-id>-<attempt>.json` after
validating root ownership, mode `0600`, file identity and binding, then publishes closed fields, counts and hashes.
`missing`/`unavailable` means no cause was established. Collection does not change the receipt, backup or services
and does not authorize a retry.

```bash
gh workflow run platform-production-storage-diagnostics.yml --repo StrayForest/old_sparky --ref dev \
  -f expected_sha=<exact-source-sha-currently-deployed> \
  -f backup_failure_run_id=<exact-backup-workflow-run-id> -f backup_failure_run_attempt=<exact-backup-run-attempt> \
  -f backup_failure_source_sha=<source-sha-bound-to-that-backup-run>
```

For this opt-in only, if the canonical local build-output lock path
`/root/old_sparky/platform/dist/releases` is absent, maintenance initializes
the fixed `dist` and `releases` directories as root-owned mode `0755`
directories. It validates the existing path chain without following symlinks,
requires the same filesystem device, fsyncs each parent after creation, and
then locks the exact `releases` directory inode used by the release builder.
Existing unsafe, replaced, or unexpected paths stop the operation. Ordinary
backup verification does not create these directories and retains its
existing lock behavior.

Dispatch `Platform production backup` from reviewed `dev` with
`operation=verify-existing`, the exact successful security-run ID/attempt and
source SHA, and `evict_build_node_cache=true`. The workflow fetches and
validates the authenticated Security artifact and exact source-bound helper
bundle before staging it.
The bounded public result reports only cache status, Node version, allocated
bytes, tree digest and receipt names; it does not publish backup metadata or
private restore diagnostics. Leave the option false when cache eviction is
not required.

Check freshness without restoring production:

```bash
/opt/oldsparky/platform/shared/venv/bin/python \
  /opt/oldsparky/platform/current/tools/platform_backup_restore_drill.py \
  --output-dir /opt/oldsparky/platform/shared/backups \
  --check-latest --max-age-hours 24 --json
```

## Off-host encrypted copy

Off-host backup remains incomplete until all of these are evidenced:

1. separate private `oldsparky-backups` R2 bucket with no `r2.dev` or custom
   domain;
2. separate bucket-scoped read/write token, not the media token;
3. offline-generated OpenPGP recovery key; only the verified public key exists
   on the VPS;
4. root-owned mode `0600` `.env.backup` with the bucket/token and full recovery
   fingerprint;
5. one upload verified by HeadObject and one offline download/decrypt/checksum
   recovery drill.

`platform_backup_offsite.py` validates and encrypts locally by default, deletes
its temporary ciphertext and makes no remote write. `--apply` uploads only the
newest format-v2 restore-verified archive and verifies size/SHA/metadata. It
never deletes remote objects.

```bash
cd /opt/oldsparky/platform/current
/opt/oldsparky/platform/shared/venv/bin/python \
  tools/platform_backup_offsite.py --json
/opt/oldsparky/platform/shared/venv/bin/python \
  tools/platform_backup_offsite.py --apply --json
```

Enable `deadlock-offsite-backup.timer` only after the manual recovery drill.
Do not automate remote deletion during launch hardening. R2 is an off-host copy,
not an immutable vault; retain tested offline ciphertext too.

## Production restore gate

A production restore is destructive and requires explicit operator approval.

1. Stop writes and stop `deadlock-api.service` and `deadlock-worker.service`.
   Record incident/recovery-point ownership; keep both units stopped through the
   restore and cache-purge steps.
2. Identify the exact archive, manifest and Alembic revision; verify checksum
   and decryption.
3. Take a fresh pre-restore snapshot when the database is readable.
4. Restore only to `platformdb`; never use `sparkydb`.
5. Run Alembic head and database-only readiness checks while API and worker
   remain stopped.
6. The command takes maintenance locks in order and checks both units are
   inactive. The current release's API helper clears only the three v1 and
   three v2 tournament profile-access prefixes and `platform:profile:read-model:v1:*`.
   It verifies all seven are empty before either service can restart.

   ```bash
   cd /opt/oldsparky/platform/current
   sudo /opt/oldsparky/platform/shared/venv/bin/python \
     tools/platform_storage_maintenance.py \
     --app-dir /opt/oldsparky/platform \
     --purge-profile-access-cache-after-restore --apply --json
   ```

   A nonzero result or missing `"ok": true` means the purge was not proven;
   keep API and worker stopped and resolve the lock, service-state or Redis
   failure before proceeding. The command does not create a backup, prune
   artifacts, or accept caller-supplied key prefixes.
7. Start API and worker, then run service readiness, role/workflow smoke and
   media reconciliation.
8. Retain the pre-restore evidence and document any data-loss interval.

Routine drills always use a new temporary database in the disposable cluster.
Never downgrade migrations
automatically. Media mapping is in PostgreSQL; after restore use targeted R2
HeadObject checks from DB rows, not a full bucket scan.

Reference: [PostgreSQL backup and restore](https://www.postgresql.org/docs/current/backup.html).
