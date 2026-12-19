#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

# End-to-end release state machine. The low-level installer only stages the
# filesystem candidate; this wrapper owns quiesce/migration/runtime/smoke.

APP_DIR="${PLATFORM_APP_DIR:-/opt/oldsparky/platform}"
ARTIFACT=""
BOOTSTRAP_RELEASE=""
RESUME=0
ABORT_RETAINED=0
ABORT_GATE_GUARD_REFUSED=0
CLOSE_GATE_RECOVERY_HOLD=0
PUBLIC_GATE_CLOSE_NO_MUTATION=0
PUBLIC_GATE_CLOSE_UNCHANGED_RECEIPT=""
QUIESCE_CREATED_THIS_RUN=0
CONFIRM_MIGRATION_NOT_REVERSED=0
PUBLIC_RELEASE_SLUG="unavailable"
PUBLIC_SOURCE_SHA="unavailable"
EXPECTED_CSP_MODE="enforce"
EDGE_ORIGIN="https://127.0.0.1"
EDGE_HOST="old-sparky.com"
PUBLIC_EDGE_ORIGIN="https://old-sparky.com"
CANDIDATE_SOURCE_SHA="${PLATFORM_CANDIDATE_SOURCE_SHA:-}"
CANDIDATE_ARTIFACT_SHA256="${PLATFORM_CANDIDATE_ARTIFACT_SHA256:-}"
CANDIDATE_CI_RECEIPT_PATH="${PLATFORM_CANDIDATE_CI_RECEIPT_PATH:-}"
CANDIDATE_CI_RECEIPT_SHA256="${PLATFORM_CANDIDATE_CI_RECEIPT_SHA256:-}"
BASELINE_COMPATIBILITY_RECEIPT_PATH="${PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH:-}"
BASELINE_COMPATIBILITY_RECEIPT_SHA256="${PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256:-}"
BASELINE_CI_RECEIPT_PATH="${PLATFORM_BASELINE_CI_RECEIPT_PATH:-}"
BASELINE_CI_RECEIPT_SHA256="${PLATFORM_BASELINE_CI_RECEIPT_SHA256:-}"
SYSTEMCTL_BIN="/usr/bin/systemctl"
SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"
SYSTEMD_CALL_TIMEOUT_SECONDS=30
SYSTEMD_OPERATION_TIMEOUT_SECONDS=120
SYSTEMD_OPERATION_DEADLINE_NS=""
HEALTH_MONITOR_RUN_TIMEOUT_SECONDS=100
HEALTH_MONITOR_PREOPEN_WAIT_SECONDS=205
LIVE_QA_RECONCILE_TIMEOUT_SECONDS=600
LIVE_QA_POST_RECONCILE_RESERVE_SECONDS=600
LIVE_QA_TIMEOUT_KILL_GRACE_SECONDS=5
ORIGINAL_ARGS=("$@")

public_status() {
  local status="$1"
  local class="$2"
  printf 'RELEASE_DEPLOY schema=1 status=%s class=%s release_slug=%s source_sha=%s\n' \
    "$status" "$class" "$PUBLIC_RELEASE_SLUG" "$PUBLIC_SOURCE_SHA"
  if [[ -n "${TIMING_STATE:-}" && -n "${TIMING_RUN_ID:-}" \
    && "${TIMING_EXPORTED:-0}" != 1 && -f "$TIMING_STATE" && ! -L "$TIMING_STATE" ]]; then
    if [[ "$status" == passed || "${EXIT_RECOVERY_RUNNING:-0}" == 1 ]]; then
      TIMING_EXPORTED=1
      /usr/bin/python3 -I -B "$TIMING_TOOL" export \
        --state "$TIMING_STATE" --run-id "$TIMING_RUN_ID" \
        --run-attempt "$TIMING_RUN_ATTEMPT" --source-sha "$TIMING_SOURCE_SHA" \
        --release-slug "$TIMING_RELEASE_SLUG" --outcome "$status" >&1 || true
    fi
  fi
}

report_candidate_gate_failure() {
  local stage="$1"
  local phase="${2:-}"
  case "$stage" in
    archive_checksum|acceptance_binding)
      printf 'RELEASE_DEPLOY_DIAG schema=1 status=failed stage=%s\n' "$stage" >&2
      ;;
    quiet_preflight)
      case "$phase" in
        release_layout|canonical_env|shared_runtime|rendered_env_verify|dotenv_contract|edge_policy|config_contract|db_warmup|alembic_revision|verified_backup)
          ;;
        *)
          phase="unknown"
          ;;
      esac
      printf 'RELEASE_DEPLOY_DIAG schema=1 status=failed stage=quiet_preflight phase=%s\n' "$phase" >&2
      ;;
    public_gate_close)
      case "$phase" in
        tool_missing_or_unsafe|transaction_parse|gate_receipt_parse|close|bind|verify)
          ;;
        *)
          phase="unknown"
          ;;
      esac
      printf 'RELEASE_DEPLOY_DIAG schema=1 status=failed stage=public_gate_close phase=%s\n' "$phase" >&2
      ;;
    health_monitor)
      case "$phase" in
        admission_state|preopen_baseline|preopen_start|preopen_proof)
          ;;
        *)
          phase="unknown"
          ;;
      esac
      printf 'RELEASE_DEPLOY_DIAG schema=1 status=failed stage=health_monitor phase=%s\n' "$phase" >&2
      ;;
    *)
      printf 'RELEASE_DEPLOY_DIAG schema=1 status=failed stage=unknown\n' >&2
      ;;
  esac
}

forward_public_gate_stage_diagnostic() {
  local output="$1" line phase bytes encoded
  # The diagnostic helper is trusted code, but only its closed phase enum and
  # bounded root-private detail record may reach the candidate sink. Never
  # forward its raw exception text or command output.
  [[ "${#output}" -le 8192 ]] || return 0
  while IFS= read -r line; do
    if [[ "$line" =~ ^RELEASE_GATE_DIAG\ schema=1\ status=failed\ phase=([a-z_]+)$ ]]; then
      phase="${BASH_REMATCH[1]}"
      case "$phase" in
        stage_candidate_precondition|stage_candidate_binding|stage_candidate_acceptance|stage_candidate_config|stage_nginx_config_test|stage_nginx_effective_dump|stage_nginx_reload|stage_nginx_worker_drain|stage_closed_origin_probe|stage_private_origin_probe|stage_receipt_write)
          printf 'RELEASE_GATE_DIAG schema=1 status=failed phase=%s\n' "$phase" >&2
          ;;
      esac
    elif [[ "$line" =~ ^RELEASE_GATE_PRIVATE_DETAIL\ schema=1\ kind=(validator_error|command_stderr)\ bytes=([0-9]{1,4})\ truncated=(true|false)\ base64=([A-Za-z0-9+/=]*)$ ]]; then
      bytes="${BASH_REMATCH[2]}"
      encoded="${BASH_REMATCH[4]}"
      if (( bytes <= 2048 )) && (( ${#encoded} <= 2732 )); then
        printf '%s\n' "$line" >&2
      fi
    fi
  done <<< "$output"
}

public_gate_receipt_snapshot() {
  /usr/bin/python3 -I - "$1" <<'PY'
import hashlib
import json
import os
import stat
import sys

path = sys.argv[1]
def _closed_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result

try:
    before = os.lstat(path)
except FileNotFoundError:
    print("absent")
    raise SystemExit(0)
except OSError:
    print("unknown")
    raise SystemExit(0)
if (not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
        or before.st_uid != 0 or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1):
    print("unknown")
    raise SystemExit(0)
flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
try:
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        current = os.fstat(stream.fileno())
        raw = stream.read(1024 * 1024 + 1)
except OSError:
    print("unknown")
    raise SystemExit(0)
if (len(raw) > 1024 * 1024 or (current.st_dev, current.st_ino, current.st_uid,
        current.st_mode, current.st_nlink) != (before.st_dev, before.st_ino, before.st_uid,
        before.st_mode, before.st_nlink)):
    print("unknown")
    raise SystemExit(0)
try:
    value = json.loads(raw, object_pairs_hook=lambda pairs: _closed_pairs(pairs))
except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
    print("unknown")
    raise SystemExit(0)
state = value.get("state") if isinstance(value, dict) else None
if not isinstance(state, str):
    print("unknown")
else:
    print(f"{state}:{hashlib.sha256(raw).hexdigest()}")
PY
}

retain_after_public_gate_failure() {
  local before="$1" after="$2"
  if [[ "$before" != "$after" ]]; then
    CLOSE_GATE_RECOVERY_HOLD=1
    return 0
  fi
  case "$before" in
    absent) ;;
    opened:*)
      if [[ "$QUIESCE_CREATED_THIS_RUN" -eq 1 && "$WRITERS_QUIESCED" -eq 0 ]]; then
        PUBLIC_GATE_CLOSE_NO_MUTATION=1
        PUBLIC_GATE_CLOSE_UNCHANGED_RECEIPT="$before"
      fi
      ;;
    *) CLOSE_GATE_RECOVERY_HOLD=1 ;;
  esac
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-dir)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      APP_DIR="$2"
      shift 2
      ;;
    --artifact)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      ARTIFACT="$2"
      shift 2
      ;;
    --bootstrap-release)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      BOOTSTRAP_RELEASE="$2"
      shift 2
      ;;
    --resume)
      RESUME=1
      shift
      ;;
    --abort-retained)
      ABORT_RETAINED=1
      shift
      ;;
    --confirm-migration-not-reversed)
      CONFIRM_MIGRATION_NOT_REVERSED=1
      shift
      ;;
    --expected-csp-mode)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      EXPECTED_CSP_MODE="$2"
      shift 2
      ;;
    --edge-origin)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      EDGE_ORIGIN="$2"
      shift 2
      ;;
    --edge-host)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      EDGE_HOST="$2"
      shift 2
      ;;
    --help|-h)
      cat <<'EOF'
Usage: platform_release_deploy.sh --artifact <artifact.tar.gz> \
         --bootstrap-release <authenticated-extracted-release> [--app-dir <path>]
       platform_release_deploy.sh --resume [--app-dir <path>]
       platform_release_deploy.sh --abort-retained \
         --confirm-migration-not-reversed [--app-dir <path>]

Runs the durable production release state machine:
  preflight -> quiesce writers -> stage -> migration decision -> pointer
  activation -> restart/readiness -> Nginx apply -> origin/public smoke
  -> transaction commit.

API/worker writers are stopped before the shared Python runtime can transition
and remain stopped through migration. The web writer and Cloudflare/Nginx timer
are also stopped across that boundary. The receipt records their pre-migration
state; recovery restarts only units that were active before quiesce and retains
the receipt on a state, identity, restart or readiness mismatch. The
authoritative release-independent lock at
/run/lock/oldsparky-platform-release.lock is acquired before preflight and
held through staging, migration, activation and abort/recovery. The
pre-quiesce transaction phase is durably written before the first stop or
staging side effect, so SIGKILL leaves enough state for the guarded abort command. The
transaction is intentionally retained after migration uncertainty; Alembic is
never downgraded automatically.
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
if [[ "$APP_DIR" != /* || "$APP_DIR" == "/" ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$RESUME" -eq 1 && -n "$ARTIFACT" ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$ABORT_RETAINED" -eq 1 && ( "$RESUME" -eq 1 || -n "$ARTIFACT" ) ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$ABORT_RETAINED" -eq 0 && "$RESUME" -eq 0 && -z "$ARTIFACT" ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$RESUME" -eq 0 && "$ABORT_RETAINED" -eq 0 && -z "$BOOTSTRAP_RELEASE" ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ ( "$RESUME" -eq 1 || "$ABORT_RETAINED" -eq 1 ) && -n "$BOOTSTRAP_RELEASE" ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$ABORT_RETAINED" -eq 1 && "$CONFIRM_MIGRATION_NOT_REVERSED" -eq 0 ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$ABORT_RETAINED" -eq 0 && "$CONFIRM_MIGRATION_NOT_REVERSED" -eq 1 ]]; then
  public_status failed argument >&2
  exit 1
fi
if [[ "$EXPECTED_CSP_MODE" != "enforce" ]]; then
  public_status failed policy >&2
  exit 1
fi

TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
INSTALL_TOOL="$TOOLS_DIR/platform_release_install.sh"
TRANSACTION_TOOL="$TOOLS_DIR/platform_release_transaction.py"
TIMING_TOOL="$TOOLS_DIR/platform_release_timing.py"
SYSTEMD_STATE_TOOL="$TOOLS_DIR/platform_release_systemd_state.py"
RUNTIME_RESTORE_TOOL="$TOOLS_DIR/platform_release_restore_runtime.sh"
PUBLIC_GATE_TOOL="$TOOLS_DIR/platform_nginx_public_gate.py"
LOCK_HELPER="$TOOLS_DIR/platform_release_lock.sh"
if [[ ! -f "$LOCK_HELPER" || -L "$LOCK_HELPER" ]]; then
  public_status failed lock >&2
  exit 3
fi
# This is the first release side effect.  The lock is independent of the
# release tree so a direct first bootstrap and an already-installed release
# use the exact same lock identity.  A supervised body re-validates its live
# /usr/bin/flock parent; no numeric descriptor is inherited.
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
RELEASE_LOCK_ACQUIRED=1
APP_DIR="$(readlink -f "$APP_DIR" 2>/dev/null || true)"
SHARED_DIR="$APP_DIR/shared"
TRANSACTION_STATE="$SHARED_DIR/.release-operation.json"
QUIESCE_STATE="$TRANSACTION_STATE"
SHARED_VENV="$SHARED_DIR/venv"
WRITERS_QUIESCED=0
SERVICE_STATE_CAPTURED=0
SERVICE_ENABLEMENT_CAPTURED=0
DEADLOCK_API_STATE=""
DEADLOCK_WORKER_STATE=""
DEADLOCK_WEB_STATE=""
CLOUDFLARE_TIMER_STATE=""
CLOUDFLARE_TIMER_ENABLED=""
DEADLOCK_API_ENABLED=""
DEADLOCK_WORKER_ENABLED=""
DEADLOCK_WEB_ENABLED=""
CANDIDATE_HINT=""
EXIT_RECOVERY_RUNNING=0
INITIAL_INSTALL=0
CURRENT_ONLY_INSTALL=0

if [[ ! -d "$APP_DIR" || -L "$APP_DIR" || ! -d "$SHARED_DIR" || -L "$SHARED_DIR" ]]; then
  public_status failed layout >&2
  exit 1
fi

read_pointer_target() {
  local pointer="$1"
  if [[ -L "$pointer" ]]; then
    readlink -f "$pointer" 2>/dev/null || return 1
  elif [[ -e "$pointer" ]]; then
    return 1
  else
    printf '%s\n' ""
  fi
}

INITIAL_CURRENT_TARGET="$(read_pointer_target "$APP_DIR/current")" || {
  public_status failed layout >&2
  exit 1
}
INITIAL_PREVIOUS_TARGET="$(read_pointer_target "$APP_DIR/previous")" || {
  public_status failed layout >&2
  exit 1
}
if [[ -z "$INITIAL_CURRENT_TARGET" && -n "$INITIAL_PREVIOUS_TARGET" ]]; then
  public_status failed layout >&2
  exit 1
elif [[ -z "$INITIAL_CURRENT_TARGET" && -z "$INITIAL_PREVIOUS_TARGET" ]]; then
  INITIAL_INSTALL=1
elif [[ -n "$INITIAL_CURRENT_TARGET" && -z "$INITIAL_PREVIOUS_TARGET" ]]; then
  CURRENT_ONLY_INSTALL=1
fi

transaction_exists() {
  [[ -f "$TRANSACTION_STATE" && ! -L "$TRANSACTION_STATE" ]] \
    && ! quiesce_receipt_exists
}

transaction_path_present() {
  [[ -e "$TRANSACTION_STATE" || -L "$TRANSACTION_STATE" ]]
}

quiesce_receipt_exists() {
  [[ -f "$QUIESCE_STATE" && ! -L "$QUIESCE_STATE" ]] || return 1
  local quiesce_phase
  quiesce_phase="$(
    /usr/bin/python3 -I "$TRANSACTION_TOOL" status \
      --state "$QUIESCE_STATE" --json 2>/dev/null | json_field phase
  )" || return 1
  [[ "$quiesce_phase" == "quiesce-pending" ]]
}

json_field() {
  local field="$1"
  /usr/bin/python3 -I -c \
    'import json,sys; value=json.load(sys.stdin)[sys.argv[1]]; print("" if value is None else value)' \
    "$field" 2>/dev/null
}

liveqa_preflight_diagnostic_stage() {
  local marker="$1" expected_slug="$2" expected_source_sha="$3" stage
  [[ "$expected_slug" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$ ]] || return 1
  [[ "$expected_source_sha" =~ ^[0-9a-f]{40}$ ]] || return 1
  if [[ "$marker" =~ ^LIVE_QA_RUNTIME_PREFLIGHT\ schema=1\ status=failed\ stage=(runtime_preflight_[a-z_]+)\ release_slug=([A-Za-z0-9][A-Za-z0-9._-]{0,179})\ source_sha=([0-9a-f]{40})$ ]] \
    && [[ "${BASH_REMATCH[2]}" == "$expected_slug" ]] \
    && [[ "${BASH_REMATCH[3]}" == "$expected_source_sha" ]]; then
    stage="${BASH_REMATCH[1]}"
    case "$stage" in
      runtime_preflight_lock|runtime_preflight_bootstrap_identity|runtime_preflight_candidate_metadata|runtime_preflight_artifact|runtime_preflight_runtime_inventory|runtime_preflight_runtime_manifest|runtime_preflight_runtime_filemap|runtime_preflight_runtime_members|runtime_preflight_active_runtime_inventory|runtime_preflight_active_runtime_manifest|runtime_preflight_active_runtime_filemap|runtime_preflight_active_runtime_members|runtime_preflight_active_manifest|runtime_preflight_active_payload|runtime_preflight_provider_binding|runtime_preflight_provider_protection|runtime_preflight_provider_tree|runtime_preflight_tool_inventory|runtime_preflight_source_trees|runtime_preflight_source_apparmor|runtime_preflight_capacity|runtime_preflight_artifact_reserve)
        printf '%s' "$stage"
        return 0
        ;;
    esac
  fi
  return 1
}

transaction_json() {
  /usr/bin/python3 -I "$TRANSACTION_TOOL" status \
    --state "$TRANSACTION_STATE" --json 2>/dev/null
}

public_gate_receipt_state_for_transaction() {
  local transaction_record
  transaction_record="$(transaction_json)" || return 1
  printf '%s\n' "$transaction_record" | /usr/bin/python3 -I -c '
import hashlib
import json
import os
import re
import stat
import sys

gate_path, stage_path, proof_path, reclose_path = sys.argv[1:]
max_bytes = 1024 * 1024

def unique_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError
        value[key] = item
    return value

def require(condition):
    if not condition:
        raise ValueError

def identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
        info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )

def read_private(path):
    before = os.lstat(path)
    require(stat.S_ISREG(before.st_mode))
    require(before.st_uid == 0 and before.st_gid == 0)
    require(stat.S_IMODE(before.st_mode) == 0o600 and before.st_nlink == 1)
    require(0 <= before.st_size <= max_bytes)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        require(identity(opened) == identity(before))
        chunks = []
        size = 0
        while True:
            chunk = os.read(descriptor, min(65536, max_bytes + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            require(size <= max_bytes)
            chunks.append(chunk)
        after = os.fstat(descriptor)
        current = os.stat(path, follow_symlinks=False)
        require(identity(after) == identity(opened) == identity(current))
        raw = b"".join(chunks)
        require(len(raw) == opened.st_size)
        return raw
    finally:
        os.close(descriptor)

def parse_json(raw):
    value = json.loads(raw.decode("ascii"), object_pairs_hook=unique_pairs)
    require(isinstance(value, dict))
    return value

def is_hex(value, length):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None

def require_file_identity(value):
    require(isinstance(value, dict) and set(value) == {"sha256", "mode", "owner"})
    require(is_hex(value.get("sha256"), 64))
    require(type(value.get("mode")) is int and 0 <= value["mode"] <= 0o7777)
    require(type(value.get("owner")) is int and value["owner"] == 0)

def read_link_target(path):
    before = os.lstat(path)
    require(stat.S_ISLNK(before.st_mode) and before.st_uid == 0 and before.st_gid == 0)
    target = os.readlink(path)
    after = os.lstat(path)
    require(identity(before) == identity(after))
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(path), target)
    return os.path.realpath(target)

try:
    transaction = json.load(sys.stdin, object_pairs_hook=unique_pairs)
    require(isinstance(transaction, dict))
    require(transaction.get("operation") == "install")
    require(transaction.get("current_before") is None or isinstance(transaction.get("current_before"), str))
    require(transaction.get("previous_before") is None or isinstance(transaction.get("previous_before"), str))
    try:
        os.lstat(reclose_path)
    except FileNotFoundError:
        pass
    else:
        raise ValueError

    gate_raw = read_private(gate_path)
    gate = parse_json(gate_raw)
    state = gate.get("state")
    gate_required = {
        "schema_version", "state", "operation", "operation_id", "app_dir",
        "current_before", "previous_before", "candidate_release", "candidate_source_sha",
        "candidate_artifact_sha256", "candidate_ci_receipt_sha256", "baseline_ci_receipt_sha256",
        "baseline_compatibility_receipt_sha256", "prior_open_receipt_sha256",
        "quiesce_state_sha256", "vhost_path", "vhost_before", "gate_snippet_before",
        "maintenance_sha256", "nginx_master_pid", "old_workers", "drain_timeout_seconds",
        "created_unix_ns",
    }
    gate_state_fields = {
        "closed": {
            "closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
            "gate_snippet_current_identity", "nginx_generation_stop_proof",
        },
        "opened": {
            "closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
            "gate_snippet_current_identity", "nginx_generation_stop_proof", "opened_unix_ns",
            "candidate_vhost_identity", "gate_snippet_open_identity", "candidate_host_proof_sha256",
            "closing_intent_sha256",
        },
    }
    require(state in gate_state_fields and set(gate) == gate_required | gate_state_fields[state])
    require(type(gate.get("schema_version")) is int and gate["schema_version"] == 2)
    require(gate.get("operation") == "install")
    require(is_hex(gate.get("operation_id"), 32))
    require(is_hex(gate.get("candidate_source_sha"), 40))
    for field in (
        "candidate_artifact_sha256", "candidate_ci_receipt_sha256",
        "baseline_ci_receipt_sha256", "baseline_compatibility_receipt_sha256",
        "quiesce_state_sha256", "maintenance_sha256",
    ):
        require(is_hex(gate.get(field), 64))
    require(gate.get("prior_open_receipt_sha256") is None or is_hex(gate.get("prior_open_receipt_sha256"), 64))
    require(isinstance(gate.get("candidate_release"), str) and isinstance(gate.get("app_dir"), str))
    require(type(gate.get("created_unix_ns")) is int and gate["created_unix_ns"] > 0)
    require(type(gate.get("nginx_master_pid")) is int and gate["nginx_master_pid"] > 1)
    require(type(gate.get("drain_timeout_seconds")) is int and 1 <= gate["drain_timeout_seconds"] <= 600)
    require(isinstance(gate.get("old_workers"), list))
    vhost_before = gate.get("vhost_before")
    require(isinstance(vhost_before, dict) and set(vhost_before) == {"sha256", "device", "inode", "mode", "owner"})
    require(is_hex(vhost_before.get("sha256"), 64))
    for field in ("device", "inode", "mode", "owner"):
        require(type(vhost_before.get(field)) is int and vhost_before[field] >= 0)
    require(vhost_before["owner"] == 0 and vhost_before["mode"] <= 0o7777)
    require(gate.get("gate_snippet_before") is None or isinstance(gate.get("gate_snippet_before"), dict))
    require_file_identity(gate.get("maintenance_vhost_identity"))
    require_file_identity(gate.get("gate_snippet_current_identity"))
    require(type(gate.get("closed_unix_ns")) is int and gate["closed_unix_ns"] > gate["created_unix_ns"])
    generation = gate.get("nginx_generation_stop_proof")
    generation_fields = {
        "unit", "unit_sha256", "old_master_pid", "stopped_control_group",
        "generation_absent", "listeners_absent", "new_master_pid", "verified_unix_ns",
    }
    require(isinstance(generation, dict) and set(generation) == generation_fields)
    require(generation.get("unit") == "nginx.service" and is_hex(generation.get("unit_sha256"), 64))
    require(type(generation.get("old_master_pid")) is int and generation["old_master_pid"] > 1)
    require(type(generation.get("new_master_pid")) is int and generation["new_master_pid"] > 1)
    require(generation["new_master_pid"] != generation["old_master_pid"])
    require(isinstance(generation.get("stopped_control_group"), str) and bool(generation["stopped_control_group"]))
    require(generation.get("generation_absent") is True)
    require(generation.get("listeners_absent") == [80, 443, 8443])
    require(type(generation.get("verified_unix_ns")) is int and generation["verified_unix_ns"] > 0)
    require(is_hex(gate.get("closed_receipt_sha256"), 64))
    if state == "opened":
        require(is_hex(gate.get("closing_intent_sha256"), 64))
        require(is_hex(gate.get("candidate_host_proof_sha256"), 64))
        require(type(gate.get("opened_unix_ns")) is int and gate["opened_unix_ns"] > gate["closed_unix_ns"])
        require_file_identity(gate.get("candidate_vhost_identity"))
        require_file_identity(gate.get("gate_snippet_open_identity"))
        require(gate["gate_snippet_open_identity"]["mode"] == 0o644)

    bindings = {
        "operation_id": "public_gate_operation_id",
        "app_dir": "app_dir",
        "candidate_release": "candidate_release",
        "candidate_source_sha": "candidate_source_sha",
        "candidate_artifact_sha256": "candidate_artifact_sha256",
        "candidate_ci_receipt_sha256": "candidate_ci_receipt_sha256",
        "baseline_ci_receipt_sha256": "baseline_ci_receipt_sha256",
        "baseline_compatibility_receipt_sha256": "baseline_compatibility_receipt_sha256",
        "quiesce_state_sha256": "public_gate_quiesce_sha256",
        "current_before": "current_before",
        "previous_before": "previous_before",
    }
    for gate_field, transaction_field in bindings.items():
        require(gate.get(gate_field) == transaction.get(transaction_field))
    closed_digest = transaction.get("public_gate_receipt_sha256")
    require(is_hex(closed_digest, 64))

    proof_digest = transaction.get("candidate_host_receipt_sha256")
    stage_digest = transaction.get("public_gate_stage_receipt_sha256")
    phase = transaction.get("phase")
    post_host_phases = {"host-smoke-passed", "nginx-applied", "smoke-passed", "activation-committed"}
    # The transaction tool records stage and proof digests only after schema
    # and operation binding validation; compare their exact protected bytes.
    if stage_digest is not None:
        require(is_hex(stage_digest, 64))
        stage_raw = read_private(stage_path)
        require(hashlib.sha256(stage_raw).hexdigest() == stage_digest)
    else:
        require(proof_digest is None and phase not in post_host_phases)

    if proof_digest is not None:
        require(is_hex(proof_digest, 64) and stage_digest is not None)
        proof_raw = read_private(proof_path)
        require(hashlib.sha256(proof_raw).hexdigest() == proof_digest)
    else:
        require(phase not in post_host_phases)

    if state == "closed":
        require(hashlib.sha256(gate_raw).hexdigest() == closed_digest)
        print("closed")
    else:
        require(phase in post_host_phases)
        require(gate.get("closed_receipt_sha256") == closed_digest)
        require(is_hex(gate.get("closed_receipt_sha256"), 64))
        require(gate.get("candidate_host_proof_sha256") == proof_digest)
        require(is_hex(gate.get("candidate_host_proof_sha256"), 64))
        app_dir = transaction.get("app_dir")
        candidate = transaction.get("candidate_release")
        require(isinstance(app_dir, str) and isinstance(candidate, str))
        current = os.path.join(app_dir, "current")
        previous = os.path.join(app_dir, "previous")
        require(read_link_target(current) == candidate)
        expected_previous = transaction.get("current_before") or transaction.get("previous_before")
        if expected_previous is None:
            try:
                os.lstat(previous)
            except FileNotFoundError:
                pass
            else:
                raise ValueError
        else:
            require(read_link_target(previous) == expected_previous)
        print("opened")
except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError, KeyError, IndexError):
    raise SystemExit(1)
' "$SHARED_DIR/.release-public-gate.json" \
  "$SHARED_DIR/.release-public-gate-stage.json" \
  "$SHARED_DIR/.candidate-host-gate.json" \
  "$SHARED_DIR/.release-public-gate-reclose.json" 2>/dev/null
}

TIMING_STATE=""
TIMING_RUN_ID=""
TIMING_RUN_ATTEMPT=""
TIMING_SOURCE_SHA=""
TIMING_RELEASE_SLUG=""
TIMING_EXPORTED=0
timing_record() {
  local phase="$1" edge="$2" operation_id=""
  [[ -n "$TIMING_STATE" && -f "$TIMING_STATE" && ! -L "$TIMING_STATE" ]] || return 0
  if transaction_exists; then
    operation_id="$(transaction_json | json_field operation_id || true)"
  fi
  /usr/bin/python3 -I -B "$TIMING_TOOL" record \
    --state "$TIMING_STATE" --run-id "$TIMING_RUN_ID" \
    --run-attempt "$TIMING_RUN_ATTEMPT" --source-sha "$TIMING_SOURCE_SHA" \
    --release-slug "$TIMING_RELEASE_SLUG" --phase "$phase" --edge "$edge" \
    --operation-id "$operation_id" >/dev/null 2>/dev/null || true
}

transaction_phase() {
  transaction_json | json_field phase
}

set_initial_install_from_transaction() {
  local operation current_before
  operation="$(printf '%s' "$TRANSACTION_JSON" | json_field operation)"
  current_before="$(printf '%s' "$TRANSACTION_JSON" | json_field current_before)"
  if [[ "$operation" == "install" && -z "$current_before" ]]; then
    INITIAL_INSTALL=1
    CURRENT_ONLY_INSTALL=0
  fi
}

quiesce_json() {
  /usr/bin/python3 -I "$TRANSACTION_TOOL" status-quiesce \
    --state "$QUIESCE_STATE" --json 2>/dev/null
}

set_phase() {
  local expected="$1"
  local phase="$2"
  /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
    --state "$TRANSACTION_STATE" \
    --expected "$expected" \
    --phase "$phase" >/dev/null 2>/dev/null
}

candidate_env() {
  export PLATFORM_ENV_FILE="$SHARED_DIR/.env.platform"
  export PLATFORM_PYTHON_BIN="$SHARED_VENV/bin/python"
  export PLATFORM_SHARED_DIR="$SHARED_DIR"
  export PLATFORM_APP_DIR="$APP_DIR"
  export PLATFORM_RELEASE_CONTROLLER=1
  local candidate_root="${CANDIDATE:-$CANDIDATE_HINT}"
  export PLATFORM_CANDIDATE_ROOT_DIR="$candidate_root"
  export PLATFORM_ROOT_DIR="$candidate_root"
  export PYTHONPATH="$candidate_root${PYTHONPATH:+:$PYTHONPATH}"
}

run_candidate_controller() {
  candidate_env
  (cd "$CANDIDATE" && "$@") >/dev/null 2>/dev/null
}

run_candidate_controller_preflight() {
  candidate_env
  local output status
  if output="$(cd "$TOOLS_DIR" && "$TOOLS_DIR/platform_run_alembic.sh" \
    --controller-preflight --candidate-dir "$CANDIDATE_HINT" 2>&1)"; then
    [[ "$output" == "RELEASE_ALEMBIC_PREFLIGHT schema=1 status=passed" ]]
    return $?
  else
    status=$?
  fi
  if [[ "$output" =~ ^RELEASE_ALEMBIC_PREFLIGHT\ schema=1\ status=failed\ reason=(arguments|production_context|trusted_tools_layout|trusted_helper_missing|shared_runtime_context|candidate_binding)$ ]]; then
    printf '%s\n' "$output" >&2
  fi
  return "$status"
}

run_candidate_artifact_preflight() {
  local release_slug
  release_slug="$(basename -- "$ARTIFACT" .tar.gz)"
  [[ "$release_slug" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$ \
    && "$CANDIDATE_SOURCE_SHA" =~ ^[0-9a-f]{40}$ \
    && -f "$ARTIFACT.sha256" && ! -L "$ARTIFACT.sha256" ]] || return 1
  /usr/bin/python3 -I -B "$TOOLS_DIR/platform_validate_release_artifact.py" \
    --artifact "$ARTIFACT" \
    --checksum "$ARTIFACT.sha256" \
    --release-slug "$release_slug" \
    --expected-source-commit "$CANDIDATE_SOURCE_SHA" \
    >/dev/null 2>/dev/null
}

systemd_now_ns() {
  local now
  now="$(date +%s%N 2>/dev/null)" || return 1
  [[ "$now" =~ ^[0-9]+$ ]] || return 1
  printf '%s\n' "$now"
}

systemd_operation_begin() {
  local now
  now="$(systemd_now_ns)" || return 1
  SYSTEMD_OPERATION_DEADLINE_NS=$((now + SYSTEMD_OPERATION_TIMEOUT_SECONDS * 1000000000))
}

systemd_operation_reset() {
  SYSTEMD_OPERATION_DEADLINE_NS=""
  systemd_operation_begin
}

systemd_operation_end() {
  SYSTEMD_OPERATION_DEADLINE_NS=""
}

systemd_call_timeout() {
  local call_limit="${1:-$SYSTEMD_CALL_TIMEOUT_SECONDS}"
  local now remaining budget seconds millis
  [[ "$call_limit" =~ ^[0-9]+$ ]] || return 1
  [[ -n "$SYSTEMD_OPERATION_DEADLINE_NS" ]] || {
    printf '%ss\n' "$call_limit"
    return 0
  }
  now="$(systemd_now_ns)" || return 1
  remaining=$((SYSTEMD_OPERATION_DEADLINE_NS - now))
  (( remaining > 0 )) || return 1
  budget=$((call_limit * 1000000000))
  (( remaining < budget )) && budget=$remaining
  seconds=$((budget / 1000000000))
  millis=$(((budget % 1000000000 + 999999) / 1000000))
  if (( millis >= 1000 )); then
    seconds=$((seconds + 1))
    millis=0
  fi
  printf '%d.%03ds\n' "$seconds" "$millis"
}

run_bounded_command() {
  local call_limit="$1"
  shift
  local timeout_value
  timeout_value="$(systemd_call_timeout "$call_limit")" || return 1
  "$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5s \
    "$timeout_value" "$@"
}

run_systemd_bounded() {
  run_bounded_command "$SYSTEMD_CALL_TIMEOUT_SECONDS" "$@"
}

run_initial_systemd_transaction() {
  run_systemd_bounded /usr/bin/python3 -I "$TRANSACTION_TOOL" "$@" \
    >/dev/null 2>/dev/null
}

run_initial_systemd_candidate() {
  candidate_env
  # This program is intentionally evaluated by the child Bash, not the caller.
  # shellcheck disable=SC2016
  run_systemd_bounded /bin/bash -c \
    'cd -- "$1" && shift && exec "$@"' _ "$CANDIDATE" "$@" \
    >/dev/null 2>/dev/null
}

report_systemd_candidate_install_failure() {
  printf 'RELEASE_INSTALL_DIAG schema=1 status=failed class=layout stage=runtime_prepare exit_status=1 release_slug=%s\n' \
    "$PUBLIC_RELEASE_SLUG" >&2
}

run_live_qa_reconcile() {
  local supervisor_deadline_ns now_ns remaining_ns reserve_ns budget_seconds child_status
  local started_ns finished_ns elapsed_ns
  supervisor_deadline_ns="${PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS:-}"
  if [[ ! "$supervisor_deadline_ns" =~ ^[0-9]{1,20}$ ]]; then
    printf 'LIVE_QA_RECONCILE status=failed outcome=deadline_unavailable\n' >&2
    return 1
  fi
  now_ns="$(/usr/bin/python3 -I -B -c 'import time; print(time.monotonic_ns())' 2>/dev/null)" || {
    printf 'LIVE_QA_RECONCILE status=failed outcome=clock_unavailable\n' >&2
    return 1
  }
  [[ "$now_ns" =~ ^[0-9]{1,20}$ ]] || {
    printf 'LIVE_QA_RECONCILE status=failed outcome=clock_unavailable\n' >&2
    return 1
  }
  remaining_ns=$((supervisor_deadline_ns - now_ns))
  reserve_ns=$(((LIVE_QA_POST_RECONCILE_RESERVE_SECONDS + LIVE_QA_TIMEOUT_KILL_GRACE_SECONDS) * 1000000000))
  if (( remaining_ns <= reserve_ns )); then
    printf 'LIVE_QA_RECONCILE status=failed outcome=budget_unavailable\n' >&2
    return 1
  fi
  budget_seconds=$(((remaining_ns - reserve_ns) / 1000000000))
  (( budget_seconds > LIVE_QA_RECONCILE_TIMEOUT_SECONDS )) && budget_seconds="$LIVE_QA_RECONCILE_TIMEOUT_SECONDS"
  if (( budget_seconds < 1 )); then
    printf 'LIVE_QA_RECONCILE status=failed outcome=budget_unavailable\n' >&2
    return 1
  fi
  started_ns="$now_ns"
  if "$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after="${LIVE_QA_TIMEOUT_KILL_GRACE_SECONDS}s" \
    "${budget_seconds}s" "$SHARED_VENV/bin/python" -I "$LIVE_QA_RUNTIME_INSTALLER" \
    reconcile --app-dir "$APP_DIR" >/dev/null; then
    printf 'LIVE_QA_RECONCILE status=passed budget_seconds=%s\n' "$budget_seconds" >&2
    return 0
  else
    child_status=$?
  fi
  finished_ns="$(/usr/bin/python3 -I -B -c 'import time; print(time.monotonic_ns())' 2>/dev/null)" || finished_ns="$started_ns"
  if [[ ! "$finished_ns" =~ ^[0-9]{1,20}$ ]]; then
    finished_ns="$started_ns"
  fi
  elapsed_ns=$((finished_ns - started_ns))
  if (( elapsed_ns >= budget_seconds * 1000000000 )); then
    printf 'LIVE_QA_RECONCILE status=failed outcome=timeout budget_seconds=%s child_exit=%s\n' \
      "$budget_seconds" "$child_status" >&2
  else
    printf 'LIVE_QA_RECONCILE status=failed outcome=child_exit budget_seconds=%s child_exit=%s\n' \
      "$budget_seconds" "$child_status" >&2
  fi
  return "$child_status"
}

wait_for_activation_readiness() {
  local attempt
  for attempt in {1..30}; do
    if run_bounded_command 5 /usr/bin/curl --fail --silent --show-error --max-time 5 \
      http://127.0.0.1:8010/api/v1/health/ready >/dev/null 2>/dev/null \
      && run_bounded_command 5 /usr/bin/curl --fail --silent --show-error --max-time 5 \
      http://127.0.0.1:3000/ >/dev/null 2>/dev/null; then
      return 0
    fi
    if [[ "$attempt" -eq 30 ]]; then
      return 1
    fi
    run_bounded_command 1 /bin/sleep 1 >/dev/null 2>/dev/null || return 1
  done
}

release_preflight() {
  local active_revision_flag=()
  local legacy_api_transport_flag=()
  local diagnostic_fd_flag=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --defer-active-alembic-revision-check)
        active_revision_flag=(--defer-active-alembic-revision-check)
        ;;
      --allow-legacy-api-web-transport)
        legacy_api_transport_flag=(--allow-legacy-api-web-transport)
        ;;
      --diagnostic-fd)
        if [[ $# -lt 2 || "$2" != "3" ]]; then
          public_status failed argument >&2
          return 1
        fi
        diagnostic_fd_flag=(--diagnostic-fd 3)
        shift
        ;;
      *)
        public_status failed argument >&2
        return 1
        ;;
    esac
    shift
  done
  local previous_flag=(--require-previous)
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    previous_flag=(--allow-initial-install)
  elif [[ "$CURRENT_ONLY_INSTALL" -eq 1 ]]; then
    previous_flag=(--allow-no-previous)
  fi
  if transaction_path_present; then
    local transaction_previous transaction_current
    transaction_previous="$(transaction_json | json_field previous_before)"
    transaction_current="$(transaction_json | json_field current_before)"
    if [[ -z "$transaction_previous" ]]; then
      if [[ -z "$transaction_current" ]]; then
        previous_flag=(--allow-initial-install)
      else
        previous_flag=(--allow-no-previous)
      fi
    else
      previous_flag=(--require-previous)
    fi
  fi
  "$TOOLS_DIR/platform_release_preflight.sh" \
    --app-dir "$APP_DIR" \
    "${active_revision_flag[@]}" \
    "${legacy_api_transport_flag[@]}" \
    "${diagnostic_fd_flag[@]}" \
    "${previous_flag[@]}" \
    --require-verified-backup \
    --require-edge-parity \
    --backup-max-age-hours 24
}

print_retained_state() {
  # Durable receipts remain on disk for the guarded recovery commands, but
  # their absolute paths and phase details are private machine state.
  return 0
}

restore_previous_runtime() {
  local release="$1"
  local rollback_reconcile_args=()
  local rollback_installer_release
  if [[ -e "$TRANSACTION_STATE" && ! -L "$TRANSACTION_STATE" ]]; then
    local operation phase current_before previous_before candidate_release target_source_sha
    operation="$(transaction_json | json_field operation)"
    phase="$(transaction_json | json_field phase)"
    current_before="$(transaction_json | json_field current_before)"
    previous_before="$(transaction_json | json_field previous_before)"
    candidate_release="$(transaction_json | json_field candidate_release)"
    target_source_sha="$(json_field source_git_commit < "$release/RELEASE.json")"
    rollback_installer_release="$release"
    if [[ "$operation" == "install" \
      && "$release" == "$current_before" \
      && -n "$candidate_release" \
      && ( "$(readlink -f "$APP_DIR/current" 2>/dev/null || true)" == "$current_before" ) \
      && ( -z "$previous_before" || "$(readlink -f "$APP_DIR/previous" 2>/dev/null || true)" == "$previous_before" ) \
      && "$target_source_sha" == "6343099bb7686671bdef49d0c4ecd10f21ef19d2" \
      && ( "$phase" == "migration-pending" \
        || "$phase" == "migration-failed" \
        || "$phase" == "migration-applied" \
        || "$phase" == "recovery-restored" ) ]]; then
      rollback_installer_release="$candidate_release"
      rollback_reconcile_args=(
        --rollback-reconcile-transaction "$TRANSACTION_STATE"
        --transaction-source-release "$candidate_release"
      )
    elif [[ "$operation" == "install" \
      && "$release" == "$current_before" \
      && -n "$candidate_release" \
      && "$phase" == "recovery-restored" \
      && "$(readlink -f "$APP_DIR/current" 2>/dev/null || true)" == "$current_before" \
      && ( -z "$previous_before" || "$(readlink -f "$APP_DIR/previous" 2>/dev/null || true)" == "$previous_before" ) \
      && -f "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
      && ! -L "$TOOLS_DIR/platform_live_qa_runtime_install.py" ]]; then
      local recovery_check_status
      if /usr/bin/python3 -I -B "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
        recovery-check --app-dir "$APP_DIR" --target-release "$release" \
        --transaction "$TRANSACTION_STATE" \
        --transaction-source-release "$candidate_release" >/dev/null 2>/dev/null; then
        # Immutable C code owns the provider transition. The retained journal
        # binds its source data to the exact candidate before the old payload
        # is reactivated.
        rollback_installer_release="$candidate_release"
        rollback_reconcile_args=(
          --rollback-reconcile-transaction "$TRANSACTION_STATE"
          --transaction-source-release "$candidate_release"
        )
      else
        recovery_check_status=$?
        if [[ "$recovery_check_status" -ne 2 ]]; then
          public_status failed liveqa_runtime >&2
          return 1
        fi
      fi
    fi
  fi
  # Runtime preparation must not implicitly enable/start managed timers. The
  # recorded service snapshot below is the only authority for what may start
  # during abort recovery.
  PLATFORM_ENABLE_SYSTEMD_UNITS=0 "$RUNTIME_RESTORE_TOOL" \
    --app-dir "$APP_DIR" \
    --release "$release" \
    --transaction "$TRANSACTION_STATE" \
    --live-qa-runtime-installer "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
    "${rollback_reconcile_args[@]}" \
    --no-restart \
    --expected-csp-mode "$EXPECTED_CSP_MODE" \
    --edge-origin "$EDGE_ORIGIN" \
    --edge-host "$EDGE_HOST" \
    --public-edge-origin "$PUBLIC_EDGE_ORIGIN" >/dev/null 2>/dev/null
}

# Keep every mutable release-side systemd operation bounded.  Recovery never
# relies on a shell's inherited timeout or on systemd returning promptly; a
# wedged manager must leave the durable receipt in place for retry. During the
# clean-install activation boundary, SYSTEMD_OPERATION_DEADLINE_NS bounds the
# complete reconcile/restore/installer/enable/readiness/verify sequence, while
# each individual systemd, installer, probe or wait call is explicitly capped.
run_systemctl() {
  run_systemd_bounded "$SYSTEMCTL_BIN" "$@"
}

run_health_monitor_admission() {
  if ! /usr/bin/python3 -I -B "$SYSTEMD_STATE_TOOL" \
    health-monitor-deploy-admission --systemctl "$SYSTEMCTL_BIN" \
    --timeout "$HEALTH_MONITOR_RUN_TIMEOUT_SECONDS" \
    >/dev/null 2>/dev/null; then
    report_candidate_gate_failure health_monitor admission_state
    return 1
  fi
}

run_health_monitor_preopen() {
  local baseline action
  if ! baseline="$(/usr/bin/python3 -I -B "$SYSTEMD_STATE_TOOL" \
    health-monitor-deploy-baseline --systemctl "$SYSTEMCTL_BIN" \
    --timeout "$HEALTH_MONITOR_PREOPEN_WAIT_SECONDS" \
    2>/dev/null)"; then
    report_candidate_gate_failure health_monitor preopen_baseline
    return 1
  fi
  if ! action="$(printf '%s' "$baseline" | /usr/bin/python3 -I -c '
import json
import re
import sys

def reject_duplicate_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate key")
        value[key] = item
    return value

try:
    value = json.load(sys.stdin, object_pairs_hook=reject_duplicate_keys)
except (UnicodeError, ValueError):
    raise SystemExit(1)
expected_keys = {
    "schema", "action", "invocation_id", "observed_at_monotonic_usec",
    "last_trigger_usec_monotonic", "next_elapse_usec_monotonic",
}
if (
    not isinstance(value, dict)
    or set(value) != expected_keys
    or type(value.get("schema")) is not int
    or value["schema"] != 1
    or value.get("action") not in {"start", "already-passed"}
    or not isinstance(value.get("invocation_id"), str)
    or (
        value["invocation_id"] != ""
        and re.fullmatch(r"[0-9a-f]{32}", value["invocation_id"]) is None
    )
    or type(value.get("observed_at_monotonic_usec")) is not int
    or value["observed_at_monotonic_usec"] <= 0
    or type(value.get("last_trigger_usec_monotonic")) is not int
    or value["last_trigger_usec_monotonic"] < 0
    or type(value.get("next_elapse_usec_monotonic")) is not int
    or value["next_elapse_usec_monotonic"] <= 0
):
    raise SystemExit(1)
print(value["action"])
' 2>/dev/null)"; then
    report_candidate_gate_failure health_monitor preopen_baseline
    return 1
  fi
  if [[ "$action" == "already-passed" ]]; then
    return 0
  fi
  if ! run_bounded_command "$HEALTH_MONITOR_RUN_TIMEOUT_SECONDS" \
    "$SYSTEMCTL_BIN" start deadlock-health-monitor.service \
    >/dev/null 2>/dev/null; then
    report_candidate_gate_failure health_monitor preopen_start
    return 1
  fi
  if ! /usr/bin/python3 -I -B "$SYSTEMD_STATE_TOOL" \
    verify-health-monitor-deploy-success --systemctl "$SYSTEMCTL_BIN" \
    --baseline "$baseline" \
    --timeout "$HEALTH_MONITOR_RUN_TIMEOUT_SECONDS" \
    >/dev/null 2>/dev/null; then
    report_candidate_gate_failure health_monitor preopen_proof
    return 1
  fi
}

read_unit_state() {
  local unit="$1"
  local state status
  state=""
  if state="$(run_systemctl is-active "$unit" 2>/dev/null)"; then
    status=0
  else
    status="$?"
  fi
  case "$state:$status" in
    active:0|inactive:3)
      printf '%s\n' "$state"
      ;;
    *)
      public_status failed service_state >&2
      return 1
      ;;
  esac
}

# Cloudflare's refresh unit is a oneshot.  A previous failed oneshot can still
# make `systemctl is-active` return `failed:3` after systemd has removed its
# cgroup.  Treat that exact, process-free state as quiescent without weakening
# the generic service-state grammar used by the runtime services and timer.
cloudflare_failed_oneshot_is_empty() {
  local properties line key value
  local -A observed=()
  if ! properties="$(run_systemctl show deadlock-cloudflare-ips.service \
    --property=ActiveState,SubState,Type,RemainAfterExit,KillMode,MainPID,ControlPID,ControlGroup \
    2>/dev/null)"; then
    return 1
  fi
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" == *=* ]] || return 1
    key="${line%%=*}"
    value="${line#*=}"
    case "$key" in
      ActiveState|SubState|Type|RemainAfterExit|KillMode|MainPID|ControlPID|ControlGroup) ;;
      *) return 1 ;;
    esac
    [[ ! -v "observed[$key]" ]] || return 1
    observed["$key"]="$value"
  done <<<"$properties"
  [[ "${#observed[@]}" -eq 8 \
    && "${observed[ActiveState]}" == "failed" \
    && "${observed[SubState]}" == "failed" \
    && "${observed[Type]}" == "oneshot" \
    && "${observed[RemainAfterExit]}" == "no" \
    && "${observed[KillMode]}" == "control-group" \
    && -z "${observed[ControlGroup]}" \
    && "${observed[MainPID]}" == "0" \
    && "${observed[ControlPID]}" == "0" ]]
}

read_cloudflare_quiescence_state() {
  local state status
  state=""
  if state="$(run_systemctl is-active deadlock-cloudflare-ips.service 2>/dev/null)"; then
    status=0
  else
    status="$?"
  fi
  case "$state:$status" in
    active:0|inactive:3)
      printf '%s\n' "$state"
      ;;
    failed:3)
      if cloudflare_failed_oneshot_is_empty; then
        printf 'inactive\n'
      else
        public_status failed service_state >&2
        return 1
      fi
      ;;
    *)
      public_status failed service_state >&2
      return 1
      ;;
  esac
}

read_unit_enabled() {
  local unit="$1"
  local state status
  state=""
  if state="$(run_systemctl is-enabled "$unit" 2>/dev/null)"; then
    status=0
  else
    status="$?"
  fi
  case "$state:$status" in
    enabled:0|disabled:1)
      printf '%s\n' "$state"
      ;;
    *)
      public_status failed service_state >&2
      return 1
      ;;
  esac
}

require_unit_state() {
  local unit="$1"
  local expected="$2"
  local actual
  actual="$(read_unit_state "$unit")" || return 1
  if [[ "$actual" != "$expected" ]]; then
    public_status failed service_state >&2
    return 1
  fi
}

require_unit_enabled() {
  local unit="$1"
  local actual
  actual="$(read_unit_enabled "$unit")" || return 1
  if [[ "$actual" != "enabled" ]]; then
    public_status failed service_state >&2
    return 1
  fi
}

capture_initial_systemd_baseline() {
  [[ "$INITIAL_INSTALL" -eq 1 ]] || return 0
  local owns_deadline=0 status
  if [[ -z "$SYSTEMD_OPERATION_DEADLINE_NS" ]]; then
    systemd_operation_begin || return 1
    owns_deadline=1
  fi
  if run_initial_systemd_transaction capture-initial-systemd \
    --state "$TRANSACTION_STATE" \
    --systemctl "$SYSTEMCTL_BIN"; then
    status=0
  else
    status=$?
  fi
  if [[ "$owns_deadline" -eq 1 ]]; then
    systemd_operation_end
  fi
  return "$status"
}

restore_initial_systemd_baseline() {
  [[ "$INITIAL_INSTALL" -eq 1 ]] || return 0
  local owns_deadline=0 status
  if [[ -z "$SYSTEMD_OPERATION_DEADLINE_NS" ]]; then
    systemd_operation_begin || return 1
    owns_deadline=1
  fi
  if run_initial_systemd_transaction restore-initial-systemd \
    --state "$TRANSACTION_STATE" \
    --systemctl "$SYSTEMCTL_BIN"; then
    status=0
  else
    status=$?
  fi
  if [[ "$owns_deadline" -eq 1 ]]; then
    systemd_operation_end
  fi
  return "$status"
}

verify_initial_systemd_baseline() {
  [[ "$INITIAL_INSTALL" -eq 1 ]] || return 0
  local owns_deadline=0 status
  if [[ -z "$SYSTEMD_OPERATION_DEADLINE_NS" ]]; then
    systemd_operation_begin || return 1
    owns_deadline=1
  fi
  if run_initial_systemd_transaction verify-initial-systemd \
    --state "$TRANSACTION_STATE" \
    --systemctl "$SYSTEMCTL_BIN"; then
    status=0
  else
    status=$?
  fi
  if [[ "$owns_deadline" -eq 1 ]]; then
    systemd_operation_end
  fi
  return "$status"
}

validate_initial_systemd_receipt() {
  [[ "$INITIAL_INSTALL" -eq 1 ]] || return 0
  /usr/bin/python3 -I "$TRANSACTION_TOOL" validate-initial-systemd \
    --state "$TRANSACTION_STATE" \
    --systemctl "$SYSTEMCTL_BIN" >/dev/null 2>/dev/null
}

verify_initial_systemd_activation() {
  [[ "$INITIAL_INSTALL" -eq 1 ]] || return 0
  local owns_deadline=0 status
  if [[ -z "$SYSTEMD_OPERATION_DEADLINE_NS" ]]; then
    systemd_operation_begin || return 1
    owns_deadline=1
  fi
  if run_initial_systemd_transaction verify-initial-systemd-activated \
    --state "$TRANSACTION_STATE" \
    --systemctl "$SYSTEMCTL_BIN"; then
    status=0
  else
    status=$?
  fi
  if [[ "$owns_deadline" -eq 1 ]]; then
    systemd_operation_end
  fi
  return "$status"
}

restore_initial_systemd_with_fresh_deadline() {
  systemd_operation_reset || return 1
  local status=0
  restore_initial_systemd_baseline || status=$?
  systemd_operation_end
  return "$status"
}

verify_initial_systemd_with_fresh_deadline() {
  systemd_operation_reset || return 1
  local status=0
  verify_initial_systemd_baseline || status=$?
  systemd_operation_end
  return "$status"
}

rewind_initial_systemd_phase_for_retry() {
  [[ "$INITIAL_INSTALL" -eq 1 ]] || return 0
  local retained_phase
  retained_phase="$(transaction_json | json_field phase)"
  case "$retained_phase" in
    systemd-activated|activation-committed)
      set_phase "$retained_phase" systemd-activation-pending
      ;;
  esac
}

capture_pre_migration_service_state() {
  if [[ "$SERVICE_STATE_CAPTURED" -eq 1 ]]; then
    return 0
  fi
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    DEADLOCK_API_STATE="inactive"
    DEADLOCK_WORKER_STATE="inactive"
    DEADLOCK_WEB_STATE="inactive"
    CLOUDFLARE_TIMER_STATE="inactive"
    DEADLOCK_API_ENABLED="disabled"
    DEADLOCK_WORKER_ENABLED="disabled"
    DEADLOCK_WEB_ENABLED="disabled"
    CLOUDFLARE_TIMER_ENABLED="disabled"
  else
    DEADLOCK_API_STATE="$(read_unit_state deadlock-api)" || return 1
    DEADLOCK_WORKER_STATE="$(read_unit_state deadlock-worker)" || return 1
    DEADLOCK_WEB_STATE="$(read_unit_state deadlock-web)" || return 1
    CLOUDFLARE_TIMER_STATE="$(read_unit_state deadlock-cloudflare-ips.timer)" || return 1
    DEADLOCK_API_ENABLED="$(read_unit_enabled deadlock-api)" || return 1
    DEADLOCK_WORKER_ENABLED="$(read_unit_enabled deadlock-worker)" || return 1
    DEADLOCK_WEB_ENABLED="$(read_unit_enabled deadlock-web)" || return 1
    CLOUDFLARE_TIMER_ENABLED="$(read_unit_enabled deadlock-cloudflare-ips.timer)" || return 1
  fi
  SERVICE_STATE_CAPTURED=1
}

load_service_state_from_json() {
  local state_json="$1"
  local allow_legacy="${2:-0}"
  local -a recorded_service_fields
  readarray -t recorded_service_fields < <(
    printf '%s' "$state_json" | /usr/bin/python3 -I -c '
import json
import sys

allow_legacy = sys.argv[1] == "1"
record = json.load(sys.stdin)
service_state = record.get("service_state_before")
quiesced = record.get("quiesced_services")
timer_state = record.get("timer_active_before")
service_enabled = record.get("service_enabled_before")
timer_enabled = record.get("timer_enabled_before")
if allow_legacy and service_enabled is None and timer_enabled is None:
    if (
        not isinstance(service_state, dict)
        or set(service_state) != {"deadlock-api", "deadlock-worker", "deadlock-web"}
        or quiesced != ["deadlock-api", "deadlock-worker", "deadlock-web"]
        or type(timer_state) is not bool
    ):
        raise SystemExit("legacy recorded pre-migration service state is unavailable")
    for unit in ("deadlock-api", "deadlock-worker", "deadlock-web"):
        value = service_state[unit]
        if type(value) is not str or value not in {"active", "inactive"}:
            raise SystemExit("legacy recorded pre-migration service state is invalid")
        print(value)
    print("active" if timer_state else "inactive")
    raise SystemExit(0)
if (
    not isinstance(service_state, dict)
    or set(service_state) != {"deadlock-api", "deadlock-worker", "deadlock-web"}
    or quiesced != ["deadlock-api", "deadlock-worker", "deadlock-web"]
    or type(timer_state) is not bool
    or not isinstance(service_enabled, dict)
    or set(service_enabled) != {"deadlock-api", "deadlock-worker", "deadlock-web"}
    or any(type(value) is not str or value not in {"enabled", "disabled"} for value in service_enabled.values())
    or timer_enabled not in {"enabled", "disabled"}
):
    raise SystemExit("recorded pre-migration service state is unavailable")
for unit in ("deadlock-api", "deadlock-worker", "deadlock-web"):
    value = service_state[unit]
    if type(value) is not str or value not in {"active", "inactive"}:
        raise SystemExit("recorded pre-migration service state is invalid")
    print(value)
print("active" if timer_state else "inactive")
for unit in ("deadlock-api", "deadlock-worker", "deadlock-web"):
    print(service_enabled[unit])
print(timer_enabled)
' "$allow_legacy" 2>/dev/null
  )
  if [[ "$allow_legacy" == "1" && "${#recorded_service_fields[@]}" -eq 4 ]]; then
    DEADLOCK_API_STATE="${recorded_service_fields[0]}"
    DEADLOCK_WORKER_STATE="${recorded_service_fields[1]}"
    DEADLOCK_WEB_STATE="${recorded_service_fields[2]}"
    CLOUDFLARE_TIMER_STATE="${recorded_service_fields[3]}"
    DEADLOCK_API_ENABLED=""
    DEADLOCK_WORKER_ENABLED=""
    DEADLOCK_WEB_ENABLED=""
    CLOUDFLARE_TIMER_ENABLED=""
    SERVICE_ENABLEMENT_CAPTURED=0
  elif [[ "${#recorded_service_fields[@]}" -ne 8 ]]; then
    public_status failed service_state >&2
    return 1
  else
    DEADLOCK_API_STATE="${recorded_service_fields[0]}"
    DEADLOCK_WORKER_STATE="${recorded_service_fields[1]}"
    DEADLOCK_WEB_STATE="${recorded_service_fields[2]}"
    CLOUDFLARE_TIMER_STATE="${recorded_service_fields[3]}"
    DEADLOCK_API_ENABLED="${recorded_service_fields[4]}"
    DEADLOCK_WORKER_ENABLED="${recorded_service_fields[5]}"
    DEADLOCK_WEB_ENABLED="${recorded_service_fields[6]}"
    CLOUDFLARE_TIMER_ENABLED="${recorded_service_fields[7]}"
    SERVICE_ENABLEMENT_CAPTURED=1
  fi
  SERVICE_STATE_CAPTURED=1
}

load_recorded_service_state() {
  load_service_state_from_json "$(transaction_json)"
}

load_quiesce_service_state() {
  load_service_state_from_json "$(quiesce_json)" 1
}

prepare_quiesce_receipt() {
  [[ "$SERVICE_STATE_CAPTURED" -eq 1 ]] || {
    public_status failed service_state >&2
    return 1
  }
  local -a candidate_flags=()
  if transaction_exists; then
    candidate_flags+=(--candidate-may-exist)
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" prepare-quiesce \
    --state "$QUIESCE_STATE" \
    --app-dir "$APP_DIR" \
    --candidate-release "$CANDIDATE_HINT" \
    --candidate-source-sha "$CANDIDATE_SOURCE_SHA" \
    --candidate-artifact-sha256 "$CANDIDATE_ARTIFACT_SHA256" \
    --candidate-ci-receipt-sha256 "$CANDIDATE_CI_RECEIPT_SHA256" \
    --baseline-ci-receipt-sha256 "$BASELINE_CI_RECEIPT_SHA256" \
    --baseline-compatibility-receipt-sha256 "$BASELINE_COMPATIBILITY_RECEIPT_SHA256" \
    "${candidate_flags[@]}" \
    --service-state "deadlock-api=$DEADLOCK_API_STATE" \
    --service-state "deadlock-worker=$DEADLOCK_WORKER_STATE" \
    --service-state "deadlock-web=$DEADLOCK_WEB_STATE" \
    --timer-active-before "$CLOUDFLARE_TIMER_STATE" \
    --service-enabled "deadlock-api=$DEADLOCK_API_ENABLED" \
    --service-enabled "deadlock-worker=$DEADLOCK_WORKER_ENABLED" \
    --service-enabled "deadlock-web=$DEADLOCK_WEB_ENABLED" \
    --timer-enabled-before "$CLOUDFLARE_TIMER_ENABLED" >/dev/null 2>/dev/null || return 1
  QUIESCE_CREATED_THIS_RUN=1
}

verify_candidate_acceptance_binding() {
  local release_slug actual_digest baseline_slug
  release_slug="$(basename -- "$CANDIDATE_HINT")"
  [[ "$CANDIDATE_SOURCE_SHA" =~ ^[0-9a-f]{40}$ \
    && "$CANDIDATE_ARTIFACT_SHA256" =~ ^[0-9a-f]{64}$ \
    && "$CANDIDATE_CI_RECEIPT_SHA256" =~ ^[0-9a-f]{64}$ \
    && "$CANDIDATE_CI_RECEIPT_PATH" == "$SHARED_DIR/candidate-acceptance/$release_slug/$CANDIDATE_CI_RECEIPT_SHA256.json" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  [[ -f "$CANDIDATE_CI_RECEIPT_PATH" && ! -L "$CANDIDATE_CI_RECEIPT_PATH" \
    && "$(stat -c '%u:%g:%a:%F:%h' -- "$CANDIDATE_CI_RECEIPT_PATH" 2>/dev/null)" == "0:0:600:regular file:1" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  actual_digest="$(/usr/bin/sha256sum -- "$CANDIDATE_CI_RECEIPT_PATH" | /usr/bin/awk '{print $1}')" || return 1
  [[ "$actual_digest" == "$CANDIDATE_CI_RECEIPT_SHA256" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  baseline_slug="$(basename -- "$(dirname -- "$BASELINE_CI_RECEIPT_PATH")")"
  [[ "$baseline_slug" =~ ^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}$ \
    && "$BASELINE_CI_RECEIPT_SHA256" =~ ^[0-9a-f]{64}$ \
    && "$BASELINE_CI_RECEIPT_PATH" == "$SHARED_DIR/candidate-acceptance/$baseline_slug/$BASELINE_CI_RECEIPT_SHA256.json" \
    && "$BASELINE_COMPATIBILITY_RECEIPT_SHA256" =~ ^[0-9a-f]{64}$ \
    && "$BASELINE_COMPATIBILITY_RECEIPT_PATH" == "$SHARED_DIR/baseline-compatibility/$baseline_slug/$BASELINE_COMPATIBILITY_RECEIPT_SHA256.json" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  [[ -f "$BASELINE_COMPATIBILITY_RECEIPT_PATH" && ! -L "$BASELINE_COMPATIBILITY_RECEIPT_PATH" \
    && "$(stat -c '%u:%g:%a:%F:%h' -- "$BASELINE_COMPATIBILITY_RECEIPT_PATH" 2>/dev/null)" == "0:0:600:regular file:1" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  actual_digest="$(/usr/bin/sha256sum -- "$BASELINE_COMPATIBILITY_RECEIPT_PATH" | /usr/bin/awk '{print $1}')" || return 1
  [[ "$actual_digest" == "$BASELINE_COMPATIBILITY_RECEIPT_SHA256" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  [[ -f "$BASELINE_CI_RECEIPT_PATH" && ! -L "$BASELINE_CI_RECEIPT_PATH" \
    && "$(stat -c '%u:%g:%a:%F:%h' -- "$BASELINE_CI_RECEIPT_PATH" 2>/dev/null)" == "0:0:600:regular file:1" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  actual_digest="$(/usr/bin/sha256sum -- "$BASELINE_CI_RECEIPT_PATH" | /usr/bin/awk '{print $1}')" || return 1
  [[ "$actual_digest" == "$BASELINE_CI_RECEIPT_SHA256" ]] || {
    public_status failed candidate_gate >&2
    return 1
  }
  /usr/bin/python3 -I -B - "$CANDIDATE_CI_RECEIPT_PATH" "$CANDIDATE_SOURCE_SHA" \
    "$release_slug" "$CANDIDATE_ARTIFACT_SHA256" <<'PY'
import json
import re
import sys
from pathlib import Path

path, source, slug, artifact = sys.argv[1:]
try:
    value = json.loads(Path(path).read_text(encoding="utf-8"))
except (OSError, UnicodeError, json.JSONDecodeError):
    raise SystemExit(1)
if not isinstance(value, dict):
    raise SystemExit(1)
checks = {"artifact_identity", "isolated_database_migration", "candidate_api_and_web",
          "canonical_tls_and_sni", "candidate_static_assets", "public_patch_source",
          "public_icon_reachability", "authenticated_user_journeys", "fixture_cleanup"}
public = ("candidate:artifact-identity", "candidate:anonymous-public-routes",
          "candidate:public-content-rendering")
projects = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
journeys = [f"{name}@{project}" for project in projects for name in public]
journeys.append("candidate:user-workflow@desktop-chromium")
if (value.get("schema_version") != 1 or value.get("kind") != "platform-candidate-acceptance"
        or value.get("status") != "passed" or value.get("source_sha") != source
        or value.get("release_slug") != slug or value.get("artifact_sha256") != artifact
        or value.get("public_source_id") != "https://old-sparky.com/api/v1/content/patch-index"
        or value.get("journeys") != journeys
        or value.get("test_counts") != {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
        or not isinstance(value.get("checks"), dict) or set(value["checks"]) != checks
        or any(item != "passed" for item in value["checks"].values())):
    raise SystemExit(1)
for name in ("artifact_sha256", "public_fixture_manifest_sha256",
             "journey_report_sha256", "cleanup_receipt_sha256"):
    if not isinstance(value.get(name), str) or re.fullmatch(r"[0-9a-f]{64}", value[name]) is None:
        raise SystemExit(1)
if not isinstance(value.get("outer_artifact_digest"), str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value["outer_artifact_digest"]) is None:
    raise SystemExit(1)
for name in ("outer_artifact_id", "workflow_run_id", "workflow_run_attempt",
             "classifier_run_id", "classifier_run_attempt"):
    if not isinstance(value.get(name), str) or re.fullmatch(r"[1-9][0-9]*", value[name]) is None:
        raise SystemExit(1)
PY
}

ensure_public_gate_closed() {
  local expected_current expected_previous gate_receipt gate_before gate_after
  [[ -f "$PUBLIC_GATE_TOOL" && ! -L "$PUBLIC_GATE_TOOL" ]] || {
    CLOSE_GATE_RECOVERY_HOLD=1
    report_candidate_gate_failure public_gate_close tool_missing_or_unsafe
    public_status failed candidate_gate >&2
    return 1
  }
  expected_current="$(/usr/bin/python3 -I - "$TRANSACTION_STATE" <<'PY'
import json, sys
from pathlib import Path
try:
    value=json.loads(Path(sys.argv[1]).read_text(encoding="ascii"))
except (OSError, UnicodeError, json.JSONDecodeError):
    raise SystemExit(1)
target=value.get("current_before")
print(target if isinstance(target,str) else "none")
PY
  )" || {
    CLOSE_GATE_RECOVERY_HOLD=1
    report_candidate_gate_failure public_gate_close transaction_parse
    return 1
  }
  expected_previous="$(/usr/bin/python3 -I - "$TRANSACTION_STATE" <<'PY'
import json, sys
from pathlib import Path
try:
    value=json.loads(Path(sys.argv[1]).read_text(encoding="ascii"))
except (OSError, UnicodeError, json.JSONDecodeError):
    raise SystemExit(1)
target=value.get("previous_before")
print(target if isinstance(target,str) else "none")
PY
  )" || {
    CLOSE_GATE_RECOVERY_HOLD=1
    report_candidate_gate_failure public_gate_close transaction_parse
    return 1
  }
  gate_receipt="$SHARED_DIR/.release-public-gate.json"
  gate_before="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_before=unknown
  if [[ -e "$gate_receipt" || -L "$gate_receipt" ]]; then
    local gate_state
    gate_state="$(/usr/bin/python3 -I - "$gate_receipt" <<'PY'
import json, sys
from pathlib import Path
try:
    value=json.loads(Path(sys.argv[1]).read_text(encoding="ascii"))
except (OSError, UnicodeError, json.JSONDecodeError):
    raise SystemExit(1)
if not isinstance(value, dict):
    raise SystemExit(1)
print(value.get("state", ""))
PY
    )" || {
      CLOSE_GATE_RECOVERY_HOLD=1
      report_candidate_gate_failure public_gate_close gate_receipt_parse
      return 1
    }
    if [[ "$gate_state" == closing || "$gate_state" == opened \
        || "$gate_state" == baseline-restored ]]; then
      /usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" close --diagnostic \
        --app-dir "$APP_DIR" --expected-current "$expected_current" \
        --expected-previous "$expected_previous" --candidate-release "$CANDIDATE_HINT" \
        --candidate-source-sha "$CANDIDATE_SOURCE_SHA" \
        --candidate-artifact-sha256 "$CANDIDATE_ARTIFACT_SHA256" \
        --transaction-state "$TRANSACTION_STATE" --receipt "$gate_receipt" \
        --drain-timeout-seconds 120 >/dev/null || {
          gate_after="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_after=unknown
          retain_after_public_gate_failure "$gate_before" "$gate_after"
          report_candidate_gate_failure public_gate_close close
          return 1
        }
    elif [[ "$gate_state" != closed ]]; then
      CLOSE_GATE_RECOVERY_HOLD=1
      report_candidate_gate_failure public_gate_close gate_receipt_parse
      return 1
    fi
    /usr/bin/python3 -I "$TRANSACTION_TOOL" bind-public-gate-close \
      --state "$TRANSACTION_STATE" --gate-receipt "$gate_receipt" >/dev/null || {
        gate_after="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_after=unknown
        retain_after_public_gate_failure "$gate_before" "$gate_after"
        report_candidate_gate_failure public_gate_close bind
        return 1
      }
    /usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" verify-closed --diagnostic \
      --app-dir "$APP_DIR" --expected-current "$expected_current" \
      --expected-previous "$expected_previous" --candidate-release "$CANDIDATE_HINT" \
      --transaction-state "$TRANSACTION_STATE" --receipt "$gate_receipt" >/dev/null || {
        gate_after="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_after=unknown
        retain_after_public_gate_failure "$gate_before" "$gate_after"
        report_candidate_gate_failure public_gate_close verify
        return 1
      }
  else
    /usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" close --diagnostic \
      --app-dir "$APP_DIR" --expected-current "$expected_current" \
      --expected-previous "$expected_previous" --candidate-release "$CANDIDATE_HINT" \
      --candidate-source-sha "$CANDIDATE_SOURCE_SHA" \
      --candidate-artifact-sha256 "$CANDIDATE_ARTIFACT_SHA256" \
      --transaction-state "$TRANSACTION_STATE" --receipt "$gate_receipt" \
      --drain-timeout-seconds 120 >/dev/null || {
        gate_after="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_after=unknown
        retain_after_public_gate_failure "$gate_before" "$gate_after"
        report_candidate_gate_failure public_gate_close close
        return 1
      }
    /usr/bin/python3 -I "$TRANSACTION_TOOL" bind-public-gate-close \
      --state "$TRANSACTION_STATE" --gate-receipt "$gate_receipt" >/dev/null || {
        gate_after="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_after=unknown
        retain_after_public_gate_failure "$gate_before" "$gate_after"
        report_candidate_gate_failure public_gate_close bind
        return 1
      }
    /usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" verify-closed --diagnostic \
      --app-dir "$APP_DIR" --expected-current "$expected_current" \
      --expected-previous "$expected_previous" --candidate-release "$CANDIDATE_HINT" \
      --transaction-state "$TRANSACTION_STATE" --receipt "$gate_receipt" >/dev/null || {
        gate_after="$(public_gate_receipt_snapshot "$gate_receipt")" || gate_after=unknown
        retain_after_public_gate_failure "$gate_before" "$gate_after"
        report_candidate_gate_failure public_gate_close verify
        return 1
      }
  fi
}

verify_quiesce_receipt() {
  /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-quiesce \
    --state "$QUIESCE_STATE" >/dev/null 2>/dev/null
}

clear_quiesce_receipt() {
  if quiesce_receipt_exists; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" clear-quiesce \
      --state "$QUIESCE_STATE" >/dev/null 2>/dev/null
  fi
  # A retained transaction is normally completed before this helper is
  # called, so the shared receipt may already be gone.  Absence is the
  # successful post-cleanup state, not a recovery failure.
  return 0
}

restart_recorded_services() {
  [[ "$SERVICE_STATE_CAPTURED" -eq 1 ]] || {
    public_status failed service_state >&2
    return 1
  }
  local service expected
  for service in deadlock-api deadlock-worker deadlock-web; do
    local enabled_expected
    case "$service" in
      deadlock-api) expected="$DEADLOCK_API_STATE"; enabled_expected="$DEADLOCK_API_ENABLED" ;;
      deadlock-worker) expected="$DEADLOCK_WORKER_STATE"; enabled_expected="$DEADLOCK_WORKER_ENABLED" ;;
      deadlock-web) expected="$DEADLOCK_WEB_STATE"; enabled_expected="$DEADLOCK_WEB_ENABLED" ;;
    esac
    if [[ "$SERVICE_ENABLEMENT_CAPTURED" -eq 1 ]]; then
      if [[ "$enabled_expected" == "enabled" ]]; then
        run_systemctl enable "$service" >/dev/null 2>/dev/null || return 1
      else
        run_systemctl disable "$service" >/dev/null 2>/dev/null || return 1
      fi
      [[ "$(read_unit_enabled "$service")" == "$enabled_expected" ]] || return 1
    fi
    if [[ "$expected" == "active" ]]; then
      run_systemctl restart "$service" >/dev/null 2>/dev/null || return 1
      require_unit_state "$service" active || return 1
    else
      run_systemctl stop "$service" >/dev/null 2>/dev/null || return 1
      require_unit_state "$service" inactive || return 1
    fi
  done
  if [[ "$SERVICE_ENABLEMENT_CAPTURED" -eq 1 ]]; then
    if [[ "$CLOUDFLARE_TIMER_ENABLED" == "enabled" ]]; then
      run_systemctl enable deadlock-cloudflare-ips.timer >/dev/null 2>/dev/null || return 1
    else
      run_systemctl disable deadlock-cloudflare-ips.timer >/dev/null 2>/dev/null || return 1
    fi
    [[ "$(read_unit_enabled deadlock-cloudflare-ips.timer)" == "$CLOUDFLARE_TIMER_ENABLED" ]] || return 1
  fi
  if [[ "$CLOUDFLARE_TIMER_STATE" == "active" ]]; then
    run_systemctl start deadlock-cloudflare-ips.timer >/dev/null 2>/dev/null || return 1
    require_unit_state deadlock-cloudflare-ips.timer active || return 1
  else
    run_systemctl stop deadlock-cloudflare-ips.timer >/dev/null 2>/dev/null || return 1
    require_unit_state deadlock-cloudflare-ips.timer inactive || return 1
  fi
}

verify_recorded_service_readiness() {
  local attempt ready
  for attempt in {1..30}; do
    ready=1
    if [[ "$DEADLOCK_API_STATE" == "active" ]] \
      && ! /usr/bin/curl --fail --silent --show-error --max-time 5 \
      http://127.0.0.1:8010/api/v1/health/ready >/dev/null 2>/dev/null; then
      ready=0
    fi
    if [[ "$DEADLOCK_WEB_STATE" == "active" ]] \
      && ! /usr/bin/curl --fail --silent --show-error --max-time 5 \
      http://127.0.0.1:3000/ >/dev/null 2>/dev/null; then
      ready=0
    fi
    if [[ "$ready" -eq 1 ]]; then
      return 0
    fi
    if [[ "$attempt" -eq 30 ]]; then
      public_status failed readiness >&2
      return 1
    fi
    sleep 1
  done
  return 1
}

restore_recorded_services() {
  if transaction_exists; then
    local transaction_operation
    transaction_operation="$(transaction_json | json_field operation)" || {
      public_status failed transaction >&2
      return 1
    }
    if [[ "$transaction_operation" != "install" ]]; then
      public_status failed transaction >&2
      return 1
    fi
    # An install transaction can coexist with the separate quiesce receipt.
    # `transaction_exists` intentionally excludes that state, so use the
    # validated transaction receipt directly at this old-service boundary.
    /usr/bin/python3 -I "$TRANSACTION_TOOL" purge-legacy-profile-access-cache \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || {
        public_status failed cache_purge >&2
      return 1
    }
  elif transaction_path_present && ! quiesce_receipt_exists; then
    # A quiesce-pending receipt shares the operation-state pathname but does
    # not represent a candidate that reached staging/migration.  Its
    # transaction-bound snapshot is already in memory, and no legacy cache
    # boundary was crossed.  Malformed, symlinked or unknown state remains a
    # hard failure rather than being treated as an absent transaction.
    public_status failed transaction >&2
    return 1
  fi
  restart_recorded_services || return 1
  verify_recorded_service_readiness || return 1
}

acquire_release_lock() {
  if [[ "${PLATFORM_RELEASE_LOCK_SUPERVISED:-}" == "1" ]]; then
    platform_release_lock_supervisor_holds || {
      public_status failed lock >&2
      exit 3
    }
    return 0
  fi
  if [[ "$RELEASE_LOCK_ACQUIRED" -ne 1 ]]; then
    public_status failed lock >&2
    exit 3
  fi
}

quiesce_runtime_writers() {
  if [[ "$WRITERS_QUIESCED" -eq 1 ]]; then
    return 0
  fi
  local cloudflare_service_state
  if quiesce_receipt_exists; then
    load_quiesce_service_state
    verify_quiesce_receipt
  else
    if transaction_exists; then
      # A staged/resumed transaction already contains the immutable snapshot.
      # It is already durable before this resumed maintenance window, so no
      # second receipt is created (and the staged transaction remains the
      # authoritative lock/identity record).
      load_recorded_service_state
      /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-original \
        --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null
    else
      capture_pre_migration_service_state
      prepare_quiesce_receipt
      verify_quiesce_receipt
    fi
  fi
  ensure_public_gate_closed || {
    public_status failed candidate_gate >&2
    return 1
  }
  # The durable receipt is now on disk. Every subsequent stop/stage operation
  # therefore has an explicit service state to recover, including SIGKILL.
  WRITERS_QUIESCED=1
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    return 0
  fi
  run_systemctl stop deadlock-cloudflare-ips.timer >/dev/null 2>/dev/null
  for attempt in {1..60}; do
    cloudflare_service_state="$(read_cloudflare_quiescence_state)"
    if [[ "$cloudflare_service_state" == "inactive" ]]; then
      break
    fi
    if [[ "$attempt" -eq 60 ]]; then
      public_status failed quiesce >&2
      return 1
    fi
    sleep 1
  done
  run_systemctl stop deadlock-api deadlock-worker deadlock-web >/dev/null 2>/dev/null
  for service in deadlock-api deadlock-worker deadlock-web; do
    if ! require_unit_state "$service" inactive; then
      public_status failed quiesce >&2
      return 1
    fi
  done
  timing_record quiesce end
  if [[ "$CLOUDFLARE_TIMER_STATE" != "active" \
    && "$CLOUDFLARE_TIMER_STATE" != "inactive" ]]; then
    public_status failed service_state >&2
    return 1
  fi
  return 0
}

original_current_from_transaction() {
  local original_current
  original_current="$(transaction_json | json_field current_before)"
  if [[ -z "$original_current" ]]; then
    original_current="$(transaction_json | json_field previous_before)"
  fi
  printf '%s\n' "$original_current"
}

original_current_from_quiesce() {
  local original_current
  original_current="$(quiesce_json | json_field current_before)"
  if [[ -z "$original_current" ]]; then
    original_current="$(quiesce_json | json_field previous_before)"
  fi
  printf '%s\n' "$original_current"
}

restore_snapshot_runtime() {
  local original_current="$1"
  if [[ -z "$original_current" ]]; then
    # A clean first install has no prior release and therefore no safe old
    # helper/runtime/systemd authority. Recovery is limited to the durable
    # transaction and pointer topology; never infer or start host services.
    [[ ! -e "$APP_DIR/shared/.release-systemd-state.json" \
      && ! -L "$APP_DIR/shared/.release-systemd-state.json" ]] || {
      public_status failed recovery >&2
      return 1
    }
    return 0
  fi
  restore_previous_runtime "$original_current"
  restore_recorded_services
}

recover_failure_transaction() {
  local retained_phase="$1"
  case "$retained_phase" in
    prepared|venv-transitioned|snapshot-placed|current-switched|previous-switched|\
    pointers-switched|staged|recovery-authorized|recovery-restored|filesystem-restored-services-pending)
      ;;
    *)
      public_status failed recovery >&2
      return 1
      ;;
  esac

  local transaction_operation original_current original_previous
  transaction_operation="$(transaction_json | json_field operation)"
  original_current="$(transaction_json | json_field current_before)"
  original_previous="$(transaction_json | json_field previous_before)"
  # A first install has no prior service authority and must remain a
  # filesystem-only recovery.  Current-only and two-pointer installs must
  # carry the complete active/enabled snapshot before any restore/cleanup.
  if [[ -n "$original_current" ]]; then
    if quiesce_receipt_exists; then
      load_quiesce_service_state || return 1
    else
      load_recorded_service_state || return 1
    fi
  else
    /usr/bin/python3 -I "$TRANSACTION_TOOL" validate-service-snapshot \
      --state "$TRANSACTION_STATE" --require optional >/dev/null 2>/dev/null || return 1
  fi
  if [[ "$transaction_operation" == "install" && -n "$original_current" && -z "$original_previous" ]]; then
    if [[ "$retained_phase" != "recovery-restored" && "$retained_phase" != "filesystem-restored-services-pending" ]]; then
      /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
        --retain --service-pending --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
    fi
    if [[ "$(transaction_json | json_field phase)" == "filesystem-restored-services-pending" ]]; then
      restore_recorded_services || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
        --state "$TRANSACTION_STATE" \
        --expected filesystem-restored-services-pending \
        --phase recovery-restored >/dev/null 2>/dev/null || return 1
    fi
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
    clear_quiesce_receipt || return 1
    return 0
  fi
  if [[ "$retained_phase" != "recovery-restored" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
      --retain \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-original \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  restore_snapshot_runtime "$(original_current_from_transaction)" || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-original \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  if [[ "$retained_phase" != "recovery-restored" ]]; then
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  fi
  clear_quiesce_receipt || return 1
}

recover_failure_uncertain_transaction() {
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    local retained_phase gate_state
    retained_phase="$(printf '%s' "$TRANSACTION_JSON" | json_field phase)" || return 1
    case "$retained_phase" in
      host-smoke-passed)
        gate_state="$(public_gate_receipt_state_for_transaction)" || return 1
        if [[ "$gate_state" == opened ]]; then
          # The gate receipt is the durable publication authority when the
          # open completed just before the phase write or a process crash.
          # Adopt that already-accepted runtime using metadata only.
          /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
            --state "$TRANSACTION_STATE" \
            --expected host-smoke-passed --phase nginx-applied \
            >/dev/null 2>/dev/null || return 1
          return 0
        fi
        # A closed receipt does not prove the live gate remained closed across
        # an interrupted open. Retain the candidate and let a bound resume
        # continue the gate protocol without restoring systemd under uncertainty.
        return 1
        ;;
      nginx-applied|smoke-passed|activation-committed)
        gate_state="$(public_gate_receipt_state_for_transaction)" || return 1
        [[ "$gate_state" == opened ]] || return 1
        # Publication is durable. Keep the candidate runtime and receipt for
        # post-open monitoring or finalization; do not restore or rewind units.
        return 0
        ;;
      *)
        gate_state="$(public_gate_receipt_state_for_transaction)" || return 1
        [[ "$gate_state" == closed ]] || return 1
        ;;
    esac
    # Before candidate host proof, the authenticated transaction-bound close
    # receipt and phase ordering prove the open step was not reachable.
    # Restore the captured initial baseline only at this closed boundary.
    systemd_operation_reset || return 1
    local restore_status=0
    restore_initial_systemd_baseline || restore_status=$?
    # Recovery has stopped/disabled the units.  A post-activation marker would
    # make the next run require the state we just restored, so rewind the
    # durable phase before returning the failed deployment.
    if [[ "$restore_status" -eq 0 ]]; then
      rewind_initial_systemd_phase_for_retry || restore_status=$?
    fi
    systemd_operation_end
    return "$restore_status"
  fi
  if quiesce_receipt_exists; then
    load_quiesce_service_state || return 1
    verify_quiesce_receipt || return 1
    restore_snapshot_runtime "$(original_current_from_quiesce)" || return 1
    verify_quiesce_receipt || return 1
  else
    load_recorded_service_state || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-original \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
    restore_snapshot_runtime "$(original_current_from_transaction)" || return 1
    /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-original \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  fi
  return 0
}

verify_unchanged_preclose_disk_state() {
  /usr/bin/python3 -I -B - \
    "$SHARED_DIR/.release-public-gate.json" "$VHOST_AVAILABLE" "$PUBLIC_GATE_SNIPPET" <<'PY'
import hashlib
import json
import os
import stat
import sys

def closed_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result

def stable_bytes(path, *, mode):
    before = os.lstat(path)
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != mode or before.st_nlink != 1):
        raise ValueError("unsafe file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino, opened.st_uid, opened.st_gid, opened.st_mode, opened.st_nlink) != (
            before.st_dev, before.st_ino, before.st_uid, before.st_gid, before.st_mode, before.st_nlink
        ):
            raise ValueError("file changed")
        chunks = []
        total = 0
        while chunk := os.read(fd, 65536):
            chunks.append(chunk)
            total += len(chunk)
            if total > 2 * 1024 * 1024:
                raise ValueError("file too large")
        after = os.fstat(fd)
        final = os.lstat(path)
        identity = (opened.st_dev, opened.st_ino, opened.st_uid, opened.st_gid,
                    opened.st_mode, opened.st_nlink, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
        if identity != (after.st_dev, after.st_ino, after.st_uid, after.st_gid,
                        after.st_mode, after.st_nlink, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("file changed while reading")
        if identity != (final.st_dev, final.st_ino, final.st_uid, final.st_gid,
                        final.st_mode, final.st_nlink, final.st_size, final.st_mtime_ns, final.st_ctime_ns):
            raise ValueError("path changed while reading")
        return b"".join(chunks)
    finally:
        os.close(fd)

receipt_path, vhost_path, snippet_path = sys.argv[1:]
raw = stable_bytes(receipt_path, mode=0o600)
gate = json.loads(raw, object_pairs_hook=closed_object)
if not isinstance(gate, dict) or gate.get("state") != "opened" or gate.get("operation") != "install":
    raise SystemExit(1)
for path, field, expected_bytes in (
    (vhost_path, "candidate_vhost_identity", None),
    (snippet_path, "gate_snippet_open_identity", b"# Public-origin maintenance gate open.\n"),
):
    content = stable_bytes(path, mode=0o644)
    identity = {"sha256": hashlib.sha256(content).hexdigest(), "mode": 0o644, "owner": 0}
    if gate.get(field) != identity or (expected_bytes is not None and content != expected_bytes):
        raise SystemExit(1)
PY
}

abort_unchanged_preclose_quiesce_without_restart() {
  [[ "$PUBLIC_GATE_CLOSE_NO_MUTATION" -eq 1 \
    && "$PUBLIC_GATE_CLOSE_UNCHANGED_RECEIPT" =~ ^opened:[0-9a-f]{64}$ \
    && "$QUIESCE_CREATED_THIS_RUN" -eq 1 \
    && "$WRITERS_QUIESCED" -eq 0 \
    && "$CLOSE_GATE_RECOVERY_HOLD" -eq 0 ]] || return 1
  quiesce_receipt_exists || return 1
  verify_quiesce_receipt || return 1
  [[ ! -e "$SHARED_DIR/.release-systemd-state.json" \
    && ! -L "$SHARED_DIR/.release-systemd-state.json" \
    && ! -e "$SHARED_DIR/.release-transaction.json" \
    && ! -L "$SHARED_DIR/.release-transaction.json" \
    && ! -e "$SHARED_DIR/.release-public-gate-reclose.json" \
    && ! -L "$SHARED_DIR/.release-public-gate-reclose.json" \
    && ! -e "$SHARED_DIR/.migration-pending.json" \
    && ! -L "$SHARED_DIR/.migration-pending.json" \
    && ! -e "$SHARED_DIR/.migration-state.json" \
    && ! -L "$SHARED_DIR/.migration-state.json" ]] || return 1

  local current_before previous_before actual_current actual_previous gate_now jobs
  current_before="$(original_current_from_quiesce)" || return 1
  previous_before="$(quiesce_json | json_field previous_before)" || return 1
  actual_current="$(readlink -f "$APP_DIR/current" 2>/dev/null || true)"
  actual_previous="$(readlink -f "$APP_DIR/previous" 2>/dev/null || true)"
  [[ -n "$current_before" && "$actual_current" == "$current_before" \
    && "$actual_previous" == "$previous_before" ]] || return 1

  gate_now="$(public_gate_receipt_snapshot "$SHARED_DIR/.release-public-gate.json")" || return 1
  [[ "$gate_now" == "$PUBLIC_GATE_CLOSE_UNCHANGED_RECEIPT" ]] || return 1
  verify_unchanged_preclose_disk_state || return 1

  jobs="$(run_systemctl list-jobs --no-legend --no-pager 2>/dev/null)" || return 1
  [[ -z "$jobs" ]] || return 1
  load_quiesce_service_state || return 1
  local service expected enabled observed_state observed_enabled
  for service in deadlock-api deadlock-worker deadlock-web; do
    case "$service" in
      deadlock-api) expected="$DEADLOCK_API_STATE"; enabled="$DEADLOCK_API_ENABLED" ;;
      deadlock-worker) expected="$DEADLOCK_WORKER_STATE"; enabled="$DEADLOCK_WORKER_ENABLED" ;;
      deadlock-web) expected="$DEADLOCK_WEB_STATE"; enabled="$DEADLOCK_WEB_ENABLED" ;;
    esac
    observed_state="$(read_unit_state "$service")" || return 1
    observed_enabled="$(read_unit_enabled "$service")" || return 1
    [[ "$observed_state" == "$expected" && "$observed_enabled" == "$enabled" ]] || return 2
  done
  observed_state="$(read_unit_state deadlock-cloudflare-ips.timer)" || return 1
  observed_enabled="$(read_unit_enabled deadlock-cloudflare-ips.timer)" || return 1
  [[ "$observed_state" == "$CLOUDFLARE_TIMER_STATE" \
    && "$observed_enabled" == "$CLOUDFLARE_TIMER_ENABLED" ]] || return 2

  verify_unchanged_preclose_disk_state || return 1
  gate_now="$(public_gate_receipt_snapshot "$SHARED_DIR/.release-public-gate.json")" || return 1
  [[ "$gate_now" == "$PUBLIC_GATE_CLOSE_UNCHANGED_RECEIPT" ]] || {
    CLOSE_GATE_RECOVERY_HOLD=1
    return 1
  }
  /usr/bin/python3 -I "$TRANSACTION_TOOL" abort-quiesce \
    --state "$QUIESCE_STATE" >/dev/null 2>/dev/null
}

recover_failure_quiesce_only() {
  load_quiesce_service_state || return 1
  verify_quiesce_receipt || return 1
  restore_snapshot_runtime "$(original_current_from_quiesce)" || return 1
  verify_quiesce_receipt || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" abort-quiesce \
    --state "$QUIESCE_STATE" >/dev/null 2>/dev/null || return 1
}

recover_after_failure() {
  if [[ "$RELEASE_LOCK_ACQUIRED" -ne 1 ]]; then
    public_status failed lock >&2
    return 1
  fi
  if transaction_path_present && ! transaction_exists \
    && ! quiesce_receipt_exists; then
    public_status failed recovery >&2
    return 1
  fi
  if ! transaction_exists && ! quiesce_receipt_exists; then
    return 0
  fi
  if [[ "$RESUME" -eq 1 ]] && ! transaction_exists; then
    public_status failed recovery >&2
    return 1
  fi
  if transaction_exists; then
    local retained_phase
    local retained_operation
    retained_operation="$(transaction_json | json_field operation)"
    if [[ "$retained_operation" != "install" ]]; then
      public_status failed recovery >&2
      return 1
    fi
    retained_phase="$(transaction_phase)"
    TRANSACTION_JSON="$(transaction_json)"
    set_initial_install_from_transaction
    if [[ "$INITIAL_INSTALL" -eq 1 && "$retained_phase" =~ ^(migration-pending|migration-failed|migration-applied|activation-pending|services-restarted|nginx-pending|nginx-applied|smoke-passed|systemd-activation-pending|systemd-activated|activation-committed|recovery-authorized)$ ]]; then
      recover_failure_uncertain_transaction
    elif [[ "$retained_phase" =~ ^(migration-pending|migration-failed|migration-applied)$ ]]; then
      recover_failure_uncertain_transaction
    else
      recover_failure_transaction "$retained_phase"
    fi
  else
    recover_failure_quiesce_only
  fi
}

on_exit() {
  local exit_status="$?"
  local recovery_status=0
  trap - EXIT HUP INT TERM
  if [[ "$EXIT_RECOVERY_RUNNING" -eq 1 ]]; then
    platform_release_lock_close
    exit "$exit_status"
  fi
  EXIT_RECOVERY_RUNNING=1
  if [[ "$exit_status" -ne 0 ]]; then
    set +e
    timing_record recovery start
    if [[ "$ABORT_GATE_GUARD_REFUSED" -eq 1 ]]; then
      # The explicit abort was refused before mutation. Do not let the generic
      # EXIT recovery path reinterpret the same ambiguous publication state.
      recovery_status=1
    elif [[ "$CLOSE_GATE_RECOVERY_HOLD" -eq 1 ]]; then
      # A changed or ambiguous gate receipt binds the prepared quiesce state.
      # Preserve both for the documented recovery workflow; do not restore or
      # clear state while the Nginx generation boundary is unproved.
      recovery_status=1
    elif [[ "$PUBLIC_GATE_CLOSE_NO_MUTATION" -eq 1 \
      && "$QUIESCE_CREATED_THIS_RUN" -eq 1 \
      && "$WRITERS_QUIESCED" -eq 0 ]]; then
      # This process created the quiesce record but failed before the gate
      # changed and before any writer was stopped. Validate the unchanged
      # opened gate and runtime snapshot, then discard only that new record;
      # never restart services that this invocation did not stop.
      local preclose_status=0
      abort_unchanged_preclose_quiesce_without_restart || preclose_status="$?"
      if [[ "$preclose_status" -eq 2 ]]; then
        recover_after_failure
        recovery_status="$?"
      elif [[ "$preclose_status" -ne 0 ]]; then
        recovery_status=1
      fi
    else
      recover_after_failure
      recovery_status="$?"
    fi
    timing_record recovery end
    set -e
    if [[ "$recovery_status" -ne 0 ]]; then
      public_status failed recovery >&2
    else
      public_status failed deployment >&2
    fi
  fi
  print_retained_state
  platform_release_lock_close
  exit "$exit_status"
}

trap on_exit EXIT
trap 'exit 130' HUP INT TERM

abort_retained_release() {
  local retained_phase="$1"
  case "$retained_phase" in
    prepared|venv-transitioned|snapshot-placed|current-switched|previous-switched|\
    pointers-switched|staged|migration-pending|migration-failed|migration-applied|activation-pending|\
    services-restarted|nginx-pending|host-smoke-passed|nginx-applied|smoke-passed|\
    systemd-activation-pending|systemd-activated|activation-committed|\
    recovery-authorized|recovery-restored|filesystem-restored-services-pending)
      ;;
    *)
      public_status failed recovery >&2
      return 1
      ;;
  esac
  local original_current original_previous phase_topology_ok candidate_from_receipt gate_state
  # Validate the immutable pre-migration snapshot before changing pointers or
  # the venv. An absent/invalid snapshot must not even enter filesystem
  # recovery, because there is no safe service state to restore afterward.
  TRANSACTION_JSON="$(transaction_json)"
  set_initial_install_from_transaction
  case "$retained_phase" in
    host-smoke-passed|nginx-applied|smoke-passed|activation-committed)
      # The open/phase-write boundary is ambiguous at host-smoke-passed. Once
      # host proof is durable, abort cannot restore either first-install or
      # prior-release runtime; retain the transaction for forward resume.
      ABORT_GATE_GUARD_REFUSED=1
      return 1
      ;;
  esac
  gate_state="$(public_gate_receipt_state_for_transaction)" || {
    ABORT_GATE_GUARD_REFUSED=1
    return 1
  }
  [[ "$gate_state" == closed ]] || {
    ABORT_GATE_GUARD_REFUSED=1
    return 1
  }
  original_current="$(printf '%s' "$TRANSACTION_JSON" | json_field current_before)"
  original_previous="$(printf '%s' "$TRANSACTION_JSON" | json_field previous_before)"
  if [[ "$(printf '%s' "$TRANSACTION_JSON" | json_field operation)" == "install" \
    && -z "$original_previous" ]]; then
    # Install receipts without a previous release (including clean
    # first-install and current-only hosts) have no rollback target. Only the
    # transaction's own pointer/venv cleanup is authorized. Clean first
    # installs additionally restore the transaction-bound systemd baseline
    # before the candidate is removed.
    if [[ -n "$original_current" ]]; then
      phase_topology_ok=0
      case "$retained_phase" in
        prepared|venv-transitioned|snapshot-placed|staged|migration-pending|\
        migration-failed|migration-applied|recovery-restored)
          [[ -L "$APP_DIR/current" && "$(readlink -f "$APP_DIR/current")" == "$original_current" \
            && ! -e "$APP_DIR/previous" && ! -L "$APP_DIR/previous" ]] && phase_topology_ok=1
          ;;
        previous-switched)
          candidate_from_receipt="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_release)"
          if [[ -L "$APP_DIR/current" && "$(readlink -f "$APP_DIR/current")" == "$original_current" \
            && -L "$APP_DIR/previous" && "$(readlink -f "$APP_DIR/previous")" == "$original_current" ]]; then
            phase_topology_ok=1
          elif [[ -L "$APP_DIR/current" && "$(readlink -f "$APP_DIR/current")" == "$candidate_from_receipt" \
            && -L "$APP_DIR/previous" && "$(readlink -f "$APP_DIR/previous")" == "$original_current" ]]; then
            # The marker is persisted before the second pointer update. A
            # kill after that update but before current-switched is still an
            # exact transaction-owned topology and is recovered identically.
            phase_topology_ok=1
          fi
          ;;
        pointers-switched|current-switched)
          candidate_from_receipt="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_release)"
          [[ -L "$APP_DIR/current" && "$(readlink -f "$APP_DIR/current")" == "$candidate_from_receipt" \
            && -L "$APP_DIR/previous" && "$(readlink -f "$APP_DIR/previous")" == "$original_current" ]] && phase_topology_ok=1
          ;;
        filesystem-restored-services-pending)
          [[ -L "$APP_DIR/current" && "$(readlink -f "$APP_DIR/current")" == "$original_current" \
            && ! -e "$APP_DIR/previous" && ! -L "$APP_DIR/previous" ]] && phase_topology_ok=1
          ;;
      esac
      [[ "$phase_topology_ok" -eq 1 ]] || {
        public_status failed recovery >&2
        return 1
      }
    else
      phase_topology_ok=0
      case "$retained_phase" in
        prepared|venv-transitioned|snapshot-placed|staged|migration-pending|\
        migration-failed|migration-applied|recovery-restored)
          [[ ! -e "$APP_DIR/current" && ! -L "$APP_DIR/current" ]] && phase_topology_ok=1
          ;;
        pointers-switched|current-switched|activation-pending|services-restarted|\
        nginx-pending|host-smoke-passed|nginx-applied|smoke-passed|systemd-activation-pending|\
        systemd-activated|activation-committed|recovery-authorized|\
        filesystem-restored-services-pending)
          candidate_from_receipt="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_release)"
          [[ -L "$APP_DIR/current" && "$(readlink -f "$APP_DIR/current")" == "$candidate_from_receipt" ]] && phase_topology_ok=1
          ;;
      esac
      [[ "$phase_topology_ok" -eq 1 ]] || {
        public_status failed recovery >&2
        return 1
      }
    fi
    if [[ -z "$original_current" || "$retained_phase" =~ ^(prepared|venv-transitioned|snapshot-placed|recovery-restored)$ ]]; then
      [[ ! -e "$APP_DIR/previous" && ! -L "$APP_DIR/previous" ]] || {
        public_status failed recovery >&2
        return 1
      }
    fi
    [[ ! -e "$APP_DIR/shared/.release-systemd-state.json" \
      && ! -L "$APP_DIR/shared/.release-systemd-state.json" ]] || {
      public_status failed recovery >&2
      return 1
    }
    if [[ -z "$original_current" ]]; then
      case "$retained_phase" in
        staged|recovery-restored)
          # These phases have no migration uncertainty, but a clean-install
          # receipt still owns the exact initial systemd topology. Prove it
          # immediately before candidate/receipt cleanup.
          verify_initial_systemd_with_fresh_deadline || return 1
          ;;
        migration-pending|migration-failed|migration-applied|previous-switched|\
        current-switched|pointers-switched|activation-pending|services-restarted|\
        nginx-pending|host-smoke-passed|nginx-applied|smoke-passed|\
        systemd-activation-pending|systemd-activated|activation-committed)
          # Restore and verify the receipt-bound baseline before writing the
          # recovery-authorized marker.  If this process dies here, the old
          # uncertain phase remains and the next abort retries restoration.
          restore_initial_systemd_with_fresh_deadline || return 1
          /usr/bin/python3 -I "$TRANSACTION_TOOL" authorize-recovery \
            --state "$TRANSACTION_STATE" \
            --confirm MIGRATION_NOT_REVERSED >/dev/null 2>/dev/null || return 1
          ;;
        recovery-authorized)
          # An earlier abort may have durably authorized recovery and then
          # died before filesystem cleanup.  Never skip the systemd proof.
          verify_initial_systemd_with_fresh_deadline || return 1
          ;;
      esac
    else
      case "$retained_phase" in
        migration-pending|migration-failed|migration-applied|activation-pending|\
        services-restarted|nginx-pending|nginx-applied|smoke-passed|\
        systemd-activation-pending|systemd-activated|activation-committed)
          public_status failed recovery >&2
          return 1
          ;;
      esac
    fi
    if [[ -n "$original_current" ]]; then
      load_recorded_service_state || return 1
      case "$retained_phase" in
        recovery-restored)
          ;;
        filesystem-restored-services-pending)
          ;;
        *)
          /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
            --retain --service-pending --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
          ;;
      esac
      if [[ "$(transaction_json | json_field phase)" == "filesystem-restored-services-pending" ]]; then
        restore_recorded_services || return 1
        /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
          --state "$TRANSACTION_STATE" \
          --expected filesystem-restored-services-pending \
          --phase recovery-restored >/dev/null 2>/dev/null || return 1
      fi
    else
      /usr/bin/python3 -I "$TRANSACTION_TOOL" validate-service-snapshot \
        --state "$TRANSACTION_STATE" --require optional >/dev/null 2>/dev/null || return 1
      /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
        --retain --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
    fi
    /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
      --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
    clear_quiesce_receipt || return 1
    public_status passed abort >&2
    return 0
  fi
  if [[ -z "$original_current" ]]; then
    original_current="$original_previous"
  fi
  case "$retained_phase" in
    migration-pending|migration-failed|migration-applied|previous-switched|\
    current-switched|pointers-switched|activation-pending|services-restarted|\
    nginx-pending|host-smoke-passed|nginx-applied|smoke-passed|\
    systemd-activation-pending|systemd-activated|activation-committed)
      # Pointer/topology evidence cannot establish database rollback. Every
      # migration-uncertain phase requires the explicit operator confirmation.
      /usr/bin/python3 -I "$TRANSACTION_TOOL" authorize-recovery \
        --state "$TRANSACTION_STATE" \
        --confirm MIGRATION_NOT_REVERSED >/dev/null 2>/dev/null
      ;;
    prepared|venv-transitioned|snapshot-placed|staged|recovery-authorized|recovery-restored)
      # These phases are outside the migration-uncertain set and need no
      # migration rollback confirmation.
      ;;
    *)
    public_status failed recovery >&2
      return 1
      ;;
  esac
  /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
    --retain \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1

  # The transaction tool has restored and identity-checked the original
  # pointers/venv. Restore unit files and Nginx without an unconditional
  # restart, then bring back only the units that were active before quiesce.
  # A missing or changed snapshot therefore fails closed with the receipt
  # retained instead of guessing which services should be started.
  TRANSACTION_JSON="$(transaction_json)"
  if [[ "$(printf '%s' "$TRANSACTION_JSON" | json_field phase)" != "recovery-restored" ]]; then
    public_status failed recovery >&2
    return 1
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" verify-original \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  # Load the immutable snapshot before restoring the runtime.  The retained
  # transaction is the only authority for the exact enabled/active states;
  # do not let the abort path reach systemd with an empty in-memory snapshot.
  load_recorded_service_state || return 1
  restore_previous_runtime "$original_current" || return 1
  # The pointer check above protects the first recovery step; repeat it after
  # restoring units/Nginx so a concurrent pointer drift cannot authorize a
  # service start. The transaction tool also rechecks the recorded venv
  # identities at this boundary.
  /usr/bin/python3 -I "$TRANSACTION_TOOL" recover \
    --retain \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  restore_recorded_services || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete-recovery \
    --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || return 1
  clear_quiesce_receipt || return 1
  public_status passed abort >&2
}

abort_quiesce_receipt() {
  load_quiesce_service_state || return 1
  verify_quiesce_receipt || return 1
  restore_snapshot_runtime "$(original_current_from_quiesce)" || return 1
  verify_quiesce_receipt || return 1
  /usr/bin/python3 -I "$TRANSACTION_TOOL" abort-quiesce \
    --state "$QUIESCE_STATE" >/dev/null 2>/dev/null || return 1
  public_status passed abort >&2
}

acquire_release_lock

run_release_preflight_quiet() {
  release_preflight "$@"
}

if [[ "$ABORT_RETAINED" -eq 1 ]]; then
  if transaction_exists; then
    abort_retained_release "$(transaction_phase)"
  elif quiesce_receipt_exists; then
    abort_quiesce_receipt
  elif transaction_path_present; then
    public_status failed recovery >&2
    exit 1
  else
    public_status failed recovery >&2
    exit 1
  fi
  platform_release_lock_close
  trap - EXIT
  exit 0
fi

if [[ "$RESUME" -eq 0 ]]; then
  if [[ ! -f "$ARTIFACT" || -L "$ARTIFACT" ]]; then
    public_status failed artifact >&2
    exit 1
  fi
  ARTIFACT="$(readlink -f "$ARTIFACT")"
  case "$(basename "$ARTIFACT")" in
    *.tar.gz)
      CANDIDATE_HINT="$APP_DIR/releases/$(basename "$ARTIFACT" .tar.gz)"
      ;;
    *)
      public_status failed artifact >&2
      exit 1
      ;;
  esac
  CANDIDATE_SOURCE_SHA="${CANDIDATE_SOURCE_SHA:-${PLATFORM_EXPECTED_TARGET_SHA:-}}"
  actual_archive_sha="$(/usr/bin/sha256sum -- "$ARTIFACT" | /usr/bin/awk '{print $1}')" || {
    report_candidate_gate_failure archive_checksum
    public_status failed candidate_gate >&2
    exit 1
  }
  [[ "$actual_archive_sha" == "$CANDIDATE_ARTIFACT_SHA256" ]] || {
    report_candidate_gate_failure archive_checksum
    public_status failed candidate_gate >&2
    exit 1
  }
  if ! verify_candidate_acceptance_binding >/dev/null 2>/dev/null; then
    report_candidate_gate_failure acceptance_binding
    public_status failed candidate_gate >&2
    exit 1
  fi
  if transaction_path_present; then
    public_status failed pending_operation >&2
    exit 3
  fi
  preflight_diagnostic_phase=""
  if preflight_diagnostic_phase="$(
    run_release_preflight_quiet --diagnostic-fd 3 \
      --defer-active-alembic-revision-check \
      --allow-legacy-api-web-transport \
      3>&1 >/dev/null 2>/dev/null |
      /usr/bin/python3 -I -B -c '
import re
import sys

allowed = {
    "release_layout", "canonical_env", "shared_runtime", "rendered_env_verify",
    "dotenv_contract", "edge_policy", "config_contract", "db_warmup",
    "alembic_revision", "verified_backup",
}
marker = re.compile(rb"RELEASE_PREFLIGHT_DIAG schema=1 status=failed phase=([a-z_]+)\n")
found = None
matches = 0
invalid = False
stream = sys.stdin.buffer
while True:
    line = stream.readline(256)
    if not line:
        break
    if len(line) == 256 and not line.endswith(b"\n"):
        invalid = True
        while line and not line.endswith(b"\n"):
            line = stream.readline(256)
        continue
    match = marker.fullmatch(line)
    if match:
        phase = match.group(1).decode("ascii")
        if phase in allowed:
            matches += 1
            found = phase
            if matches > 1:
                invalid = True
        else:
            invalid = True
    else:
        invalid = True
if matches == 1 and not invalid:
    print(found)
')"; then
    :
  else
    preflight_status=$?
    report_candidate_gate_failure quiet_preflight "$preflight_diagnostic_phase"
    public_status failed candidate_gate >&2
    exit "$preflight_status"
  fi
  # The installed host validator has already authenticated and extracted this
  # private bootstrap tree. Check its browser source, active provider and copy
  # reserve before stopping any application writer or creating a receipt.
  bootstrap_release="$BOOTSTRAP_RELEASE"
  bootstrap_slug="$(basename "$ARTIFACT" .tar.gz)"
  bootstrap_source_sha="${PLATFORM_EXPECTED_TARGET_SHA:-}"
  if [[ ! "$bootstrap_source_sha" =~ ^[0-9a-f]{40}$ ]]; then
    bootstrap_source_sha=""
  fi
  preflight_output=""
  if preflight_output="$(/usr/bin/python3 -I -B "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
    preflight --app-dir "$APP_DIR" --release "$bootstrap_release" \
    --bootstrap-slug "$bootstrap_slug" --artifact "$ARTIFACT" \
    --diagnostic-source-sha "$bootstrap_source_sha")"; then
    preflight_status=0
  else
    preflight_status=$?
  fi
  if [[ "$preflight_status" -ne 0 ]]; then
    if [[ "$bootstrap_slug" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$ ]]; then
      preflight_stage="runtime_prepare"
      preflight_stage="$(liveqa_preflight_diagnostic_stage \
        "$preflight_output" "$bootstrap_slug" "$bootstrap_source_sha" || true)"
      [[ -n "$preflight_stage" ]] || preflight_stage="runtime_prepare"
      if [[ "$preflight_stage" == runtime_prepare ]]; then
        printf 'RELEASE_INSTALL_DIAG schema=1 status=failed class=liveqa_runtime stage=runtime_prepare exit_status=1 release_slug=%s\n' \
          "$bootstrap_slug" >&2
      else
        printf 'RELEASE_INSTALL_DIAG schema=1 status=failed class=liveqa_runtime stage=%s source_sha=%s exit_status=1 release_slug=%s\n' \
          "$preflight_stage" "$bootstrap_source_sha" "$bootstrap_slug" >&2
      fi
    fi
    public_status failed liveqa_preflight >&2
    exit 1
  fi
  if ! run_candidate_artifact_preflight; then
    printf 'RELEASE_ALEMBIC_PREFLIGHT schema=1 status=failed reason=candidate_artifact\n' >&2
    public_status failed preflight >&2
    exit 1
  fi
  if ! run_candidate_controller_preflight; then
    public_status failed preflight >&2
    exit 1
  fi
  if [[ "$bootstrap_source_sha" =~ ^[0-9a-f]{40}$ \
    && "$bootstrap_slug" =~ ^gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})$ \
    && "$bootstrap_slug" == "gha-${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${bootstrap_source_sha:0:12}" ]]; then
    TIMING_RELEASE_SLUG="$bootstrap_slug"
    TIMING_RUN_ID="${BASH_REMATCH[1]}"
    TIMING_RUN_ATTEMPT="${BASH_REMATCH[2]}"
    TIMING_SOURCE_SHA="$bootstrap_source_sha"
    TIMING_STATE="$SHARED_DIR/.release-timing-${TIMING_RELEASE_SLUG}.json"
    /usr/bin/python3 -I -B "$TIMING_TOOL" init \
      --state "$TIMING_STATE" --run-id "$TIMING_RUN_ID" \
      --run-attempt "$TIMING_RUN_ATTEMPT" --source-sha "$TIMING_SOURCE_SHA" \
      --release-slug "$TIMING_RELEASE_SLUG" >/dev/null 2>/dev/null || TIMING_STATE=""
  fi
  if [[ "$INITIAL_INSTALL" -ne 1 ]]; then
    # A prior failed monitor result must not first become visible after the
    # public gate closes. Run the exact installed full checker while the
    # current release is still serving; a failing check aborts admission.
    run_health_monitor_admission || {
      public_status failed candidate_gate >&2
      exit 1
    }
  fi
  timing_record quiesce start
  quiesce_runtime_writers
  timing_record quiesce end
  # The candidate installer re-enters through the same pathname-form flock
  # supervisor.  Do not pass a numeric lock FD through the environment: util-
  # linux flock --close treats that value as a pathname and descendants must
  # never inherit the release lock descriptor.
  timing_record stage start
  "$INSTALL_TOOL" --stage-only "$ARTIFACT" "$APP_DIR"
  ensure_public_gate_closed || {
    public_status failed candidate_gate >&2
    exit 1
  }
  timing_record stage end
fi

if ! transaction_exists; then
  if [[ "$RESUME" -eq 1 ]] && quiesce_receipt_exists; then
    public_status failed pending_operation >&2
    exit 3
  fi
  public_status failed pending_operation >&2
  exit 1
fi
TRANSACTION_JSON="$(transaction_json)"
if [[ "$RESUME" -eq 0 ]]; then
  if quiesce_receipt_exists; then
    public_status failed pending_operation >&2
    exit 1
  fi
  load_recorded_service_state
  TRANSACTION_JSON="$(transaction_json)"
fi
CANDIDATE="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_release)"
CANDIDATE_HINT="$CANDIDATE"
CURRENT_BEFORE="$(printf '%s' "$TRANSACTION_JSON" | json_field current_before)"
# The live current pointer may already point at the candidate after a crash
# between promotion and activation. Re-derive the immutable topology from the
# transaction rather than from that mutable pointer.
set_initial_install_from_transaction
if [[ "$INITIAL_INSTALL" -eq 1 && "$(printf '%s' "$TRANSACTION_JSON" | json_field phase)" == "staged" ]]; then
  capture_initial_systemd_baseline || {
    public_status failed systemd >&2
    exit 1
  }
elif [[ "$INITIAL_INSTALL" -eq 1 ]]; then
  validate_initial_systemd_receipt || {
    public_status failed systemd >&2
    exit 1
  }
fi
if [[ -z "$CANDIDATE" || ! -d "$CANDIDATE" || -L "$CANDIDATE" ]]; then
  public_status failed artifact >&2
  exit 1
fi
CANDIDATE="$(readlink -f "$CANDIDATE")"
candidate_slug="$(basename "$CANDIDATE")"
if [[ ! "$candidate_slug" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$ ]]; then
  public_status failed artifact >&2
  exit 1
fi
PUBLIC_RELEASE_SLUG="$candidate_slug"
candidate_sha="$({
  /usr/bin/python3 -I - "$CANDIDATE/RELEASE.json" <<'PY'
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
if [[ -n "$candidate_sha" ]]; then
  PUBLIC_SOURCE_SHA="$candidate_sha"
fi
if [[ "$RESUME" -eq 1 ]]; then
  CANDIDATE_SOURCE_SHA="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_source_sha)"
  CANDIDATE_ARTIFACT_SHA256="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_artifact_sha256)"
  CANDIDATE_CI_RECEIPT_SHA256="$(printf '%s' "$TRANSACTION_JSON" | json_field candidate_ci_receipt_sha256)"
  CANDIDATE_CI_RECEIPT_PATH="$SHARED_DIR/candidate-acceptance/$candidate_slug/$CANDIDATE_CI_RECEIPT_SHA256.json"
  BASELINE_CI_RECEIPT_SHA256="$(printf '%s' "$TRANSACTION_JSON" | json_field baseline_ci_receipt_sha256)"
  BASELINE_COMPATIBILITY_RECEIPT_SHA256="${PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256:-}"
  BASELINE_COMPATIBILITY_RECEIPT_PATH="${PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH:-}"
  BASELINE_CI_RECEIPT_PATH="${PLATFORM_BASELINE_CI_RECEIPT_PATH:-}"
  BASELINE_CI_RECEIPT_PATH="$SHARED_DIR/candidate-acceptance/$(basename -- "$(dirname -- "$BASELINE_CI_RECEIPT_PATH")")/$BASELINE_CI_RECEIPT_SHA256.json"
  recorded_compatibility_sha="$(printf '%s' "$TRANSACTION_JSON" | json_field baseline_compatibility_receipt_sha256)"
  [[ "$recorded_compatibility_sha" == "$BASELINE_COMPATIBILITY_RECEIPT_SHA256" ]] || {
    public_status failed candidate_gate >&2
    exit 1
  }
fi
[[ "$CANDIDATE_SOURCE_SHA" == "$PUBLIC_SOURCE_SHA" ]] || {
  public_status failed candidate_gate >&2
  exit 1
}
verify_candidate_acceptance_binding || exit 1

if [[ -z "$TIMING_STATE" \
  && "$PUBLIC_SOURCE_SHA" =~ ^[0-9a-f]{40}$ \
  && "$PUBLIC_RELEASE_SLUG" =~ ^gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})$ ]]; then
  TIMING_RELEASE_SLUG="$PUBLIC_RELEASE_SLUG"
  TIMING_RUN_ID="${BASH_REMATCH[1]}"
  TIMING_RUN_ATTEMPT="${BASH_REMATCH[2]}"
  TIMING_SOURCE_SHA="$PUBLIC_SOURCE_SHA"
  TIMING_STATE="$SHARED_DIR/.release-timing-${TIMING_RELEASE_SLUG}.json"
  /usr/bin/python3 -I -B "$TIMING_TOOL" init \
    --state "$TIMING_STATE" --run-id "$TIMING_RUN_ID" \
    --run-attempt "$TIMING_RUN_ATTEMPT" --source-sha "$TIMING_SOURCE_SHA" \
    --release-slug "$TIMING_RELEASE_SLUG" >/dev/null 2>/dev/null || TIMING_STATE=""
fi

phase="$(printf '%s' "$TRANSACTION_JSON" | json_field phase)"
if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
  case "$phase" in
    host-smoke-passed)
      gate_state="$(public_gate_receipt_state_for_transaction)" || {
        public_status failed candidate_gate >&2
        exit 1
      }
      if [[ "$gate_state" == opened ]]; then
        /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
          --state "$TRANSACTION_STATE" \
          --expected host-smoke-passed --phase nginx-applied \
          >/dev/null 2>/dev/null || {
            public_status failed candidate_gate >&2
            exit 1
          }
        phase=nginx-applied
      fi
      ;;
    nginx-applied|smoke-passed|activation-committed)
      gate_state="$(public_gate_receipt_state_for_transaction)" || {
        public_status failed candidate_gate >&2
        exit 1
      }
      [[ "$gate_state" == opened ]] || {
        public_status failed candidate_gate >&2
        exit 1
      }
      ;;
  esac
fi
if [[ "$RESUME" -eq 1 \
  || "$phase" != "prepared" ]]; then
  load_recorded_service_state
fi
if [[ "$RESUME" -eq 1 && ( "$phase" == "staged" \
  || "$phase" == "migration-pending" || "$phase" == "migration-failed" ) ]]; then
  live_qa_preflight="$TOOLS_DIR/platform_live_qa_runtime_install.py"
  if [[ -n "$CURRENT_BEFORE" ]] && {
    [[ ! -f "$live_qa_preflight" || -L "$live_qa_preflight" ]] \
      || ! /usr/bin/python3 -I -B "$live_qa_preflight" \
        preflight --app-dir "$APP_DIR" --release "$CANDIDATE" >/dev/null;
  }; then
    public_status failed liveqa_preflight >&2
    exit 1
  fi
  quiesce_runtime_writers
fi

# Re-run the read-only gate while the release lock is held and writers are
# quiesced. This closes the preflight -> stage TOCTOU window before migration.
if [[ "$phase" == "staged" || "$phase" == "migration-pending" || "$phase" == "migration-failed" ]]; then
  release_preflight --defer-active-alembic-revision-check \
    --allow-legacy-api-web-transport \
    >/dev/null 2>/dev/null
  # Validate the source-only browser runtime against the still-active typed
  # provider before migration or pointer promotion. In particular, a changed
  # web lock may require a candidate-owned provider copy and its disk reserve.
  # The installer repeats this check at publication under the same release
  # lock; this early gate keeps an incompatible candidate off current.
  if [[ -n "$CURRENT_BEFORE" ]]; then
    live_qa_preflight="$TOOLS_DIR/platform_live_qa_runtime_install.py"
    if [[ ! -f "$live_qa_preflight" || -L "$live_qa_preflight" ]] \
      || ! "$SHARED_VENV/bin/python" -I -B "$live_qa_preflight" \
        preflight --app-dir "$APP_DIR" --release "$CANDIDATE" >/dev/null; then
      public_status failed liveqa_preflight >&2
      exit 1
    fi
  fi
fi

if [[ "$phase" == "staged" || "$phase" == "migration-pending" || "$phase" == "migration-failed" ]]; then
  timing_record migration start
fi
case "$phase" in
  staged|migration-pending|migration-failed)
    if [[ "$phase" == "staged" ]]; then
      set_phase staged migration-pending
    elif [[ "$phase" == "migration-failed" ]]; then
      :
      set_phase migration-failed migration-pending
    fi
    if run_candidate_controller "$TOOLS_DIR/platform_run_alembic.sh" upgrade head; then
      :
    else
      migration_status="$?"
      set_phase migration-pending migration-failed
      exit "$migration_status"
    fi
    set_phase migration-pending migration-applied
    phase=migration-applied
    ;;
  migration-applied|previous-switched|current-switched|pointers-switched|\
  activation-pending|services-restarted|nginx-pending|host-smoke-passed|nginx-applied|\
  smoke-passed|systemd-activation-pending|systemd-activated|activation-committed)
    ;;
  *)
    public_status failed transaction >&2
    exit 1
    ;;
esac
if [[ "$phase" == "migration-applied" ]]; then
  timing_record migration end
fi

phase="$(transaction_phase)"
if [[ "$phase" == "migration-applied" || "$phase" == "previous-switched" \
  || "$phase" == "current-switched" || "$phase" == "pointers-switched" ]]; then
  timing_record pointer_activation start
fi
case "$phase" in
  migration-applied)
    if [[ -n "$CURRENT_BEFORE" ]]; then
      /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
        --state "$TRANSACTION_STATE" --name previous --target "$CURRENT_BEFORE" \
        >/dev/null 2>/dev/null || exit 1
      # This marker is written between the two independent pointer updates.
      # A retry can therefore distinguish a previous-only move from a fully
      # promoted pair without guessing from the live filesystem.
      set_phase migration-applied previous-switched || exit 1
      phase=previous-switched
    else
      /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
        --state "$TRANSACTION_STATE" --name current --target "$CANDIDATE" \
        >/dev/null 2>/dev/null || exit 1
      set_phase migration-applied current-switched || exit 1
      phase=current-switched
    fi
    ;;
esac
case "$phase" in
  previous-switched)
    /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \
      --state "$TRANSACTION_STATE" --name current --target "$CANDIDATE" \
      >/dev/null 2>/dev/null || exit 1
    set_phase previous-switched current-switched || exit 1
    phase=current-switched
    ;;
esac
case "$phase" in
  current-switched)
    set_phase current-switched pointers-switched || exit 1
    phase=pointers-switched
    ;;
esac
if [[ "$phase" == "pointers-switched" || "$phase" == "activation-pending" ]]; then
  timing_record pointer_activation end
fi
case "$phase" in
  pointers-switched)
    set_phase pointers-switched activation-pending || exit 1
    phase=activation-pending
    ;;
esac

if [[ "$phase" == "activation-pending" ]]; then
  # The trusted live-QA payload is part of activation identity. Reconcile it
  # while the canonical release lock is still held, before any post-activation
  # readiness or smoke work can observe the new current release.
  LIVE_QA_RUNTIME_INSTALLER="$TOOLS_DIR/platform_live_qa_runtime_install.py"
  if [[ ! -f "$LIVE_QA_RUNTIME_INSTALLER" || -L "$LIVE_QA_RUNTIME_INSTALLER" ]]; then
    public_status failed liveqa_runtime >&2
    exit 1
  fi
  run_live_qa_reconcile || {
    public_status failed liveqa_runtime >&2
    exit 1
  }
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    # Live-QA publication has its own supervisor-clamped budget. Start the
    # original 120-second initial systemd window only after it succeeds.
    systemd_operation_reset || {
      public_status failed systemd >&2
      exit 1
    }
  fi
  # Unit files are prepared without mutating enablement or activation. A clean
  # first install activates them after API/worker/web readiness and records the
  # durable systemd-activation-pending phase while the public gate is closed.
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    if ! PLATFORM_ENABLE_SYSTEMD_UNITS=0 \
      PLATFORM_SYSTEMD_SOURCE_DIR="$CANDIDATE/deploy/systemd" \
      PLATFORM_DEPLOY_SOURCE_DIR="$CANDIDATE/deploy" \
      run_initial_systemd_candidate "$TOOLS_DIR/platform_install_systemd_units.sh"; then
      report_systemd_candidate_install_failure
      exit 1
    fi
  else
    candidate_env
    if ! PLATFORM_ENABLE_SYSTEMD_UNITS=0 \
      PLATFORM_SYSTEMD_SOURCE_DIR="$CANDIDATE/deploy/systemd" \
      PLATFORM_DEPLOY_SOURCE_DIR="$CANDIDATE/deploy" \
      "$TOOLS_DIR/platform_install_systemd_units.sh" >/dev/null 2>/dev/null; then
      report_systemd_candidate_install_failure
      exit 1
    fi
  fi
  timing_record restart start
  run_systemctl restart deadlock-api deadlock-worker deadlock-web \
    >/dev/null 2>/dev/null
  for service in deadlock-api deadlock-worker deadlock-web; do
    require_unit_state "$service" active || {
      public_status failed service_state >&2
      exit 1
    }
  done
  timing_record restart end
  timing_record readiness start
  wait_for_activation_readiness || {
    public_status failed readiness >&2
    exit 1
  }
  timing_record readiness end
  if [[ "$CLOUDFLARE_TIMER_STATE" == "active" ]]; then
    run_systemctl start deadlock-cloudflare-ips.timer >/dev/null 2>/dev/null
    require_unit_state deadlock-cloudflare-ips.timer active || {
      public_status failed service_state >&2
      exit 1
    }
  fi
  WRITERS_QUIESCED=0
  set_phase activation-pending services-restarted
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    systemd_operation_end
  fi
  phase=services-restarted
fi

if [[ "$phase" == "services-restarted" && "$INITIAL_INSTALL" -eq 1 ]]; then
  set_phase services-restarted systemd-activation-pending
  phase=systemd-activation-pending
fi

if [[ "$phase" == "systemd-activation-pending" ]]; then
  # The receipt was captured and fsynced before migration/pointer activation.
  # Return to that exact baseline before enabling anything so a retry after a
  # partial activation is deterministic and never accumulates enablement.
  systemd_operation_reset || {
    public_status failed systemd >&2
    exit 1
  }
  restore_initial_systemd_baseline || {
    public_status failed systemd >&2
    exit 1
  }
  if ! PLATFORM_ENABLE_SYSTEMD_UNITS=1 \
    PLATFORM_SYSTEMD_SOURCE_DIR="$CANDIDATE/deploy/systemd" \
    PLATFORM_DEPLOY_SOURCE_DIR="$CANDIDATE/deploy" \
    run_initial_systemd_candidate "$TOOLS_DIR/platform_install_systemd_units.sh"; then
    report_systemd_candidate_install_failure
    exit 1
  fi
  run_systemctl restart deadlock-api deadlock-worker deadlock-web \
    >/dev/null 2>/dev/null || {
    public_status failed service_state >&2
    exit 1
  }
  for service in deadlock-api deadlock-worker deadlock-web; do
    require_unit_state "$service" active || {
      public_status failed service_state >&2
      exit 1
    }
    require_unit_enabled "$service" || {
      public_status failed service_state >&2
      exit 1
    }
  done
  for timer in \
    deadlock-maintenance.timer \
    deadlock-logrotate.timer \
    deadlock-cloudflare-ips.timer \
    deadlock-health-monitor.timer; do
    require_unit_enabled "$timer" || {
      public_status failed service_state >&2
      exit 1
    }
    require_unit_state "$timer" active || {
      public_status failed service_state >&2
      exit 1
    }
  done
  wait_for_activation_readiness || {
    public_status failed readiness >&2
    exit 1
  }
  set_phase systemd-activation-pending systemd-activated
  systemd_operation_end
  phase=systemd-activated
fi

if [[ "$phase" == "systemd-activated" ]]; then
  systemd_operation_reset || {
    public_status failed systemd >&2
    exit 1
  }
  verify_initial_systemd_activation || {
    public_status failed systemd >&2
    exit 1
  }
  systemd_operation_end
  phase=systemd-activated
fi

if [[ "$phase" == "systemd-activated" ]]; then
  # Initial-install unit enablement and timer activation are part of the final
  # production configuration. Complete and verify them while public routing is
  # still held by the maintenance gate, then proceed to Nginx staging.
  set_phase systemd-activated nginx-pending || exit 1
  phase=nginx-pending
fi

if [[ "$phase" == "services-restarted" ]]; then
  set_phase services-restarted nginx-pending
  phase=nginx-pending
fi

if [[ "$phase" == "nginx-pending" ]]; then
  # The required operator-retention timer is part of final runtime config.
  # Enable/start it under the still-closed public gate before host proof.
  run_systemctl enable deadlock-operator-storage-retention.timer \
    >/dev/null 2>/dev/null || {
      public_status failed service_state >&2
      exit 1
    }
  require_unit_enabled deadlock-operator-storage-retention.timer || exit 1
  run_systemctl start deadlock-operator-storage-retention.timer \
    >/dev/null 2>/dev/null || {
      public_status failed service_state >&2
      exit 1
    }
  require_unit_state deadlock-operator-storage-retention.timer active || exit 1
fi

if [[ "$phase" == "nginx-pending" ]]; then
  timing_record nginx start
  candidate_env
  # Install the exact candidate Nginx files without reloading. The independent
  # maintenance gate stays closed until syntax, effective config, private
  # origin, final services and read-only host probes all pass.
  "$SHARED_VENV/bin/python" "$TOOLS_DIR/platform_install_nginx.py" \
    --source "$CANDIDATE/deploy/nginx/deadlock-platform.conf" \
    --candidate-root "$CANDIDATE" \
    --main-source "$CANDIDATE/deploy/nginx/nginx.conf" \
    --snippet-source "$CANDIDATE/deploy/nginx/snippets/deadlock-platform-security-headers.conf" \
    --apply --json >/dev/null 2>/dev/null || {
      public_status failed nginx_stage >&2
      exit 1
    }
  expected_current="${CURRENT_BEFORE:-none}"
  expected_previous="$(printf '%s' "$TRANSACTION_JSON" | json_field previous_before)"
  expected_previous="${expected_previous:-none}"
  if stage_gate_output="$(/usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" stage-candidate-public \
    --app-dir "$APP_DIR" --expected-current "$expected_current" \
    --expected-previous "$expected_previous" \
    --candidate-release "$CANDIDATE" --transaction-state "$TRANSACTION_STATE" \
    --receipt "$SHARED_DIR/.release-public-gate.json" --drain-timeout-seconds 120 \
    --diagnostic 2>&1)"; then
    :
  else
    forward_public_gate_stage_diagnostic "$stage_gate_output"
      public_status failed candidate_gate >&2
      exit 1
  fi
  /usr/bin/python3 -I "$TRANSACTION_TOOL" record-candidate-public-stage \
    --state "$TRANSACTION_STATE" \
    --stage-receipt "$SHARED_DIR/.release-public-gate-stage.json" \
    --gate-receipt "$SHARED_DIR/.release-public-gate.json" >/dev/null 2>/dev/null || {
      public_status failed candidate_gate >&2
      exit 1
    }
  timing_record nginx end
  phase=nginx-pending
fi

if [[ "$phase" == "nginx-pending" ]]; then
  timing_record smoke start
  "$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5 300 \
    "$SHARED_VENV/bin/python" "$TOOLS_DIR/platform_candidate_host_smoke.py" \
    --app-dir "$APP_DIR" --candidate-release "$CANDIDATE" \
    --transaction-state "$TRANSACTION_STATE" \
    --gate-receipt "$SHARED_DIR/.release-public-gate.json" \
    --stage-receipt "$SHARED_DIR/.release-public-gate-stage.json" \
    --output "$SHARED_DIR/.candidate-host-gate.json" \
    --expected-csp-mode "$EXPECTED_CSP_MODE" >/dev/null 2>/dev/null || {
      public_status failed candidate_host_smoke >&2
      exit 1
    }
  /usr/bin/python3 -I "$TRANSACTION_TOOL" record-candidate-host-pass \
    --state "$TRANSACTION_STATE" --proof "$SHARED_DIR/.candidate-host-gate.json" \
    --stage-receipt "$SHARED_DIR/.release-public-gate-stage.json" \
    --gate-receipt "$SHARED_DIR/.release-public-gate.json" >/dev/null 2>/dev/null || {
      public_status failed candidate_gate >&2
      exit 1
    }
  phase=host-smoke-passed
fi

if [[ "$phase" == "host-smoke-passed" ]]; then
  gate_state="$(public_gate_receipt_state_for_transaction)" || {
    public_status failed candidate_gate >&2
    exit 1
  }
  case "$gate_state" in
    closed)
      # The full monitor is run synchronously after smoke while the release
      # lock is held and before any public-open mutation. Its exact fresh
      # systemd invocation must succeed; a timer's maintenance-window failure
      # is never accepted as current health.
      run_health_monitor_preopen || {
        public_status failed candidate_gate >&2
        exit 1
      }
      ;;
    opened)
      # A retry may resume after the gate opened but before the transaction
      # phase advanced. open_gate revalidates the final runtime state and
      # re-closes on any failed proof.
      ;;
    *)
      public_status failed candidate_gate >&2
      exit 1
      ;;
  esac
  expected_current="${CURRENT_BEFORE:-none}"
  expected_previous="$(printf '%s' "$TRANSACTION_JSON" | json_field previous_before)"
  expected_previous="${expected_previous:-none}"
  /usr/bin/python3 -I -B "$PUBLIC_GATE_TOOL" open \
    --app-dir "$APP_DIR" --expected-current "$expected_current" \
    --expected-previous "$expected_previous" --candidate-release "$CANDIDATE" \
    --transaction-state "$TRANSACTION_STATE" \
    --receipt "$SHARED_DIR/.release-public-gate.json" \
    --candidate-pass-receipt "$SHARED_DIR/.candidate-host-gate.json" \
    --drain-timeout-seconds 120 >/dev/null 2>/dev/null || {
      public_status failed candidate_gate >&2
      exit 1
    }
  /usr/bin/python3 -I "$TRANSACTION_TOOL" phase \
    --state "$TRANSACTION_STATE" --expected host-smoke-passed --phase nginx-applied \
    >/dev/null 2>/dev/null || exit 1
  phase=nginx-applied
fi

if [[ "$phase" == "nginx-applied" ]]; then
  # This GET-only public-edge monitor reports convergence after publication.
  # It is bounded and cannot change the result of the committed release.
  if "$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5 45 \
    "$SHARED_VENV/bin/python" "$TOOLS_DIR/platform_deploy_smoke.py" \
    --edge-origin "$PUBLIC_EDGE_ORIGIN" \
    --expected-csp-mode "$EXPECTED_CSP_MODE" \
    --edge-monitor-only >/dev/null 2>/dev/null; then
    edge_monitor_status=passed
  else
    edge_monitor_status=failed
  fi
  printf 'RELEASE_EDGE_MONITOR schema=1 status=%s release_slug=%s source_sha=%s\n' \
    "$edge_monitor_status" "$PUBLIC_RELEASE_SLUG" "$PUBLIC_SOURCE_SHA"
  set_phase nginx-applied smoke-passed
  phase=smoke-passed
  timing_record smoke end
fi

if [[ "$phase" == "smoke-passed" ]]; then
  set_phase smoke-passed activation-committed
  phase=activation-committed
fi


if [[ "$phase" == "activation-committed" ]]; then
  if [[ "$INITIAL_INSTALL" -eq 1 ]]; then
    gate_state="$(public_gate_receipt_state_for_transaction)" || {
      public_status failed candidate_gate >&2
      exit 1
    }
    [[ "$gate_state" == opened ]] || {
      public_status failed candidate_gate >&2
      exit 1
    }
  fi
  timing_record commit start
  systemd_operation_reset || {
    public_status failed systemd >&2
    exit 1
  }
  verify_initial_systemd_activation || {
    public_status failed systemd >&2
    exit 1
  }
  systemd_operation_end
  clear_quiesce_receipt
  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete --state "$TRANSACTION_STATE"
  timing_record commit end

fi

TIMING_MARKER=""
if [[ -n "$TIMING_STATE" && -f "$TIMING_STATE" && ! -L "$TIMING_STATE" ]]; then
  TIMING_EXPORTED=1
  TIMING_MARKER="$(/usr/bin/python3 -I -B "$TIMING_TOOL" export \
    --state "$TIMING_STATE" --run-id "$TIMING_RUN_ID" \
    --run-attempt "$TIMING_RUN_ATTEMPT" --source-sha "$TIMING_SOURCE_SHA" \
    --release-slug "$TIMING_RELEASE_SLUG" --outcome passed 2>/dev/null || true)"
fi
platform_release_lock_close
trap - EXIT
[[ -z "$TIMING_MARKER" ]] || printf '%s\n' "$TIMING_MARKER"
if [[ -n "${TIMING_STATE:-}" && -n "${TIMING_RUN_ID:-}" \
  && "${TIMING_EXPORTED:-0}" != 1 && -f "$TIMING_STATE" && ! -L "$TIMING_STATE" ]]; then
  TIMING_EXPORTED=1
  /usr/bin/python3 -I -B "$TIMING_TOOL" export \
    --state "$TIMING_STATE" --run-id "$TIMING_RUN_ID" \
    --run-attempt "$TIMING_RUN_ATTEMPT" --source-sha "$TIMING_SOURCE_SHA" \
    --release-slug "$TIMING_RELEASE_SLUG" --outcome passed >&1 || true
fi
printf 'RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment release_slug=%s source_sha=%s\n' \
  "$PUBLIC_RELEASE_SLUG" "$PUBLIC_SOURCE_SHA"
