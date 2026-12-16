#!/usr/bin/env bash
set +x

# Root-side production deployment supervisor. The workflow reaches this
# helper through the fixed remote dispatcher, never through SSH shell text.
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
# Explicit ``-B`` flags below are the primary contract.  Keep this defense
# for nested non-isolated helpers as well, so no Python child writes into the
# root-owned immutable generation.
export PYTHONDONTWRITEBYTECODE=1
NGINX_BIN="/usr/sbin/nginx"
NGINX_TIMEOUT_BIN="/usr/bin/timeout"
NGINX_CONFIG_TIMEOUT_SECONDS=30
SYSTEMCTL_BIN="/usr/bin/systemctl"
SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"
SYSTEMCTL_TIMEOUT_SECONDS=30

invalid_input() {
  printf '%s\n' 'ERROR: deployment input is invalid' >&2
  exit 2
}

if (( $# != 5 && $# != 7 && $# != 8 && $# != 9 && $# != 19 )); then
  invalid_input
fi
target_sha="$1"
release_slug="$2"
deploy_mode="$3"
artifact_dir="$4"
runtime_profile="$5"
host_tools_sha=""
host_manifest_sha=""
host_capabilities_sha=""
baseline_identity_b64=""
expected_runtime_profile=""
candidate_gate_receipt_path=""
candidate_gate_receipt_sha256=""
candidate_archive_sha256=""
baseline_gate_receipt_path=""
baseline_gate_receipt_sha256=""
baseline_archive_sha256=""
baseline_source_sha=""
baseline_release_slug=""
baseline_compatibility_receipt_path=""
baseline_compatibility_receipt_sha256=""
if (( $# == 7 )) && [[ "$deploy_mode" == "profile-switch" ]]; then
  expected_runtime_profile="$6"
  host_tools_sha="$7"
elif (( $# == 8 )); then
  host_tools_sha="$6"
  host_manifest_sha="$7"
  host_capabilities_sha="$8"
elif (( $# == 9 )); then
  host_tools_sha="$6"
  host_manifest_sha="$7"
  host_capabilities_sha="$8"
  baseline_identity_b64="$9"
elif (( $# == 19 )) && [[ "$deploy_mode" == "deploy" ]]; then
  host_tools_sha="$6"
  host_manifest_sha="$7"
  host_capabilities_sha="$8"
  baseline_identity_b64="$9"
  candidate_gate_receipt_path="${10}"
  candidate_gate_receipt_sha256="${11}"
  candidate_archive_sha256="${12}"
  baseline_gate_receipt_path="${13}"
  baseline_gate_receipt_sha256="${14}"
  baseline_archive_sha256="${15}"
  baseline_source_sha="${16}"
  baseline_release_slug="${17}"
  baseline_compatibility_receipt_path="${18}"
  baseline_compatibility_receipt_sha256="${19}"
fi

runtime=/opt/oldsparky/platform
current="$runtime/current"
host_tools_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
artifact_path=""
provenance_path="$artifact_dir/RELEASE.provenance.json"
bootstrap_dir=""
artifact_cleanup_owned=0
artifact_identity_before_lock=""
artifact_identity_owned=""

failure_class="preflight"
failure_phase="preflight"
failure_reason="internal"
failure_lock_stage=""
candidate_diag_state=""
candidate_diag_reason=""
candidate_install_class=""
candidate_install_stage=""
candidate_install_exit_status=""
TIMING_MARKER_PATH=""

set_failure_context() {
  failure_class="$1"
  failure_phase="$2"
  failure_reason="$3"
  failure_lock_stage=""
}

set_lock_failure_context() {
  failure_class="preflight"
  failure_phase="preflight"
  failure_reason="lock"
  failure_lock_stage="$1"
}

apply_shared_env_profile() {
  # The remote dispatcher accepts only the fixed RELEASE_DEPLOY marker on
  # stdout. Keep the helper's human-readable summary off that protocol stream;
  # preserve stderr and its exit status for failure handling. Always select
  # the heap metrics key so static-8 activates it and every other profile,
  # including baseline restoration, writes its reviewed value. The renderer
  # keeps this web-only setting out of the API environment.
  "$runtime/shared/venv/bin/python" -B \
    "$host_tools_dir/platform_configure_shared_env.py" "$@" \
    --only PLATFORM_SSR_HEAP_METRICS_ENABLED >/dev/null
}

run_nginx_config_test() {
  "$NGINX_TIMEOUT_BIN" --foreground --signal=TERM --kill-after=5s \
    "${NGINX_CONFIG_TIMEOUT_SECONDS}s" "$NGINX_BIN" -t
}

run_systemctl() {
  "$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5s \
    "${SYSTEMCTL_TIMEOUT_SECONDS}s" "$SYSTEMCTL_BIN" "$@"
}

service_is_active() {
  local service="$1" output status
  if output="$(run_systemctl is-active "$service" 2>/dev/null)"; then
    status=0
  else
    status=$?
  fi
  case "$status:$output" in
    0:active) return 0 ;;
    3:inactive) return 3 ;;
    *) return 4 ;;
  esac
}

verify_candidate_gate_file() {
  local path="$1" expected_sha="$2" metadata actual
  [[ "$expected_sha" =~ ^[0-9a-f]{64}$ ]] || return 1
  metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%s' -- "$path" 2>/dev/null)" || return 1
  [[ "$metadata" =~ ^"regular file":0:0:1:600:([1-9][0-9]*)$ ]] || return 1
  (( BASH_REMATCH[1] <= 1000000 )) || return 1
  actual="$(/usr/bin/sha256sum -- "$path" 2>/dev/null)" || return 1
  [[ "${actual%% *}" == "$expected_sha" ]] || return 1
  [[ "$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%s' -- "$path" 2>/dev/null)" == "$metadata" ]]
}

emit_failure_marker() {
  local marker="RELEASE_DEPLOY schema=1 status=failed class=$failure_class phase=$failure_phase reason=$failure_reason"
  if [[ -n "$failure_lock_stage" ]]; then
    marker+=" lock_stage=$failure_lock_stage"
  fi
  if [[ "$failure_class:$failure_phase:$failure_reason" == "deployment:candidate:activation_failed" \
    && -n "$candidate_diag_state" ]]; then
    marker+=" candidate_diag_state=$candidate_diag_state candidate_diag_reason=$candidate_diag_reason"
    marker+=" candidate_class=$candidate_install_class candidate_stage=$candidate_install_stage"
    marker+=" candidate_exit_status=$candidate_install_exit_status"
  fi
  printf '%s release_slug=%s source_sha=%s\n' "$marker" "$release_slug" "$target_sha"
  emit_timing_marker
}

emit_timing_marker() {
  local metadata marker
  [[ -n "$TIMING_MARKER_PATH" ]] || return 0
  metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%s' -- "$TIMING_MARKER_PATH" 2>/dev/null || true)"
  [[ "$metadata" =~ ^'regular file':0:0:1:600:([1-9][0-9]*)$ \
    && "${BASH_REMATCH[1]}" -le 32768 ]] || return 0
  marker="$(< "$TIMING_MARKER_PATH")"
  if [[ "$marker" =~ ^RELEASE_PHASE_TIMING\ schema=1\ payload_b64=([A-Za-z0-9+/]+={0,2})$ \
    && "${#marker}" -le 32768 ]]; then
    printf '%s\n' "$marker"
  fi
}

fail() {
  # Failure detail remains private machine state. The runner only
  # accepts the fixed, token-only RELEASE_DEPLOY line below.
  printf '%s\n' 'ERROR: deployment failed' >&2
  emit_failure_marker
  exit 1
}

fail_with_status() {
  local exit_status="$1"
  printf '%s\n' 'ERROR: deployment failed' >&2
  emit_failure_marker
  exit "$exit_status"
}

validate_systemctl_binary() {
  [[ -f "$SYSTEMCTL_BIN" && ! -L "$SYSTEMCTL_BIN" ]] \
    || fail "trusted systemctl binary is unavailable"
  [[ "$(/usr/bin/stat -c '%F:%u:%g:%h:%a' -- "$SYSTEMCTL_BIN" 2>/dev/null)" \
    == "regular file:0:0:1:755" ]] \
    || fail "trusted systemctl binary metadata is unsafe"
  [[ "$(/usr/bin/readlink -f -- "$SYSTEMCTL_BIN" 2>/dev/null)" == "$SYSTEMCTL_BIN" ]] \
    || fail "trusted systemctl binary resolves through a link"
}

artifact_identity_snapshot() {
  local directory="$1" marker="$1/.old-sparky-platform-artifact-owner"
  local directory_metadata marker_metadata marker_content parent_metadata
  local directory_device directory_inode expected_marker_content
  [[ "$directory" =~ ^/tmp/old-sparky-platform-artifact-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}$ ]] \
    || return 1
  [[ -d "$directory" && ! -L "$directory" ]] || return 1
  [[ "$(/usr/bin/stat -c '%F:%u' -- / 2>/dev/null)" == "directory:0" ]] \
    || return 1
  [[ "$(/usr/bin/stat -c '%F:%u:%g:%a' -- /tmp 2>/dev/null)" == "directory:0:0:1777" ]] \
    || return 1
  directory_metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%d:%i' -- "$directory" 2>/dev/null)" \
    || return 1
  [[ "$directory_metadata" =~ ^directory:0:0:[2-9][0-9]*:700:[0-9]+:[0-9]+$ ]] \
    || return 1
  directory_inode="${directory_metadata##*:}"
  directory_device="${directory_metadata%:*}"
  directory_device="${directory_device##*:}"
  expected_marker_content="platform_prepare_artifact_dir schema=1 dev=$directory_device ino=$directory_inode"
  parent_metadata="$(/usr/bin/stat -c '%F:%u:%g:%a:%d:%i' -- /tmp 2>/dev/null)" \
    || return 1
  [[ "$parent_metadata" == directory:0:0:1777:* ]] || return 1
  [[ -f "$marker" && ! -L "$marker" ]] || return 1
  marker_metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%d:%i:%s' -- "$marker" 2>/dev/null)" \
    || return 1
  [[ "$marker_metadata" =~ ^"regular file":0:0:1:600:[0-9]+:[0-9]+:([1-9][0-9]*)$ ]] \
    || return 1
  marker_content="$(/usr/bin/cat -- "$marker" 2>/dev/null)" || return 1
  [[ "$marker_content" == "$expected_marker_content" ]] || return 1
  [[ "$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%d:%i:%s' -- "$marker" 2>/dev/null)" \
    == "$marker_metadata" ]] || return 1
  [[ "$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%d:%i' -- "$directory" 2>/dev/null)" \
    == "$directory_metadata" ]] || return 1
  printf '%s|%s|%s\n' "$directory_metadata" "$marker_metadata" "$parent_metadata"
}

cleanup() {
  local cleanup_rc=$?
  trap - EXIT
  set +e
  if (( artifact_cleanup_owned == 1 )); then
    local current_artifact_identity=""
    current_artifact_identity="$(artifact_identity_snapshot "$artifact_dir" 2>/dev/null || true)"
    if [[ -n "$current_artifact_identity" \
      && "$current_artifact_identity" == "$artifact_identity_owned" ]]; then
      rm -rf -- "$artifact_dir" || cleanup_rc=1
    else
      # The dispatcher-created directory was replaced, relinked or otherwise
      # lost its immutable identity.  Never broaden cleanup to a new path.
      cleanup_rc=1
    fi
  fi
  if [[ -n "$bootstrap_dir" && -d "$bootstrap_dir" && ! -L "$bootstrap_dir" ]]; then
    rm -rf -- "$bootstrap_dir" || cleanup_rc=1
  fi
  if declare -F platform_retained_load_lock_close >/dev/null 2>&1; then
    platform_retained_load_lock_close
  fi
  if declare -F platform_release_lock_close >/dev/null 2>&1; then
    platform_release_lock_close
  fi
  exit "$cleanup_rc"
}

[[ "$target_sha" =~ ^[0-9a-f]{40}$ ]] || invalid_input
[[ "$release_slug" =~ ^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}$ ]] || invalid_input
[[ "$release_slug" == *"-${target_sha:0:12}" ]] || invalid_input
[[ "$artifact_dir" =~ ^/tmp/old-sparky-platform-artifact-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}$ ]] || invalid_input
artifact_run_id="${artifact_dir##*/old-sparky-platform-artifact-}"
artifact_run_id="${artifact_run_id%%-*}"
artifact_attempt="${artifact_dir##*-}"
[[ "$release_slug" == "gha-${artifact_run_id}-${artifact_attempt}-${target_sha:0:12}" ]] \
  || invalid_input
case "$deploy_mode" in
  preflight|deploy|profile-switch) ;;
  *) invalid_input ;;
esac
if [[ "$deploy_mode" == "deploy" && $# -ne 19 ]]; then
  invalid_input
fi
case "$runtime_profile" in
  baseline|ready-vote-static-4|ready-vote-static-6|ready-vote-static-8|ready-vote-cprofile|ready-vote-static-12|ready-vote-static-16|ready-vote-adaptive-v2|api-3x16|api-1x48|read-mix-cprofile|authenticated-read-admission-32|authenticated-read-admission-24x8|authenticated-read-admission-24x8-native|pool-pre-ping-off|web-ssr-diagnostics|web-ssr-native-transport|web-ssr-workers-2|uvicorn-classic|uvicorn-optimized|api-pool-12|api-pool-16|api-pool-20|api-pool-24) ;;
  *) invalid_input ;;
esac
if [[ "$deploy_mode" == "profile-switch" ]]; then
  [[ "$expected_runtime_profile" =~ ^authenticated-read-admission-24x8(-native)?$ ]] \
    || invalid_input
  [[ "$runtime_profile" =~ ^authenticated-read-admission-24x8(-native)?$ ]] \
    || invalid_input
  [[ "$expected_runtime_profile" != "$runtime_profile" ]] || invalid_input
  [[ "$host_tools_sha" =~ ^[0-9a-f]{40}$ ]] || invalid_input
  [[ "$host_tools_dir" == "/opt/oldsparky/platform/shared/host-tools/$host_tools_sha" ]] \
    || invalid_input
  [[ ! -e "$artifact_dir" && ! -L "$artifact_dir" ]] || invalid_input
fi

validate_systemctl_binary

if [[ -e "$artifact_dir" || -L "$artifact_dir" ]]; then
  artifact_identity_before_lock="$(artifact_identity_snapshot "$artifact_dir" 2>/dev/null || true)"
  [[ -n "$artifact_identity_before_lock" ]] || invalid_input
fi

restart_web_and_wait() {
  if ! run_systemctl restart deadlock-web; then
    if [[ "${profile_switch_recoverable:-0}" == "1" ]]; then
      return 1
    fi
    fail "deadlock-web restart failed after runtime profile"
  fi
  for _ in $(seq 1 30); do
    if service_is_active deadlock-web \
      && curl --fail --silent --show-error --max-time 2 \
        http://127.0.0.1:3000/ >/dev/null; then
      return 0
    fi
    sleep 1
  done
  if [[ "${profile_switch_recoverable:-0}" == "1" ]]; then
    return 1
  fi
  fail "deadlock-web did not recover after runtime profile"
}

check_runtime_profile_identity() {
  local selected_profile="$1" report
  report="$(
    "$runtime/shared/venv/bin/python" -B \
      "$host_tools_dir/platform_configure_shared_env.py" \
      --profile "$selected_profile" \
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_ENABLED \
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_CONCURRENCY \
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_MAX_WAITERS \
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_WAIT_TIMEOUT_MS \
      --only PLATFORM_API_WORKERS \
      --only PLATFORM_DB_POOL_SIZE \
      --only PLATFORM_DB_MAX_OVERFLOW \
      --only PLATFORM_DB_CONNECTION_BUDGET \
      --only PLATFORM_WEB_WORKERS \
      --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT \
      --only PLATFORM_WORKER_CONCURRENCY \
      --only PLATFORM_WORKER_DB_POOL_SIZE \
      --only PLATFORM_COOKIE_SECURE \
      --json 2>/dev/null
  )" || return 1
  /usr/bin/python3.12 -I -B - \
    "$selected_profile" "$report" \
    "$runtime/shared/.env.platform" "$runtime/shared/env/worker.env" <<'PY'
import json
from pathlib import Path
import stat
import sys

WORKER_POOL_KEY = "PLATFORM_WORKER_DB_POOL_SIZE"
# The application setting defaults to 2; do not materialize that omitted env key.
WORKER_POOL_DEFAULT = "2"

def values_for(path):
    target = Path(path)
    metadata = target.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise SystemExit(1)
    values = []
    with target.open("r", encoding="utf-8") as stream:
        for raw_line in stream:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == WORKER_POOL_KEY:
                values.append(value.strip().strip("'\""))
    return values

try:
    profile, raw, canonical_path, worker_env_path = sys.argv[1:]
    report = json.loads(raw)
except (IndexError, json.JSONDecodeError, ValueError):
    raise SystemExit(1)
try:
    canonical_worker_pool = values_for(canonical_path)
    worker_env_pool = values_for(worker_env_path)
except (OSError, UnicodeError):
    raise SystemExit(1)
if (
    len(canonical_worker_pool) > 1
    or len(worker_env_pool) > 1
    or any(value != WORKER_POOL_DEFAULT for value in canonical_worker_pool)
    or any(value != WORKER_POOL_DEFAULT for value in worker_env_pool)
):
    raise SystemExit(1)
expected_changed_keys = (
    [WORKER_POOL_KEY] if not canonical_worker_pool else []
)
if (
    not isinstance(report, dict)
    or report.get("ok") is not True
    or report.get("mode") != "dry-run"
    or report.get("profile") != profile
    or type(report.get("changed_count")) is not int
    or report.get("changed_keys") != expected_changed_keys
    or report.get("changed_count") != len(expected_changed_keys)
):
    raise SystemExit(1)
PY
}

verify_active_profile_switch_identity() {
  /usr/bin/python3.12 -I -B - \
    "$runtime" "$current" "$target_sha" "$host_tools_sha" "$host_tools_dir" <<'PY'
import json
from pathlib import Path
import re
import stat
import sys

runtime_root, current, expected_source, expected_tools, tools_dir = map(Path, sys.argv[1:])
try:
    pointer = current.lstat()
    release = current.resolve(strict=True)
    releases = current.parent / "releases"
    release_json = release / "RELEASE.json"
    metadata = release_json.lstat()
    if (
        not stat.S_ISLNK(pointer.st_mode)
        or not stat.S_ISDIR(release.lstat().st_mode)
        or release.parent != releases.resolve(strict=True)
        or not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) not in {0o444, 0o644}
        or metadata.st_size > 64 * 1024
    ):
        raise SystemExit(1)
    receipt = json.loads(release_json.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict) or (
        receipt.get("source_git_commit") != str(expected_source)
        or receipt.get("release_slug") != release.name
        or re.fullmatch(r"[0-9a-f]{40}", str(expected_tools)) is None
        or tools_dir != runtime_root / "shared/host-tools" / str(expected_tools)
    ):
        raise SystemExit(1)
    pin_path = release / "contracts/host_tools_pin.json"
    pin_metadata = pin_path.lstat()
    if (
        not stat.S_ISREG(pin_metadata.st_mode)
        or stat.S_ISLNK(pin_metadata.st_mode)
        or pin_metadata.st_uid != 0
        or pin_metadata.st_gid != 0
        or pin_metadata.st_nlink != 1
        or stat.S_IMODE(pin_metadata.st_mode) not in {0o444, 0o644}
        or pin_metadata.st_size > 64 * 1024
    ):
        raise SystemExit(1)
    pin = json.loads(pin_path.read_text(encoding="utf-8"))
    if not isinstance(pin, dict) or (
        pin.get("schema") != 1
        or pin.get("repository") != "StrayForest/old_sparky"
        or pin.get("host_tools_sha") != str(expected_tools)
    ):
        raise SystemExit(1)
except (OSError, json.JSONDecodeError, TypeError, ValueError):
    raise SystemExit(1)
PY
}

run_profile_switch() {
  local old_profile="$expected_runtime_profile" new_profile="$runtime_profile"
  local api_pid_before worker_pid_before api_env_digest worker_env_digest
  local web_env="$runtime/shared/env/web.env"
  local old_transport="fetch" new_transport="fetch" env_path
  [[ "$old_profile" == authenticated-read-admission-24x8-native ]] && old_transport="node"
  [[ "$new_profile" == authenticated-read-admission-24x8-native ]] && new_transport="node"
  set_failure_context deployment readiness runtime_profile_failed

  [[ ! -e "$runtime/shared/.release-operation.json" && ! -L "$runtime/shared/.release-operation.json" ]] \
    || fail "a release operation is pending"
  platform_release_lock_supervisor_holds \
    && platform_retained_load_lock_supervisor_holds \
    || fail "profile switch lost its exclusive operation locks"
  set_failure_context deployment readiness runtime_profile_identity
  verify_active_profile_switch_identity \
    || fail "active app or host-tools identity differs"
  check_runtime_profile_identity "$old_profile" \
    || fail "the actual runtime profile differs from the expected profile"
  for env_path in \
    "$runtime/shared/env/api.env" \
    "$runtime/shared/env/worker.env" \
    "$web_env"; do
    [[ -f "$env_path" && ! -L "$env_path" ]] \
      || fail "a service runtime environment is unavailable"
  done
  grep -qx "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=$old_transport" "$web_env" \
    || fail "the effective web transport differs from the expected profile"
  api_pid_before="$(run_systemctl show --property=MainPID --value deadlock-api.service 2>/dev/null)" \
    || fail "the API process identity is unavailable"
  worker_pid_before="$(run_systemctl show --property=MainPID --value deadlock-worker.service 2>/dev/null)" \
    || fail "the worker process identity is unavailable"
  [[ "$api_pid_before" =~ ^[1-9][0-9]*$ && "$worker_pid_before" =~ ^[1-9][0-9]*$ ]] \
    || fail "the API or worker process identity is invalid"
  api_env_digest="$(/usr/bin/sha256sum -- "$runtime/shared/env/api.env" | /usr/bin/awk '{print $1}')" \
    || fail "the API runtime environment is unavailable"
  worker_env_digest="$(/usr/bin/sha256sum -- "$runtime/shared/env/worker.env" | /usr/bin/awk '{print $1}')" \
    || fail "the worker runtime environment is unavailable"
  [[ "$api_env_digest" =~ ^[0-9a-f]{64}$ && "$worker_env_digest" =~ ^[0-9a-f]{64}$ ]] \
    || fail "the API or worker runtime environment is invalid"

  set_failure_context deployment readiness runtime_profile_failed
  profile_switch_recoverable=1
  if "$runtime/shared/venv/bin/python" -B \
    "$host_tools_dir/platform_configure_shared_env.py" \
    --apply --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
    --profile "$new_profile" --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT --json \
    >/dev/null 2>/dev/null; then
    if restart_web_and_wait \
      && check_runtime_profile_identity "$new_profile" \
      && grep -qx "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=$new_transport" "$web_env" \
      && [[ "$(run_systemctl show --property=MainPID --value deadlock-api.service 2>/dev/null)" == "$api_pid_before" ]] \
      && [[ "$(run_systemctl show --property=MainPID --value deadlock-worker.service 2>/dev/null)" == "$worker_pid_before" ]] \
      && [[ "$(/usr/bin/sha256sum -- "$runtime/shared/env/api.env" | /usr/bin/awk '{print $1}')" == "$api_env_digest" ]] \
      && [[ "$(/usr/bin/sha256sum -- "$runtime/shared/env/worker.env" | /usr/bin/awk '{print $1}')" == "$worker_env_digest" ]]; then
      profile_switch_recoverable=0
      printf 'RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug=%s source_sha=%s\n' \
        "$release_slug" "$target_sha"
      return 0
    fi
  fi

  if "$runtime/shared/venv/bin/python" -B \
      "$host_tools_dir/platform_configure_shared_env.py" \
      --apply --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$old_profile" --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT \
      --json >/dev/null 2>/dev/null \
    && restart_web_and_wait \
    && check_runtime_profile_identity "$old_profile" \
    && grep -qx "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=$old_transport" "$web_env" \
    && [[ "$(run_systemctl show --property=MainPID --value deadlock-api.service 2>/dev/null)" == "$api_pid_before" ]] \
    && [[ "$(run_systemctl show --property=MainPID --value deadlock-worker.service 2>/dev/null)" == "$worker_pid_before" ]] \
    && [[ "$(/usr/bin/sha256sum -- "$runtime/shared/env/api.env" | /usr/bin/awk '{print $1}')" == "$api_env_digest" ]] \
    && [[ "$(/usr/bin/sha256sum -- "$runtime/shared/env/worker.env" | /usr/bin/awk '{print $1}')" == "$worker_env_digest" ]]; then
    profile_switch_recoverable=0
    failure_reason="runtime_profile_restored"
    fail "runtime profile switch failed; prior profile restored"
  fi
  profile_switch_recoverable=0
  fail "runtime profile switch failed; prior profile health could not be verified"
}

restart_api_and_wait() {
  run_systemctl restart deadlock-api || return 1
  for _ in $(seq 1 30); do
    if service_is_active deadlock-api \
      && curl --fail --silent --show-error --max-time 2 \
        http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

[[ "$host_tools_dir" =~ ^/opt/oldsparky/platform/shared/host-tools/[0-9a-f]{40}$ ]] \
  || fail "trusted host-tools generation path is invalid"
[[ -d "$host_tools_dir" && ! -L "$host_tools_dir" ]] \
  || fail "trusted host-tools generation directory is unsafe"
[[ "$(/usr/bin/stat -c '%F:%u:%g:%h:%a' -- "$host_tools_dir" 2>/dev/null)" \
  == "directory:0:0:2:555" ]] \
  || fail "trusted host-tools generation metadata is unsafe"

require_host_helper() {
  local path="$1"
  [[ -f "$path" && ! -L "$path" && -x "$path" ]] || fail "trusted host helper is missing"
  [[ "$(/usr/bin/stat -c '%F:%u:%g:%h:%a' -- "$path" 2>/dev/null)" \
    == "regular file:0:0:1:555" ]] \
    || fail "trusted host helper metadata is unsafe"
}

set_failure_context preflight preflight host_tools_invalid
for host_helper in \
  platform_workflow_remote_dispatch.py \
  platform_workflow_input_guard.py \
  platform_prepare_artifact_dir.py \
  platform_retained_load_export_executor.py \
  platform_cpu_diagnostic_plan.py \
  platform_production_deploy_supervisor.sh \
  platform_release_lock.sh \
  platform_release_preflight.sh \
  platform_validate_release_artifact.py \
  platform_safe_env_exec.py \
  platform_render_service_envs.py \
  platform_validate_edge_policy.py \
  platform_update_cloudflare_ips.py \
  platform_configure_shared_env.py \
  platform_release_deploy.sh \
  platform_release_rollback.sh \
  platform_release_install.sh \
  platform_release_transaction.py \
  platform_release_systemd_state.py \
  platform_release_restore_runtime.sh \
  platform_release_timing.py \
  platform_release_venv_capacity.py \
  platform_validate_wheelhouse.py \
  platform_verify_venv_reuse.py \
  platform_install_nginx.py \
  platform_deploy_smoke.py \
  platform_deploy_smoke_impl.py \
  platform_install_systemd_units.sh \
  platform_prepare_service_user.sh \
  platform_install_logging.sh \
  platform_live_qa_runtime_install.py \
  platform_nginx_public_gate.py \
  platform_candidate_host_smoke.py \
  platform_api_worker_service_recovery.py \
  platform_candidate_acceptance_receipt.py \
  platform_release_active_artifact_proof.py \
  platform_release_recovery_shim.sh \
  platform_release_lock_exec.sh \
  platform_run_alembic.sh \
  platform_release_capture_probe.py \
  platform_runtime_common.sh \
  platform_release_migration_guard.py; do
  require_host_helper "$host_tools_dir/$host_helper"
done
# This shared host-tool member is consumed by the storage, backup and recovery
# workflows.  Validate it as part of the complete pinned generation even
# though deployment failures no longer print its host-state summaries.
require_host_helper "$host_tools_dir/platform_storage_evidence_summary.py"

if (( $# == 8 )); then
  [[ "$host_tools_sha" =~ ^[0-9a-f]{40}$ ]] || invalid_input
  [[ "$host_manifest_sha" =~ ^[0-9a-f]{64}$ ]] || invalid_input
  [[ "$host_capabilities_sha" =~ ^[0-9a-f]{64}$ ]] || invalid_input
  [[ "$host_tools_dir" == "/opt/oldsparky/platform/shared/host-tools/$host_tools_sha" ]] || invalid_input
  host_tools_validation_status=0
  /usr/bin/python3.12 -I -B - \
    "$host_tools_dir" "$host_tools_sha" "$host_manifest_sha" "$host_capabilities_sha" \
    >/dev/null 2>&1 <<'PY' || host_tools_validation_status=$?
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

root, expected_generation, expected_manifest, expected_capabilities = sys.argv[1:]
root = Path(root)
expected_generation = str(expected_generation)
expected_manifest = str(expected_manifest)
expected_capabilities = str(expected_capabilities)
expected_files = {
    "platform_workflow_remote_dispatch.py",
    "platform_workflow_input_guard.py",
    "platform_prepare_artifact_dir.py",
    "platform_retained_load_export_executor.py",
    "platform_cpu_diagnostic_plan.py",
    "platform_production_deploy_supervisor.sh",
    "platform_release_lock.sh",
    "platform_release_preflight.sh",
    "platform_validate_release_artifact.py",
    "platform_safe_env_exec.py",
    "platform_render_service_envs.py",
    "platform_validate_edge_policy.py",
    "platform_update_cloudflare_ips.py",
    "platform_configure_shared_env.py",
    "platform_storage_evidence_summary.py",
    "platform_release_deploy.sh",
    "platform_release_rollback.sh",
    "platform_release_install.sh",
    "platform_release_transaction.py",
    "platform_release_systemd_state.py",
    "platform_release_restore_runtime.sh",
    "platform_release_timing.py",
    "platform_release_venv_capacity.py",
    "platform_validate_wheelhouse.py",
    "platform_verify_venv_reuse.py",
    "platform_install_nginx.py",
    "platform_deploy_smoke.py",
    "platform_deploy_smoke_impl.py",
    "platform_install_systemd_units.sh",
    "platform_prepare_service_user.sh",
    "platform_install_logging.sh",
    "platform_live_qa_runtime_install.py",
    "platform_nginx_public_gate.py",
    "platform_candidate_host_smoke.py",
    "platform_api_worker_service_recovery.py",
    "platform_candidate_acceptance_receipt.py",
    "platform_release_active_artifact_proof.py",
    "platform_release_recovery_shim.sh",
    "platform_release_lock_exec.sh",
    "platform_run_alembic.sh",
    "platform_release_capture_probe.py",
    "platform_runtime_common.sh",
    "platform_release_migration_guard.py",
    "capabilities.txt",
}
if set(path.name for path in root.iterdir()) != expected_files | {"manifest.json"}:
    raise SystemExit(1)
def read_stable(path, mode):
    before = os.lstat(path)
    if (
        not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
        or before.st_uid != 0 or before.st_gid != 0 or before.st_nlink != 1
        or stat.S_IMODE(before.st_mode) != mode or before.st_size > 512 * 1024
    ):
        raise SystemExit(1)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened = os.fstat(fd)
        data = bytearray()
        while len(data) <= 512 * 1024:
            chunk = os.read(fd, min(1024 * 1024, 512 * 1024 + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        final = os.fstat(fd)
        if (
            len(data) != final.st_size or opened.st_ino != final.st_ino
            or opened.st_dev != final.st_dev or opened.st_mode != final.st_mode
            or opened.st_mtime_ns != final.st_mtime_ns or opened.st_ctime_ns != final.st_ctime_ns
        ):
            raise SystemExit(1)
        return bytes(data)
    finally:
        os.close(fd)
manifest_bytes = read_stable(root / "manifest.json", 0o444)
capabilities_bytes = read_stable(root / "capabilities.txt", 0o444)
if hashlib.sha256(manifest_bytes).hexdigest() != expected_manifest:
    raise SystemExit(1)
if hashlib.sha256(capabilities_bytes).hexdigest() != expected_capabilities:
    raise SystemExit(1)
manifest = json.loads(manifest_bytes.decode("utf-8"))
if (
    manifest.get("schema") != 1
    or manifest.get("source_sha") != expected_generation
    or manifest.get("generation") != expected_generation
    or not isinstance(manifest.get("files"), list)
):
    raise SystemExit(1)
records = {record.get("path"): record for record in manifest["files"] if isinstance(record, dict)}
if set(records) != expected_files:
    raise SystemExit(1)
for name, record in records.items():
    mode = 0o444 if name == "capabilities.txt" else 0o555
    data = capabilities_bytes if name == "capabilities.txt" else read_stable(root / name, mode)
    if set(record) != {"path", "sha256", "mode"} or record["mode"] != mode:
        raise SystemExit(1)
    if hashlib.sha256(data).hexdigest() != record["sha256"]:
        raise SystemExit(1)
PY
  if (( host_tools_validation_status != 0 )); then
    fail_with_status "$host_tools_validation_status"
  fi
fi

# Lock order is release -> retained-load.  Both locks use the shared pathname
# supervisors with util-linux `--close`, so this body and every candidate child
# have no release or retained-load lock FD.  Each supervised body revalidates
# the exact exclusive WRITE FLOCK owner in /proc/locks before mutation.
lock_helper="$host_tools_dir/platform_release_lock.sh"
set_lock_failure_context helper_metadata
if [[ ! -f "$lock_helper" || -L "$lock_helper" || ! -x "$lock_helper" ]]; then
  fail "the canonical release lock helper is missing or unsafe"
fi
ORIGINAL_ARGS=("$@")
# shellcheck source=/dev/null
source "$lock_helper"

# Only this production entrypoint waits for scheduled maintenance to release
# the canonical lock. Reuse the shared helper's path, metadata and live-owner
# checks; keep every other release-lock consumer nonblocking.
platform_release_lock_supervise_deploy() {
  platform_release_lock_select_path \
    || return "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE"
  if [[ "${PLATFORM_RELEASE_LOCK_SUPERVISED:-}" == "1" ]]; then
    [[ -z "${PLATFORM_RELEASE_LOCK_FD:-}" ]] \
      || return "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE"
    platform_release_lock_supervisor_holds \
      || return "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE"
    return 0
  fi
  [[ -z "${PLATFORM_RELEASE_LOCK_FD:-}" ]] \
    || return "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE"
  platform_release_lock_prepare \
    || return "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE"
  /usr/bin/env -u PLATFORM_RELEASE_LOCK_FD \
    PLATFORM_RELEASE_LOCK_SUPERVISED=1 \
    /usr/bin/flock -w 120 -E "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE" \
      --close "$PLATFORM_RELEASE_LOCK_PATH" "$0" "$@"
}

set_lock_failure_context release_supervise
platform_release_lock_supervise_deploy "${ORIGINAL_ARGS[@]}" || {
  lock_status=$?
  if [[ "$lock_status" -eq "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE" ]]; then
    fail "another platform release or recovery operation is active"
  fi
  exit "$lock_status"
}
if [[ "${PLATFORM_RELEASE_LOCK_SUPERVISED:-}" != "1" ]]; then
  exit 0
fi
set_lock_failure_context release_open
platform_release_lock_open || fail "the canonical release lock could not be validated"
set_lock_failure_context retained_supervise
if platform_retained_load_lock_supervise "${ORIGINAL_ARGS[@]}"; then
  :
else
  lock_status=$?
  if [[ "$lock_status" -eq "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE" ]]; then
    fail "the retained-load lock supervisor could not be started"
  fi
  # A successfully acquired flock returns its callback body's status.  Let
  # ordinary child failures and their already-validated marker reach the
  # dispatcher without relabeling them as a retained-lock boundary failure.
  exit "$lock_status"
fi
if [[ "${PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED:-}" != "1" ]]; then
  exit 0
fi
set_lock_failure_context retained_open
platform_retained_load_lock_open \
  || fail "the retained-load lock could not be opened or is already held"

if [[ "$deploy_mode" == "deploy" ]]; then
  set_failure_context artifact artifact artifact_missing
  [[ -n "$artifact_identity_before_lock" ]] \
    || fail "CI release artifact directory was not prepared by the dispatcher"
  artifact_identity_owned="$(artifact_identity_snapshot "$artifact_dir" 2>/dev/null || true)"
  [[ -n "$artifact_identity_owned" \
    && "$artifact_identity_owned" == "$artifact_identity_before_lock" ]] \
    || fail "CI release artifact directory identity changed before ownership"
  artifact_cleanup_owned=1
fi
trap cleanup EXIT

set_failure_context preflight preflight environment
test "$(id -u)" -eq 0 || fail "deployment user must be root"
initial_install=0
current_only_install=0
if [[ -L "$current" ]]; then
  if [[ -L "$runtime/previous" ]]; then
    :
  elif [[ ! -e "$runtime/previous" ]]; then
    current_only_install=1
  else
    fail "previous release pointer is unsafe"
  fi
elif [[ ! -e "$current" ]]; then
  [[ ! -e "$runtime/previous" && ! -L "$runtime/previous" ]] \
    || fail "first install cannot have a previous release"
  initial_install=1
else
  fail "current release pointer is unsafe"
fi

if (( initial_install == 0 )); then
  set_failure_context preflight preflight service_state
  for service in deadlock-api deadlock-worker deadlock-web; do
    service_is_active "$service" || fail "$service is not active before deployment"
  done

  set_failure_context preflight preflight nginx_config
  run_nginx_config_test >/dev/null 2>&1 \
    || fail "Nginx configuration validation failed or timed out"
fi

if [[ "$deploy_mode" == "profile-switch" ]]; then
  (( initial_install == 0 )) || fail "profile switch requires an active release"
  run_profile_switch
  exit 0
fi

set_failure_context preflight preflight preflight_failed
preflight_previous_flag=(--require-previous)
active_revision_preflight_flag=()
legacy_api_transport_preflight_flag=(--allow-legacy-api-web-transport)
if [[ "$deploy_mode" == "deploy" ]]; then
  active_revision_preflight_flag=(--defer-active-alembic-revision-check)
fi
if (( initial_install == 1 )); then
  preflight_previous_flag=(--allow-initial-install)
elif (( current_only_install == 1 )); then
  preflight_previous_flag=(--allow-no-previous)
fi
"$host_tools_dir/platform_release_preflight.sh" \
  "${preflight_previous_flag[@]}" \
  "${active_revision_preflight_flag[@]}" \
  "${legacy_api_transport_preflight_flag[@]}" \
  --require-verified-backup \
  --require-edge-parity \
  --backup-max-age-hours 24 >/dev/null 2>/dev/null \
  || fail "production preflight failed"

if [[ "$deploy_mode" == "preflight" ]]; then
  printf 'RELEASE_DEPLOY schema=1 status=passed class=preflight release_slug=%s source_sha=%s\n' \
    "$release_slug" "$target_sha"
  exit 0
fi

[[ "$deploy_mode" == "deploy" ]] || fail "unsupported deployment mode"
if [[ -n "$baseline_identity_b64" ]]; then
  set_failure_context preflight preflight baseline_changed
  [[ "$baseline_identity_b64" =~ ^[A-Za-z0-9+/]{1,4096}={0,2}$ ]] \
    || fail "authenticated release baseline is malformed"
  /usr/bin/python3.12 -I -B \
    "$host_tools_dir/platform_workflow_remote_dispatch.py" \
    host-release-baseline-match "$baseline_identity_b64" >/dev/null 2>&1 \
    || fail "active release identity changed before deployment"
fi
set_failure_context artifact artifact artifact_missing
if [[ ! -d "$artifact_dir" || -L "$artifact_dir" ]]; then
  fail "CI release artifact directory is missing"
fi

if artifact_count="$(find "$artifact_dir" -maxdepth 1 -type f -name '*.tar.gz' -printf 'x\n' | wc -l)"; then
  :
else
  artifact_command_status=$?
  set_failure_context artifact artifact artifact_count_invalid
  fail_with_status "$artifact_command_status"
fi
if [[ "$artifact_count" != "1" ]]; then
  set_failure_context artifact artifact artifact_count_invalid
  fail "CI release artifact count is invalid"
fi
if artifact_path="$(find "$artifact_dir" -maxdepth 1 -type f -name '*.tar.gz' -print -quit)"; then
  :
else
  artifact_command_status=$?
  set_failure_context artifact artifact artifact_missing
  fail_with_status "$artifact_command_status"
fi
[[ -n "$artifact_path" ]] || fail "CI release artifact is missing"
artifact_checksum="$artifact_path.sha256"
if [[ ! -f "$artifact_checksum" || -L "$artifact_checksum" ]]; then
  set_failure_context artifact artifact checksum_missing
  fail "CI release checksum is missing"
fi
if [[ ! -f "$provenance_path" || -L "$provenance_path" ]]; then
  set_failure_context artifact provenance provenance_missing
  fail "CI release provenance is missing"
fi
artifact_name="$(basename "$artifact_path")"
artifact_slug="$(basename "$artifact_path" .tar.gz)"
if [[ ! "$artifact_name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,179}\.tar\.gz$ ]]; then
  set_failure_context artifact artifact artifact_name_invalid
  fail "CI release artifact name is invalid"
fi
if [[ "$artifact_slug" != "$release_slug" ]]; then
  set_failure_context artifact provenance release_slug_mismatch
  fail "CI release artifact slug does not match the deployment slug"
fi
(cd "$artifact_dir" && sha256sum -c "$(basename "$artifact_checksum")" >/dev/null) \
  || {
    set_failure_context artifact artifact checksum_mismatch
    fail "CI release artifact digest mismatch"
  }
actual_archive_sha256="$(/usr/bin/sha256sum -- "$artifact_path" | /usr/bin/cut -d ' ' -f 1)" \
  || {
    set_failure_context artifact artifact checksum_mismatch
    fail "CI release artifact digest could not be read"
  }
if [[ "$deploy_mode" == "deploy" ]]; then
  [[ "$candidate_archive_sha256" =~ ^[0-9a-f]{64}$ \
    && "$actual_archive_sha256" == "$candidate_archive_sha256" \
    && "$candidate_gate_receipt_path" == "$runtime/shared/candidate-acceptance/$release_slug/$candidate_gate_receipt_sha256.json" \
    && "$baseline_release_slug" =~ ^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}$ \
    && "$baseline_source_sha" =~ ^[0-9a-f]{40}$ \
    && "$baseline_release_slug" == *"-${baseline_source_sha:0:12}" \
    && "$baseline_gate_receipt_path" == "$runtime/shared/candidate-acceptance/$baseline_release_slug/$baseline_gate_receipt_sha256.json" \
    && "$baseline_compatibility_receipt_sha256" =~ ^[0-9a-f]{64}$ \
    && "$baseline_compatibility_receipt_path" == "$runtime/shared/baseline-compatibility/$baseline_release_slug/$baseline_compatibility_receipt_sha256.json" ]] \
    || {
      set_failure_context deployment candidate candidate_missing
      fail "candidate acceptance receipt identity is invalid"
    }
  verify_candidate_gate_file "$candidate_gate_receipt_path" "$candidate_gate_receipt_sha256" \
    || {
      set_failure_context deployment candidate candidate_missing
      fail "candidate acceptance receipt is unavailable"
    }
  verify_candidate_gate_file "$baseline_gate_receipt_path" "$baseline_gate_receipt_sha256" \
    || {
      set_failure_context deployment candidate candidate_missing
      fail "baseline acceptance receipt is unavailable"
    }
  verify_candidate_gate_file "$baseline_compatibility_receipt_path" "$baseline_compatibility_receipt_sha256" \
    || {
      set_failure_context deployment candidate candidate_missing
      fail "baseline compatibility receipt is unavailable"
    }
  export PLATFORM_EXPECTED_TARGET_SHA="$target_sha"
  export PLATFORM_CANDIDATE_SOURCE_SHA="$target_sha"
  export PLATFORM_CANDIDATE_ARTIFACT_SHA256="$candidate_archive_sha256"
  export PLATFORM_CANDIDATE_CI_RECEIPT_PATH="$candidate_gate_receipt_path"
  export PLATFORM_CANDIDATE_CI_RECEIPT_SHA256="$candidate_gate_receipt_sha256"
  export PLATFORM_BASELINE_SOURCE_SHA="$baseline_source_sha"
  export PLATFORM_BASELINE_ARTIFACT_SHA256="$baseline_archive_sha256"
  export PLATFORM_BASELINE_CI_RECEIPT_PATH="$baseline_gate_receipt_path"
  export PLATFORM_BASELINE_CI_RECEIPT_SHA256="$baseline_gate_receipt_sha256"
  export PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH="$baseline_compatibility_receipt_path"
  export PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256="$baseline_compatibility_receipt_sha256"
fi
if bootstrap_dir="$(mktemp -d /tmp/old-sparky-release-bootstrap.XXXXXX)"; then
  :
else
  artifact_command_status=$?
  set_failure_context artifact artifact validation_failed
  fail_with_status "$artifact_command_status"
fi
if chmod 0700 "$bootstrap_dir"; then
  :
else
  artifact_command_status=$?
  set_failure_context artifact artifact validation_failed
  fail_with_status "$artifact_command_status"
fi
/usr/bin/python3 -I -B "$host_tools_dir/platform_validate_release_artifact.py" \
  --artifact "$artifact_path" \
  --checksum "$artifact_checksum" \
  --release-slug "$artifact_slug" \
  --expected-source-commit "$target_sha" \
  --extract-bootstrap-to "$bootstrap_dir" \
  >/dev/null 2>/dev/null \
  || {
    set_failure_context artifact artifact validation_failed
    fail "CI release artifact provenance is invalid"
  }
if ! /usr/bin/python3 -I -B - "$artifact_path" "$artifact_slug" "$target_sha" "$provenance_path" <<'PY'
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile

artifact, slug, expected_commit, provenance_path = sys.argv[1:]
def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result

def reject():
    raise ValueError

try:
    provenance = json.loads(
        Path(provenance_path).read_text(encoding="utf-8"),
        object_pairs_hook=strict_object,
    )
    if (
        not isinstance(provenance, dict)
        or set(provenance)
        != {"schema", "artifact_file", "artifact_sha256", "source_git_commit"}
        or type(provenance["schema"]) is not int
        or provenance["schema"] != 1
    ):
        reject()
    artifact_name = Path(artifact).name
    if (
        not isinstance(provenance["artifact_file"], str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}\.tar\.gz", artifact_name)
        is None
        or provenance["artifact_file"] != artifact_name
        or artifact_name != f"{slug}.tar.gz"
    ):
        reject()
    if (
        not isinstance(provenance["artifact_sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", provenance["artifact_sha256"]) is None
    ):
        reject()
    if (
        not isinstance(expected_commit, str)
        or re.fullmatch(r"[0-9a-f]{40}", expected_commit) is None
        or not isinstance(provenance["source_git_commit"], str)
        or provenance["source_git_commit"] != expected_commit
    ):
        reject()
    if (
        not isinstance(slug, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", slug) is None
    ):
        reject()
    actual_sha256 = hashlib.sha256(Path(artifact).read_bytes()).hexdigest()
    if provenance["artifact_sha256"] != actual_sha256:
        reject()
    with tarfile.open(Path(artifact), mode="r:gz") as archive:
        member = archive.getmember(f"{slug}/RELEASE.json")
        handle = archive.extractfile(member)
        if handle is None:
            reject()
        payload = json.load(handle, object_pairs_hook=strict_object)
    if (
        not isinstance(payload, dict)
        or payload.get("release_slug") != slug
        or payload.get("source_git_commit") != expected_commit
    ):
        reject()
except (OSError, KeyError, TypeError, ValueError, UnicodeError, tarfile.TarError):
    raise SystemExit("release provenance is invalid")
PY
then
  set_failure_context artifact provenance provenance_invalid
  fail "CI release source commit does not match target SHA"
fi

set_failure_context preflight preflight preflight_failed
"$host_tools_dir/platform_release_preflight.sh" \
  --app-dir "$runtime" \
  "${preflight_previous_flag[@]}" \
  "${legacy_api_transport_preflight_flag[@]}" \
  --defer-active-alembic-revision-check \
  --require-verified-backup \
  --require-edge-parity \
  --backup-max-age-hours 24 >/dev/null 2>/dev/null \
  || fail "production preflight failed"

set_failure_context deployment candidate candidate_missing
candidate_deploy="$host_tools_dir/platform_release_deploy.sh"
candidate_deploy_metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a' -- "$candidate_deploy" 2>/dev/null || true)"
[[ "$candidate_deploy_metadata" == 'regular file:0:0:1:555' ]] \
  || fail "trusted release deploy controller is unavailable"
if candidate_result="$(
  /usr/bin/python3.12 -I -B - \
    "$candidate_deploy" "$artifact_path" "$runtime" "$release_slug" \
    "$target_sha" "$artifact_run_id" "$artifact_attempt" "$host_tools_sha" \
    "$bootstrap_dir/$artifact_slug" \
    <<'PY'
import errno
import base64
from datetime import datetime
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import time

candidate, artifact, runtime, release_slug, source_sha, run_id, attempt, host_tools_sha, bootstrap_release = sys.argv[1:]
capture_limit = 64 * 1024
capture_timeout_seconds = 1800.0
pipe_eof_grace_seconds = 1.0
termination_grace_seconds = 2.0
run_name = f"{run_id}-{attempt}"
file_names = ("candidate.stdout", "candidate.stderr", "candidate.json")
opened_files = {}
stderr_scan = bytearray()
created_run = False
root_fd = run_fd = var_tmp_fd = None
capture_state = "setup_failed"
candidate_started = False
stdout_observed = stderr_observed = 0
stdout_stored = stderr_stored = 0
exit_status = None
metadata_written = False
timing_marker = None
write_failed = False
read_failed = False
interrupted_signal = None
child = None
child_reaped = False
child_reap_failed = False
group_reaped = False
selector = None
streams = {}
group_id = None

def signal_handler(signum, _frame):
    global interrupted_signal
    interrupted_signal = signum

old_handlers = {}
for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    old_handlers[sig] = signal.signal(sig, signal_handler)

class RunnerInterrupted(Exception):
    pass

def open_dir(parent_fd, name, *, expected_mode):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=parent_fd)
    info = os.fstat(fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != expected_mode
        or info.st_nlink < 2
    ):
        os.close(fd)
        raise OSError(errno.EPERM, "unsafe diagnostic directory")
    return fd

def write_all(fd, payload):
    view = memoryview(payload)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            raise OSError(errno.EIO, "short diagnostic write")
        view = view[count:]

def group_alive():
    if group_id is None:
        return False
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True

def signal_group(signum):
    if group_id is not None:
        try:
            os.killpg(group_id, signum)
        except ProcessLookupError:
            pass
        except OSError:
            pass

def drain_once(timeout):
    global read_failed, write_failed
    global stdout_observed, stderr_observed, stdout_stored, stderr_stored
    if selector is None or not selector.get_map():
        time.sleep(max(0.0, timeout))
        return
    for key, _ in selector.select(max(0.0, timeout)):
        try:
            chunk = os.read(key.fd, 8192)
        except BlockingIOError:
            continue
        except OSError:
            read_failed = True
            try:
                selector.unregister(key.fd)
            except Exception:
                pass
            try:
                os.close(key.fd)
            except OSError:
                pass
            continue
        if not chunk:
            selector.unregister(key.fd)
            continue
        name, channel = streams[key.fd]
        if channel == "stdout":
            stdout_observed = min(capture_limit + 1, stdout_observed + len(chunk))
            stored = stdout_stored
        else:
            stderr_observed = min(capture_limit + 1, stderr_observed + len(chunk))
            stored = stderr_stored
        accepted = chunk[: max(0, capture_limit - stored)]
        if channel == "stderr" and accepted:
            stderr_scan.extend(accepted)
        if accepted and not write_failed:
            try:
                write_all(opened_files[name], accepted)
                stored += len(accepted)
                if channel == "stdout":
                    stdout_stored = stored
                else:
                    stderr_stored = stored
            except OSError:
                write_failed = True

def close_streams():
    if selector is None:
        return
    for key in list(selector.get_map().values()):
        try:
            selector.unregister(key.fd)
        except Exception:
            pass
        try:
            os.close(key.fd)
        except OSError:
            pass

def stop_group_and_reap(reason):
    global exit_status, capture_state, child_reaped, child_reap_failed, group_reaped
    exited_before_stop = child is not None and child.poll() is not None
    if exited_before_stop and child.returncode is not None:
        raw = child.returncode
        exit_status = raw if raw >= 0 else 128 - raw
        child_reaped = True
    signal_group(signal.SIGTERM)
    stop_deadline = time.monotonic() + termination_grace_seconds
    while time.monotonic() < stop_deadline:
        drain_once(min(0.1, stop_deadline - time.monotonic()))
        if child is not None and child.poll() is not None and not group_alive():
            break
    if group_alive():
        signal_group(signal.SIGKILL)
    if child is not None:
        try:
            child.wait(timeout=termination_grace_seconds)
            child_reaped = True
        except subprocess.TimeoutExpired:
            signal_group(signal.SIGKILL)
            try:
                child.wait(timeout=termination_grace_seconds)
                child_reaped = True
            except subprocess.TimeoutExpired:
                # Do not turn the outer dispatcher deadline into an unbounded
                # wait, or report a status that was never safely reaped.
                child_reap_failed = True
                exit_status = None
                capture_state = "cleanup_unreaped"
    drain_deadline = time.monotonic() + termination_grace_seconds
    while group_alive() and time.monotonic() < drain_deadline:
        drain_once(min(0.1, drain_deadline - time.monotonic()))
    group_reaped = not group_alive()
    if not child_reaped or not group_reaped:
        capture_state = "cleanup_unreaped"
    if not child_reaped:
        exit_status = None
    drain_deadline = time.monotonic() + 1.0
    while selector is not None and selector.get_map() and time.monotonic() < drain_deadline:
        drain_once(min(0.1, drain_deadline - time.monotonic()))
    close_streams()

try:
    if (
        re.fullmatch(r"[1-9][0-9]{0,31}", run_id) is None
        or re.fullmatch(r"[1-9][0-9]{0,31}", attempt) is None
        or re.fullmatch(r"[0-9a-f]{40}", source_sha) is None
        or re.fullmatch(r"[0-9a-f]{40}", host_tools_sha) is None
        or release_slug != f"gha-{run_id}-{attempt}-{source_sha[:12]}"
    ):
        raise OSError(errno.EINVAL, "invalid candidate binding")
    var_tmp_fd = os.open(
        "/var/tmp", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    var_tmp_info = os.fstat(var_tmp_fd)
    if (
        not stat.S_ISDIR(var_tmp_info.st_mode)
        or var_tmp_info.st_uid != 0
        or var_tmp_info.st_gid != 0
        or stat.S_IMODE(var_tmp_info.st_mode) != 0o1777
    ):
        raise OSError(errno.EPERM, "unsafe var tmp")
    try:
        os.mkdir("oldsparky-release-diagnostics", 0o700, dir_fd=var_tmp_fd)
        os.fsync(var_tmp_fd)
    except FileExistsError:
        pass
    root_fd = open_dir(
        var_tmp_fd, "oldsparky-release-diagnostics", expected_mode=0o700
    )
    os.mkdir(run_name, 0o700, dir_fd=root_fd)
    created_run = True
    os.fsync(root_fd)
    run_fd = open_dir(root_fd, run_name, expected_mode=0o700)
    for name in file_names:
        fd = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=run_fd,
        )
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            os.close(fd)
            raise OSError(errno.EPERM, "unsafe diagnostic file")
        opened_files[name] = fd
    os.fsync(run_fd)
except (OSError, ValueError):
    for fd in opened_files.values():
        try:
            os.close(fd)
        except OSError:
            pass
    if run_fd is not None:
        os.close(run_fd)
    if created_run and root_fd is not None:
        for name in file_names:
            try:
                os.unlink(name, dir_fd=root_fd)
            except OSError:
                pass
        try:
            os.rmdir(run_name, dir_fd=root_fd)
        except OSError:
            pass
        try:
            os.fsync(root_fd)
        except OSError:
            pass
    for fd in (root_fd, var_tmp_fd):
        if fd is not None:
            os.close(fd)
    print("candidate_status=none capture_state=setup_failed")
    raise SystemExit(0)

capture_deadline = time.monotonic() + capture_timeout_seconds
try:
    if interrupted_signal is not None:
        raise RunnerInterrupted()
    child_env = os.environ.copy()
    child_env["LC_ALL"] = "C.UTF-8"
    child_env["PLATFORM_EXPECTED_TARGET_SHA"] = source_sha
    child_env["PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS"] = str(
        int(capture_deadline * 1_000_000_000)
    )
    command = [
        "/bin/bash", candidate,
        "--artifact", artifact,
        "--app-dir", runtime,
        "--bootstrap-release", bootstrap_release,
    ]
    child = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env,
        close_fds=True,
        start_new_session=True,
    )
    candidate_started = True
    group_id = child.pid
    selector = selectors.DefaultSelector()
    streams = {
        child.stdout.fileno(): ("candidate.stdout", "stdout"),
        child.stderr.fileno(): ("candidate.stderr", "stderr"),
    }
    for fd in streams:
        os.set_blocking(fd, False)
        selector.register(fd, selectors.EVENT_READ)
    child_exit_seen_at = None
    capture_state = "complete"
    while selector.get_map() or child.poll() is None:
        if interrupted_signal is not None:
            capture_state = "interrupted"
            stop_group_and_reap("interrupted")
            break
        now = time.monotonic()
        if now >= capture_deadline:
            capture_state = "timeout"
            stop_group_and_reap("timeout")
            break
        if child.poll() is not None and child_exit_seen_at is None:
            child_exit_seen_at = now
        if child_exit_seen_at is not None and selector.get_map() and now - child_exit_seen_at >= pipe_eof_grace_seconds:
            capture_state = "inherited_pipe_open"
            stop_group_and_reap("inherited_pipe_open")
            break
        drain_once(min(0.1, capture_deadline - now))
        if read_failed:
            capture_state = "read_failed"
            stop_group_and_reap("read_failed")
            break
        if child.poll() is not None and not selector.get_map() and group_alive():
            capture_state = "descendant_processes_open"
            stop_group_and_reap("descendant_processes_open")
            break
    if child is not None and child.poll() is None:
        stop_group_and_reap("unfinished")
    if child is not None and child.poll() is not None and not child_reap_failed:
        child_reaped = True
        group_reaped = not group_alive()
    if exit_status is None and child is not None and child.returncode is not None and child_reaped:
        raw_status = child.returncode
        exit_status = raw_status if raw_status >= 0 else 128 - raw_status
    if capture_state == "complete":
        capture_state = "write_failed" if write_failed else "read_failed" if read_failed else (
            "truncated" if stdout_observed > capture_limit or stderr_observed > capture_limit else "complete"
        )
except RunnerInterrupted:
    capture_state = "interrupted"
except OSError:
    if child is None:
        capture_state = "spawn_failed"
    else:
        capture_state = "read_failed"
        stop_group_and_reap("read_failed")
finally:
    if child is not None and child.poll() is None and not child_reap_failed:
        stop_group_and_reap("finally")
    elif child is not None and child.poll() is not None and not child_reap_failed:
        child_reaped = True
        group_reaped = not group_alive()
    if selector is not None:
        try:
            selector.close()
        except OSError:
            pass
    for sig, handler in old_handlers.items():
        signal.signal(sig, handler)
    for name in ("candidate.stdout", "candidate.stderr"):
        fd = opened_files.get(name)
        if fd is not None:
            try:
                os.fsync(fd)
            except OSError:
                write_failed = True
            try:
                stored_size = os.fstat(fd).st_size
                if name == "candidate.stdout":
                    stdout_stored = stored_size
                else:
                    stderr_stored = stored_size
            except OSError:
                write_failed = True
            try:
                os.close(fd)
            except OSError:
                write_failed = True
    if write_failed and capture_state in ("complete", "truncated"):
        capture_state = "write_failed"
    if read_failed and capture_state in ("complete", "truncated"):
        capture_state = "read_failed"
    install_diag_state = "unknown"
    install_diag_reason = "missing"
    install_diag_class = "unknown"
    install_diag_stage = "unknown"
    install_diag_exit = "none"
    install_classes = (
        b"argument|privilege|artifact|checksum|environment|layout|production_guard|"
        b"pending_operation|duplicate|pointer|cleanup|liveqa_runtime_recovery|"
        b"recovery|venv_policy|venv|rollback_metadata|wheelhouse|liveqa_runtime|unknown"
    )
    install_stages = (
        b"artifact_validation|wheelhouse_validation|venv_policy_parse|"
        b"venv_policy_preconditions|venv_policy_proof|venv_policy_space|disk_guard|environment_prepare|"
        b"venv_setup|transaction_stage|runtime_prepare|"
        b"runtime_preflight_(?:lock|bootstrap_identity|candidate_metadata|artifact|"
        b"runtime_inventory|runtime_manifest|runtime_filemap|runtime_members|"
        b"active_runtime_inventory|active_runtime_manifest|active_runtime_filemap|"
        b"active_runtime_members|active_manifest|active_payload|provider_binding|"
        b"provider_protection|provider_tree|tool_inventory|source_trees|"
        b"source_apparmor|capacity|artifact_reserve)|unknown"
    )
    install_diag_pattern = re.compile(
        rb"RELEASE_INSTALL_DIAG schema=1 status=failed class=(?P<class>" + install_classes + rb") "
        rb"stage=(?P<stage>" + install_stages + rb") "
        rb"(?:source_sha=(?P<source_sha>[0-9a-f]{40}) )?"
        rb"exit_status=(?P<status>[1-9][0-9]{0,2}) "
        rb"release_slug=(?P<slug>[A-Za-z0-9][A-Za-z0-9._-]{0,179})\n"
    )
    marker_lines = [
        line for line in stderr_scan.splitlines(keepends=True)
        if line.startswith(b"RELEASE_INSTALL_DIAG ")
    ]
    if stderr_observed > capture_limit or capture_state == "truncated":
        install_diag_reason = "truncated"
    elif capture_state != "complete":
        install_diag_reason = "capture_incomplete"
    elif len(marker_lines) > 1:
        install_diag_reason = "duplicate"
    elif not marker_lines:
        install_diag_reason = "missing"
    elif exit_status is None:
        install_diag_reason = "capture_incomplete"
    else:
        marker_match = install_diag_pattern.fullmatch(marker_lines[0])
        if marker_match is None:
            install_diag_reason = "malformed"
        elif marker_match.group("slug").decode("ascii") != release_slug:
            install_diag_reason = "malformed"
        elif (
            marker_match.group("stage").startswith(b"runtime_preflight_")
            and marker_match.group("source_sha") != source_sha.encode("ascii")
        ):
            install_diag_reason = "malformed"
        elif (
            not marker_match.group("stage").startswith(b"runtime_preflight_")
            and marker_match.group("source_sha") is not None
        ):
            install_diag_reason = "malformed"
        elif int(marker_match.group("status")) != exit_status:
            install_diag_reason = "status_mismatch"
        else:
            install_diag_state = "classified"
            install_diag_reason = "matched"
            install_diag_class = marker_match.group("class").decode("ascii")
            install_diag_stage = marker_match.group("stage").decode("ascii")
            install_diag_exit = marker_match.group("status").decode("ascii")
phase_timing_status = "unavailable"
if capture_state == "complete" and stdout_observed <= capture_limit:
    try:
        stdout_fd = os.open(
            "candidate.stdout", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=run_fd,
        )
        try:
            raw_stdout = os.read(stdout_fd, capture_limit + 1)
        finally:
            os.close(stdout_fd)
        release_marker_prefix = b"RELEASE_DEPLOY schema=1 status="
        release_markers = [
            line for line in raw_stdout.splitlines(keepends=True)
            if line.startswith(release_marker_prefix)
        ]
        expected_release_marker = (
            f"RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment "
            f"release_slug={release_slug} source_sha={source_sha}\n"
        ).encode("ascii")
        if exit_status == 0 and (
            len(release_markers) != 1
            or release_markers[0] != expected_release_marker
            or not raw_stdout.endswith(expected_release_marker)
        ):
            capture_state = "protocol_failed"
        marker_prefix = b"RELEASE_PHASE_TIMING schema=1 payload_b64="
        timing_lines = [
            line for line in raw_stdout.splitlines(keepends=True)
            if line.startswith(marker_prefix)
        ]
        if len(timing_lines) == 1 and timing_lines[0].endswith(b"\n"):
            marker = timing_lines[0][:-1]
            encoded = marker[len(marker_prefix):]
            if 0 < len(marker) <= 32768:
                raw = base64.b64decode(encoded, validate=True)
                def unique_pairs(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError("duplicate timing key")
                        result[key] = value
                    return result

                payload = json.loads(raw.decode("ascii"), object_pairs_hook=unique_pairs)
                phase_names = {
                    "quiesce", "stage", "migration", "pointer_activation", "restart",
                    "readiness", "nginx", "smoke", "commit", "recovery",
                }
                phases = payload.get("phases") if isinstance(payload, dict) else None
                if (
                    isinstance(payload, dict)
                    and set(payload) == {
                        "schema", "run_id", "run_attempt", "source_sha", "release_slug",
                        "operation_id", "outcome", "phase_status", "phases",
                    }
                    and payload.get("schema") == 1
                    and payload.get("run_id") == run_id
                    and payload.get("run_attempt") == attempt
                    and payload.get("source_sha") == source_sha
                    and payload.get("release_slug") == release_slug
                    and payload.get("outcome") in {"passed", "failed", "review"}
                    and payload.get("phase_status") in {"complete", "partial"}
                    and isinstance(payload.get("operation_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", payload["operation_id"]) is not None
                    and isinstance(phases, dict)
                    and 0 < len(phases) <= len(phase_names)
                    and set(phases) <= phase_names
                ):
                    for phase in phases.values():
                        if (
                            not isinstance(phase, dict)
                            or set(phase) != {"start_at", "end_at", "elapsed_ms"}
                            or not isinstance(phase.get("start_at"), str)
                            or phase.get("end_at") is not None and not isinstance(phase.get("end_at"), str)
                            or phase.get("elapsed_ms") is not None
                            and (type(phase.get("elapsed_ms")) is not int or not 0 <= phase["elapsed_ms"] <= 86_400_000)
                            or (phase.get("end_at") is None) != (phase.get("elapsed_ms") is None)
                        ):
                            raise ValueError("timing phase is not closed")
                        datetime.fromisoformat(phase["start_at"].replace("Z", "+00:00"))
                        if phase["end_at"] is not None:
                            datetime.fromisoformat(phase["end_at"].replace("Z", "+00:00"))
                    timing_marker = marker + b"\n"
                    timing_fd = os.open(
                        "timing.marker",
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                        0o600,
                        dir_fd=run_fd,
                    )
                    try:
                        write_all(timing_fd, timing_marker)
                        os.fsync(timing_fd)
                    finally:
                        os.close(timing_fd)
                    phase_timing_status = "complete"
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        timing_marker = None
metadata = {
    "schema": 1,
    "source_sha": source_sha,
    "host_tools_sha": host_tools_sha,
    "release_slug": release_slug,
    "run_id": run_id,
    "attempt": attempt,
    "phase": "candidate",
    "candidate_started": candidate_started,
    "candidate_exit_status": exit_status,
    "candidate_child_reaped": child_reaped,
    "candidate_child_reap_failed": child_reap_failed,
    "candidate_group_reaped": group_reaped,
    "capture_state": capture_state,
    "stdout_observed_bytes": stdout_observed,
    "stderr_observed_bytes": stderr_observed,
    "stdout_stored_bytes": stdout_stored,
    "stderr_stored_bytes": stderr_stored,
    "stdout_truncated": stdout_observed > capture_limit,
    "stderr_truncated": stderr_observed > capture_limit,
    "capture_limit_bytes_per_stream": capture_limit,
    "capture_timeout_seconds": capture_timeout_seconds,
    "phase_timing_status": phase_timing_status,
}
try:
    fd = opened_files["candidate.json"]
    write_all(fd, (json.dumps(metadata, sort_keys=True) + "\n").encode("ascii"))
    os.fsync(fd)
    os.close(fd)
    opened_files.pop("candidate.json", None)
    os.fsync(run_fd)
    metadata_written = True
except OSError:
    capture_state = "metadata_failed"
can_cleanup = (
    candidate_started
    and exit_status == 0
    and metadata_written
    and capture_state in ("complete", "truncated")
    and child is not None
    and child.returncode is not None
    and child_reaped
    and group_reaped
)
if can_cleanup:
    try:
        for name in file_names:
            os.unlink(name, dir_fd=run_fd)
        os.fsync(run_fd)
        os.close(run_fd)
        run_fd = None
        if timing_marker is None:
            os.rmdir(run_name, dir_fd=root_fd)
            os.fsync(root_fd)
    except OSError:
        capture_state = "cleanup_failed"
fd = opened_files.pop("candidate.json", None)
if fd is not None:
    try:
        os.close(fd)
    except OSError:
        pass
for fd in (run_fd, root_fd, var_tmp_fd):
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass

print(
    f"candidate_status={exit_status if exit_status is not None else 'none'} "
    f"capture_state={capture_state} install_diag_state={install_diag_state} "
    f"install_diag_reason={install_diag_reason} install_class={install_diag_class} "
    f"install_stage={install_diag_stage} install_exit={install_diag_exit}"
)
PY
  2>/dev/null
)"; then
if [[ "$candidate_result" =~ ^candidate_status=(none|0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])\ capture_state=(complete|truncated|write_failed|read_failed|inherited_pipe_open|descendant_processes_open|metadata_failed|cleanup_failed|cleanup_unreaped|spawn_failed|setup_failed|timeout|interrupted|protocol_failed)\ install_diag_state=(classified|unknown)\ install_diag_reason=(matched|missing|malformed|duplicate|truncated|capture_incomplete|status_mismatch)\ install_class=(argument|privilege|artifact|checksum|environment|layout|production_guard|pending_operation|duplicate|pointer|cleanup|liveqa_runtime_recovery|recovery|venv_policy|venv|rollback_metadata|wheelhouse|liveqa_runtime|unknown)\ install_stage=(artifact_validation|wheelhouse_validation|venv_policy_parse|venv_policy_preconditions|venv_policy_proof|venv_policy_space|disk_guard|environment_prepare|venv_setup|transaction_stage|runtime_prepare|runtime_preflight_lock|runtime_preflight_bootstrap_identity|runtime_preflight_candidate_metadata|runtime_preflight_artifact|runtime_preflight_runtime_inventory|runtime_preflight_runtime_manifest|runtime_preflight_runtime_filemap|runtime_preflight_runtime_members|runtime_preflight_active_runtime_inventory|runtime_preflight_active_runtime_manifest|runtime_preflight_active_runtime_filemap|runtime_preflight_active_runtime_members|runtime_preflight_active_manifest|runtime_preflight_active_payload|runtime_preflight_provider_binding|runtime_preflight_provider_protection|runtime_preflight_provider_tree|runtime_preflight_tool_inventory|runtime_preflight_source_trees|runtime_preflight_source_apparmor|runtime_preflight_capacity|runtime_preflight_artifact_reserve|unknown)\ install_exit=(none|[1-9][0-9]{0,2})$ ]]; then
  candidate_status="${BASH_REMATCH[1]}"
  candidate_capture_state="${BASH_REMATCH[2]}"
  install_diag_state="${BASH_REMATCH[3]}"
  install_diag_reason="${BASH_REMATCH[4]}"
  install_class="${BASH_REMATCH[5]}"
  install_stage="${BASH_REMATCH[6]}"
  install_exit="${BASH_REMATCH[7]}"
  if [[ "$install_diag_state" == "classified" ]]; then
    [[ "$install_diag_reason" == "matched" && "$install_exit" == "$candidate_status" ]] || {
      set_failure_context preflight preflight internal
      fail "candidate diagnostic result is inconsistent"
    }
  else
    [[ "$install_diag_reason" != "matched" && "$install_class:$install_stage:$install_exit" == "unknown:unknown:none" ]] || {
      set_failure_context preflight preflight internal
      fail "candidate diagnostic result is inconsistent"
    }
  fi
else
    set_failure_context preflight preflight internal
    fail "candidate diagnostic result is invalid"
  fi
else
  set_failure_context preflight preflight internal
  fail "candidate diagnostic capture could not be started"
fi
timing_candidate_dir="/var/tmp/oldsparky-release-diagnostics/${artifact_run_id}-${artifact_attempt}"
timing_candidate_dir_metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a' -- "$timing_candidate_dir" 2>/dev/null || true)"
timing_marker_metadata="$(/usr/bin/stat -c '%F:%u:%g:%h:%a:%s' -- "$timing_candidate_dir/timing.marker" 2>/dev/null || true)"
if [[ "$timing_candidate_dir_metadata" == 'directory:0:0:2:700' \
  && "$timing_marker_metadata" =~ ^'regular file':0:0:1:600:([1-9][0-9]*)$ \
  && "${BASH_REMATCH[1]}" -le 32768 ]]; then
  TIMING_MARKER_PATH="$timing_candidate_dir/timing.marker"
fi
if [[ "$candidate_status" != "none" && "$candidate_status" != "0" ]]; then
  candidate_diag_state="$install_diag_state"
  candidate_diag_reason="$install_diag_reason"
  candidate_install_class="$install_class"
  candidate_install_stage="$install_stage"
  candidate_install_exit_status="$candidate_status"
fi
if [[ "$candidate_capture_state" == setup_failed ]]; then
  set_failure_context preflight preflight internal
  fail "candidate diagnostic capture could not be prepared"
fi
if [[ "$candidate_capture_state" == spawn_failed ]]; then
  set_failure_context deployment candidate candidate_missing
  fail "candidate release process could not be started"
fi
if [[ "$candidate_capture_state" == timeout || "$candidate_capture_state" == interrupted || "$candidate_capture_state" == read_failed ]]; then
  set_failure_context deployment candidate activation_failed
  fail "candidate execution did not complete with a usable capture"
fi
if [[ "$candidate_capture_state" == cleanup_unreaped ]]; then
  set_failure_context deployment candidate activation_failed
  fail "candidate process group could not be fully reaped"
fi
if [[ "$candidate_status" == none ]]; then
  set_failure_context preflight preflight internal
  fail "candidate diagnostic runner did not return a child status"
fi
if [[ "$candidate_capture_state" != complete && "$candidate_capture_state" != truncated ]]; then
  set_failure_context deployment candidate activation_failed
  if (( candidate_status == 0 )); then
    fail "candidate completed but its diagnostic capture was incomplete"
  fi
  fail_with_status "$candidate_status"
fi
if (( candidate_status != 0 )); then
  set_failure_context deployment candidate activation_failed
  fail_with_status "$candidate_status"
fi
# The candidate deploy process has returned, but the release lock
# remains held by this shell for all runtime-profile writes,
# restarts/readiness checks and final smoke evidence below.
platform_release_lock_supervisor_holds \
  || {
    set_failure_context deployment candidate lock_lost
    fail "the platform release lock was lost"
  }

# Candidate-gated C control owns every runtime mutation, private check and
# public gate transition. Re-verify its durable opened proof after transaction
# cleanup, then return without running the legacy profile/restart block below.
opened_gate_proof="$(/usr/bin/python3.12 -I -B \
  "$host_tools_dir/platform_candidate_acceptance_receipt.py" verify-opened \
  --app-dir "$runtime" \
  --expected-source-sha "$target_sha" \
  --expected-release-slug "$release_slug" \
  --expected-archive-sha256 "$candidate_archive_sha256" \
  --expected-candidate-receipt-sha256 "$candidate_gate_receipt_sha256" \
  --expected-baseline-source-sha "$baseline_source_sha" \
  --expected-baseline-release-slug "$baseline_release_slug" \
  --expected-baseline-archive-sha256 "$baseline_archive_sha256" \
  --expected-baseline-receipt-sha256 "$baseline_gate_receipt_sha256" \
  --expected-baseline-compatibility-receipt-sha256 "$baseline_compatibility_receipt_sha256" \
  2>/dev/null)" || {
  set_failure_context deployment readiness activation_failed
  fail "candidate controller did not leave a valid opened public-gate proof"
}
OPENED_GATE_PROOF="$opened_gate_proof" \
EXPECTED_TARGET_SHA="$target_sha" \
EXPECTED_RELEASE_SLUG="$release_slug" \
EXPECTED_ARCHIVE_SHA256="$candidate_archive_sha256" \
EXPECTED_CANDIDATE_RECEIPT_SHA256="$candidate_gate_receipt_sha256" \
EXPECTED_BASELINE_CI_RECEIPT_SHA256="$baseline_gate_receipt_sha256" \
EXPECTED_BASELINE_COMPATIBILITY_RECEIPT_SHA256="$baseline_compatibility_receipt_sha256" \
/usr/bin/python3.12 -I -B - <<'PY' || {
import json
import os
import re
import sys

try:
    value = json.loads(os.environ["OPENED_GATE_PROOF"])
except (KeyError, json.JSONDecodeError):
    raise SystemExit(1)
expected = {
    "state": "opened",
    "source_sha": os.environ["EXPECTED_TARGET_SHA"],
    "release_slug": os.environ["EXPECTED_RELEASE_SLUG"],
    "artifact_sha256": os.environ["EXPECTED_ARCHIVE_SHA256"],
    "candidate_receipt_sha256": os.environ["EXPECTED_CANDIDATE_RECEIPT_SHA256"],
    "baseline_ci_receipt_sha256": os.environ["EXPECTED_BASELINE_CI_RECEIPT_SHA256"],
    "baseline_compatibility_receipt_sha256": os.environ["EXPECTED_BASELINE_COMPATIBILITY_RECEIPT_SHA256"],
    # verify-opened already binds these values to the opened receipt, host
    # proof, candidate stage and current unit files. Keep the supervisor's
    # projection closed while accepting the explicitly supported legacy and
    # stable unit-config policies.
    "candidate_unit_config_sha256": value.get("candidate_unit_config_sha256")
        if isinstance(value, dict) else None,
    "candidate_unit_config_policy": value.get("candidate_unit_config_policy")
        if isinstance(value, dict) else None,
}
unit_config_sha = expected["candidate_unit_config_sha256"]
unit_config_policy = expected["candidate_unit_config_policy"]
if (
    not isinstance(value, dict)
    or set(value) != set(expected) | {"operation_id", "closed_receipt_sha256"}
    or any(value.get(key) != wanted for key, wanted in expected.items())
    or not isinstance(unit_config_sha, str)
    or re.fullmatch(r"[0-9a-f]{64}", unit_config_sha) is None
    or unit_config_policy not in (None, "stable-config-v1", "stable-config-v2")
    or not isinstance(value.get("operation_id"), str)
    or re.fullmatch(r"[0-9a-f]{32}", value["operation_id"]) is None
    or not isinstance(value.get("closed_receipt_sha256"), str)
    or re.fullmatch(r"[0-9a-f]{64}", value["closed_receipt_sha256"]) is None
):
    raise SystemExit(1)
PY
  set_failure_context deployment readiness activation_failed
  fail "candidate opened-gate proof did not match the verified release identity"
}
# The candidate controller's timing record is private and source-bound. Read
# it through the same bounded validator as the other successful release path,
# remove its exact attempt-owned file, and only then return the success marker.
candidate_timing_marker=""
if [[ -n "$TIMING_MARKER_PATH" ]]; then
  candidate_timing_marker="$(emit_timing_marker)"
  if ! rm -f -- "$TIMING_MARKER_PATH"; then
    set_failure_context deployment readiness activation_failed
    fail "candidate timing evidence cleanup failed"
  fi
  rmdir -- "${TIMING_MARKER_PATH%/*}" 2>/dev/null || true
  TIMING_MARKER_PATH=""
fi
[[ -z "$candidate_timing_marker" ]] || printf '%s\n' "$candidate_timing_marker"
printf 'RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug=%s source_sha=%s\n' \
  "$release_slug" "$target_sha"
exit 0

set_failure_context deployment readiness runtime_profile_failed
case "$runtime_profile" in
  baseline)
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile baseline \
      --only PLATFORM_LOG_LEVEL \
      --only PLATFORM_PERF_LOG_ENABLED \
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED \
      --only PLATFORM_API_WORKERS \
      --only PLATFORM_DB_POOL_SIZE \
      --only PLATFORM_DB_MAX_OVERFLOW \
      --only PLATFORM_DB_CONNECTION_BUDGET \
      --only PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY \
      --only PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY \
      --only PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY \
      --only PLATFORM_WEB_WORKERS \
      --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT \
      --only PLATFORM_SSR_PERF_LOG_ENABLED \
      --only PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC \
      --only PLATFORM_SSR_PERF_SAMPLE_RATE \
      --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
    run_systemctl restart deadlock-api
    api_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-api \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
        api_ready=true
        break
      fi
      sleep 1
    done
    [[ "$api_ready" == true ]] \
      || fail "API did not recover on baseline runtime profile"
    ;;
  ready-vote-static-4|ready-vote-static-6|ready-vote-static-8|ready-vote-static-12|ready-vote-static-16|ready-vote-cprofile)
    ready_vote_profile_args=(
      --only PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY
      --only PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY
      --only PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY
      --only PLATFORM_WEB_WORKERS
      --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT
      --only PLATFORM_LOG_LEVEL
      --only PLATFORM_PERF_LOG_ENABLED
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
      --only PLATFORM_SSR_PERF_LOG_ENABLED
      --only PLATFORM_SSR_PERF_SAMPLE_RATE
      --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
    )
    if [[ "$runtime_profile" == ready-vote-cprofile ]]; then
      ready_vote_profile_args+=(
        --only PLATFORM_READY_VOTE_CPU_PROFILE_DIR
        --only PLATFORM_PERF_SLOW_REQUEST_MS
        --only PLATFORM_PERF_LOG_MUTATIONS
      )
    else
      # A static profile must also clear one-shot diagnostic
      # overrides left by a preceding cProfile deployment.
      ready_vote_profile_args+=(
        --only PLATFORM_READY_VOTE_CPU_PROFILE_DIR
        --only PLATFORM_PERF_SLOW_REQUEST_MS
        --only PLATFORM_PERF_LOG_MUTATIONS
      )
    fi
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$runtime_profile" \
      "${ready_vote_profile_args[@]}"
    run_systemctl restart deadlock-api
    api_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-api \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
        api_ready=true
        break
      fi
      sleep 1
    done
    if [[ "$api_ready" != true ]]; then
      restore_ready_vote_profile_args=(
        --only PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY
        --only PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY
        --only PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY
        --only PLATFORM_WEB_WORKERS
        --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT
        --only PLATFORM_LOG_LEVEL
        --only PLATFORM_PERF_LOG_ENABLED
        --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
        --only PLATFORM_SSR_PERF_LOG_ENABLED
        --only PLATFORM_SSR_PERF_SAMPLE_RATE
        --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
      )
      if [[ "$runtime_profile" == ready-vote-cprofile ]]; then
        restore_ready_vote_profile_args+=(
          --only PLATFORM_READY_VOTE_CPU_PROFILE_DIR
          --only PLATFORM_PERF_SLOW_REQUEST_MS
          --only PLATFORM_PERF_LOG_MUTATIONS
        )
      else
        restore_ready_vote_profile_args+=(
          --only PLATFORM_READY_VOTE_CPU_PROFILE_DIR
          --only PLATFORM_PERF_SLOW_REQUEST_MS
          --only PLATFORM_PERF_LOG_MUTATIONS
        )
      fi
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile baseline \
        "${restore_ready_vote_profile_args[@]}"
      run_systemctl restart deadlock-api
      api_ready=false
      for _ in $(seq 1 30); do
        if service_is_active deadlock-api \
          && curl --fail --silent --show-error --max-time 2 \
            http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
          api_ready=true
          break
        fi
        sleep 1
      done
      [[ "$api_ready" == true ]] \
        || fail "static Ready Vote profile health check failed; baseline restore failed"
      fail "static Ready Vote profile health check failed; baseline restored"
    fi
    ;;
  ready-vote-adaptive-v2)
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$runtime_profile" \
      --only PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY \
      --only PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY \
      --only PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY \
      --only PLATFORM_READY_VOTE_ADMISSION_MAX_WAITERS \
      --only PLATFORM_READY_VOTE_ADMISSION_WAIT_TIMEOUT_MS \
      --only PLATFORM_READY_VOTE_ADMISSION_CPU_SAMPLE_INTERVAL_SECONDS \
      --only PLATFORM_READY_VOTE_ADMISSION_CPU_EWMA_ALPHA \
      --only PLATFORM_READY_VOTE_ADMISSION_RECOVERY_SAMPLES \
      --only PLATFORM_READY_VOTE_ADMISSION_CONTROL_INTERVAL_SECONDS \
      --only PLATFORM_LOG_LEVEL \
      --only PLATFORM_PERF_LOG_ENABLED \
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED \
      --only PLATFORM_SSR_PERF_LOG_ENABLED \
      --only PLATFORM_SSR_PERF_SAMPLE_RATE \
      --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
    run_systemctl restart deadlock-api
    api_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-api \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
        api_ready=true
        break
      fi
      sleep 1
    done
    if [[ "$api_ready" != true ]]; then
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile ready-vote-static-8 \
        --only PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY \
        --only PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY \
        --only PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY \
        --only PLATFORM_LOG_LEVEL \
        --only PLATFORM_PERF_LOG_ENABLED \
        --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED \
        --only PLATFORM_SSR_PERF_LOG_ENABLED \
        --only PLATFORM_SSR_PERF_SAMPLE_RATE \
        --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
      run_systemctl restart deadlock-api
      api_ready=false
      for _ in $(seq 1 30); do
        if service_is_active deadlock-api \
          && curl --fail --silent --show-error --max-time 2 \
            http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
          api_ready=true
          break
        fi
        sleep 1
      done
      [[ "$api_ready" == true ]] \
        || fail "adaptive-v2 health check failed; static-8 restore failed"
      fail "adaptive-v2 health check failed; static-8 restored"
    fi
    ;;
  web-ssr-diagnostics)
    web_ssr_profile_args=(
      --only PLATFORM_WEB_WORKERS
      --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT
      --only PLATFORM_LOG_LEVEL
      --only PLATFORM_PERF_LOG_ENABLED
      --only PLATFORM_SSR_PERF_LOG_ENABLED
      --only PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC
      --only PLATFORM_SSR_PERF_SAMPLE_RATE
      --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
    )
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$runtime_profile" \
      "${web_ssr_profile_args[@]}"
    api_env="$runtime/shared/env/api.env"
    web_env="$runtime/shared/env/web.env"
    grep -qx 'PLATFORM_LOG_LEVEL=INFO' "$api_env" \
      || fail "web SSR diagnostic API env did not select INFO log level"
    grep -qx 'PLATFORM_PERF_LOG_ENABLED=true' "$api_env" \
      || fail "web SSR diagnostic API perf logging is not enabled"
    grep -qx 'PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED=true' "$api_env" \
      || fail "web SSR diagnostic API auth bootstrap log gate is not enabled"
    grep -qx 'PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC=true' "$web_env" \
      || fail "web SSR diagnostic workspace error gate is not enabled"
    if ! restart_api_and_wait; then
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile baseline \
        "${web_ssr_profile_args[@]}"
      restart_api_and_wait \
        || fail "web SSR diagnostic API health check failed; baseline restore failed"
      fail "web SSR diagnostic API health check failed; baseline restored"
    fi
    run_systemctl restart deadlock-web
    web_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-web \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:3000/ >/dev/null; then
        web_ready=true
        break
      fi
      sleep 1
    done
    if [[ "$web_ready" != true ]]; then
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile baseline \
        "${web_ssr_profile_args[@]}"
      restart_api_and_wait \
        || fail "web SSR diagnostic profile health check failed; API baseline restore failed"
      run_systemctl restart deadlock-web
      web_ready=false
      for _ in $(seq 1 30); do
        if service_is_active deadlock-web \
          && curl --fail --silent --show-error --max-time 2 \
            http://127.0.0.1:3000/ >/dev/null; then
          web_ready=true
          break
        fi
        sleep 1
      done
      [[ "$web_ready" == true ]] \
        || fail "web SSR diagnostic profile health check failed; baseline restore failed"
      fail "web SSR diagnostic profile health check failed; baseline restored"
    fi
    ;;
  web-ssr-native-transport)
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$runtime_profile" \
      --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT
    restart_web_and_wait
    ;;
  web-ssr-workers-2)
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$runtime_profile" \
      --only PLATFORM_WEB_WORKERS \
      --only PLATFORM_WEB_SERVER_AUTH_TRANSPORT
    restart_web_and_wait
    ;;
  read-mix-cprofile|authenticated-read-admission-32|authenticated-read-admission-24x8|authenticated-read-admission-24x8-native|pool-pre-ping-off|uvicorn-classic|uvicorn-optimized|api-pool-12|api-pool-16|api-pool-20|api-pool-24)
    candidate_profile_args=(
      --only PLATFORM_API_WORKERS
      --only PLATFORM_UVICORN_LOOP
      --only PLATFORM_UVICORN_HTTP
      --only PLATFORM_DB_POOL_SIZE
      --only PLATFORM_DB_MAX_OVERFLOW
      --only PLATFORM_DB_POOL_PRE_PING
      --only PLATFORM_DB_CONNECTION_BUDGET
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_ENABLED
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_CONCURRENCY
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_MAX_WAITERS
      --only PLATFORM_AUTHENTICATED_READ_ADMISSION_WAIT_TIMEOUT_MS
      --only PLATFORM_READY_VOTE_CPU_PROFILE_DIR
      --only PLATFORM_PERF_SLOW_REQUEST_MS
      --only PLATFORM_PERF_LOG_MUTATIONS
      --only PLATFORM_LOG_LEVEL
      --only PLATFORM_PERF_LOG_ENABLED
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
      --only PLATFORM_SSR_PERF_LOG_ENABLED
      --only PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC
      --only PLATFORM_SSR_PERF_SAMPLE_RATE
      --only PLATFORM_SSR_PERF_EVENT_LOOP_INTERVAL_SECONDS
    )
    if [[ "$runtime_profile" == authenticated-read-admission-24x8 \
          || "$runtime_profile" == authenticated-read-admission-24x8-native ]]; then
      candidate_profile_args+=(--only PLATFORM_WEB_SERVER_AUTH_TRANSPORT)
    fi
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile "$runtime_profile" \
      "${candidate_profile_args[@]}"
    run_systemctl restart deadlock-api
    api_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-api \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
        api_ready=true
        break
      fi
      sleep 1
    done
    if [[ "$api_ready" != true ]]; then
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile baseline \
        "${candidate_profile_args[@]}"
      run_systemctl restart deadlock-api
      api_ready=false
      for _ in $(seq 1 30); do
        if service_is_active deadlock-api \
          && curl --fail --silent --show-error --max-time 2 \
            http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
          api_ready=true
          break
        fi
        sleep 1
      done
      [[ "$api_ready" == true ]] \
        || fail "runtime profile health check failed; baseline restore failed"
      fail "runtime profile health check failed; baseline restored"
    fi
    ;;
  api-3x16)
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile api-3x16 \
      --only PLATFORM_API_WORKERS \
      --only PLATFORM_DB_POOL_SIZE \
      --only PLATFORM_DB_MAX_OVERFLOW \
      --only PLATFORM_DB_CONNECTION_BUDGET \
      --only PLATFORM_LOG_LEVEL \
      --only PLATFORM_PERF_LOG_ENABLED \
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
    run_systemctl restart deadlock-api
    api_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-api \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
        api_ready=true
        break
      fi
      sleep 1
    done
    if [[ "$api_ready" != true ]]; then
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile baseline \
        --only PLATFORM_API_WORKERS \
        --only PLATFORM_DB_POOL_SIZE \
        --only PLATFORM_DB_MAX_OVERFLOW \
        --only PLATFORM_DB_CONNECTION_BUDGET \
        --only PLATFORM_LOG_LEVEL \
        --only PLATFORM_PERF_LOG_ENABLED \
        --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
      run_systemctl restart deadlock-api
      api_ready=false
      for _ in $(seq 1 30); do
        if service_is_active deadlock-api \
          && curl --fail --silent --show-error --max-time 2 \
            http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
          api_ready=true
          break
        fi
        sleep 1
      done
      [[ "$api_ready" == true ]] \
        || fail "API did not recover on baseline runtime profile"
      fail "runtime profile health check failed; baseline restored"
    fi
    ;;
  api-1x48)
    apply_shared_env_profile \
      --apply \
      --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
      --profile api-1x48 \
      --only PLATFORM_API_WORKERS \
      --only PLATFORM_DB_POOL_SIZE \
      --only PLATFORM_DB_MAX_OVERFLOW \
      --only PLATFORM_DB_CONNECTION_BUDGET \
      --only PLATFORM_LOG_LEVEL \
      --only PLATFORM_PERF_LOG_ENABLED \
      --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
    run_systemctl restart deadlock-api
    api_ready=false
    for _ in $(seq 1 30); do
      if service_is_active deadlock-api \
        && curl --fail --silent --show-error --max-time 2 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
        api_ready=true
        break
      fi
      sleep 1
    done
    if [[ "$api_ready" != true ]]; then
      apply_shared_env_profile \
        --apply \
        --confirm APPLY_PUBLIC_PRODUCTION_BASELINE \
        --profile baseline \
        --only PLATFORM_API_WORKERS \
        --only PLATFORM_DB_POOL_SIZE \
        --only PLATFORM_DB_MAX_OVERFLOW \
        --only PLATFORM_DB_CONNECTION_BUDGET \
        --only PLATFORM_LOG_LEVEL \
        --only PLATFORM_PERF_LOG_ENABLED \
        --only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED
      run_systemctl restart deadlock-api
      api_ready=false
      for _ in $(seq 1 30); do
        if service_is_active deadlock-api \
          && curl --fail --silent --show-error --max-time 2 \
            http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
          api_ready=true
          break
        fi
        sleep 1
      done
      [[ "$api_ready" == true ]] \
        || fail "API did not recover on baseline runtime profile"
      fail "runtime profile health check failed; baseline restored"
    fi
    ;;
  *)
    fail "unsupported runtime profile"
    ;;
esac

# SSR diagnostics are read by the Next.js process at startup. Several
# API-oriented runtime profiles also write those keys while updating
# their own limits, so a successful API restart alone can leave the
# web process on the previous diagnostic state.
case "$runtime_profile" in
  baseline|ready-vote-static-*|ready-vote-cprofile|ready-vote-adaptive-v2|read-mix-cprofile|authenticated-read-admission-32|authenticated-read-admission-24x8|authenticated-read-admission-24x8-native|pool-pre-ping-off|uvicorn-classic|uvicorn-optimized|api-pool-*)
    restart_web_and_wait
    ;;
esac

printf 'RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug=%s source_sha=%s\n' \
  "$release_slug" "$target_sha"
emit_timing_marker
if [[ -n "$TIMING_MARKER_PATH" ]]; then
  rm -f -- "$TIMING_MARKER_PATH"
  rmdir -- "${TIMING_MARKER_PATH%/*}" 2>/dev/null || true
fi
