#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

ORIGINAL_ARGS=("$@")
APP_DIR="${PLATFORM_APP_DIR:-/opt/oldsparky/platform}"
PUBLIC_RELEASE_SLUG="unavailable"
PUBLIC_SOURCE_SHA="unavailable"

public_status() {
  local status="$1"
  local class="$2"
  printf 'RELEASE_ROLLBACK schema=1 status=%s class=%s release_slug=%s source_sha=%s\n' \
    "$status" "$class" "$PUBLIC_RELEASE_SLUG" "$PUBLIC_SOURCE_SHA"
}
RESTART_AFTER=1
NO_RESTART_REQUESTED=0
DRY_RUN=0
RESTORE_VENV=1
SKIP_VENV_REQUESTED=0
RECOVER_PENDING=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-dir)
      if [[ $# -lt 2 ]]; then
        public_status failed argument >&2
        exit 1
      fi
      APP_DIR="$2"
      shift 2
      ;;
    --no-restart)
      RESTART_AFTER=0
      NO_RESTART_REQUESTED=1
      shift
      ;;
    --skip-venv-restore)
      RESTORE_VENV=0
      SKIP_VENV_REQUESTED=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --recover-pending)
      RECOVER_PENDING=1
      shift
      ;;
    --help|-h)
      cat <<'EOF'
Usage: platform_release_rollback.sh [--app-dir <path>] [--no-restart] [--skip-venv-restore] [--dry-run]
       platform_release_rollback.sh --recover-pending [--app-dir <path>]

Switches /opt/oldsparky/platform/current back to /opt/oldsparky/platform/previous.
This does not reverse database migrations. By default, the exact shared Python
runtime retained by the current release is atomically restored with the pointer
switch. A release installed with --skip-python-deps instead carries a root-only
receipt; rollback verifies that the unchanged shared venv still exactly matches
that receipt before switching pointers. --skip-venv-restore requires manual
dependency compatibility review and must not bypass a failed receipt check.

If an operation was interrupted, --recover-pending follows its typed durable
phase. A gate-bound rollback resumes toward its authenticated previous release
and opens public routing only after fresh host proof; legacy ungated recovery
restores the exact pre-operation pointers and venv. An unactivated install
candidate is removed only after its receipt permits cleanup. A rollback in the
rollback-cache-purged phase resumes restart only after the transaction proves
the candidate-bound v1 cache purge completed. Older restart-pending receipts
fail closed because they do not carry that proof.
The rollback path prepares shared/.release-recovery before switching current;
the previous release's rollback entrypoint delegates there if a second process
must recover after that pointer switch.
Retry the intended operation afterward only after pre-operation recovery.
EOF
      exit 0
      ;;
    *)
      public_status failed argument >&2
      exit 1
      ;;
  esac
done

if [[ "$EUID" -ne 0 ]]; then
  public_status failed privilege >&2
  exit 1
fi
if [[ "$APP_DIR" != /* ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$RECOVER_PENDING" -eq 1 \
  && ( "$DRY_RUN" -eq 1 || "$RESTORE_VENV" -eq 0 || "$NO_RESTART_REQUESTED" -eq 1 ) ]]; then
  public_status failed argument >&2
  exit 1
fi

TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
TRANSACTION_TOOL="$TOOLS_DIR/platform_release_transaction.py"
RUNTIME_RESTORE_TOOL="$TOOLS_DIR/platform_release_restore_runtime.sh"
LOCK_HELPER="$TOOLS_DIR/platform_release_lock.sh"
if [[ ! -f "$LOCK_HELPER" || -L "$LOCK_HELPER" ]]; then
  public_status failed lock >&2
  exit 3
fi
# Rollback and every recovery entrypoint share the release-independent lock.
# Acquire it before validating or mutating the release layout; a supervised
# recovery body re-validates its live /usr/bin/flock parent.
# shellcheck source=/dev/null
source "$LOCK_HELPER"
platform_release_lock_supervise "${ORIGINAL_ARGS[@]}" || {
  lock_status=$?
  if [[ "$lock_status" -eq "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE" ]]; then
    public_status failed lock >&2
    exit 3
  fi
  exit "$lock_status"
}
if [[ "${PLATFORM_RELEASE_LOCK_SUPERVISED:-}" != "1" ]]; then
  exit 0
fi
if ! platform_release_lock_open; then
  public_status failed lock >&2
  exit 3
fi
close_release_locks() {
  local close_status=0
  platform_retained_load_lock_close || close_status=1
  platform_release_lock_close || close_status=1
  return "$close_status"
}
trap close_release_locks EXIT
platform_retained_load_lock_supervise "${ORIGINAL_ARGS[@]}" || {
  lock_status=$?
  if [[ "$lock_status" -eq "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE" ]]; then
    public_status failed lock >&2
    exit 3
  fi
  exit "$lock_status"
}
if [[ "${PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED:-}" != "1" ]]; then
  exit 0
fi
if ! platform_retained_load_lock_open; then
  public_status failed lock >&2
  exit 3
fi
trap close_release_locks EXIT
if [[ ! -d "$APP_DIR" || -L "$APP_DIR" ]]; then
  public_status failed layout >&2
  exit 1
fi
APP_DIR="$(readlink -f "$APP_DIR")"
if [[ "$NO_RESTART_REQUESTED" -eq 1 && "$DRY_RUN" -eq 0 \
  && "$APP_DIR" == "/opt/oldsparky/platform" ]]; then
  public_status failed policy >&2
  exit 2
fi
RELEASES_DIR="$APP_DIR/releases"
SHARED_DIR="$APP_DIR/shared"
SHARED_VENV_DIR="$SHARED_DIR/venv"
TRANSACTION_STATE="$SHARED_DIR/.release-operation.json"
RECOVERY_BUNDLE_DIR="$SHARED_DIR/.release-recovery"
SYSTEMD_STATE_RECEIPT="$SHARED_DIR/.release-systemd-state.json"
SYSTEMD_STATE_TOOL="$TOOLS_DIR/platform_release_systemd_state.py"
SYSTEMCTL_BIN="/usr/bin/systemctl"
PUBLIC_GATE_TOOL="$TOOLS_DIR/platform_nginx_public_gate.py"
PUBLIC_GATE_RECEIPT="$SHARED_DIR/.release-public-gate.json"
PUBLIC_GATE_STAGE_RECEIPT="$SHARED_DIR/.release-public-gate-stage.json"
PUBLIC_HOST_PROOF="$SHARED_DIR/.candidate-host-gate.json"
BASELINE_HOST_PROOF="$SHARED_DIR/.baseline-current-host-gate.json"
PUBLIC_GATE_DRAIN_TIMEOUT_SECONDS="120"

if [[ ! -f "$SYSTEMD_STATE_TOOL" || -L "$SYSTEMD_STATE_TOOL" \
  || ! -x "$SYSTEMD_STATE_TOOL" ]]; then
  public_status failed systemd_state >&2
  exit 1
fi

for SAFE_DIR in "$APP_DIR" "$RELEASES_DIR" "$SHARED_DIR"; do
  if [[ ! -d "$SAFE_DIR" || -L "$SAFE_DIR" ]]; then
    public_status failed layout >&2
    exit 1
  fi
  SAFE_UID="$(stat -c %u "$SAFE_DIR")"
  SAFE_MODE="$(stat -c %a "$SAFE_DIR")"
  if [[ "$SAFE_UID" != "0" || $((8#$SAFE_MODE & 8#022)) -ne 0 ]]; then
    public_status failed layout >&2
    exit 1
  fi
done

transaction_json() {
  /usr/bin/python3 -I "$TRANSACTION_TOOL" status \
    --state "$TRANSACTION_STATE" --json 2>/dev/null
}

run_public_gate() {
  /usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" "$@" >/dev/null 2>/dev/null
}

verify_public_gate_closed() {
  local candidate="$1"
  run_public_gate verify-closed \
    --app-dir "$APP_DIR" \
    --expected-current "$CURRENT_TARGET" \
    --expected-previous "$PREVIOUS_TARGET" \
    --candidate-release "$candidate" \
    --transaction-state "$TRANSACTION_STATE" \
    --receipt "$PUBLIC_GATE_RECEIPT"
}

close_public_gate_for_rollback() {
  local candidate="$1" source_sha="$2" artifact_sha="$3"
  run_public_gate close \
    --app-dir "$APP_DIR" \
    --expected-current "$CURRENT_TARGET" \
    --expected-previous "$PREVIOUS_TARGET" \
    --candidate-release "$candidate" \
    --candidate-source-sha "$source_sha" \
    --candidate-artifact-sha256 "$artifact_sha" \
    --transaction-state "$TRANSACTION_STATE" \
    --receipt "$PUBLIC_GATE_RECEIPT" \
    --drain-timeout-seconds "$PUBLIC_GATE_DRAIN_TIMEOUT_SECONDS"
}

json_field() {
  local field="$1"
  /usr/bin/python3 -I -c \
    'import json,sys; value=json.load(sys.stdin).get(sys.argv[1]); print("" if value is None else value)' \
    "$field" 2>/dev/null
}

ROLLBACK_RUNTIME_INSTALLER=""
ROLLBACK_RECONCILE_ARGS=()
PENDING_INSTALL=0

select_rollback_runtime() {
  local release="$1"
  local operation phase current_before previous_before candidate_release target_source_sha
  local current_installer check_status
  ROLLBACK_RUNTIME_INSTALLER="$TOOLS_DIR/platform_live_qa_runtime_install.py"
  ROLLBACK_RECONCILE_ARGS=()
  if [[ ! -e "$TRANSACTION_STATE" || -L "$TRANSACTION_STATE" ]]; then
    return 0
  fi
  operation="$(transaction_json | json_field operation)"
  phase="$(transaction_json | json_field phase)"
  current_before="$(transaction_json | json_field current_before)"
  previous_before="$(transaction_json | json_field previous_before)"
  candidate_release="$(transaction_json | json_field candidate_release)"
  target_source_sha="$(json_field source_git_commit < "$release/RELEASE.json")"
  current_installer="$TOOLS_DIR/platform_live_qa_runtime_install.py"
  if [[ "$operation" != "rollback" \
    || ( "$phase" != "rollback-runtime-pending" \
      && "$phase" != "rollback-cache-purged" ) \
    || "$current_before" != "$CURRENT_TARGET" \
    || "$candidate_release" != "$CURRENT_TARGET" \
    || "$previous_before" != "$release" \
    || "$CURRENT_TARGET" == "$release" ]]; then
    return 0
  fi
  if [[ "$target_source_sha" == "6343099bb7686671bdef49d0c4ecd10f21ef19d2" ]]; then
    # Preserve the existing receipt-bound reporter-omission exception.
    ROLLBACK_RECONCILE_ARGS=(
      --rollback-reconcile-transaction "$TRANSACTION_STATE"
      --transaction-source-release "$current_before"
    )
  fi
  if [[ ! -f "$current_installer" || -L "$current_installer" \
    || ! -r "$current_installer" ]]; then
    public_status failed runtime >&2
    return 1
  fi
  # New typed-provider restores are selected by live evidence, not a list of
  # release SHAs. The current installer checks the real receipt, exact pointer
  # pair, immutable runtime manifests and existing target provider before it
  # advertises this route. Unsupported historical targets keep their own
  # installer; any other refusal fails closed.
  if /usr/bin/python3 -I "$current_installer" rollback-check \
    --app-dir "$APP_DIR" --target-release "$release" \
    --rollback-transaction "$TRANSACTION_STATE" \
    --transaction-source-release "$current_before" >/dev/null 2>/dev/null; then
    ROLLBACK_RUNTIME_INSTALLER="$current_installer"
    ROLLBACK_RECONCILE_ARGS=(
      --rollback-reconcile-transaction "$TRANSACTION_STATE"
      --transaction-source-release "$current_before"
    )
  else
    check_status=$?
    public_status failed runtime >&2
    return "$check_status"
  fi
}

restore_release_runtime() {
  local release="$1"
  local force_no_restart="${2:-0}"
  local rollback_reconcile_args=()
  local runtime_installer
  select_rollback_runtime "$release" || return 1
  runtime_installer="$ROLLBACK_RUNTIME_INSTALLER"
  rollback_reconcile_args=("${ROLLBACK_RECONCILE_ARGS[@]}")
  if [[ ! -f "$SYSTEMD_STATE_RECEIPT" || -L "$SYSTEMD_STATE_RECEIPT" ]]; then
    public_status failed systemd_state >&2
    return 1
  fi
  if [[ "$RESTART_AFTER" -eq 1 && "$force_no_restart" -eq 0 ]]; then
  "$RUNTIME_RESTORE_TOOL" \
      --app-dir "$APP_DIR" \
      --release "$release" \
      --live-qa-runtime-installer "$runtime_installer" \
      "${rollback_reconcile_args[@]}" \
      --systemd-state "$SYSTEMD_STATE_RECEIPT" \
      --transaction "$TRANSACTION_STATE" \
      --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
  else
    "$RUNTIME_RESTORE_TOOL" \
      --app-dir "$APP_DIR" \
      --release "$release" \
      --live-qa-runtime-installer "$runtime_installer" \
      "${rollback_reconcile_args[@]}" \
      --no-restart \
      --systemd-state "$SYSTEMD_STATE_RECEIPT" \
      --transaction "$TRANSACTION_STATE" \
      --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
  fi
}

restore_rollback_systemd_state() {
  local active="$1"
  local helper_release="${2:-${PREVIOUS_TARGET:-}}"
  local command=(restore-enabled)
  if [[ "$active" == "1" ]]; then
    command=(restore)
  elif [[ "$active" != "0" ]]; then
    public_status failed systemd_state >&2
    return 1
  fi
  /usr/bin/python3 -I "$SYSTEMD_STATE_TOOL" \
    "${command[@]}" \
    --state "$SYSTEMD_STATE_RECEIPT" \
    --transaction "$TRANSACTION_STATE" \
    --helper-release "$helper_release" \
    --app-dir "$APP_DIR" \
    --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
}

verify_rollback_systemd_state() {
  local helper_release="${1:-${PREVIOUS_TARGET:-}}"
  /usr/bin/python3 -I "$SYSTEMD_STATE_TOOL" \
    verify --state "$SYSTEMD_STATE_RECEIPT" \
    --transaction "$TRANSACTION_STATE" \
    --helper-release "$helper_release" \
    --app-dir "$APP_DIR" \
    --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
}

finish_baseline_current_restore() {
  local release gate_state
  release="$(transaction_json | json_field current_before)"
  gate_state="$(json_field state < "$PUBLIC_GATE_RECEIPT")"
  if [[ "$gate_state" == "baseline-restored" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-baseline-current-restore \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null
    return $?
  fi
  [[ "$gate_state" == "closed" && -n "$release" ]] || return 1
  # Every retry after a service restart takes a fresh baseline proof. A
  # previous proof may contain old service PIDs from a crash before opening;
  # the host smoke writer archives that exact proof before replacing it.
  "$RUNTIME_RESTORE_TOOL" --app-dir "$APP_DIR" --release "$release" \
    --live-qa-runtime-installer "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
    --prepare-only \
    >/dev/null 2>/dev/null || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" restore-baseline-current-services \
    --state "$TRANSACTION_STATE" --systemctl "$SYSTEMCTL_BIN" \
    >/dev/null 2>/dev/null || return 1
  /usr/bin/python3 -I "$PUBLIC_GATE_TOOL" stage-baseline-current \
    --app-dir "$APP_DIR" --transaction-state "$TRANSACTION_STATE" \
    --receipt "$PUBLIC_GATE_RECEIPT" \
    --drain-timeout-seconds "$PUBLIC_GATE_DRAIN_TIMEOUT_SECONDS" \
    >/dev/null 2>/dev/null || return 1
  /usr/bin/python3 -I "$TOOLS_DIR/platform_candidate_host_smoke.py" baseline-current \
    --app-dir "$APP_DIR" --transaction-state "$TRANSACTION_STATE" \
    --gate-receipt "$PUBLIC_GATE_RECEIPT" --output "$BASELINE_HOST_PROOF" \
    >/dev/null 2>/dev/null || return 1
  /usr/bin/python3 -I "$PUBLIC_GATE_TOOL" open-baseline-current \
    --app-dir "$APP_DIR" --transaction-state "$TRANSACTION_STATE" \
    --receipt "$PUBLIC_GATE_RECEIPT" --candidate-pass-receipt "$BASELINE_HOST_PROOF" \
    --drain-timeout-seconds "$PUBLIC_GATE_DRAIN_TIMEOUT_SECONDS" \
    >/dev/null 2>/dev/null || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-baseline-current-restore \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null
}

clear_rollback_systemd_state() {
  local helper_release="${1:-${PREVIOUS_TARGET:-}}"
  /usr/bin/python3 -I "$SYSTEMD_STATE_TOOL" \
    clear --state "$SYSTEMD_STATE_RECEIPT" \
    --transaction "$TRANSACTION_STATE" \
    --helper-release "$helper_release" \
    --app-dir "$APP_DIR" \
    --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
}

capture_rollback_systemd_state() {
  /usr/bin/python3 -I "$SYSTEMD_STATE_TOOL" \
    capture-transaction --state "$SYSTEMD_STATE_RECEIPT" \
    --transaction "$TRANSACTION_STATE" \
    --helper-release "$PREVIOUS_TARGET" \
    --app-dir "$APP_DIR" \
    --require-helper-manifest \
    --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
}

finish_gated_rollback() {
  local phase candidate
  phase="$(transaction_json | json_field phase)"
  candidate="$(transaction_json | json_field public_gate_target_release)"
  if [[ -z "$candidate" || "$candidate" != "$PREVIOUS_TARGET" ]]; then
    public_status failed candidate_gate >&2
    return 1
  fi
  case "$phase" in
    services-restarted)
      verify_rollback_systemd_state || return 1
      verify_public_gate_closed "$candidate" || return 1
      run_public_gate stage-candidate-public \
        --app-dir "$APP_DIR" \
        --expected-current "$CURRENT_TARGET" \
        --expected-previous "$PREVIOUS_TARGET" \
        --candidate-release "$candidate" \
        --transaction-state "$TRANSACTION_STATE" \
        --receipt "$PUBLIC_GATE_RECEIPT" \
        --drain-timeout-seconds "$PUBLIC_GATE_DRAIN_TIMEOUT_SECONDS" || return 1
      /usr/bin/python3 -I "$TRANSACTION_TOOL" record-candidate-public-stage \
        --state "$TRANSACTION_STATE" --stage-receipt "$PUBLIC_GATE_STAGE_RECEIPT" \
        --gate-receipt "$PUBLIC_GATE_RECEIPT" >/dev/null 2>/dev/null || return 1
      "$SHARED_VENV_DIR/bin/python" "$TOOLS_DIR/platform_candidate_host_smoke.py" \
        --app-dir "$APP_DIR" --candidate-release "$candidate" \
        --transaction-state "$TRANSACTION_STATE" \
        --gate-receipt "$PUBLIC_GATE_RECEIPT" \
        --stage-receipt "$PUBLIC_GATE_STAGE_RECEIPT" \
        --output "$PUBLIC_HOST_PROOF" >/dev/null 2>/dev/null || return 1
      /usr/bin/python3 -I "$TRANSACTION_TOOL" record-candidate-host-pass \
        --state "$TRANSACTION_STATE" --proof "$PUBLIC_HOST_PROOF" \
        --stage-receipt "$PUBLIC_GATE_STAGE_RECEIPT" \
        --gate-receipt "$PUBLIC_GATE_RECEIPT" >/dev/null 2>/dev/null || return 1
      phase="host-smoke-passed"
      ;;
    host-smoke-passed|nginx-applied)
      verify_rollback_systemd_state || return 1
      ;;
    *)
      public_status failed candidate_gate >&2
      return 1
      ;;
  esac
  if [[ "$phase" == "host-smoke-passed" || "$phase" == "nginx-applied" ]]; then
    run_public_gate open \
      --app-dir "$APP_DIR" \
      --expected-current "$CURRENT_TARGET" \
      --expected-previous "$PREVIOUS_TARGET" \
      --candidate-release "$candidate" \
      --transaction-state "$TRANSACTION_STATE" \
      --receipt "$PUBLIC_GATE_RECEIPT" \
      --candidate-pass-receipt "$PUBLIC_HOST_PROOF" \
      --drain-timeout-seconds "$PUBLIC_GATE_DRAIN_TIMEOUT_SECONDS" || return 1
  fi
  if [[ "$phase" == "host-smoke-passed" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected host-smoke-passed --phase nginx-applied \
      >/dev/null 2>/dev/null || return 1
    phase="nginx-applied"
  fi
  if [[ "$phase" == "nginx-applied" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected nginx-applied --phase rollback-runtime-applied \
      >/dev/null 2>/dev/null || return 1
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete \
    --retain-receipt --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  clear_rollback_systemd_state || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
}

resume_gated_rollback_before_runtime() {
  local phase candidate source_sha artifact_sha transition
  phase="$(transaction_json | json_field phase)"
  candidate="$(transaction_json | json_field public_gate_target_release)"
  source_sha="$(transaction_json | json_field public_gate_target_source_sha)"
  artifact_sha="$(transaction_json | json_field public_gate_target_artifact_sha256)"
  if [[ -z "$candidate" || "$candidate" != "$PREVIOUS_TARGET" \
    || ! "$source_sha" =~ ^[0-9a-f]{40}$ \
    || ! "$artifact_sha" =~ ^[0-9a-f]{64}$ ]]; then
    return 1
  fi

  prepare_recovery_bundle || return 1
  install_recovery_shim "$candidate" || return 1
  if [[ ! -e "$SYSTEMD_STATE_RECEIPT" && ! -L "$SYSTEMD_STATE_RECEIPT" ]]; then
    [[ "$phase" == "prepared" ]] || return 1
    capture_rollback_systemd_state || return 1
  else
    verify_rollback_systemd_state "$candidate" || return 1
  fi

  # A gated rollback is a forward recovery to its authenticated E target.
  # Never restore P and discard this journal while the public gate remains
  # closed. Establish the gate only when this operation has no typed binding;
  # retries reuse and validate the immutable existing receipt.
  if [[ "$phase" == "prepared" ]]; then
    local gate_receipt_sha
    gate_receipt_sha="$(transaction_json | json_field public_gate_receipt_sha256)"
    if [[ -z "$gate_receipt_sha" ]]; then
      close_public_gate_for_rollback "$candidate" "$source_sha" "$artifact_sha" \
        || return 1
      /usr/bin/python3 -I "$TRANSACTION_TOOL" bind-public-gate-close \
        --state "$TRANSACTION_STATE" --gate-receipt "$PUBLIC_GATE_RECEIPT" \
        >/dev/null 2>/dev/null || return 1
    fi
    verify_public_gate_closed "$candidate" || return 1
  fi
  if [[ "$phase" != "host-smoke-passed" && "$phase" != "nginx-applied" ]]; then
    verify_public_gate_closed "$candidate" || return 1
  fi

  phase="$(transaction_json | json_field phase)"
  if [[ "$phase" == "prepared" ]]; then
    transition="$(transaction_json | json_field transition)"
    case "$transition" in
      exchange)
        /usr/bin/python3 -I "$TRANSACTION_TOOL" exchange \
          --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
        ;;
      none)
        ;;
      *)
        return 1
        ;;
    esac
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected prepared --phase venv-transitioned \
      >/dev/null 2>/dev/null || return 1
    phase="venv-transitioned"
  fi
  if [[ "$phase" == "venv-transitioned" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
      --state "$TRANSACTION_STATE" --name current --target "$candidate" \
      >/dev/null 2>/dev/null || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected venv-transitioned --phase current-switched \
      >/dev/null 2>/dev/null || return 1
    phase="current-switched"
  fi
  if [[ "$phase" == "current-switched" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
      --state "$TRANSACTION_STATE" --name previous --target "$CURRENT_TARGET" \
      >/dev/null 2>/dev/null || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected current-switched --phase pointers-switched \
      >/dev/null 2>/dev/null || return 1
    phase="pointers-switched"
  fi
  if [[ "$phase" == "pointers-switched" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected pointers-switched \
      --phase rollback-runtime-pending >/dev/null 2>/dev/null || return 1
    phase="rollback-runtime-pending"
  fi
  if [[ "$phase" == "rollback-runtime-pending" ]]; then
    select_rollback_runtime "$candidate" || return 1
    "$RUNTIME_RESTORE_TOOL" \
      --app-dir "$APP_DIR" --release "$candidate" \
      --live-qa-runtime-installer "$ROLLBACK_RUNTIME_INSTALLER" \
      "${ROLLBACK_RECONCILE_ARGS[@]}" --prepare-only \
      --systemd-state "$SYSTEMD_STATE_RECEIPT" \
      --transaction "$TRANSACTION_STATE" --systemctl "$SYSTEMCTL_BIN" \
      >/dev/null 2>/dev/null || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" purge-legacy-profile-access-cache \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected rollback-runtime-pending \
      --phase rollback-cache-purged >/dev/null 2>/dev/null || return 1
    phase="rollback-cache-purged"
  fi
  if [[ "$phase" == "rollback-cache-purged" ]]; then
    select_rollback_runtime "$candidate" || return 1
    "$RUNTIME_RESTORE_TOOL" \
      --app-dir "$APP_DIR" --release "$candidate" \
      --live-qa-runtime-installer "$ROLLBACK_RUNTIME_INSTALLER" \
      "${ROLLBACK_RECONCILE_ARGS[@]}" --restart-only \
      --systemd-state "$SYSTEMD_STATE_RECEIPT" \
      --transaction "$TRANSACTION_STATE" --systemctl "$SYSTEMCTL_BIN" \
      >/dev/null 2>/dev/null || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" --expected rollback-cache-purged \
      --phase services-restarted >/dev/null 2>/dev/null || return 1
    "$RUNTIME_RESTORE_TOOL" \
      --app-dir "$APP_DIR" --release "$candidate" \
      --live-qa-runtime-installer "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
      --smoke-only >/dev/null 2>/dev/null || return 1
    verify_rollback_systemd_state "$candidate" || return 1
    phase="services-restarted"
  fi
  case "$phase" in
    services-restarted|host-smoke-passed|nginx-applied)
      finish_gated_rollback
      ;;
    *)
      return 1
      ;;
  esac
}

recover_rollback_to_original() {
  local original_current pending_phase
  original_current="$(transaction_json | json_field current_before)"
  if [[ -z "$original_current" ]]; then
    original_current="$(transaction_json | json_field previous_before)"
  fi
  pending_phase="$(transaction_json | json_field phase)"
  if [[ "$pending_phase" != "filesystem-restored-runtime-pending" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
      --retain --runtime-pending \
      --state "$TRANSACTION_STATE"
  fi
  restore_release_runtime "$original_current" 1
  restore_rollback_systemd_state 1 "$original_current"
  /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
    --state "$TRANSACTION_STATE" \
    --expected filesystem-restored-runtime-pending \
    --phase recovery-restored
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
    --retain-receipt \
    --state "$TRANSACTION_STATE"
  if [[ -e "$SYSTEMD_STATE_RECEIPT" || -L "$SYSTEMD_STATE_RECEIPT" ]]; then
    clear_rollback_systemd_state "$original_current"
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
    --state "$TRANSACTION_STATE"
}

recover_rollback_before_runtime() {
  if [[ -n "$(transaction_json | json_field public_gate_target_release)" ]]; then
    resume_gated_rollback_before_runtime
    return $?
  fi
  # A rollback receipt is captured before the venv/pointer transition.  If an
  # interruption happens before rollback-runtime-pending, restore the
  # filesystem with the transaction retained, clear the correlated systemd
  # receipt while that operation identity still exists, then remove the
  # transaction receipt.  Deleting either receipt first would leave a stale
  # systemd snapshot that cannot be safely correlated on the next attempt.
  local original_current
  original_current="$(transaction_json | json_field current_before)"
  [[ -n "$original_current" ]] || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
    --retain --state "$TRANSACTION_STATE"
  if [[ -e "$SYSTEMD_STATE_RECEIPT" || -L "$SYSTEMD_STATE_RECEIPT" ]]; then
    clear_rollback_systemd_state "$original_current"
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
    --state "$TRANSACTION_STATE"
}

resume_rollback_recovery_restored() {
  # recover_rollback_to_original retains the transaction before clearing the
  # systemd receipt.  If the process dies in that gap, validate and verify the
  # same operation pair before clearing it; do not rerun runtime restoration.
  local original_current
  original_current="$(transaction_json | json_field current_before)"
  [[ -n "$original_current" ]] || return 1
  if [[ -e "$SYSTEMD_STATE_RECEIPT" || -L "$SYSTEMD_STATE_RECEIPT" ]]; then
    verify_rollback_systemd_state "$original_current"
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
      --retain-receipt --state "$TRANSACTION_STATE"
    clear_rollback_systemd_state "$original_current"
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
    --state "$TRANSACTION_STATE"
}

validate_root_directory() {
  local path="$1"
  if [[ ! -d "$path" || -L "$path" ]]; then
    public_status failed layout >&2
    return 1
  fi
  local owner mode
  owner="$(stat -c %u "$path")"
  mode="$(stat -c %a "$path")"
  if [[ "$owner" != "0" || $((8#$mode & 8#022)) -ne 0 ]]; then
    public_status failed layout >&2
    return 1
  fi
}

prepare_recovery_bundle() {
  if [[ -e "$RECOVERY_BUNDLE_DIR" || -L "$RECOVERY_BUNDLE_DIR" ]]; then
    validate_root_directory "$RECOVERY_BUNDLE_DIR" "Stable recovery bundle"
  else
    install -d -o root -g root -m 0755 "$RECOVERY_BUNDLE_DIR"
  fi

  local filename source temporary destination
  for filename in \
    platform_release_lock.sh \
    platform_release_rollback.sh \
    platform_release_transaction.py \
    platform_release_restore_runtime.sh \
    platform_release_systemd_state.py \
    platform_release_recovery_shim.sh; do
    source="$TOOLS_DIR/$filename"
    destination="$RECOVERY_BUNDLE_DIR/$filename"
    if [[ ! -f "$source" || -L "$source" ]]; then
      public_status failed recovery >&2
      return 1
    fi
    temporary="$(mktemp "$RECOVERY_BUNDLE_DIR/.$filename.XXXXXX")"
    install -o root -g root -m 0755 "$source" "$temporary"
    mv -T -- "$temporary" "$destination"
  done
}

install_recovery_shim() {
  local release="$1"
  local release_tools="$release/tools"
  local source="$RECOVERY_BUNDLE_DIR/platform_release_recovery_shim.sh"
  local destination="$release_tools/platform_release_rollback.sh"
  local temporary
  validate_root_directory "$release_tools" "Previous release tools"
  if [[ ! -f "$source" || -L "$source" || ! -x "$source" ]]; then
    public_status failed recovery >&2
    return 1
  fi
  if [[ -f "$destination" && ! -L "$destination" ]] && cmp -s "$source" "$destination"; then
    return 0
  fi
  temporary="$(mktemp "$release_tools/.platform_release_rollback.sh.recovery.XXXXXX")"
  install -o root -g root -m 0755 "$source" "$temporary"
  mv -T -- "$temporary" "$destination"
}

if [[ -e "$TRANSACTION_STATE" || -L "$TRANSACTION_STATE" ]]; then
  if [[ "$RECOVER_PENDING" -eq 0 ]] && [[ "$(transaction_json | json_field operation)" == "install" ]]; then
    PENDING_INSTALL=1
  elif [[ "$RECOVER_PENDING" -eq 0 ]]; then
    public_status failed pending_operation >&2
    exit 3
  fi
  TRANSACTION_STATUS="$(
    /usr/bin/python3 -I "$TRANSACTION_TOOL" status --state "$TRANSACTION_STATE"
  )"
  PENDING_OPERATION="${TRANSACTION_STATUS%% *}"
  PENDING_PHASE="${TRANSACTION_STATUS#* }"
  if [[ "$PENDING_OPERATION" == "rollback" ]]; then
    CURRENT_TARGET="$(transaction_json | json_field current_before)"
    PREVIOUS_TARGET="$(transaction_json | json_field previous_before)"
    if [[ -z "$CURRENT_TARGET" || -z "$PREVIOUS_TARGET" ]]; then
      public_status failed transaction >&2
      exit 1
    fi
  fi
  if [[ "$PENDING_INSTALL" -eq 1 && ( \
    "$PENDING_PHASE" == "baseline-current-restore-pending" || \
    "$PENDING_PHASE" == "baseline-current-restored" ) ]]; then
    trap '' HUP INT TERM
    finish_baseline_current_restore
    trap - HUP INT TERM
    public_status passed recovery
    exit 0
  elif [[ "$PENDING_INSTALL" -eq 1 ]]; then
    :
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && -n "$(transaction_json | json_field public_gate_target_release)" \
    && ( "$PENDING_PHASE" == "prepared" \
      || "$PENDING_PHASE" == "venv-transitioned" \
      || "$PENDING_PHASE" == "current-switched" \
      || "$PENDING_PHASE" == "pointers-switched" \
      || "$PENDING_PHASE" == "rollback-runtime-pending" \
      || "$PENDING_PHASE" == "rollback-cache-purged" \
      || "$PENDING_PHASE" == "services-restarted" \
      || "$PENDING_PHASE" == "host-smoke-passed" \
      || "$PENDING_PHASE" == "nginx-applied" ) ]]; then
    trap '' HUP INT TERM
    resume_gated_rollback_before_runtime || {
      trap - HUP INT TERM
      public_status failed candidate_gate >&2
      exit 1
    }
    trap - HUP INT TERM
    public_status passed recovery
    exit 0
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && -n "$(transaction_json | json_field public_gate_target_release)" \
    && ( "$PENDING_PHASE" == "filesystem-restored-runtime-pending" \
      || "$PENDING_PHASE" == "recovery-restored" ) ]]; then
    # These legacy restore-to-original phases cannot authorize cleanup of a
    # transaction that has a public E target; keep its closed gate and journal.
    public_status failed candidate_gate >&2
    exit 1
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && "$PENDING_PHASE" == "recovery-restored" ]]; then
    trap '' HUP INT TERM
    resume_rollback_recovery_restored
    trap - HUP INT TERM
    public_status passed recovery
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && "$PENDING_PHASE" == "rollback-cache-purged" \
    && -n "$(transaction_json | json_field public_gate_target_release)" ]]; then
    trap '' HUP INT TERM
    PENDING_RELEASE="$(readlink -f "$APP_DIR/current")"
    restore_release_runtime "$PENDING_RELEASE" 1
    restore_rollback_systemd_state 1
    verify_rollback_systemd_state
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" \
      --expected rollback-cache-purged --phase services-restarted
    finish_gated_rollback
    trap - HUP INT TERM
    public_status passed recovery
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && "$PENDING_PHASE" == "rollback-cache-purged" ]]; then
    trap '' HUP INT TERM
    PENDING_RELEASE="$(readlink -f "$APP_DIR/current")"
    restore_release_runtime "$PENDING_RELEASE" 1
    restore_rollback_systemd_state 1
    verify_rollback_systemd_state
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete \
      --retain-receipt --state "$TRANSACTION_STATE"
    # Persist that runtime and service verification completed before removing
    # the systemd receipt.  A crash after clear can then finish from this
    # phase using pointer/venv validation without trying to restore a missing
    # receipt or invoking runtime helpers blindly.
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
      --state "$TRANSACTION_STATE" \
      --expected rollback-cache-purged \
      --phase rollback-runtime-applied
    clear_rollback_systemd_state
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete --state "$TRANSACTION_STATE"
    trap - HUP INT TERM
    public_status passed recovery
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && "$PENDING_PHASE" == "restart-pending" ]]; then
    public_status failed cache_purge >&2
    exit 1
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && ( "$PENDING_PHASE" == "rollback-runtime-pending" \
      || "$PENDING_PHASE" == "filesystem-restored-runtime-pending" ) ]]; then
    trap '' HUP INT TERM
    recover_rollback_to_original
    trap - HUP INT TERM
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && "$PENDING_PHASE" == "rollback-runtime-applied" ]]; then
    trap '' HUP INT TERM
    if [[ -e "$SYSTEMD_STATE_RECEIPT" || -L "$SYSTEMD_STATE_RECEIPT" ]]; then
      verify_rollback_systemd_state
      /usr/bin/python3 -I "$TRANSACTION_TOOL" complete \
        --retain-receipt --state "$TRANSACTION_STATE"
      clear_rollback_systemd_state
    fi
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete --state "$TRANSACTION_STATE"
    trap - HUP INT TERM
    public_status passed recovery
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && -n "$(transaction_json | json_field public_gate_target_release)" ]]; then
    # Do not route a gated transaction with an unsupported or legacy recovery
    # phase through restore-to-original cleanup; its public origin may still be
    # closed and the journal remains the only authority for opening E.
    public_status failed candidate_gate >&2
    exit 1
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && -n "$(transaction_json | json_field public_gate_target_release)" \
    && ( "$PENDING_PHASE" == "services-restarted" \
      || "$PENDING_PHASE" == "host-smoke-passed" \
      || "$PENDING_PHASE" == "nginx-applied" ) ]]; then
    trap '' HUP INT TERM
    finish_gated_rollback
    trap - HUP INT TERM
    public_status passed recovery
  elif [[ "$PENDING_OPERATION" == "rollback" \
    && ( "$PENDING_PHASE" == "services-restarted" \
      || "$PENDING_PHASE" == "smoke-passed" ) ]]; then
    trap '' HUP INT TERM
    recover_rollback_to_original
    trap - HUP INT TERM
  elif [[ "$PENDING_OPERATION" == "rollback" ]]; then
    trap '' HUP INT TERM
    recover_rollback_before_runtime
    trap - HUP INT TERM
    public_status passed recovery
  elif [[ "$PENDING_OPERATION" == "install" ]]; then
    # Install recovery is deliberately pointer/transaction-only.  A release
    # install may have started with no pointers, or with current only; neither
    # topology owns a rollback systemd snapshot.  Never synthesize one and
    # never let a receipt-bearing install invoke retained runtime helpers.
    operation_id="$(transaction_json | json_field operation_id)"
    if [[ -z "$operation_id" ]]; then
      public_status failed transaction >&2
      exit 1
    fi
    if [[ -e "$SYSTEMD_STATE_RECEIPT" || -L "$SYSTEMD_STATE_RECEIPT" ]]; then
      public_status failed systemd_state >&2
      exit 1
    fi
    original_current="$(transaction_json | json_field current_before)"
    original_previous="$(transaction_json | json_field previous_before)"
    trap '' HUP INT TERM
    if [[ -n "$original_current" && -z "$original_previous" ]]; then
      # A deploy-owned current-only receipt must carry a complete service
      # snapshot before it can enter the service-pending recovery protocol.
      # The low-level installer can, however, be interrupted before promotion
      # (including the previous-pointer rename) before deploy has captured any
      # service state.  That narrow pre-pointer window is filesystem-only and
      # may recover without invoking systemd; every later current-only phase
      # remains fail-closed when the snapshot is absent or partial.
      snapshot_mode=""
      if /usr/bin/python3 -I "$TRANSACTION_TOOL" validate-service-snapshot \
        --state "$TRANSACTION_STATE" --require present; then
        snapshot_mode=present
      elif /usr/bin/python3 -I "$TRANSACTION_TOOL" validate-service-snapshot \
        --state "$TRANSACTION_STATE" --require absent; then
        snapshot_mode=absent
      else
        public_status failed transaction >&2
        exit 1
      fi
      if [[ "$snapshot_mode" == "absent" ]]; then
        case "$PENDING_PHASE" in
          prepared|venv-transitioned|snapshot-placed|current-switched|previous-switched|staged)
            /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
              --retain --state "$TRANSACTION_STATE"
            /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
              --state "$TRANSACTION_STATE"
            ;;
          *)
            public_status failed transaction >&2
            exit 1
            ;;
        esac
      else
        case "$PENDING_PHASE" in
          recovery-restored)
            ;;
          filesystem-restored-services-pending)
            ;;
          prepared|venv-transitioned|snapshot-placed|current-switched|previous-switched|pointers-switched|staged|recovery-authorized)
            /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
              --retain --service-pending --state "$TRANSACTION_STATE"
            ;;
          *)
            public_status failed transaction >&2
            exit 1
            ;;
        esac
        if [[ "$(transaction_json | json_field phase)" == "filesystem-restored-services-pending" ]]; then
          /usr/bin/python3 -I "$TRANSACTION_TOOL" restore-services \
            --state "$TRANSACTION_STATE" --systemctl "$SYSTEMCTL_BIN"
          /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
            --state "$TRANSACTION_STATE" \
            --expected filesystem-restored-services-pending \
            --phase recovery-restored
        fi
        /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
          --state "$TRANSACTION_STATE"
      fi
    else
      /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
        --state "$TRANSACTION_STATE"
    fi
    trap - HUP INT TERM
    public_status passed recovery
  else
    public_status failed transaction >&2
    exit 1
  fi
  if [[ "$PENDING_INSTALL" -eq 0 ]]; then
    exit 0
  fi
fi
if [[ "$RECOVER_PENDING" -eq 1 ]]; then
  public_status failed pending_operation >&2
  exit 1
fi

validate_release_pointer() {
  local pointer_name="$1"
  local pointer_path="$APP_DIR/$pointer_name"
  local target=""
  if [[ ! -L "$pointer_path" || "$(stat -c %u "$pointer_path")" != "0" ]]; then
    public_status failed pointer >&2
    return 1
  fi
  target="$(readlink -f "$pointer_path" 2>/dev/null || true)"
  if [[ -z "$target" || ! -d "$target" || -L "$target" \
    || "$(dirname "$target")" != "$RELEASES_DIR" \
    || ! "$(basename "$target")" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$ ]]; then
    public_status failed pointer >&2
    return 1
  fi
  local target_uid target_mode
  target_uid="$(stat -c %u "$target")"
  target_mode="$(stat -c %a "$target")"
  if [[ "$target_uid" != "0" || $((8#$target_mode & 8#022)) -ne 0 ]]; then
    public_status failed layout >&2
    return 1
  fi
  printf '%s\n' "$target"
}

CURRENT_TARGET="$(validate_release_pointer current)"
PREVIOUS_TARGET="$(validate_release_pointer previous)"
if [[ "$CURRENT_TARGET" == "$PREVIOUS_TARGET" ]]; then
  public_status failed policy >&2
  exit 1
fi
PUBLIC_RELEASE_SLUG="$(basename "$CURRENT_TARGET")"
PUBLIC_SOURCE_SHA="unavailable"
source_sha="$({
  /usr/bin/python3 -I - "$CURRENT_TARGET/RELEASE.json" <<'PY'
import json
import re
import sys
from pathlib import Path

try:
    value = json.loads(Path(sys.argv[1]).read_text(encoding="ascii")).get(
        "source_git_commit", ""
    )
except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
    value = ""
if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40,64}", value):
    print(value)
PY
} 2>/dev/null)"
if [[ -n "$source_sha" ]]; then
  PUBLIC_SOURCE_SHA="$source_sha"
fi

VENV_ROLLBACK_DIR="$CURRENT_TARGET/.rollback"
VENV_ROLLBACK_SNAPSHOT_DIR="$VENV_ROLLBACK_DIR/shared-venv-before-install"
VENV_ROLLBACK_PREVIOUS_FILE="$VENV_ROLLBACK_DIR/previous-release"
VENV_ROLLBACK_TRANSITION_FILE="$VENV_ROLLBACK_DIR/venv-transition"
VENV_ROLLBACK_FREEZE_FILE="$VENV_ROLLBACK_DIR/shared-freeze.sha256"
read_safe_record() {
  local path="$1"
  if [[ ! -f "$path" || -L "$path" ]]; then
    public_status failed rollback_metadata >&2
    return 1
  fi
  local owner links mode size lines value
  owner="$(stat -c %u "$path")"
  links="$(stat -c %h "$path")"
  mode="$(stat -c %a "$path")"
  size="$(stat -c %s "$path")"
  lines="$(wc -l <"$path")"
  if [[ "$owner" != "0" || "$links" != "1" || "$mode" != "600" \
    || "$size" -gt 4096 || "$lines" != "1" ]]; then
    public_status failed rollback_metadata >&2
    return 1
  fi
  IFS= read -r value <"$path"
  printf '%s\n' "$value"
}

if [[ -e "$SHARED_VENV_DIR" || -L "$SHARED_VENV_DIR" ]]; then
  validate_root_directory "$SHARED_VENV_DIR" "Shared venv"
  if [[ ! -x "$SHARED_VENV_DIR/bin/python" ]]; then
    public_status failed tooling >&2
    exit 1
  fi
fi

if [[ "$RESTORE_VENV" -eq 1 ]]; then
  validate_root_directory "$SHARED_VENV_DIR" "Shared venv"
  validate_root_directory "$VENV_ROLLBACK_DIR" "Rollback metadata directory"
  EXPECTED_PREVIOUS_TARGET="$(
      read_safe_record "$VENV_ROLLBACK_PREVIOUS_FILE"
  )"
  if [[ "$EXPECTED_PREVIOUS_TARGET" != "$PREVIOUS_TARGET" ]]; then
    public_status failed rollback_metadata >&2
    exit 1
  fi
  VENV_TRANSITION_MODE="snapshot"
  if [[ -e "$VENV_ROLLBACK_TRANSITION_FILE" \
    || -L "$VENV_ROLLBACK_TRANSITION_FILE" ]]; then
    VENV_TRANSITION_MODE="$(
      read_safe_record "$VENV_ROLLBACK_TRANSITION_FILE"
    )"
  fi
  case "$VENV_TRANSITION_MODE" in
    snapshot)
      validate_root_directory "$VENV_ROLLBACK_SNAPSHOT_DIR" "Rollback venv snapshot"
      if [[ ! -x "$VENV_ROLLBACK_SNAPSHOT_DIR/bin/python" ]]; then
        public_status failed rollback_metadata >&2
        exit 1
      fi
      if [[ -e "$VENV_ROLLBACK_FREEZE_FILE" \
        || -L "$VENV_ROLLBACK_FREEZE_FILE" ]]; then
        public_status failed rollback_metadata >&2
        exit 1
      fi
      ;;
    unchanged)
      if [[ -e "$VENV_ROLLBACK_SNAPSHOT_DIR" \
        || -L "$VENV_ROLLBACK_SNAPSHOT_DIR" ]]; then
        public_status failed rollback_metadata >&2
        exit 1
      fi
      EXPECTED_FREEZE_DIGEST="$(
        read_safe_record "$VENV_ROLLBACK_FREEZE_FILE"
      )"
      if [[ ! "$EXPECTED_FREEZE_DIGEST" =~ ^[0-9a-f]{64}$ ]]; then
        public_status failed rollback_metadata >&2
        exit 1
      fi
      CURRENT_FREEZE="$CURRENT_TARGET/requirements-platform.freeze.txt"
      if [[ ! -f "$CURRENT_FREEZE" || -L "$CURRENT_FREEZE" \
        || "$(stat -c %u:%h:%a "$CURRENT_FREEZE")" != "0:1:444" \
        || "$(stat -c %s "$CURRENT_FREEZE")" -gt 1048576 ]]; then
        public_status failed rollback_metadata >&2
        exit 1
      fi
      CURRENT_FREEZE_DIGEST="$(/usr/bin/sha256sum "$CURRENT_FREEZE")"
      CURRENT_FREEZE_DIGEST="${CURRENT_FREEZE_DIGEST%% *}"
      if [[ "$CURRENT_FREEZE_DIGEST" != "$EXPECTED_FREEZE_DIGEST" ]]; then
        public_status failed rollback_metadata >&2
        exit 1
      fi
      LIVE_FREEZE_CHECK="$(mktemp "$SHARED_DIR/.rollback-freeze.XXXXXX")"
      if ! /usr/bin/env -i \
        HOME=/nonexistent \
        LANG=C.UTF-8 \
        LC_ALL=C.UTF-8 \
        PATH=/usr/bin:/bin \
        PIP_CONFIG_FILE=/dev/null \
        PIP_DISABLE_PIP_VERSION_CHECK=1 \
        PIP_NO_INDEX=1 \
        "$SHARED_VENV_DIR/bin/python" -I -m pip freeze --all \
        | /usr/bin/sort >"$LIVE_FREEZE_CHECK"; then
        rm -f -- "$LIVE_FREEZE_CHECK"
        public_status failed rollback_metadata >&2
        exit 1
      fi
      chmod 0600 "$LIVE_FREEZE_CHECK"
      if ! /usr/bin/cmp -s "$CURRENT_FREEZE" "$LIVE_FREEZE_CHECK"; then
        rm -f -- "$LIVE_FREEZE_CHECK"
        public_status failed rollback_metadata >&2
        exit 1
      fi
      rm -f -- "$LIVE_FREEZE_CHECK"
      RESTORE_VENV=0
      ;;
    *)
      public_status failed rollback_metadata >&2
      exit 1
      ;;
  esac
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  public_status review rollback
  exit 0
fi

# Production rollback requires restart, readiness and smoke before completion.
# A rollback changes current to the previous release. Install a stable,
# release-independent recovery bundle and a tiny handoff shim before that
# pointer switch, so a second process launched through the old current can
# still recover the new receipt and runtime phases.
ROLLBACK_COMPLETE=0
ROLLBACK_GATED_PATH_STARTED=0
cleanup_failed_rollback() {
  local primary_rc=$?
  local cleanup_rc=0
  trap - EXIT
  if [[ "$ROLLBACK_COMPLETE" -ne 1 \
    && ( -e "$TRANSACTION_STATE" || -L "$TRANSACTION_STATE" ) ]]; then
    if [[ "$ROLLBACK_GATED_PATH_STARTED" -eq 1 ]]; then
      # Once C begins binding the rollback target, retain the transaction and
      # any systemd receipt on every later failure. The edge stays in
      # maintenance (or is stopped by the gate helper); a separate recovery
      # invocation can restore the known pre-operation site without guessing
      # whether the closed config had already been installed.
      cleanup_rc=1
    else
    local pending_status pending_operation pending_phase
    pending_status="$(
      /usr/bin/python3 -I "$TRANSACTION_TOOL" status --state "$TRANSACTION_STATE" \
        2>/dev/null || true
    )"
    pending_operation="${pending_status%% *}"
    pending_phase="${pending_status#* }"
    if [[ "$pending_operation" == "rollback" && ( \
      "$pending_phase" == "rollback-runtime-pending" || \
      "$pending_phase" == "filesystem-restored-runtime-pending" || \
      "$pending_phase" == "restart-pending" || \
      "$pending_phase" == "rollback-cache-purged" || \
      "$pending_phase" == "services-restarted" || \
      "$pending_phase" == "smoke-passed" || \
      "$pending_phase" == "rollback-runtime-applied" ) ]]; then
      if ! recover_rollback_to_original; then
        cleanup_rc=1
      fi
    elif [[ "$pending_operation" == "rollback" ]]; then
      if ! recover_rollback_before_runtime >/dev/null 2>/dev/null; then
        cleanup_rc=1
      fi
    elif ! /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null; then
      cleanup_rc=1
    fi
    fi
  fi
  if ! close_release_locks; then
    cleanup_rc=1
  fi
  if [[ "$cleanup_rc" -ne 0 ]]; then
    public_status failed recovery >&2
  fi
  if [[ "$primary_rc" -ne 0 ]]; then
    exit "$primary_rc"
  fi
  exit "$cleanup_rc"
}
trap cleanup_failed_rollback EXIT

if [[ "$RESTART_AFTER" -ne 1 || "$SKIP_VENV_REQUESTED" -eq 1 ]]; then
  public_status failed policy >&2
  exit 2
fi
ROLLBACK_GATED_PATH_STARTED=1
TRANSACTION_TRANSITION="none"
if [[ "$RESTORE_VENV" -eq 1 ]]; then
  TRANSACTION_TRANSITION="exchange"
fi
if [[ "$PENDING_INSTALL" -eq 1 ]]; then
  INSTALL_CURRENT_BEFORE="$(transaction_json | json_field current_before)"
  INSTALL_CANDIDATE="$(transaction_json | json_field candidate_release)"
  INSTALL_PREVIOUS_BEFORE="$(transaction_json | json_field previous_before)"
  if [[ "$PENDING_PHASE" != "recovery-authorized" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" authorize-recovery \
      --state "$TRANSACTION_STATE" --confirm MIGRATION_NOT_REVERSED \
      >/dev/null 2>/dev/null || {
        public_status failed candidate_gate >&2
        exit 1
      }
  fi
  if [[ "$CURRENT_TARGET" == "$INSTALL_CURRENT_BEFORE" \
    && "$PREVIOUS_TARGET" == "$INSTALL_PREVIOUS_BEFORE" ]]; then
    # The failed install never switched release pointers. Keep the same E
    # release active under the closed gate, restore its C-rendered runtime,
    # prove it, then reopen only through the baseline-current typed action.
    /usr/bin/python3 -I "$TRANSACTION_TOOL" restore-current-from-install \
      --state "$TRANSACTION_STATE" --app-dir "$APP_DIR" \
      --systemd-state "$SYSTEMD_STATE_RECEIPT" --systemctl "$SYSTEMCTL_BIN" \
      >/dev/null 2>/dev/null || { public_status failed candidate_gate >&2; exit 1; }
    finish_baseline_current_restore || { public_status failed candidate_gate >&2; exit 1; }
    ROLLBACK_COMPLETE=1
    close_release_locks
    trap - HUP INT TERM
    trap - EXIT
    public_status passed recovery
    exit 0
  fi
  if [[ "$CURRENT_TARGET" != "$INSTALL_CANDIDATE" \
    || "$PREVIOUS_TARGET" != "$INSTALL_CURRENT_BEFORE" ]]; then
    public_status failed candidate_gate >&2
    exit 1
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" create-rollback-from-install \
    --state "$TRANSACTION_STATE" --app-dir "$APP_DIR" >/dev/null 2>/dev/null || {
      public_status failed candidate_gate >&2
      exit 1
    }
else
  /usr/bin/python3 -I "$TRANSACTION_TOOL" create-rollback-from-opened-install \
    --state "$TRANSACTION_STATE" --app-dir "$APP_DIR" \
    --shared-venv "$SHARED_VENV_DIR" \
    --peer "$VENV_ROLLBACK_SNAPSHOT_DIR" \
    --snapshot "$VENV_ROLLBACK_SNAPSHOT_DIR" \
    --transition "$TRANSACTION_TRANSITION" >/dev/null 2>/dev/null || {
      public_status failed candidate_gate >&2
      exit 1
    }
fi

prepare_recovery_bundle
install_recovery_shim "$PREVIOUS_TARGET"

# Capture the exact owned service/timer state only after the rollback receipt
# exists.  If this process is interrupted before the capture completes, the
# prepared transaction is recoverable without touching systemd; a partial or
# malformed snapshot can never authorize a later start.
capture_rollback_systemd_state

ROLLBACK_TARGET_SOURCE_SHA="$(transaction_json | json_field public_gate_target_source_sha)"
ROLLBACK_TARGET_ARTIFACT_SHA256="$(transaction_json | json_field public_gate_target_artifact_sha256)"
if [[ ! "$ROLLBACK_TARGET_SOURCE_SHA" =~ ^[0-9a-f]{40}$ \
  || ! "$ROLLBACK_TARGET_ARTIFACT_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  public_status failed candidate_gate >&2
  exit 1
fi
close_public_gate_for_rollback "$PREVIOUS_TARGET" \
  "$ROLLBACK_TARGET_SOURCE_SHA" "$ROLLBACK_TARGET_ARTIFACT_SHA256" || {
    public_status failed candidate_gate >&2
    exit 1
  }
/usr/bin/python3 -I "$TRANSACTION_TOOL" bind-public-gate-close \
  --state "$TRANSACTION_STATE" --gate-receipt "$PUBLIC_GATE_RECEIPT" \
  >/dev/null 2>/dev/null || {
    public_status failed candidate_gate >&2
    exit 1
  }
verify_public_gate_closed "$PREVIOUS_TARGET" || {
  public_status failed candidate_gate >&2
  exit 1
}

trap '' HUP INT TERM
if [[ "$RESTORE_VENV" -eq 1 ]]; then
  /usr/bin/python3 -I "$TRANSACTION_TOOL" exchange --state "$TRANSACTION_STATE"
fi
/usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
  --state "$TRANSACTION_STATE" \
  --expected prepared \
  --phase venv-transitioned
trap - HUP INT TERM

trap '' HUP INT TERM
/usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
  --state "$TRANSACTION_STATE" \
  --name current \
  --target "$PREVIOUS_TARGET"
/usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
  --state "$TRANSACTION_STATE" \
  --expected venv-transitioned \
  --phase current-switched
trap - HUP INT TERM

trap '' HUP INT TERM
/usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
  --state "$TRANSACTION_STATE" \
  --name previous \
  --target "$CURRENT_TARGET"
/usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
  --state "$TRANSACTION_STATE" \
  --expected current-switched \
  --phase pointers-switched
trap - HUP INT TERM

trap '' HUP INT TERM
/usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
  --state "$TRANSACTION_STATE" \
  --expected pointers-switched \
  --phase rollback-runtime-pending

select_rollback_runtime "$PREVIOUS_TARGET" || exit 1

"$RUNTIME_RESTORE_TOOL" \
  --app-dir "$APP_DIR" \
  --release "$PREVIOUS_TARGET" \
  --live-qa-runtime-installer "$ROLLBACK_RUNTIME_INSTALLER" \
  "${ROLLBACK_RECONCILE_ARGS[@]}" \
  --prepare-only \
  --systemd-state "$SYSTEMD_STATE_RECEIPT" \
  --transaction "$TRANSACTION_STATE" \
  --systemctl "$SYSTEMCTL_BIN"

/usr/bin/python3 -I "$TRANSACTION_TOOL" purge-legacy-profile-access-cache \
  --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || {
    public_status failed cache_purge >&2
    exit 1
  }
/usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
  --state "$TRANSACTION_STATE" \
  --expected rollback-runtime-pending \
  --phase rollback-cache-purged
if [[ "$RESTART_AFTER" -eq 1 ]]; then
  "$RUNTIME_RESTORE_TOOL" \
    --app-dir "$APP_DIR" \
    --release "$PREVIOUS_TARGET" \
    --live-qa-runtime-installer "$ROLLBACK_RUNTIME_INSTALLER" \
    "${ROLLBACK_RECONCILE_ARGS[@]}" \
    --restart-only \
    --systemd-state "$SYSTEMD_STATE_RECEIPT" \
    --transaction "$TRANSACTION_STATE" \
    --systemctl "$SYSTEMCTL_BIN"
  /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
    --state "$TRANSACTION_STATE" \
    --expected rollback-cache-purged \
    --phase services-restarted
  "$RUNTIME_RESTORE_TOOL" \
    --app-dir "$APP_DIR" \
    --release "$PREVIOUS_TARGET" \
    --live-qa-runtime-installer "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
    --smoke-only
  verify_rollback_systemd_state
  finish_gated_rollback || {
    public_status failed candidate_gate >&2
    exit 1
  }
else
  public_status failed policy >&2
  exit 2
fi
  ROLLBACK_COMPLETE=1
close_release_locks
trap - HUP INT TERM
trap - EXIT

public_status passed rollback
