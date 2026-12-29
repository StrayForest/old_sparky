# Release state machine and recovery contract

- Status: Active release design
- Owner: Production operator and platform maintainers
- Last reviewed: 2026-12-29

This document owns the end-to-end release transaction. Normal production
releases start through the exact-SHA GitHub Actions chain. Before the child
workflow, AUTO completes the source-bound backup proof and installed
host-tools readiness in parallel after common source and route checks, then
revalidates the source and backup before dispatch; see the
[deployment runbook](deployment-runbook.md#normal-production-deploy-through-github-actions)
for that orchestration. This state machine starts at the guarded production
install. The low-level installer is a filesystem primitive; direct server
execution is limited to recovery or rollback required by the assigned task
under the deployment runbook; do not request separate conversational approval.

The normal deploy-only builder depends on exact dispatch/classifier validation
and may run while host readiness is in progress. Baseline/recovery builders
keep their baseline/runtime proof dependencies; authenticated no-op routes do
not build. The shared consumer waits for the selected artifact and successful
host-capability preflight before transfer or install.

## Candidate acceptance receipt digests

Before close intent, the host gate validates the producer's exact
prepublication receipt. `outer_artifact_digest` is canonical
`sha256:<64 lowercase hex>` and distinct from inner `artifact_sha256`.
Security and present baseline proof digests accept bare or prefixed lowercase
64-hex; an absent baseline proof is JSON `null`. Content digests stay bare
lowercase 64-hex. All source, run-attempt, receipt, journey, count and check
bindings remain mandatory before the public gate can close; schema-2 E baseline receipts bind the database OID and digest to persisted E/P compatibility, while forward P stays schema 1 and rollback accepts E schema 2 only through that lineage.

## State flow

```text
authenticated exact-SHA target + baseline candidate-acceptance receipts
    -> validate immutable target/baseline/compatibility proof
canonical release lock `/run/lock/oldsparky-platform-release.lock`
 (held for the whole operation)
    -> pre-quiesce transaction + read-only health admission + baseline digests
    -> close public origin gate and bind close receipt to transaction
    -> quiesce writers
candidate artifact
    -> staged (reverify closed gate before migration)
    -> first-install systemd baseline captured (initial installs only)
    -> migration-pending
    -> migration-applied
    -> activation-pending
    -> services-restarted
    -> systemd-activation-pending / systemd-activated (initial install only)
    -> nginx-pending
    -> private host proof + deploy-smoke/readiness receipts + fresh health-monitor pass
    -> open public origin gate
    -> nginx-applied
    -> post-open edge availability monitor
    -> activation-committed
```

The deploy wrapper holds the release-independent lock through preflight,
closure, migration, activation and recovery. After stage-only, install verifies
the exact staged source and rechecks the closed gate while current/previous
still match their pre-transaction bindings. After pointer activation,
`nginx-pending` staging verifies the same immutable receipt bindings and the
post-switch current/previous pair before it writes a candidate-stage receipt.
Candidate code stays behind the closed gate through final service configuration
and private host proof. Before opening, the gate verifies the [schema-3 host proof](deployment-runbook.md#smoke)
against the staged `candidate_unit_config_policy` and final systemd configuration digest.
The proof binds the embedded schema-1 pre-open smoke receipt by SHA-256, including its 33 ordered checks and rendered readiness policy digest. Checks cover identity,
services, DB `SELECT 1`, private TLS API/web, headers and CSP. C validates one
exact 18-directive readiness block and changes only `satisfy any` to
`satisfy all` in candidate bytes. The gate requires that exact tuple, rejects
extra directives and server-level `auth_request`, and binds its digest and
certificate for the pinned loopback endpoint. The application vhost source
remains unchanged. The post-open edge monitor is GET-only and informational;
failure cannot fail or roll back a passed release. Worker drain is cleanup;
replay does not claim completion. CDN caches may converge later, but candidate
bytes are unreachable before gate opening. During rollback `prepared`, candidate-mode closed-config validation is allowed only for the exact failed P lineage after the archived forward receipt/journal, P acceptance/release, C-rendered/installed Nginx files, closed snippet, `nginx -t`, bound generation, and local 503 probes all match; missing or drifting evidence fails closed on the maintenance path.
Before stop, C binds the dedicated unit/digest, cgroup root/slice/group inodes, and complete cgroup PID/start-time set, which must match the serving master/workers; unsupported or changing identity aborts before mutation. `closing` durably binds this snapshot; `closed`/`opened` schemas are unchanged. After stop, empty `ControlGroup` requires the snapshot, absent or same-inode empty group, gone processes, and no public 80/443/8443 listeners. C repeats checks before starting closed config and probing maintenance routes, while the old app is intact and before quiesce/runtime changes. Resume requires matching transaction/quiesce receipts. Legacy `closing` without a snapshot cannot prove an inactive generation; retain its journal and fail closed. Never infer an empty cgroup or bypass locked recovery.
Only a persisted closed receipt plus live 503 probes establishes maintenance
closure. A failure before the vhost switch can leave an unused snippet on disk
while the prior release continues serving; retain the transaction and use the
locked recovery workflow rather than treating that partial disk state as closed.
If an open attempt fails, a separate root-owned reclose marker records the
intent before the snippet changes and binds the subsequent empty-generation
stop/start proof to the immutable gate receipt. The transaction-bound gate
receipt is not rewritten. Recovery validates the marker and closed generation
before continuing; an emergency-stop marker remains fail-closed. The marker is
removed only by a verified open/supersession path. Operators must not delete or
edit it manually.
An opened receipt retains the exact host-proof digest and the digest of its
closing intent in `closing_intent_sha256`; `closed_receipt_sha256` remains the
digest of the exact persisted closed-receipt bytes. Recovery readers require
both opened-state digests in lowercase SHA-256 form and reject incomplete
receipts; pinned historical evidence exceptions remain separately
source-bound. When a later operation rotates a canonical proof, the old bytes
remain in the matching digest-named evidence directory and readers accept only
the digest named by that receipt.
The low-level installer reuses an
inherited release-lock file descriptor when called by the wrapper; direct
first-install,
rollback, runtime-restore and recovery invocations acquire the same lock
themselves, so they cannot overlap. The lock file is created and validated
under `/run/lock` before a first bootstrap creates `APP_DIR/releases/shared`.

Production deploy has one additional lock edge: it acquires the release lock
first, then `/run/lock/oldsparky-retained-load-matrix.lock`, and holds both
through candidate activation, runtime-profile mutation, service
restart/readiness, final smoke and the success boundary. Retained-load and
cleanup acquire only the second lock; storage maintenance acquires release then
second; rollback, release recovery and service recovery acquire only release, so
the order cannot deadlock. Production waits at most 120 seconds for the release
lock before its only callback; timeout fails closed, and other consumers remain
nonblocking. Exit 73 is ambiguous between acquisition and callback. Recovery
passes the inherited release-lock descriptor through rollback and runtime
restore, keeping it held for final Nginx/readiness checks.

## Installation topology

Preflight is explicit about pointer topology. A clean first install has no
`current` or `previous` pointer and performs only layout, lock, shared-runtime
and candidate checks; it never invokes an old-release runtime. Once the staged
operation receipt exists, the wrapper captures the exact inactive and disabled
state of the seven platform-owned application units/timers into that same
receipt before any first-install systemd mutation. The receipt is the
authority for first-install activation and every abort/recovery retry. A
current-only install validates `current` and deliberately permits no
`previous`; it requires a complete API/worker/web/timer snapshot, permits no
first-install systemd receipt, and uses the immutable transaction helper to
restore that snapshot before cleanup. An upgrade requires both canonical
pointers and uses the full runtime/systemd snapshot contract. A previous
pointer without current, or any pointer/symlink identity mismatch, is
rejected. Rollback remains a separate two-pointer operation.

### Initial-install systemd boundary

First-install baseline has every intended unit inactive/disabled. During
`activation-pending`, `PLATFORM_ENABLE_SYSTEMD_UNITS=0` prepares files; API/worker/web pass readiness with the gate closed.
`systemd-activation-pending` restores the baseline, enables units/timers, verifies them and readiness, then records `systemd-activated`.
Nginx staging and private smoke/readiness follow. Before open, controller requires a full monitor pass started after smoke (or a fresh successful timer pass), verifies invocation identity/empty jobs, then revalidates the gate.
The post-smoke baseline waits at most 205 seconds, binds the timer's monotonic last-trigger and next-elapse values, and waits for a tick due within 10 seconds or already triggered without a started invocation. A failed invocation started before the smoke boundary may receive the single required fresh check; a failed invocation started after that boundary may not. After a controlled start, any last-trigger change or ambiguous timer overlap fails closed, even if the explicit check passed. The controller does not retry/reset; a later operator may use the existing same-transaction `--resume` procedure after correcting the cause, preserving strict gate proof. Existing releases require read-only admission (bounded at 100 seconds) before quiescence; first install skips it because baseline is inactive/disabled.

The live-QA payload reconciliation is a separate, bounded candidate step.
The production supervisor supplies its monotonic candidate deadline; the
reconcile timeout is capped at 600 seconds and clamped to leave 600 seconds
plus timeout-reaping grace for activation, readiness, smoke and durable
receipt work. The candidate supervisor allows 1800 seconds, the remote
dispatcher 1950 seconds, and the workflow SSH call 2100 seconds. A reconcile
timeout or non-zero result leaves the candidate and receipt retained. For a
clean initial install, the existing 120-second systemd-operation deadline
starts only after reconciliation succeeds; individual systemd calls remain
capped at 30 seconds. Before the gate opens, first-install failure recovery
may restore the captured baseline only after the transaction-bound closed
receipt verifies that the gate is closed. At `host-smoke-passed`, only the
guarded same-operation forward path may continue: exact transaction-bound
`closed` plus a closed gate permits its open attempt; `opened` must bind
operation, candidate and persisted host-proof digest before advancing to
`nginx-applied`. Invalid or ambiguous gate, stage or proof retains candidate and transaction without runtime restore.
After authenticated opening, `nginx-applied`,
`smoke-passed` and `activation-committed` retain the accepted candidate and
resume forward through activation and receipt cleanup; they never restore the
initial baseline or rewind the phase. A stale or incomplete legacy
`.release-systemd-state.json` alongside an initial transaction is rejected
before cleanup; only the transaction-bound `systemd_state_before` snapshot is
accepted.

Recovery provenance is a three-way identity chain. The security
checkout/source SHA is **A**; the immutable producer workflow code SHA is
**B**; and the completed publisher workflow code SHA is **C**. The producer
and publisher are separate `workflow_run` jobs: the publisher accepts only the
supplied completed producer run/attempt and exact producer job/artifact, never
a latest-by-SHA match. Manual abort/recover inputs carry the exact security,
producer and publisher run/attempt pairs. Attestation verifies **B**, while the
bundle manifest/evidence independently bind **A**, producer **P**, and
publisher **C**. A branch advance or rerun therefore fails closed unless the
operator selects its exact identity.

Before stopping a writer or invoking the installer, the wrapper atomically
writes `shared/.release-operation.json` in the `quiesce-pending` phase. It
contains the exact original current and previous release identities, candidate
path and the API/worker/web/timer states. This pre-stage transaction is the
recovery authority if SIGKILL occurs before the installer can promote it to the
full staged schema. The installer promotes the same file while retaining the
snapshot before migration; the operation state file is removed only after
final commit.
In production the migration wrapper accepts only the exact two-argument
`upgrade head` command; introspection, downgrade, flags and other Alembic
argv forms are rejected before any writer quiesce or database access.

During a deploy, operational preflight remains mandatory while active-release
Alembic current/head equality is deferred until the authenticated candidate is
staged. With both release locks held and application writers stopped, the
candidate runtime validates that the single live `platformdb` revision is an
ancestor or the sole head of the candidate graph before recovery helpers or
migration writes run. Only a clean first-install transaction may have an
empty revision registry. Operator preflight and post-activation checks remain
strict; see the [candidate-bound migration guard ADR](adr/candidate-forward-migration-guard.md).

Before the first service stop, the deploy wrapper captures the state of
`deadlock-api`, `deadlock-worker`, `deadlock-web` and the
`deadlock-cloudflare-ips.timer`. It records that snapshot in
`shared/.release-operation.json` in `quiesce-pending` before quiesce or staging,
then promotes and validates it before entering `migration-pending`; the
receipt also identifies the exact application services quiesced by the
migration boundary. A production transaction without this snapshot cannot run
Alembic or restart services during recovery. If staging is interrupted, the
pre-quiesce transaction is sufficient to restore the old runtime and remove a
partial candidate, or remains retained for explicit abort when any identity,
pointer, restart or readiness check fails.

Pointer promotion is durable in two steps: after `previous` is switched the
transaction records `previous-switched`; after `current` is switched it
records `current-switched`, then `pointers-switched` and
`activation-pending`. A crash between either symlink update is therefore
recovered from the phase-specific topology rather than inferred from the live
links. If the `previous` symlink changes before `previous-switched` is
persisted, `migration-applied` also accepts the exact previous-only pair
`(current_before, current_before)`, alongside the unchanged original pair and
the fully promoted pair. In the narrow interval before `current-switched` is
persisted, `previous-switched` authorizes exactly either the previous-only
pair or the fully promoted pair; the immutable validator rejects every other
combination.
Mutable systemd calls are individually bounded so a wedged manager leaves this
durable phase available for retry.

The immutable recovery wrapper has a deliberately narrow operation-less
exception for `install`/`quiesce-pending`. The ordinary `recover_pending`
action accepts an absent candidate or an empty canonical root-owned directory;
version 2 also restores the exact enabled/disabled service and timer snapshot.
An occupied or replaced candidate remains retained before any systemd call.
The separate signed `quarantine_populated_quiesce` capability accepts only the
exact failed deployment run/attempt, workflow, `dev` ref, source SHA and failed
job validated by the recovery workflow, plus its derived candidate slug. Under
the release lock it binds the current pending-receipt digest and original
pointer identities, then atomically moves the root-owned candidate to a
same-filesystem private quarantine using no-replace semantics. It records a
bounded no-follow tree digest as custody evidence only: the candidate is
untrusted, is never executed or deleted, and is not claimed equivalent to the
signed release artifact. The durable quarantine receipt advances through
`prepared`, `quarantined`, `services_restored` and `receipt_consumed`; retries
must match its exact receipt, inode/tree and pointer bindings. Only after the
recorded service/timer snapshot is restored and verified may recovery consume
the exact original quiesce receipt. A mismatch or partial step retains both
receipts and all candidate bytes. `inspect-quarantined-quiesce` validates the
durable quarantine receipt and restored pointers after the original pending
receipt has been consumed, so a retry can confirm the exact unit/timer
snapshot without inferring state from missing files; readiness is checked
separately before receipt consumption. This is separate from the legacy
`recovery-restored` cleanup bridge.

For a no-current, operation-less pre-promotion topology, a complete
all-inactive snapshot is accepted only as compatibility evidence: version 2
must also be all-disabled, while version 1 has no enablement fields. That
specific bridge is a filesystem-only no-op and never calls `systemctl`. It is
distinct from a staged operation-ID first install, whose durable
`systemd_state_before` snapshot is required for activation and recovery.

Rollback uses the same receipt discipline after switching pointers:

```text
pointer/venv switch
    -> rollback-runtime-pending
    -> filesystem-restored-runtime-pending
    -> immutable runtime/systemd restore
    -> rollback-cache-purged
    -> services-restarted
    -> smoke-passed
    -> rollback-runtime-applied
```

A rollback from a completed P install is authorized by the exact opened-gate
receipt digest, the target E acceptance receipt, and their compatibility proof.
It has no failed-forward transaction journal; that journal remains mandatory
for rollback converted from an explicitly authorized failed install. The
transaction validator accepts the opened-install provenance only when the
complete P/E receipt tuple and prior-open digest are present.

The rollback target's systemd units and Nginx configuration are installed while
the receipt is in `rollback-runtime-pending`, before any restart or smoke.
Before restart, the `current-before` release's API helper clears the three v1
tournament profile-access prefixes and `platform:profile:read-model:v1:*` so
older code cannot reuse stale grants or expose a hidden Discord account.
It verifies all four are empty. Restart requires `rollback-cache-purged` with
the unchanged proof scope `tournament-profile-access-v1`. A legacy `restart-pending`
receipt lacks proof and fails closed with receipts retained. A purge failure
in a candidate-gated rollback retains the closed gate and transaction. Recovery
resumes toward authenticated E without restoring P while the gate is closed.
`--no-restart` still restores units and Nginx but deliberately omits service
restart and smoke. Runtime restore always invokes the unit installer with
`PLATFORM_ENABLE_SYSTEMD_UNITS=0`, so restoring unit files never enables or
starts a timer implicitly.

Before the rollback pointer switch, the tool creates the separate root-owned
`shared/.release-systemd-state.json` receipt. It contains the exact active and
enablement state of the closed platform-owned service/timer set and the
pre-rollback release identities. Both receipts carry one immutable operation ID;
the systemd receipt also carries digest manifests for both rollback targets'
runtime data. After checking receipt operation, phase, current pointer and
candidate, normal rollback passes journal `current_before` as
`--transaction-source-release` to `rollback-check` and runtime restore; the
immutable C helper path does not select the source. M8 rollback reconcile also
passes that option bound to `current_before`, targeting `previous_before`.
Retained-install recovery binds its journal candidate for `recovery-check` and
rollback reconcile, targeting `current_before`. Recovery
validates IDs, paths, inode identities and the target manifest before helper
or systemd action, then restores enablement without `--now` and active state
only for the recorded units.
Unsupported or malformed state is fail-closed. Completion is two-phase:
`complete --retain-receipt`, systemd clear, then final `complete`; a crash
after clear leaves a retryable transaction and no guessed service transition.

Before a rollback pointer switch, the rollback tool refreshes the root-owned
`shared/.release-recovery/` bundle and installs a small compatibility shim as
the previous release's `tools/platform_release_rollback.sh`. That shim is a
normal rollback handoff only. Operation-ID recovery is entered through the
exact verified content-addressed generation and its immutable
`platform_recover_pending.sh` wrapper; it never selects `current/tools` or the
shim as control code. The application files and runtime tools of the previous
release remain unchanged; only its rollback entrypoint is replaced by the
compatibility handoff needed for the normal cross-release boundary.

## Failure behavior

### Read-only systemd capture-precondition probe

After a signed recovery reports a closed `capture_transaction` failure, an
operator may use the separate diagnostics workflow to identify a current
pre-write predicate. First bind `dev` to a successful exact-SHA
`Platform security and build` push run, then dispatch:

```bash
gh workflow run platform-production-diagnostics.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f mode=capture-probe
```

The mode uses the existing production SSH identity and pinned host key, stages
its source-pinned helper in a private root-owned `/run` directory, and holds
the canonical release lock while it reads transaction, pointer, helper,
receipt and owned-unit state. It also returns fixed HTTP health results for
the local API live/ready endpoints, local web endpoint and public origin. It
does not invoke receipt capture or clear operations, change pointers or units,
or mutate database/cache state. It removes the temporary helper only after
its recorded identity and digest still match; a cleanup failure is reported
and must be investigated without manual deletion.

`capture_predicate=prewrite_predicates_passed` means the current read-only
getters passed; it does not prove why an earlier receipt write failed.
`capture_predicate=existing_receipt_valid` means the existing receipt passed
its validator. Any failed check or transport result is diagnostic only; retain
the original transaction and evidence and follow the documented recovery path.

- A failure before `staged` is recovered from the pre-quiesce transaction by
  the transaction tool. The original
  pointers and shared venv remain authoritative; a partial candidate is
  removed only after its path and ownership are validated.
- `migration-pending` and `migration-failed` retain the transaction because
  the Alembic outcome may be uncertain. An ERR/TERM/INT handler may restore
  the old runtime and only units that were active before quiesce when the
  original pointers and release identities still match, but it never downgrades
  the database and never clears the receipt. An operator must check the
  database and use the matching phase-specific recovery in the
  [deployment runbook](deployment-runbook.md#release-state-activation-and-recovery).
  Do not treat this state description as authorization for a generic resume
  command; code/runtime rollback requires an explicit compatibility review. The
  explicit abort path is:

  ```bash
  tools/platform_release_deploy.sh \
    --abort-retained \
    --confirm-migration-not-reversed \
    --app-dir /opt/oldsparky/platform
  ```

  This restores the recorded pointers and venv and reapplies the old units
  and Nginx configuration. The candidate's API helper idempotently purges
  the three v1 tournament profile-access prefixes and `platform:profile:read-model:v1:*`.
  Recovery then restarts and checks only services active before the transaction.
  If the source-bound purge cannot complete, recovery keeps the application
  services stopped and retains the transaction.
  Services intentionally inactive before quiesce remain stopped. A restart,
  readiness, pointer or identity mismatch retains the receipt for another
  recovery attempt. The confirmation is an operator statement that the
  database migration was not reversed and compatibility has been reviewed.
- `migration-applied` and the pointer-promotion phases `previous-switched`,
  `current-switched` and `pointers-switched` retain the candidate and state on
  failure. Generic recovery refuses to restore the old filesystem in these
  phases because database migration outcome may be uncertain. Resume the same
  deployment so pointer promotion can continue idempotently. The rollback CLI
  does not convert these pointer phases into a rollback transaction. The
  `--abort-retained` is limited to supported topologies with a verified
  transaction-bound closed gate and operator confirmation
  `MIGRATION_NOT_REVERSED` plus compatibility review. At or after
  `host-smoke-passed`, or whenever open state is ambiguous, abort refuses
  before runtime restoration; retain and resume the same transaction. A
  current-only host with no previous pointer remains unsupported for this
  migration-uncertain abort. For any refusal, retain the journal. Do not
  delete the state file,
  downgrade Alembic, or start an unrelated install. Rollback remains a
  code/runtime operation and never reverses database migrations automatically.
- Initial-install failure recovery follows the publication boundary above:
  restore the baseline only with a verified closed receipt; for ambiguous or
  opened state, retain the same transaction for resume. `staged` and
  `recovery-restored` aborts prove the baseline before cleanup; failed proof
  retains the candidate and receipt.
  A service-owned web cache inside an inactive candidate is the sole ownership
  exception: cleanup requires the verified `legacy-services-restored` phase,
  API/web readiness and loaded web-unit `KillMode=control-group`; all other
  candidate entries remain root-owned.
- `nginx-pending` is an explicit uncertainty boundary. If the process stops
  after Nginx has been mutated but before `nginx-applied`, abort recovery first
  restores the recorded pointers/venv and then reinstalls the previous
  release's units and Nginx configuration before restart/readiness/smoke.
- A legacy ungated rollback runtime failure retains
  `rollback-runtime-pending` (or its later phase). Recovery first durably
  restores the filesystem and venv, recording
  `filesystem-restored-runtime-pending` before invoking any runtime or systemd
  helper. A retry at that marker replays the bound runtime/systemd restore and
  only then advances to `recovery-restored` and the two-phase receipt cleanup.
  A candidate-gated rollback instead resumes forward to its authenticated E
  target from each typed phase, including `prepared`, pointer transitions,
  `rollback-cache-purged`, and host proof/open replay. It retains the closed
  public gate and both receipts until E passes private host checks and the
  bound open succeeds; it never restores P and clears the journal under 503.
  Both paths refuse a legacy `restart-pending` receipt without purge proof.
  Recovery is invoked through the shared bundle, including when `current`
  already resolves to the previous release. A missing, stale or malformed
  systemd-state receipt never authorizes an enable/start operation.
- An operation-ID first install with both pointers absent is recovered only
  with its transaction-bound `systemd_state_before` snapshot; immutable
  recovery restores and verifies that baseline before candidate/receipt
  cleanup. A stale separate `.release-systemd-state.json`, missing snapshot,
  or incomplete pair fails closed. The operation-less pre-promotion bridge is
  the separate systemd-free compatibility path described above. A current-only
  receipt must instead carry the complete pre-quiesce service/timer snapshot;
  immutable recovery restores it before candidate and receipt cleanup, with a
  durable retry marker if restoration is interrupted.
- A legacy v2 install receipt in `recovery-restored` has no operation ID and is
  not upgraded in place. Only the immutable recovery-bootstrap bridge may
  consume it, and only when the systemd receipt is absent, the candidate is
  inactive and the peer is absent; that path performs transaction cleanup only
  and never executes retained release helpers. The normal release-recover
  workflow rejects it and directs the operator to that bridge.
- `activation-committed` is resumable and idempotently calls final receipt
  completion. A crash after activation commit therefore cannot report success
  while leaving the receipt to block the next install.

The same explicit abort path may recover a `staged` receipt when staging has
already quiesced services. It still requires the confirmation flag for a
single guarded operator command, but no migration authorization is applied to
that phase. A SIGKILL before promotion is represented by
`.release-operation.json` with `phase=quiesce-pending`; ordinary abort consumes
that receipt, restores its exact service state and removes only an empty,
canonical candidate directory. A populated candidate uses the separate signed
quarantine capability above. Missing or malformed service-state data is never
interpreted as “all active”; recovery stops before any service start and
retains the receipt. Quarantining preserves evidence and does not reclaim its
storage; later retention requires its own identity-bound authorization.

The retained state is the recovery receipt: the pre-quiesce transaction phase
records the original pointers, candidate path and service snapshot, while the
promoted operation receipt additionally records candidate and shared-venv
identities.
A restart/readiness or smoke failure therefore cannot silently leave an
untracked pointer/venv combination. Recovery also rejects a pointer pair
outside the transaction's recorded pre-switch or in-transaction transition
states; it never starts services after an unrelated pointer or release
identity is detected. Receipts from an older schema are not guessed or
rewritten: production migration and recovery fail closed and require the
documented recovery bundle/operator review.

## Normal production path and recovery

Normal production releases start from a reviewed push to `dev` and pass through
the exact-SHA Security gate and automatic production chain. Follow the
[deployment runbook](deployment-runbook.md); do not invoke the release installer
or resume command directly for a normal release. Direct server execution is
limited to recovery or rollback required by the assigned task under the
[deployment recovery procedure](deployment-runbook.md#release-state-activation-and-recovery)
and [production rollback runbook](production-rollback-runbook.md). The manual
workflow fallback is a GitHub Actions path and does not authorize direct shell
execution.

When an installer retains a receipt, inspect its exact phase and database revision, then follow the
matching guarded path below. Forward continuation is only the same-operation high-level `--resume`
specified by the deployment runbook; phase, receipt schema and systemd state determine eligibility.
Never use a generic shell resume or low-level installer/helper.

For an install receipt in a non-migration-uncertain phase such as
`nginx-applied`, an operator may perform the explicit recovery through GitHub
Actions after reviewing the receipt:

```bash
gh workflow run platform-production-release-recover.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f confirmation=RECOVER-PENDING-RELEASE \
  -f security_run_id=<exact-security-run-id> \
  -f security_run_attempt=<exact-security-run-attempt>
```

The recovery restores the exact pre-operation release/runtime and verifies
service readiness before the normal deployment chain is retried. It must not
be used for `migration-pending` or `migration-failed` without the separate
database compatibility review and explicit abort/resume decision.

When the receipt is in `migration-applied` or a later phase and the reviewed
database evidence confirms that the migration was not reversed, use the
immutable recovery-bootstrap abort workflow described in the runbook. The
older release-abort workflow is compatibility-only: it accepts only a legacy
operation-less v2 `install`/`recovery-restored` receipt with no systemd receipt
and performs receipt cleanup through the installed immutable generation. It
never invokes a retained release deploy/runtime helper.

```bash
gh workflow run platform-production-release-abort.yml \
  --repo StrayForest/old_sparky \
  --ref dev \
  -f confirmation=ABORT-LEGACY-RELEASE \
  -f generation_sha=<installed-recovery-generation-sha256>
```

The legacy bridge performs receipt-owned candidate/venv cleanup only through
the installed immutable generation. It does not restore runtime or Nginx,
restart or verify services, invoke a retained release helper, or downgrade
Alembic. It accepts only an operation-less v2 `install`/`recovery-restored`
receipt with no systemd receipt and leaves malformed, mismatched, or
operation-ID receipts retained for the immutable recovery-bootstrap workflow.

The immutable recovery-bootstrap workflow also has a narrow operation-ID
`install`/`recovery-restored` path for an original release that predates
managed LiveQA. It is accepted only with no paired systemd receipt, verified
transaction identities and pointers, and both legacy-release LiveQA inputs
absent. The recovery generation prepares the old unit/Nginx files without
running reconcile, restores the recorded service/timer snapshot, verifies
readiness, and persists `legacy-services-restored` before receipt cleanup.
Partial LiveQA payloads fail closed. Generic phase changes and generic
recovery cannot create or rewind that proof, and retries recheck readiness
before cleanup; the shared managed-LiveQA state is left untouched.

The deploy gate also requires a read-only Cloudflare/Nginx/UFW range-parity
proof and a direct-origin negative test. The current closure evidence for the
production source SHA `97db79b681dd90cc8e89dd91f549610c943c16b8` is recorded in
[`archive/as-12-origin-perimeter-2026-09-05.md`](archive/as-12-origin-perimeter-2026-09-05.md).
Any future perimeter, listener or trust-configuration change requires a fresh
proof run before the affected release is approved.

## Release timing and availability evidence

For each actual install mode, the candidate records a private schema-1 timing
sidecar under `shared/` while holding the canonical release lock. It binds the exact
release slug, source SHA, GitHub run/attempt and transaction `operation_id`;
it is diagnostic only and does not extend or replace the closed transaction
receipt schema. UTC phase boundaries and host-monotonic durations cover
quiesce, staging, migration, pointer activation, restart, readiness, Nginx,
smoke, commit and failure recovery. On failure, only completed boundaries are
reported; missing timing identity yields `unavailable`.

The fixed supervisor validates the sidecar against the closed phase allowlist
and source tuple before forwarding one bounded timing marker. The immutable
host-tools dispatcher validates the marker again. Invalid or missing timing
data is reported as unavailable and cannot change deployment status, skip
rollback, or hide a health failure. Old operation receipts remain valid and
have no timing fields.

The runner starts an independent, unauthenticated GET sampler immediately
before each actual production install operation. It calls only
`https://old-sparky.com/` and the public read-only
`/api/v1/content/patch-index` projection, at most once per 15 seconds, with a
four-second timeout and no redirects; it records timestamps, endpoint, HTTP status class, latency and bounded network outcomes.
It reads no bodies, sends no credentials and writes nothing. Sampling runs only for actual
`deploy`, `baseline-reconcile` when runtime installation is required, and
`recovery-deploy`; no-op reconciliation and preflight do not sample. It stops
after the remote operation or bounded cancellation cleanup and is uploaded as
a private artifact bound to that run/attempt/SHA/slug. The API sample confirms
availability of this public read surface, not deep API readiness.
Probe setup, sample and upload errors are diagnostic availability failures,
not release gates; existing host readiness, origin/public smoke and rollback
rules remain authoritative.

Phase intervals and external samples answer different questions. Phase UTC
timestamps come from the host and probe UTC timestamps from the runner, so do
not subtract them as if their clocks were synchronized. A failed external
sample followed by a successful sample brackets an observed interruption at
the sampling resolution; it does not establish exact downtime. Missing or
incomplete sampling means availability is unknown, not uninterrupted.

## Explicit non-goals

- Alembic downgrade is not part of deploy recovery.
- A production browser/translation warm-up is not read-only QA. The patch
  translation workflow is now named and reported as a controlled warm-up with
  an explicit cache-miss/OpenAI call budget.
- Building on the production host from a source archive is not immutable
  provenance and is not part of the normal workflow. CI now builds and attests
  the immutable artifact and wheelhouse; the VPS verifies the artifact digest
  and source commit before installation. A reviewed push to `dev` is now the
  normal path: successful exact-SHA security/build feeds the automatic
  production chain. Manual production dispatch remains an operator fallback.
