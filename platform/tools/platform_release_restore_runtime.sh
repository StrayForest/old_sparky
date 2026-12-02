#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

ORIGINAL_ARGS=("$@")
APP_DIR="${PLATFORM_APP_DIR:-/opt/oldsparky/platform}"
RELEASE=""
RESTART_AFTER=1
RUN_SMOKE=1
PREPARE_RUNTIME=1
RUN_RESTART=1
PREPARE_ONLY_MODE=0
EXPECTED_CSP_MODE="enforce"
EDGE_ORIGIN="https://127.0.0.1"
EDGE_HOST="old-sparky.com"
PUBLIC_EDGE_ORIGIN="https://old-sparky.com"
SYSTEMD_STATE=""
TRANSACTION_STATE=""
SYSTEMCTL_BIN="/usr/bin/systemctl"
SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"
NGINX_BIN="/usr/sbin/nginx"
NGINX_TIMEOUT_BIN="/usr/bin/timeout"
NGINX_CONFIG_TIMEOUT_SECONDS=30
LIVE_QA_RUNTIME_INSTALLER=""
ROLLBACK_RECONCILE_TRANSACTION=""
TRANSACTION_SOURCE_RELEASE=""
PRESERVE_LEGACY_LIVE_QA=0
SOURCE_BOUND_LIVEQA_REUSE=0
SOURCE_BOUND_LIVEQA_DIR="/tmp/oldsparky-source-bound-liveqa-proof"
SOURCE_BOUND_LIVEQA_TAR="$SOURCE_BOUND_LIVEQA_DIR/gha-38185744516-1-9ceaf09ab7ba.tar.gz"
SOURCE_BOUND_LIVEQA_CHECKSUM="$SOURCE_BOUND_LIVEQA_TAR.sha256"
SOURCE_BOUND_LIVEQA_RECEIPT="$SOURCE_BOUND_LIVEQA_DIR/attestation-receipt.json"
PUBLIC_RELEASE_SLUG="unavailable"
PUBLIC_SOURCE_SHA="unavailable"
RUNTIME_PRIVATE_CAPTURE="${PLATFORM_RUNTIME_PRIVATE_CAPTURE:-0}"
RUNTIME_PRIVATE_ROUTE="${PLATFORM_RUNTIME_PRIVATE_ROUTE:-}"
RUNTIME_PRIVATE_MARKER_COUNT=0
RUNTIME_PRIVATE_LAST_GUARD="runtime"

public_status() {
  local status="$1"
  local class="${2:-runtime}"
  [[ "$status" != "failed" ]] || RUNTIME_PRIVATE_LAST_GUARD="$class"
  printf 'RELEASE_RUNTIME schema=1 status=%s class=%s release_slug=%s source_sha=%s\n' \
    "$status" "$class" "$PUBLIC_RELEASE_SLUG" "$PUBLIC_SOURCE_SHA"
}

case "$RUNTIME_PRIVATE_CAPTURE" in
  0) ;;
  1)
    case "$RUNTIME_PRIVATE_ROUTE" in
      recover_pending) ;;
      *) public_status failed argument >&2; exit 1 ;;
    esac
    ;;
  *) public_status failed argument >&2; exit 1 ;;
esac

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-dir)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      APP_DIR="$2"
      shift 2
      ;;
    --release)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      RELEASE="$2"
      shift 2
      ;;
    --no-restart)
      RESTART_AFTER=0
      RUN_SMOKE=0
      RUN_RESTART=0
      shift
      ;;
    --prepare-only)
      RESTART_AFTER=0
      RUN_SMOKE=0
      RUN_RESTART=0
      PREPARE_ONLY_MODE=1
      shift
      ;;
    --restart-only)
      PREPARE_RUNTIME=0
      RUN_SMOKE=0
      shift
      ;;
    --smoke-only)
      PREPARE_RUNTIME=0
      RESTART_AFTER=0
      RUN_RESTART=0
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
    --public-edge-origin)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      PUBLIC_EDGE_ORIGIN="$2"
      shift 2
      ;;
    --systemd-state)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      SYSTEMD_STATE="$2"
      shift 2
      ;;
    --transaction)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      TRANSACTION_STATE="$2"
      shift 2
      ;;
    --systemctl)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      SYSTEMCTL_BIN="$2"
      shift 2
      ;;
    --live-qa-runtime-installer)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      LIVE_QA_RUNTIME_INSTALLER="$2"
      shift 2
      ;;
    --rollback-reconcile-transaction)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      ROLLBACK_RECONCILE_TRANSACTION="$2"
      shift 2
      ;;
    --transaction-source-release)
      [[ $# -ge 2 ]] || { public_status failed argument >&2; exit 1; }
      TRANSACTION_SOURCE_RELEASE="$2"
      shift 2
      ;;
    --preserve-legacy-live-qa)
      PRESERVE_LEGACY_LIVE_QA=1
      shift
      ;;
    --source-bound-liveqa-reuse)
      SOURCE_BOUND_LIVEQA_REUSE=1
      shift
      ;;
    --skip-smoke)
      RUN_SMOKE=0
      shift
      ;;
    --help|-h)
      cat <<'EOF'
Usage: platform_release_restore_runtime.sh --release <release-dir> [options]

Installs the release-specific systemd units and Nginx configuration before
optionally restarting services and running readiness/smoke checks. It is used
while a durable release receipt remains retained by the caller.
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
TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
LOCK_HELPER="$TOOLS_DIR/platform_release_lock.sh"
if [[ ! -f "$LOCK_HELPER" || -L "$LOCK_HELPER" ]]; then
  public_status failed lock >&2
  exit 3
fi
# Runtime restore may be called directly or as part of rollback/recovery.  In
# both cases it must use the one canonical release lock; a supervised body
# re-validates its live /usr/bin/flock parent across readiness checks.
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
trap platform_release_lock_close EXIT
if [[ -z "$RELEASE" || "$RELEASE" != /* || ! -d "$RELEASE" || -L "$RELEASE" ]]; then
  public_status failed layout >&2
  exit 1
fi
if [[ ! -d "$APP_DIR/shared" || -L "$APP_DIR/shared" ]]; then
  public_status failed layout >&2
  exit 1
fi

RELEASE="$(readlink -f "$RELEASE" 2>/dev/null || true)"
RELEASES_DIR="$(readlink -f "$APP_DIR/releases" 2>/dev/null || true)"
if [[ "$(dirname "$RELEASE")" != "$RELEASES_DIR" ]]; then
  public_status failed layout >&2
  exit 1
fi
if [[ ! "$RELEASE" =~ /[A-Za-z0-9][A-Za-z0-9._-]{0,179}$ ]]; then
  public_status failed layout >&2
  exit 1
fi

PUBLIC_RELEASE_SLUG="$(basename "$RELEASE")"
PUBLIC_SOURCE_SHA="unavailable"
source_sha="$({
  /usr/bin/python3 -I - "$RELEASE/RELEASE.json" <<'PY'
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
[[ -n "$source_sha" ]] && PUBLIC_SOURCE_SHA="$source_sha"

emit_private_guard_context() {
  [[ "$RUNTIME_PRIVATE_CAPTURE" == "1" && "$RUNTIME_PRIVATE_MARKER_COUNT" -eq 0 ]] || return 0
  /usr/bin/python3 -I - "$RUNTIME_PRIVATE_ROUTE" "$RUNTIME_PRIVATE_LAST_GUARD" "$1" <<'PY' >&2
import json
import sys
route, guard_id, status = sys.argv[1:]
if route != "recover_pending" or guard_id not in {
    "argument", "privilege", "lock", "layout", "tooling", "systemd_state",
    "transaction_state", "legacy_liveqa_authority", "liveqa_runtime", "nginx", "runtime",
}:
    guard_id = "runtime"
try:
    returncode = int(status)
except ValueError:
    returncode = 1
if not 1 <= returncode <= 255:
    returncode = 1
print("RUNTIME_PRIVATE_CONTEXT " + json.dumps({
    "schema": 1,
    "route": route,
    "component": "runtime_guard",
    "guard_id": guard_id,
    "returncode": returncode,
    "stream": "guard",
    "output_b64": "",
    "total_bytes": 0,
    "truncated": False,
    "retained": "tail",
}, sort_keys=True, separators=(",", ":")))
PY
}

on_exit() {
  local exit_status="$?"
  trap - EXIT
  if [[ "$exit_status" -ne 0 ]]; then
    emit_private_guard_context "$exit_status"
    public_status failed >&2
  fi
  platform_release_lock_close
  exit "$exit_status"
}
trap on_exit EXIT

UNITS_TOOL="$TOOLS_DIR/platform_install_systemd_units.sh"
NGINX_TOOL="$TOOLS_DIR/platform_install_nginx.py"
SMOKE_TOOL="$TOOLS_DIR/platform_deploy_smoke.py"
SYSTEMD_STATE_TOOL="$TOOLS_DIR/platform_release_systemd_state.py"
SHARED_VENV="$APP_DIR/shared/venv"
if [[ ! -x "$UNITS_TOOL" || ! -f "$NGINX_TOOL" || ! -x "$SHARED_VENV/bin/python" ]]; then
  public_status failed tooling >&2
  exit 1
fi
if [[ -n "$SYSTEMD_STATE" ]]; then
  systemd_state_tool_metadata="$(stat -c '%u:%g:%h:%a' "$SYSTEMD_STATE_TOOL" 2>/dev/null || true)"
  if [[ ! -f "$SYSTEMD_STATE" || -L "$SYSTEMD_STATE" || -L "$SYSTEMD_STATE_TOOL" \
    || "$systemd_state_tool_metadata" != "0:0:1:444" && "$systemd_state_tool_metadata" != "0:0:1:755" ]]; then
    public_status failed systemd_state >&2
    exit 1
  fi
  if [[ -z "$TRANSACTION_STATE" || ! -f "$TRANSACTION_STATE" || -L "$TRANSACTION_STATE" ]]; then
    public_status failed transaction_state >&2
    exit 1
  fi
fi
if [[ "$RUN_SMOKE" -eq 1 && ! -f "$SMOKE_TOOL" ]]; then
  public_status failed tooling >&2
  exit 1
fi
if [[ "$PRESERVE_LEGACY_LIVE_QA" -eq 1 ]]; then
  if [[ "$TRANSACTION_STATE" != "$APP_DIR/shared/.release-operation.json" \
    || ! -f "$TRANSACTION_STATE" || -L "$TRANSACTION_STATE" \
    || -n "$SYSTEMD_STATE" || "$PREPARE_ONLY_MODE" -ne 1 \
    || "$RUN_RESTART" -ne 0 || "$RUN_SMOKE" -ne 0 \
    || -n "$LIVE_QA_RUNTIME_INSTALLER" \
    || -n "$TRANSACTION_SOURCE_RELEASE" ]]; then
    public_status failed legacy_liveqa_authority >&2
    exit 1
  fi
  "$SHARED_VENV/bin/python" -I "$TOOLS_DIR/platform_release_transaction.py" \
    validate-legacy-liveqa-recovery --state "$TRANSACTION_STATE" \
    --app-dir "$APP_DIR" --release "$RELEASE" >/dev/null 2>/dev/null
else
  if [[ -n "$ROLLBACK_RECONCILE_TRANSACTION" \
    && ( "$ROLLBACK_RECONCILE_TRANSACTION" != "$TRANSACTION_STATE" \
      || -z "$TRANSACTION_STATE" \
      || -z "$LIVE_QA_RUNTIME_INSTALLER" ) ]]; then
    public_status failed liveqa_runtime >&2
    exit 1
  fi
  if [[ -n "$TRANSACTION_SOURCE_RELEASE" \
    && -z "$ROLLBACK_RECONCILE_TRANSACTION" ]]; then
    public_status failed liveqa_runtime >&2
    exit 1
  fi
  if [[ -z "$LIVE_QA_RUNTIME_INSTALLER" ]]; then
    LIVE_QA_RUNTIME_INSTALLER="$TOOLS_DIR/platform_live_qa_runtime_install.py"
  fi
  if [[ ! -f "$LIVE_QA_RUNTIME_INSTALLER" || -L "$LIVE_QA_RUNTIME_INSTALLER" \
    || "$LIVE_QA_RUNTIME_INSTALLER" != "$TOOLS_DIR/platform_live_qa_runtime_install.py" \
    || "$(stat -c '%F:%u:%g:%h:%a' "$LIVE_QA_RUNTIME_INSTALLER" 2>/dev/null || true)" \
      != "regular file:0:0:1:444" ]]; then
    public_status failed liveqa_runtime >&2
    exit 1
  fi
fi
if [[ "$SOURCE_BOUND_LIVEQA_REUSE" -eq 1 ]]; then
  if [[ "$APP_DIR" != "/opt/oldsparky/platform" || -z "$SYSTEMD_STATE" \
    || -z "$TRANSACTION_STATE" || "$PRESERVE_LEGACY_LIVE_QA" -ne 0 \
    || "$PREPARE_RUNTIME" -ne 1 || "$RUN_RESTART" -ne 1 ]]; then
    public_status failed liveqa_runtime >&2
    exit 1
  fi
  proof_metadata="$(stat -c '%F:%u:%g:%h:%a' "$TOOLS_DIR/platform_release_active_artifact_proof.py" 2>/dev/null || true)"
  [[ "$proof_metadata" == "regular file:0:0:1:444" ]] || {
    public_status failed liveqa_runtime >&2
    exit 1
  }
  proof_directory_metadata="$(stat -c '%F:%u:%g:%h:%a' "$SOURCE_BOUND_LIVEQA_DIR" 2>/dev/null || true)"
  [[ "$proof_directory_metadata" == "directory:0:0:2:700" ]] || {
    public_status failed liveqa_runtime >&2
    exit 1
  }
fi
prepare_runtime_private() {
  # Restoring unit files is a data-plane operation.  The installer defaults
  # to enable/start for a first activation, so every rollback/recovery call
  # must override that default explicitly before it can touch systemd.
  export PLATFORM_ENABLE_SYSTEMD_UNITS=0
  export PLATFORM_SYSTEMCTL_BIN="$SYSTEMCTL_BIN"
  PLATFORM_APP_DIR="$APP_DIR" \
    PLATFORM_SYSTEMD_SOURCE_DIR="$RELEASE/deploy/systemd" \
    PLATFORM_DEPLOY_SOURCE_DIR="$RELEASE/deploy" \
    run_private_command systemd_units "$UNITS_TOOL"
  set +e
  PLATFORM_APP_DIR="$APP_DIR" run_private_command nginx_apply \
    "$SHARED_VENV/bin/python" "$NGINX_TOOL" \
    --source "$RELEASE/deploy/nginx/deadlock-platform.conf" \
    --main-source "$RELEASE/deploy/nginx/nginx.conf" \
    --snippet-source "$RELEASE/deploy/nginx/snippets/deadlock-platform-security-headers.conf" \
    --candidate-root "$RELEASE" \
    --apply --json
  nginx_status="$?"
  set -e
}

run_private_command() {
  local component="$1" status=0 marker_path capture_status=0
  local -a pipeline_status
  shift
  if [[ "$RUNTIME_PRIVATE_CAPTURE" != "1" ]]; then
    "$@" >/dev/null 2>&1
    return $?
  fi

  case "$component" in
    systemd_state_validate|runtime_artifact_proof|runtime_reconcile|systemd_units|nginx_apply|nginx_config_test|nginx_reload|systemd_restore_enabled|systemd_state_restore|systemd_restart|systemd_active_api|systemd_active_worker|systemd_active_web|readiness_internal|readiness_public|smoke_internal|smoke_external) ;;
    *) return 1 ;;
  esac
  marker_path="$(mktemp --tmpdir=/tmp "oldsparky-runtime-${component}.XXXXXX")" || return 1
  chmod 600 -- "$marker_path"
  if "$@" 2>&1 | /usr/bin/python3 -I -c '
import base64
import json
import os
import sys

route, component, filename = sys.argv[1:]
raw = bytearray()
total = 0
while True:
    chunk = sys.stdin.buffer.read(8192)
    if not chunk:
        break
    total += len(chunk)
    raw.extend(chunk)
    if len(raw) > 16384:
        del raw[:-16384]
if route != "recover_pending" or component not in {
    "systemd_state_validate", "runtime_artifact_proof", "runtime_reconcile", "systemd_units", "nginx_apply",
    "nginx_config_test", "nginx_reload", "systemd_restore_enabled", "systemd_state_restore",
    "systemd_restart", "systemd_active_api", "systemd_active_worker", "systemd_active_web",
    "readiness_internal", "readiness_public", "smoke_internal", "smoke_external",
}:
    raise SystemExit("private runtime context is invalid")
payload = "RUNTIME_PRIVATE_CONTEXT " + json.dumps({
    "schema": 1,
    "route": route,
    "component": component,
    "guard_id": None,
    "returncode": "unavailable",
    "stream": "combined",
    "output_b64": base64.b64encode(raw).decode("ascii"),
    "total_bytes": total if total <= 9223372036854775807 else "unavailable",
    "truncated": total > len(raw),
    "retained": "tail",
}, sort_keys=True, separators=(",", ":"))
descriptor = os.open(filename, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
with os.fdopen(descriptor, "w", encoding="ascii") as stream:
    stream.write(payload + "\n")
    stream.flush()
    os.fsync(stream.fileno())
' "$RUNTIME_PRIVATE_ROUTE" "$component" "$marker_path"; then
    pipeline_status=("${PIPESTATUS[@]}")
  else
    pipeline_status=("${PIPESTATUS[@]}")
  fi
  status="${pipeline_status[0]:-1}"
  capture_status="${pipeline_status[1]:-1}"
  if (( capture_status != 0 )); then
    rm -f -- "$marker_path"
    return 1
  fi
  if (( status == 0 )); then
    rm -f -- "$marker_path"
    return 0
  fi
  /usr/bin/python3 -I -c '
import json
import os
import sys

path, returncode = sys.argv[1:]
with open(path, "r", encoding="ascii") as stream:
    line = stream.read()
if not line.startswith("RUNTIME_PRIVATE_CONTEXT "):
    raise SystemExit("private runtime context is invalid")
value = json.loads(line.removeprefix("RUNTIME_PRIVATE_CONTEXT "))
value["returncode"] = int(returncode)
payload = "RUNTIME_PRIVATE_CONTEXT " + json.dumps(value, sort_keys=True, separators=(",", ":"))
descriptor = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
with os.fdopen(descriptor, "w", encoding="ascii") as stream:
    stream.write(payload + "\n")
    stream.flush()
    os.fsync(stream.fileno())
' "$marker_path" "$status"
  # Ordered bounded markers are encrypted by the runner; no raw child bytes
  # reach the Actions log or public failure report.
  cat -- "$marker_path" >&2
  rm -f -- "$marker_path"
  RUNTIME_PRIVATE_MARKER_COUNT=$((RUNTIME_PRIVATE_MARKER_COUNT + 1))
  return "$status"
}


if [[ -n "$SYSTEMD_STATE" ]]; then
  # Correlate the durable systemd receipt, transaction operation and helper
  # manifest before live-QA reconciliation or any release helper can mutate
  # runtime files. The validator is read-only and runs once under the lock.
  run_private_command systemd_state_validate "$SHARED_VENV/bin/python" -I "$SYSTEMD_STATE_TOOL" \
    validate --state "$SYSTEMD_STATE" --app-dir "$APP_DIR" \
    --transaction "$TRANSACTION_STATE" --helper-release "$RELEASE" \
    --systemctl "$SYSTEMCTL_BIN"
fi
if [[ "$PRESERVE_LEGACY_LIVE_QA" -eq 0 \
  && ( "$PREPARE_RUNTIME" -eq 1 || "$RUN_RESTART" -eq 1 ) ]]; then
  # Rollback/recovery uses this same path, so reconcile the digest-bound
  # generation before units, Nginx, readiness or smoke can observe the restored
  # release. The canonical release lock remains held here.
  reuse_active_liveqa=0
  if [[ "$SOURCE_BOUND_LIVEQA_REUSE" -eq 1 ]]; then
    if run_private_command runtime_artifact_proof "$SHARED_VENV/bin/python" -I -B - \
      "$TOOLS_DIR/platform_release_active_artifact_proof.py" \
      "$APP_DIR" "$SOURCE_BOUND_LIVEQA_TAR" "$SOURCE_BOUND_LIVEQA_CHECKSUM" \
      "$SOURCE_BOUND_LIVEQA_RECEIPT" <<'PY'
import re
import runpy
import sys
from pathlib import Path

module_path, app_dir, artifact_tar, checksum_path, receipt_path = sys.argv[1:]
namespace = runpy.run_path(module_path)
verify = namespace.get("verify_active_release_artifact")
if not callable(verify):
    raise SystemExit(1)
try:
    result = verify(
        Path(app_dir), Path(artifact_tar), Path(checksum_path), Path(receipt_path),
        deadline_seconds=600,
    )
except namespace.get("ActiveArtifactProofError", RuntimeError) as error:
    code = getattr(error, "code", "refused")
    if not isinstance(code, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) is None:
        code = "refused"
    print(f"SOURCE_BOUND_LIVEQA_PROOF status=refused code={code}", file=sys.stderr)
    raise SystemExit(1)
if (not isinstance(result, dict) or result.get("schema") != 1
        or result.get("status") != "passed"
        or result.get("proof") != "active_signed_artifact_reuse"
        or result.get("source_sha") != "9ceaf09ab7ba4bf5c5e636865106910eaa034c8d"):
    raise SystemExit(1)
PY
    then
      reuse_active_liveqa=1
    else
      # An explicit reuse request is a strict proof route. Do not fall through
      # to the known failing installer when the signed-artifact proof refuses.
      public_status failed liveqa_runtime >&2
      exit 1
    fi
  fi
  if [[ "$reuse_active_liveqa" -ne 1 ]]; then
    if [[ -n "$ROLLBACK_RECONCILE_TRANSACTION" ]]; then
      transaction_source_args=()
      if [[ -n "$TRANSACTION_SOURCE_RELEASE" ]]; then
        transaction_source_args=(--transaction-source-release "$TRANSACTION_SOURCE_RELEASE")
      fi
      run_private_command runtime_reconcile "$SHARED_VENV/bin/python" -I "$LIVE_QA_RUNTIME_INSTALLER" \
        reconcile --app-dir "$APP_DIR" \
        --rollback-transaction "$ROLLBACK_RECONCILE_TRANSACTION" \
        "${transaction_source_args[@]}"
    else
      run_private_command runtime_reconcile "$SHARED_VENV/bin/python" -I "$LIVE_QA_RUNTIME_INSTALLER" \
        reconcile --app-dir "$APP_DIR"
    fi
  fi
fi

# Keep all direct systemctl calls bounded just like the immutable systemd
# receipt helper.  A hung manager must retain the caller's recovery receipt.
run_systemctl() {
  "$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5s 30s "$SYSTEMCTL_BIN" "$@"
}

run_nginx_config_test() {
  run_private_command nginx_config_test "$NGINX_TIMEOUT_BIN" --signal=TERM --kill-after=5s "${NGINX_CONFIG_TIMEOUT_SECONDS}s" \
    "$NGINX_BIN" -t
}

restore_systemd_enabled_state() {
  [[ -n "$SYSTEMD_STATE" ]] || return 0
  local transaction_args=()
  [[ -n "$TRANSACTION_STATE" ]] && transaction_args=(--transaction "$TRANSACTION_STATE")
  run_private_command systemd_restore_enabled "$SHARED_VENV/bin/python" -I "$SYSTEMD_STATE_TOOL" \
    restore-enabled --state "$SYSTEMD_STATE" --app-dir "$APP_DIR" \
    --helper-release "$RELEASE" \
    --systemctl "$SYSTEMCTL_BIN" \
    "${transaction_args[@]}"
}

restore_systemd_state() {
  [[ -n "$SYSTEMD_STATE" ]] || return 0
  local transaction_args=()
  [[ -n "$TRANSACTION_STATE" ]] && transaction_args=(--transaction "$TRANSACTION_STATE")
  run_private_command systemd_state_restore "$SHARED_VENV/bin/python" -I "$SYSTEMD_STATE_TOOL" \
    restore --state "$SYSTEMD_STATE" --app-dir "$APP_DIR" \
    --helper-release "$RELEASE" \
    --systemctl "$SYSTEMCTL_BIN" \
    "${transaction_args[@]}"
}

if [[ "$PREPARE_RUNTIME" -eq 1 ]]; then
  if [[ "$RUNTIME_PRIVATE_CAPTURE" == "1" ]]; then
    prepare_runtime_private
  else
    prepare_runtime_private >/dev/null 2>/dev/null
  fi
  if [[ "$nginx_status" -ne 0 ]]; then
    # The installer restores its disk snapshots on failure. Validate and reload
    # that restored disk state before returning failure so active Nginx cannot
    # remain divergent from the recovery contour.
    run_nginx_config_test || { public_status failed nginx >&2; exit "$nginx_status"; }
    run_private_command nginx_reload run_systemctl reload nginx.service
    exit "$nginx_status"
  fi
  # --prepare-only must never start an inactive unit.  It may repair the
  # enablement symlinks recorded by the rollback receipt, without touching
  # active state; the later restart-only phase restores both dimensions.
  restore_systemd_enabled_state
fi

if [[ "$RUN_RESTART" -eq 1 && "$RESTART_AFTER" -eq 1 ]]; then
  if [[ -n "$SYSTEMD_STATE" ]]; then
    restore_systemd_state
  else
    run_private_command systemd_restart run_systemctl restart deadlock-api deadlock-worker deadlock-web
    for service in deadlock-api deadlock-worker deadlock-web; do
      case "$service" in
        deadlock-api) active_component=systemd_active_api ;;
        deadlock-worker) active_component=systemd_active_worker ;;
        deadlock-web) active_component=systemd_active_web ;;
      esac
      run_private_command "$active_component" run_systemctl is-active --quiet "$service"
    done
  fi
  if run_systemctl is-active --quiet deadlock-api >/dev/null 2>/dev/null; then
    # A simple systemd service can be active before the API binds its listener.
    # Keep the strict health endpoint but wait within a fixed bound, capturing
    # all retries as one private command so only terminal failure is retained.
    run_private_command readiness_internal /usr/bin/bash -c '
      ready=0
      last_status=1
      for attempt in {1..30}; do
        if /usr/bin/curl --fail --silent --show-error --max-time 5 \
          http://127.0.0.1:8010/api/v1/health/ready >/dev/null; then
          ready=1
          break
        else
          last_status=$?
        fi
        sleep 1
      done
      [[ "$ready" == 1 ]] || exit "$last_status"
    '
  fi
  if run_systemctl is-active --quiet deadlock-web >/dev/null 2>/dev/null; then
    # The restored web service can take a short interval to bind its listener
    # after systemd reports it active. Retry only this same strict HTTP check
    # within a fixed bound; run it as one private command so transient curl
    # errors are discarded on success and exhaustion emits one final context.
    run_private_command readiness_public /usr/bin/bash -c '
      ready=0
      last_status=1
      for attempt in {1..30}; do
        if /usr/bin/curl --fail --silent --show-error --max-time 5 \
          http://127.0.0.1:3000/ >/dev/null; then
          ready=1
          break
        else
          last_status=$?
        fi
        sleep 1
      done
      [[ "$ready" == 1 ]] || exit "$last_status"
    '
  fi
fi

if [[ "$RUN_SMOKE" -eq 1 ]]; then
  PLATFORM_ENV_FILE="$APP_DIR/shared/.env.platform" \
    PLATFORM_PYTHON_BIN="$SHARED_VENV/bin/python" \
    PLATFORM_SHARED_DIR="$APP_DIR/shared" \
    PLATFORM_APP_DIR="$APP_DIR" \
    run_private_command smoke_internal "$SHARED_VENV/bin/python" "$SMOKE_TOOL" \
      --app-dir "$APP_DIR" \
      --env-file "$APP_DIR/shared/.env.platform" \
      --edge-origin "$EDGE_ORIGIN" \
      --edge-host "$EDGE_HOST" \
      --edge-insecure-loopback \
      --expected-csp-mode "$EXPECTED_CSP_MODE"
  PLATFORM_ENV_FILE="$APP_DIR/shared/.env.platform" \
    PLATFORM_PYTHON_BIN="$SHARED_VENV/bin/python" \
    PLATFORM_SHARED_DIR="$APP_DIR/shared" \
    PLATFORM_APP_DIR="$APP_DIR" \
    run_private_command smoke_external "$SHARED_VENV/bin/python" "$SMOKE_TOOL" \
      --app-dir "$APP_DIR" \
      --env-file "$APP_DIR/shared/.env.platform" \
      --edge-origin "$PUBLIC_EDGE_ORIGIN" \
      --expected-csp-mode "$EXPECTED_CSP_MODE"
fi

public_status restored
