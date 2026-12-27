#!/usr/bin/env bash
set +x
set -euo pipefail

# This supervisor owns only the origin-side fixture lifecycle for the external
# production load workflow.  The measured HTTP generator runs on the
# GitHub-hosted runner; no production retained-matrix generator is allowed
# here.
RUNTIME_ROOT="/opt/oldsparky/platform"
PLATFORM_ROOT="$RUNTIME_ROOT/current"
TOOLS_DIR="$PLATFORM_ROOT/tools"
OBSERVER_SHUTDOWN_HELPER="$TOOLS_DIR/platform_external_fixture_observer_shutdown.sh"
SETSID="/usr/bin/setsid"
SCRIPT_PATH="$(readlink -f -- "$TOOLS_DIR/platform_production_external_fixture_qa.sh")"
QA_PYTHON="$RUNTIME_ROOT/shared/venv/bin/python"
OUTPUT_ROOT_BASE="$RUNTIME_ROOT/shared/production-retained-matrix"
SYSTEM_PYTHON="/usr/bin/python3.12"
EXTERNAL_CONFIRMATION="RUN-PRODUCTION-EXTERNAL-LOAD"
TIMEOUT_DIAGNOSTICS_CONFIRMATION="RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS"
CPU_DIAGNOSTIC_CONFIRMATION="RUN-PRODUCTION-CPU-DIAGNOSTIC"
SSR_CAPACITY_CONFIRMATION="RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC"
LIFECYCLE_CONFIRMATION="RUN-PRODUCTION-TOURNAMENT-LIFECYCLE-10K"
LIFECYCLE_KIND="tournament_lifecycle_10k_v1"
LIFECYCLE_PROFILE="tournament-lifecycle-10k-v1"
EXPECTED_ORIGIN="https://old-sparky.com"
MAX_RUNTIME="180m"
# Explicit ``-B`` flags below are the primary contract.  Keep this defense
# for the venv-backed fixture and observer children as well, so no Python
# child writes into the root-owned active release.
export PYTHONDONTWRITEBYTECODE=1

if [[ "$EUID" -ne 0 ]]; then
  echo "Production external-load fixture supervisor must run as root." >&2
  exit 1
fi
if [[ "$(/usr/bin/readlink -f -- "${BASH_SOURCE[0]}")" != "$SCRIPT_PATH" ]]; then
  echo "Production external-load fixture must run from the active immutable release." >&2
  exit 1
fi
LOCK_HELPER="$TOOLS_DIR/platform_release_lock.sh"
if [[ ! -f "$LOCK_HELPER" || -L "$LOCK_HELPER" || ! -x "$LOCK_HELPER" ]]; then
  echo "Canonical retained-load lock helper is missing or unsafe." >&2
  exit 1
fi
if [[ ! -f "$OBSERVER_SHUTDOWN_HELPER" || -L "$OBSERVER_SHUTDOWN_HELPER" \
  || ! -r "$OBSERVER_SHUTDOWN_HELPER" || ! -x "$SETSID" ]]; then
  echo "Canonical observer shutdown support is missing or unsafe." >&2
  exit 1
fi
# The helper is selected only after the active immutable release path has been
# validated above; ShellCheck cannot resolve that runtime-derived source path.
# shellcheck source=/dev/null
source "$LOCK_HELPER"
# shellcheck source=/dev/null
source "$OBSERVER_SHUTDOWN_HELPER"
if [[ "${1:-}" == "--finalize-tournament-lifecycle-v1" ]]; then
  # The live supervisor already owns this lock. The signal helper verifies
  # its exact argv, flock parent, attempt, active release and private binding.
  exec "$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_abort_retained_load.py" "$@"
fi
ORIGINAL_ARGS=("$@")
platform_retained_load_lock_supervise "${ORIGINAL_ARGS[@]}" || {
  echo "Another retained load or cleanup operation is already running on this host." >&2
  exit 1
}
if [[ "${PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED:-}" != "1" ]]; then
  exit 0
fi
platform_retained_load_lock_open || {
  echo "Retained-load lock supervisor could not be validated." >&2
  exit 1
}
trap platform_retained_load_lock_close EXIT
source_binding_b64=""
run_attempt=""
input_handoff_sha256=""
fixture_kind=""
fixture_schedule=""
if (( $# < 7 || $# > 16 )); then
  echo "Usage: $0 $EXTERNAL_CONFIRMATION <target-sha> <concurrency> <run-id> external-vote <tournament-count> <users-per-tournament> [timeout-path] [typed options]" >&2
  exit 2
fi

confirmation="$1"
target_sha="$2"
concurrency="$3"
run_id="$4"
profile="$5"
external_vote_tournament_count="$6"
external_vote_users_per_tournament="$7"
timeout_diagnostics="${8:-false}"
next_extra_arg=9
if (( $# >= 9 )) && [[ "${9}" == "--source-binding-base64" ]]; then
  (( $# >= 10 )) || {
    echo "Source-binding option is incomplete." >&2
    exit 2
  }
  source_binding_b64="${10}"
  next_extra_arg=11
fi
while (( $# >= next_extra_arg )); do
  option_index="$next_extra_arg"
  value_index=$((next_extra_arg + 1))
  option="${!option_index}"
  value="${!value_index:-}"
  case "$option" in
    --run-attempt)
      [[ -z "$run_attempt" && -n "$value" ]] || {
        echo "Run-attempt option is invalid." >&2
        exit 2
      }
      run_attempt="$value"
      ;;
    --input-handoff-sha256)
      [[ -z "$input_handoff_sha256" && -n "$value" ]] || {
        echo "Input handoff digest option is invalid." >&2
        exit 2
      }
      input_handoff_sha256="$value"
      ;;
    --fixture-kind)
      [[ -z "$fixture_kind" && -n "$value" ]] || {
        echo "Fixture kind option is invalid." >&2
        exit 2
      }
      fixture_kind="$value"
      ;;
    --fixture-schedule)
      [[ -z "$fixture_schedule" && "$value" == "read-mix-concurrency-ramp-v1" ]] || {
        echo "External-load fixture schedule is invalid." >&2
        exit 2
      }
      fixture_schedule="$value"
      ;;
    *)
      echo "Unexpected external-load fixture option." >&2
      exit 2
      ;;
  esac
  (( $# >= value_index )) || {
    echo "External-load fixture option is incomplete." >&2
    exit 2
  }
  next_extra_arg=$((next_extra_arg + 2))
done
if [[ -z "$fixture_kind" ]]; then
  fixture_kind="external_load"
fi
if [[ "$profile" == "$LIFECYCLE_PROFILE" || "$fixture_kind" == "$LIFECYCLE_KIND" \
      || "$confirmation" == "$LIFECYCLE_CONFIRMATION" ]]; then
  [[ "$profile" == "$LIFECYCLE_PROFILE" && "$fixture_kind" == "$LIFECYCLE_KIND" \
    && "$confirmation" == "$LIFECYCLE_CONFIRMATION" && "$concurrency" == "20" \
    && "$external_vote_tournament_count" == "20" && "$external_vote_users_per_tournament" == "500" \
    && "$timeout_diagnostics" == "false" && -z "$fixture_schedule" \
    && -n "$run_attempt" && -n "$input_handoff_sha256" ]] || exit 2
elif [[ "$profile" != "external-vote" ]]; then
  echo "External-load fixture profile is unsupported." >&2
  exit 1
fi
if [[ -n "$fixture_schedule" ]] && [[ "$fixture_kind" != "external_load" \
  || "$external_vote_tournament_count" != "40" \
  || "$external_vote_users_per_tournament" != "500" \
  || "$timeout_diagnostics" != "false" ]]; then
  echo "Scheduled Ready Check fixture does not match the exact read-mix profile." >&2
  exit 1
fi
[[ "$target_sha" =~ ^[0-9a-f]{40}$ ]] || {
  echo "Target SHA must be a lowercase 40-character commit SHA." >&2
  exit 1
}
app_target_sha="$target_sha"
if [[ -n "$source_binding_b64" ]]; then
  binding_marker="$("$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_noop_source_binding.py" \
    validate-active-runtime-binding "$target_sha" "$source_binding_b64")" || {
    echo "Active source-binding tuple does not match the fixture release." >&2
    exit 1
  }
  if [[ "$binding_marker" =~ ^ACTIVE_RUNTIME_BINDING\ schema=1\ status=matched\ runner_sha=([0-9a-f]{40})\ app_target_sha=([0-9a-f]{40})$ ]] \
    && [[ "${BASH_REMATCH[1]}" == "$target_sha" ]]; then
    app_target_sha="${BASH_REMATCH[2]}"
  else
    echo "Active source-binding response is invalid." >&2
    exit 1
  fi
fi
unset control_email
control_email="$("$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_workflow_input_guard.py" \
  control-email-json-stdin)" || {
  echo "Control email is invalid." >&2
  exit 1
}
[[ -n "$control_email" ]] || {
  echo "Control email is invalid." >&2
  exit 1
}
if [[ ! "$concurrency" =~ ^[1-9][0-9]{0,2}$ ]] || (( concurrency > 256 )); then
  echo "Concurrency must be an integer from 1 to 256." >&2
  exit 1
fi
[[ "$run_id" =~ ^[1-9][0-9]{0,31}$ ]] || {
  echo "Run id must be numeric." >&2
  exit 1
}
if [[ -n "$run_attempt" && ! "$run_attempt" =~ ^[1-9][0-9]{0,8}$ ]]; then
  echo "Run attempt must be a positive decimal integer." >&2
  exit 1
fi
if [[ -n "$input_handoff_sha256" && ! "$input_handoff_sha256" =~ ^[0-9a-f]{64}$ ]]; then
  echo "Input handoff digest is invalid." >&2
  exit 1
fi
if [[ -n "$fixture_kind" && "$fixture_kind" != "external_load" \
  && "$fixture_kind" != "$LIFECYCLE_KIND" \
  && "$fixture_kind" != "cpu_diagnostic_only_v1" \
  && "$fixture_kind" != "ssr_capacity_diagnostic_v1" \
  && "$fixture_kind" != "ssr_html_capacity_diagnostic_v1" \
  && "$fixture_kind" != "ssr_html_capacity_composite_diagnostic_v1" ]]; then
  echo "Fixture kind is invalid." >&2
  exit 1
fi
if [[ ! "$external_vote_tournament_count" =~ ^[1-9][0-9]?$ ]] \
  || (( external_vote_tournament_count > 40 )); then
  echo "External vote tournament count must be between 1 and 40." >&2
  exit 1
fi
if [[ ! "$external_vote_users_per_tournament" =~ ^[1-9][0-9]{1,2}$ ]] \
  || (( external_vote_users_per_tournament < 14 || external_vote_users_per_tournament > 500 )); then
  echo "External vote users per tournament must be between 14 and 500." >&2
  exit 1
fi
[[ "$timeout_diagnostics" == "true" || "$timeout_diagnostics" == "false" ]] || {
  echo "Timeout diagnostics mode must be true or false." >&2
  exit 1
}
test -x "$QA_PYTHON" || {
  echo "Production QA Python runtime is missing." >&2
  exit 1
}
test -L "$RUNTIME_ROOT/current" || {
  echo "Active production release is missing." >&2
  exit 1
}

release_sha="$($SYSTEM_PYTHON -I -B - "$RUNTIME_ROOT/current/RELEASE.json" <<'PY'
import json
from pathlib import Path
import sys

payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(payload.get("source_git_commit", ""))
PY
)"
test "$release_sha" = "$app_target_sha" || {
  echo "Active production release does not match the validated app target SHA." >&2
  exit 1
}

platform_environment="$($SYSTEM_PYTHON -I -B "$TOOLS_DIR/platform_safe_env_exec.py" print-public-value PLATFORM_ENVIRONMENT)"
test "$platform_environment" = "production" || {
  echo "Production external-load fixture requires PLATFORM_ENVIRONMENT=production." >&2
  exit 1
}
platform_origin="$($SYSTEM_PYTHON -I -B "$TOOLS_DIR/platform_safe_env_exec.py" print-public-value PLATFORM_WEB_ORIGIN)"
test "$platform_origin" = "$EXPECTED_ORIGIN" || {
  echo "Production external-load fixture requires the canonical origin." >&2
  exit 1
}

run_root="$OUTPUT_ROOT_BASE/gha-$run_id"
export_dir="/tmp/old-sparky-production-retained-load-$run_id"
supervisor_exit_path="$export_dir/supervisor.exit"
export_created=0
export_dir_identity=""
observer_pid=""
observer_launch_in_progress=0
pending_supervisor_exit_status=""
# ShellCheck cannot infer functions invoked through a dynamically registered
# EXIT trap; this callback is reachable only when that trap fires.
# shellcheck disable=SC2317
write_supervisor_exit() {
  local supervisor_status=$?
  local observer_stopped=1
  # Ignore a second termination signal while the observer session is being
  # stopped. The terminal receipt must not race with a live progress writer.
  trap '' INT TERM
  if [[ -n "${observer_pid:-}" ]]; then
    if platform_external_fixture_stop_observer_group "$observer_pid"; then
      observer_pid=""
    else
      observer_stopped=0
      supervisor_status=1
      echo "Observer process group did not stop; withholding terminal fixture receipts." >&2
    fi
  fi
  if [[ "${progress_enabled:-0}" == "1" && "$observer_stopped" == "1" ]]; then
    record_progress "supervisor_exit" "${progress_stop_marker_seen:-false}" || true
    if [[ "${progress_write_failed:-0}" == "1" && "$supervisor_status" == "0" ]]; then
      supervisor_status=1
    fi
  fi
  if [[ "$observer_stopped" == "1" && "$export_created" == "1" && -n "$export_dir_identity" \
    && -d "$export_dir" && ! -L "$export_dir" \
    && "$(/usr/bin/stat -c '%d:%i:%u:%g:%a:%h' -- "$export_dir" 2>/dev/null || true)" == "$export_dir_identity" ]]; then
    if [[ ! -e "$supervisor_exit_path" && ! -L "$supervisor_exit_path" ]] \
      && (umask 077; set -o noclobber; printf '%s\n' "$supervisor_status" > "$supervisor_exit_path") \
      && chmod 0600 "$supervisor_exit_path" 2>/dev/null \
      && [[ "${export_uid:-}" =~ ^[0-9]+$ && "${export_gid:-}" =~ ^[0-9]+$ ]] \
      && chown "$export_uid:$export_gid" "$supervisor_exit_path" 2>/dev/null; then
      local leaf_metadata
      local leaf_device leaf_inode leaf_uid leaf_gid leaf_mode leaf_links
      leaf_metadata="$(/usr/bin/stat -c '%d:%i:%u:%g:%a:%h' -- "$supervisor_exit_path" 2>/dev/null || true)"
      IFS=: read -r leaf_device leaf_inode leaf_uid leaf_gid leaf_mode leaf_links <<< "$leaf_metadata"
      if [[ "$leaf_device" != "${export_dir_identity%%:*}" \
        || ! "$leaf_inode" =~ ^[0-9]+$ \
        || "$leaf_uid" != "$export_uid" || "$leaf_gid" != "$export_gid" \
        || "$leaf_mode" != "600" || "$leaf_links" != "1" \
        || ! -f "$supervisor_exit_path" || -L "$supervisor_exit_path" ]]; then
        supervisor_status=1
      fi
    else
      supervisor_status=1
    fi
  fi
  # This trap replaces the acquisition trap above; close the retained-load
  # descriptor explicitly before returning the supervisor status.
  platform_retained_load_lock_close
  exit "$supervisor_status"
}
trap write_supervisor_exit EXIT
# shellcheck disable=SC2317
handle_supervisor_signal() {
  local requested_status="$1"
  if [[ "${observer_launch_in_progress:-0}" == "1" ]]; then
    pending_supervisor_exit_status="$requested_status"
    return 0
  fi
  exit "$requested_status"
}
trap 'handle_supervisor_signal 130' INT
trap 'handle_supervisor_signal 143' TERM
validate_fixture_confirmation() {
  case "$confirmation:$fixture_kind" in
    "$LIFECYCLE_CONFIRMATION:$LIFECYCLE_KIND") return 0 ;;
    "$EXTERNAL_CONFIRMATION:external_load"|"$TIMEOUT_DIAGNOSTICS_CONFIRMATION:external_load"|\
      "$CPU_DIAGNOSTIC_CONFIRMATION:cpu_diagnostic_only_v1"|\
      "$SSR_CAPACITY_CONFIRMATION:ssr_capacity_diagnostic_v1"|\
      "$SSR_CAPACITY_CONFIRMATION:ssr_html_capacity_diagnostic_v1"|\
      "$SSR_CAPACITY_CONFIRMATION:ssr_html_capacity_composite_diagnostic_v1") ;;
    *)
      echo "Fixture kind does not match its diagnostic confirmation." >&2
      return 1
      ;;
  esac
  if [[ "$timeout_diagnostics" == "true" ]]; then
    [[ "$confirmation" == "$TIMEOUT_DIAGNOSTICS_CONFIRMATION" ]] || {
      echo "Timeout diagnostics require the dedicated timeout-diagnostics confirmation." >&2
      return 1
    }
    return 0
  fi
  if [[ "$confirmation" == "$EXTERNAL_CONFIRMATION" ]]; then
    return 0
  fi
  if [[ "$confirmation" == "$CPU_DIAGNOSTIC_CONFIRMATION" \
    || "$confirmation" == "$SSR_CAPACITY_CONFIRMATION" ]]; then
    [[ "$external_vote_tournament_count" == "1" \
      && "$external_vote_users_per_tournament" == "14" ]] || {
      echo "Diagnostic fixture confirmation requires the exact one-by-fourteen fixture." >&2
      return 1
    }
    [[ "$timeout_diagnostics" == "false" ]] || {
      echo "Diagnostic fixture confirmation cannot enable timeout diagnostics." >&2
      return 1
    }
    return 0
  fi
  echo "External-load fixture requires an approved confirmation." >&2
  return 1
}
artifact_owner_json="$("$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_retained_load_export_executor.py" owner)" || {
  echo "Dedicated retained-load artifact owner is not available." >&2
  exit 1
}
artifact_owner_pair="$("$SYSTEM_PYTHON" -I -B -c '
import json
import sys

try:
    payload = json.load(sys.stdin)
except (TypeError, json.JSONDecodeError):
    raise SystemExit(1)
if (
    not isinstance(payload, dict)
    or set(payload) != {"uid", "gid"}
    or type(payload.get("uid")) is not int
    or type(payload.get("gid")) is not int
    or payload["uid"] <= 0
    or payload["gid"] <= 0
):
    raise SystemExit(1)
print("{} {}".format(payload["uid"], payload["gid"]))
' <<< "$artifact_owner_json")" || {
  echo "Dedicated retained-load artifact owner projection is invalid." >&2
  exit 1
}
read -r export_uid export_gid <<< "$artifact_owner_pair"
if [[ -e "$run_root" || -L "$run_root" ]]; then
  echo "A production external-load run already exists for this GitHub run id." >&2
  exit 1
fi
if [[ -e "$export_dir" || -L "$export_dir" ]]; then
  echo "A retained-load artifact export already exists for this GitHub run id." >&2
  exit 1
fi

install -d -o root -g root -m 0700 "$OUTPUT_ROOT_BASE"
install -d -o root -g root -m 0700 "$run_root"
/usr/bin/mkdir -m 0700 -- "$export_dir"
/usr/bin/chown "$export_uid:$export_gid" -- "$export_dir"
/usr/bin/chmod 0700 -- "$export_dir"
export_dir_identity="$(/usr/bin/stat -c '%d:%i:%u:%g:%a:%h' -- "$export_dir")"
export_created=1
validate_fixture_confirmation || exit 1
private_ready=0
if [[ "$fixture_kind" == "external_load" && -z "$fixture_schedule" \
      && "$timeout_diagnostics" == "false" && "$confirmation" == "$EXTERNAL_CONFIRMATION" ]]; then
  # The dispatcher normalizes ordinary fixtures without a --fixture-kind pair.
  # Never fall back to a public tournament if the attempt binding is missing.
  [[ "$run_attempt" == "1" && -n "$input_handoff_sha256" ]] || {
    echo "Private Ready Check fixture binding is incomplete." >&2
    exit 1
  }
  private_ready=1
  # A killed prepare command can leave its log before final permissions.
  umask 077
fi
if [[ "$fixture_kind" == "cpu_diagnostic_only_v1" \
  || "$fixture_kind" == "ssr_capacity_diagnostic_v1" \
  || "$fixture_kind" == "ssr_html_capacity_diagnostic_v1" \
  || "$fixture_kind" == "ssr_html_capacity_composite_diagnostic_v1" ]] \
  && [[ -z "$run_attempt" || -z "$input_handoff_sha256" ]]; then
  echo "Typed diagnostic fixture binding is incomplete." >&2
  exit 1
fi
log_path="$run_root/canonical.log"
server_observability_log="$run_root/server-observability.json"
external_vote_root="$run_root/external-vote"
if [[ "$private_ready" != "1" ]]; then
  install -d -o root -g root -m 0700 "$external_vote_root"
fi
external_vote_report="$external_vote_root/external-vote.json"
external_vote_timing="$external_vote_root/fixture-timing.json"
external_vote_manifest="$external_vote_root/manifest.json"
external_vote_summary="$external_vote_root/matrix-summary.json"
external_vote_complete="$export_dir/complete"
if [[ "$fixture_kind" == "$LIFECYCLE_KIND" ]]; then
  external_vote_complete="$run_root/lifecycle-stop-$run_attempt"
fi
external_vote_ready="$export_dir/ready"
external_vote_observer_output="$external_vote_root/server-observability.json"
external_vote_observer_log="$external_vote_root/server-observer.log"
external_vote_progress="$run_root/observer-progress.json"
timeout_diagnostic_ids_path="$export_dir/timeout-diagnostic-ids.json"
progress_enabled=0
progress_write_failed=0
progress_stop_marker_seen=false
if [[ -n "$run_attempt" ]]; then
  progress_enabled=1
fi
completion_marker_was_present() {
  [[ -f "$1" && ! -L "$1" ]]
}
record_progress() {
  local phase="$1"
  local stop_marker_seen="${2:-false}"
  local observer_exit_code="${3:-}"
  local progress_args=(
    --progress-path "$external_vote_progress"
    --record-progress-phase "$phase"
    --source-sha "$target_sha"
    --external-run-id "$run_id"
    --run-attempt "$run_attempt"
    --profile-id "$profile"
    --stop-marker-seen "$stop_marker_seen"
  )
  if [[ -n "$observer_exit_code" ]]; then
    progress_args+=(--observer-exit-code "$observer_exit_code")
  fi
  if ! "$QA_PYTHON" -B "$TOOLS_DIR/platform_external_load_observer.py" \
    "${progress_args[@]}" >/dev/null 2>&1; then
    progress_write_failed=1
    return 1
  fi
}
fixture_source_binding_args=(--runner-sha "$target_sha")
if [[ -n "$source_binding_b64" ]]; then
  fixture_source_binding_args+=(--source-binding-base64 "$source_binding_b64")
fi
if [[ -n "$fixture_schedule" ]]; then
  fixture_source_binding_args+=(--fixture-schedule "$fixture_schedule")
fi
unset fixture_stdin
fixture_stdin=""
if [[ "$fixture_kind" == "$LIFECYCLE_KIND" ]]; then
  fixture_stdin="$control_email"
  fixture_source_binding_args+=(--lifecycle "$run_id" "$run_attempt" "$input_handoff_sha256")
elif [[ "$private_ready" == "1" ]]; then
  fixture_stdin="$control_email"
  fixture_source_binding_args+=(--private-ready "$run_id" "$run_attempt" "$input_handoff_sha256")
fi

set +e
if [[ "$progress_enabled" == "1" ]]; then
  if ! record_progress "fixture_setup_requested" false && [[ "$private_ready" == "1" ]]; then
    exit 1
  fi
fi
timeout --signal=TERM --kill-after=30s "$MAX_RUNTIME" \
  env PLATFORM_RUNTIME_SERVICE=qa \
  "$QA_PYTHON" -B "$TOOLS_DIR/platform_prepare_external_vote_fixture.py" \
    --env-file "$RUNTIME_ROOT/shared/.env.platform" \
    --origin "$EXPECTED_ORIGIN" \
    --local-origin "http://127.0.0.1:8010" \
    --report-path "$external_vote_report" \
    --manifest-path "$external_vote_manifest" \
    --tournament-count "$external_vote_tournament_count" \
    --users-per-tournament "$external_vote_users_per_tournament" \
    --concurrency "$concurrency" \
    --http-timeout 30 \
    "${fixture_source_binding_args[@]}" \
    > "$run_root/qa-command.log" 2>&1 <<< "$fixture_stdin"
qa_status="$?"
unset fixture_stdin control_email
set -e

# The command log can contain exception text, request values or credential
# material from a failed setup.  Reduce it to one bounded fixed-schema record
# before anything is exported, then remove the raw source.
"$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_evidence_sanitizer.py" \
  --input "$run_root/qa-command.log" --output "$log_path"
rm -f -- "$run_root/qa-command.log"
test ! -e "$run_root/qa-command.log"

write_fixture_summary() {
"$SYSTEM_PYTHON" -I -B - "$external_vote_report" "$external_vote_summary" \
  "$qa_status" \
  "$external_vote_tournament_count" "$external_vote_users_per_tournament" "$private_ready" <<'PY'
import json
import os
from pathlib import Path
import sys
import tempfile

(
    report_path,
    summary_path,
    status,
    tournament_count,
    users_per_tournament,
    private_ready,
) = sys.argv[1:]
try:
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
except (OSError, UnicodeDecodeError, json.JSONDecodeError):
    report = {}
if not isinstance(report, dict):
    report = {}
marker = str(report.get("marker") or "")
user_ids = report.get("user_ids") if isinstance(report.get("user_ids"), list) else []
tournament_ids = report.get("tournament_ids") if isinstance(report.get("tournament_ids"), list) else []
passed = int(status) == 0 and report.get("passed") is True
if private_ready == "1" and (
    not passed or not marker or report.get("report_path") != report_path
    or len(tournament_ids) != int(tournament_count)
    or len(user_ids) != int(tournament_count) * int(users_per_tournament)
):
    raise SystemExit("Private Ready Check completion report is incomplete")
summary = {
    "mode": "write-burst",
    # This is emitted before cleanup.  Only the independent final cleanup
    # receipt can authoritatively state whether the control account survived.
    "control_account_preserved": None,
    "planned_tournaments": int(tournament_count),
    "completed_tournaments": len(tournament_ids),
    "planned_users": int(tournament_count) * int(users_per_tournament),
    "completed_users": len(user_ids),
    "passed": passed,
    "external_vote_fixture": {
        "tournament_count": int(tournament_count),
        "users_per_tournament": int(users_per_tournament),
        "measurement_runs_on_external_runner": True,
    },
    "rows": [{
        "synthetic_users": len(user_ids),
        "report_path": report_path,
        "result": {
            "passed": passed,
            "marker": marker,
            "report_path": report_path,
        },
    }],
}
data = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
if private_ready == "1":
    # An interrupted write must not mask the exact durable recovery record.
    destination = Path(summary_path)
    tmp = tempfile.NamedTemporaryFile(dir=destination.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        # Exclusive retained lock, private run directory, no prior summary.
        if os.path.lexists(destination):
            raise SystemExit("Private Ready Check summary already exists")
        os.rename(tmp.name, destination)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
else:
    Path(summary_path).write_text(data, encoding="utf-8")
PY
}
if [[ "$private_ready" == "1" ]]; then
  if [[ ! -s "$external_vote_report" || ! -s "$external_vote_manifest" ]]; then
    qa_status=1
  fi
elif [[ "$fixture_kind" != "$LIFECYCLE_KIND" || "$qa_status" == "0" ]]; then
  write_fixture_summary
fi

if [[ "$qa_status" == "0" && -s "$external_vote_manifest" ]]; then
  # The manifest is temporary session credential material. It is exported
  # only to the dedicated artifact export and is never in a report or
  # Actions artifact.
  if [[ "$private_ready" == "1" || "$fixture_kind" == "$LIFECYCLE_KIND" || "$fixture_kind" == "cpu_diagnostic_only_v1" \
    || "$fixture_kind" == "ssr_capacity_diagnostic_v1" \
    || "$fixture_kind" == "ssr_html_capacity_diagnostic_v1" \
    || "$fixture_kind" == "ssr_html_capacity_composite_diagnostic_v1" ]]; then
    /usr/bin/python3.12 -I -B - \
      "$run_root" "$external_vote_manifest" "$run_id" "$run_attempt" \
      "$target_sha" "$app_target_sha" "$input_handoff_sha256" "$fixture_kind" \
      "$external_vote_tournament_count" "$external_vote_users_per_tournament" 2>/dev/null <<'PY' || {
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

run_root, manifest_path = (Path(value) for value in sys.argv[1:3])
run_id, attempt, source_sha, app_sha, input_sha, fixture_kind, count, width = sys.argv[3:]
private_ready = fixture_kind == "external_load"
if (
    re.fullmatch(r"[1-9][0-9]{0,31}", run_id) is None
    or run_root.name != f"gha-{run_id}" or manifest_path != run_root / "external-vote" / "manifest.json"
    or re.fullmatch(r"[1-9][0-9]{0,8}", attempt) is None
    or re.fullmatch(r"[0-9a-f]{40}", source_sha) is None
    or re.fullmatch(r"[0-9a-f]{40}", app_sha) is None
    or re.fullmatch(r"[0-9a-f]{64}", input_sha) is None
    or fixture_kind not in {
        "external_load",
        "cpu_diagnostic_only_v1",
        "tournament_lifecycle_10k_v1",
        "ssr_capacity_diagnostic_v1",
        "ssr_html_capacity_diagnostic_v1",
        "ssr_html_capacity_composite_diagnostic_v1",
    }
):
    raise SystemExit(1)
root_meta = run_root.lstat()
if not stat.S_ISDIR(root_meta.st_mode) or root_meta.st_uid != 0 or root_meta.st_gid != 0 or stat.S_IMODE(root_meta.st_mode) != 0o700:
    raise SystemExit(1)
vote_meta = (run_root / "external-vote").lstat()
if not stat.S_ISDIR(vote_meta.st_mode) or vote_meta.st_uid != 0 or vote_meta.st_gid != 0 or stat.S_IMODE(vote_meta.st_mode) != 0o700:
    raise SystemExit(1)
flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
fd = os.open(manifest_path, flags)
try:
    meta = os.fstat(fd)
    limit = 24 * 1024 * 1024 if private_ready or fixture_kind == "tournament_lifecycle_10k_v1" else 1_048_576
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0 or meta.st_gid != 0 or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) != 0o600 or not 0 < meta.st_size <= limit:
        raise SystemExit(1)
    digest = hashlib.sha256()
    remaining = meta.st_size
    pieces = bytearray()
    while chunk := os.read(fd, min(65536, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            raise SystemExit(1)
        digest.update(chunk)
        if private_ready:
            pieces.extend(chunk)
    if remaining or os.fstat(fd).st_ctime_ns != meta.st_ctime_ns or not os.path.samestat(meta, manifest_path.lstat()):
        raise SystemExit(1)
    if fixture_kind == "tournament_lifecycle_10k_v1":
        from_check = json.loads((manifest_path.parent / "external-vote.json").read_bytes())
        if from_check.get("fixture_manifest_sha256") != digest.hexdigest():
            raise SystemExit(1)
finally:
    os.close(fd)
record = {
    "schema": 1,
    "fixture_kind": fixture_kind,
    "external_run_id": run_id,
    "external_run_attempt": attempt,
    "source_sha": source_sha,
    "app_target_sha": app_sha,
    "input_handoff_sha256": input_sha,
    "fixture_manifest_sha256": digest.hexdigest(),
}
if private_ready:
    # Use the same immutable-release validator as the staged abort reader.
    sys.path.insert(0, "/opt/oldsparky/platform/current/tools")
    from platform_abort_retained_load import _private_ready_report_digest, _reject_duplicate_keys

    try:
        manifest = json.loads(pieces.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(manifest, dict):
            raise ValueError
        report_digest = _private_ready_report_digest(
            run_root, source_sha, app_sha, manifest=manifest, dimensions=(int(count), int(width)),
        )
    except (OSError, ValueError, TypeError, RecursionError):
        raise SystemExit(1) from None
    if report_digest is None:
        raise SystemExit(1)
    record["fixture_report_sha256"] = report_digest
destination = run_root / "diagnostic-abort-binding.json"
data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
create_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
out = os.open(destination, create_flags, 0o600)
try:
    metadata = os.fstat(out)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_gid != 0 or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600:
        raise SystemExit(1)
    with os.fdopen(out, "wb", closefd=False) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
finally:
    os.close(out)
PY
    echo "Typed fixture abort binding could not be published safely." >&2
    qa_status=1
  }
  fi
  if [[ "$qa_status" == "0" ]]; then
    install -o "$export_uid" -g "$export_gid" -m 0600 \
      "$external_vote_manifest" "$export_dir/manifest.json"
  fi
  if [[ "$fixture_kind" == "$LIFECYCLE_KIND" ]]; then
    [[ ! -e "$external_vote_complete" && ! -L "$external_vote_complete" ]] || exit 1
  else
    rm -f -- "$external_vote_complete"
  fi
  rm -f -- "$external_vote_ready"

  # Bind the observer to the exact fixture created by this run.  The prepare
  # command writes the marker to both the manifest and report; requiring an
  # exact, independently validated match prevents a stale/shared fixture from
  # being presented as origin evidence for this external run.
  fixture_marker=""
  if [[ "$qa_status" == "0" ]] && ! fixture_marker="$($SYSTEM_PYTHON -I -B - "$external_vote_manifest" "$external_vote_report" 2>/dev/null <<'PY'
import json
import re
from pathlib import Path
import sys

manifest_path, report_path = (Path(value) for value in sys.argv[1:])
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
report = json.loads(report_path.read_text(encoding="utf-8"))
marker = manifest.get("marker")
if not isinstance(marker, str) or re.fullmatch(r"preprod[0-9]{12}[0-9a-f]{4}", marker) is None:
    raise SystemExit("prepared fixture marker is invalid")
if report.get("marker") != marker:
    raise SystemExit("prepared fixture marker/report mismatch")
print(marker)
PY
  )"; then
    echo "Prepared fixture marker could not be validated for observer binding." >&2
    rm -f -- "$external_vote_manifest" "$export_dir/manifest.json"
    qa_status=1
  fi

  if [[ "$qa_status" == "0" && -n "$fixture_marker" ]]; then
  if [[ "$progress_enabled" == "1" ]]; then
    record_progress "observer_startup" false || true
  fi
  set +e
  observer_args=(
    "$TOOLS_DIR/platform_external_load_observer.py"
    --env-file "$RUNTIME_ROOT/shared/.env.platform"
    --output "$external_vote_observer_output"
    --stop-file "$external_vote_complete"
    --interval 1
    --max-runtime 10_800
    --fixture-marker "$fixture_marker"
    --external-run-id "$run_id"
  )
  if [[ "$progress_enabled" == "1" ]]; then
    observer_args+=(
      --run-attempt "$run_attempt"
      --source-sha "$target_sha"
      --progress-path "$external_vote_progress"
      --profile-id "$profile"
    )
  fi
  if [[ "$timeout_diagnostics" == "true" ]]; then
    observer_args+=(--diagnostic-id-file "$timeout_diagnostic_ids_path")
  fi
  observer_launch_in_progress=1
  "$SETSID" timeout --signal=TERM --kill-after=30s "$MAX_RUNTIME" \
    env PLATFORM_RUNTIME_SERVICE=observer \
    "$QA_PYTHON" -B "${observer_args[@]}" \
      > "$external_vote_observer_log" 2>&1 &
  observer_pid="$!"
  observer_launch_in_progress=0
  if [[ -n "$pending_supervisor_exit_status" ]]; then
    exit "$pending_supervisor_exit_status"
  fi
  set -e
  sleep 1
  kill -0 "$observer_pid" 2>/dev/null || {
    echo "External-load observer failed to start." >&2
    qa_status=1
  }
  if [[ "$private_ready" == "1" && "$progress_write_failed" != "0" ]]; then
    qa_status=1
  fi
  if [[ "$qa_status" == "0" ]]; then
    : > "$external_vote_ready"
    chown "$export_uid:$export_gid" "$external_vote_ready"
    chmod 0600 "$external_vote_ready"
    printf 'PRODUCTION_EXTERNAL_LOAD_READY=%s\n' "$export_dir/manifest.json"
  fi
  observer_deadline=$(( $(date +%s) + 10800 ))
  observer_waited_early=0
  observer_early_status=0
  while [[ ! -e "$external_vote_complete" && "$qa_status" == "0" ]]; do
    if ! kill -0 "$observer_pid" 2>/dev/null; then
      wait "$observer_pid" 2>/dev/null || observer_early_status="$?"
      observer_waited_early=1
      echo "External-load observer exited before the load completed." >&2
      qa_status=1
      break
    fi
    if (( $(date +%s) >= observer_deadline )); then
      echo "External load completion barrier timed out." >&2
      qa_status=1
      break
    fi
    sleep 1
  done
  # Snapshot whether the client completed before the supervisor creates its
  # forced stop marker.  The observer needs the marker in either case to exit,
  # but only the pre-existing regular marker proves client completion.
  if completion_marker_was_present "$external_vote_complete"; then
    progress_stop_marker_seen=true
  else
    progress_stop_marker_seen=false
  fi
  if [[ "$fixture_kind" == "$LIFECYCLE_KIND" && "$progress_stop_marker_seen" != "true" ]]; then
    qa_status=1
    if [[ "$observer_waited_early" == "0" ]]; then
      platform_external_fixture_stop_observer_group "$observer_pid" || exit 1
      observer_waited_early=1
      observer_early_status=1
    fi
  elif [[ ! -e "$external_vote_complete" ]]; then
    : > "$external_vote_complete"
    chown "$export_uid:$export_gid" "$external_vote_complete"
    chmod 0600 "$external_vote_complete"
  fi
  if [[ "$observer_waited_early" == "1" ]]; then
    observer_status="$observer_early_status"
    observer_pid=""
  else
    observer_status=0
    wait "$observer_pid" 2>/dev/null || observer_status="$?"
    observer_pid=""
  fi
  if [[ "$progress_enabled" == "1" ]]; then
    record_progress "observer_reaped" "$progress_stop_marker_seen" "$observer_status" || true
  fi
  if [[ "$observer_status" != "0" ]]; then
    qa_status=1
  fi
  if [[ -s "$external_vote_observer_output" ]]; then
    cp "$external_vote_observer_output" "$server_observability_log"
  else
    # Preserve a debuggable fixed-schema failure without exporting the raw
    # observer stderr (which may contain paths, IDs or SQL diagnostics).
    "$SYSTEM_PYTHON" -I -B - "$server_observability_log" "$observer_status" <<'PY'
import json
from pathlib import Path
import sys

destination, status = sys.argv[1:]
Path(destination).write_text(
    json.dumps(
        {
            "schema": 1,
            "available": False,
            "error_class": "observer_unavailable",
            "observer_exit_code": int(status),
            "binding": {"complete": False},
            "system": {},
            "server_request_perf_logs": {"logged_requests": 0},
            "server_ssr_observability": {"timeout_diagnostics": {"rows": []}},
        },
        sort_keys=True,
    )
    + "\n",
    encoding="utf-8",
)
PY
  fi
  if [[ "$fixture_kind" == "$LIFECYCLE_KIND" && "$qa_status" == "0" ]]; then
    # Scope the post-client proof to the original private inventory. A failed
    # proof never disables independent cleanup or publishes the raw error.
    timeout --signal=TERM --kill-after=10s 120s env PLATFORM_RUNTIME_SERVICE=qa \
      "$QA_PYTHON" -B "$TOOLS_DIR/platform_prepare_external_vote_fixture.py" \
      --env-file "$RUNTIME_ROOT/shared/.env.platform" --report-path "$external_vote_report" \
      --manifest-path "$external_vote_manifest" --tournament-count 20 --users-per-tournament 500 \
      --concurrency 20 --verify-lifecycle "${fixture_source_binding_args[@]}" >/dev/null 2>&1 || qa_status=1
  fi
  # No credential-bearing manifest should survive the measurement barrier.
  rm -f -- "$external_vote_manifest" "$export_dir/manifest.json" "$export_dir/timeout-diagnostic-ids.json" "$external_vote_ready"
  test ! -e "$external_vote_manifest"
  test ! -e "$export_dir/manifest.json"
  test ! -e "$export_dir/timeout-diagnostic-ids.json"
  rm -f -- "$external_vote_observer_log"
  test ! -e "$external_vote_observer_log"
  fi
fi

if [[ "$private_ready" == "1" ]]; then
  rm -f -- "$external_vote_manifest" "$export_dir/manifest.json" "$external_vote_ready"
  if [[ "$qa_status" == "0" && "$progress_write_failed" == "0" ]]; then
    write_fixture_summary
  else
    qa_status=1
  fi
fi

shopt -s nullglob
summaries=("$run_root"/*/matrix-summary.json)
shopt -u nullglob
if [[ "$private_ready" == "1" ]]; then
  if [[ "$qa_status" == "0" ]]; then
    [[ ${#summaries[@]} == 1 && "${summaries[0]}" == "$external_vote_summary" ]] || exit 1
  else
    # Let the timing projector emit its fixed failure shape. Only durable
    # recovery may create the missing private inventory and cleanup summary.
    [[ ${#summaries[@]} == 0 && ! -L "$external_vote_summary" ]] || exit 1
  fi
  summary_path="$external_vote_summary"
elif (( ${#summaries[@]} != 1 )); then
  summary_path="$run_root/matrix-summary.json"
  "$SYSTEM_PYTHON" -I -B - "$summary_path" "$run_id" "$qa_status" <<'PY'
import json
from pathlib import Path
import sys

path, run_id, status = sys.argv[1:]
Path(path).write_text(
    json.dumps(
        {
            "passed": False,
            "error": "production_external_load_summary_missing_or_ambiguous",
            "github_run_id": int(run_id),
            "exit_code": int(status),
        },
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY
else
  summary_path="${summaries[0]}"
fi

if [[ "$progress_enabled" == "1" ]]; then
  record_progress "export_summary" "$progress_stop_marker_seen" || true
fi

# Keep the exact origin-side report private until the compact export is copied.
find "$run_root" -xdev -type f -links 1 \
  -exec chown root:root -- {} + \
  -exec chmod 0600 -- {} +

safe_matrix_summary="$run_root/fixture-export-matrix-summary.json"
if [[ "$fixture_kind" == "$LIFECYCLE_KIND" ]]; then
  rm -f -- "$external_vote_manifest" "$export_dir/manifest.json" "$external_vote_ready"
  if [[ "$qa_status" == "0" && "$progress_write_failed" == "0" \
        && -f "$external_vote_root/terminal.json" && ! -L "$external_vote_root/terminal.json" ]]; then
    safe_matrix_summary="$external_vote_root/terminal.json"
  else
    qa_status=1
    (umask 077; set -o noclobber; printf '%s\n' '{"schema":1,"passed":false}' > "$safe_matrix_summary")
  fi
else
env PLATFORM_RUNTIME_SERVICE=qa "$QA_PYTHON" -B \
  "$TOOLS_DIR/platform_prepare_external_vote_fixture.py" \
  --project-fixture-timing "$external_vote_timing" \
  "$summary_path" "$safe_matrix_summary" "$qa_status"
fi
install -o "$export_uid" -g "$export_gid" -m 0600 \
  "$safe_matrix_summary" "$export_dir/matrix-summary.json"
install -o "$export_uid" -g "$export_gid" -m 0600 \
  "$log_path" "$export_dir/canonical.log"
if [[ -s "$server_observability_log" ]]; then
  install -o "$export_uid" -g "$export_gid" -m 0600 \
    "$server_observability_log" "$export_dir/server-observability.json"
fi
printf 'PRODUCTION_EXTERNAL_LOAD_EXPORT=%s\n' "$export_dir"
printf 'PRODUCTION_EXTERNAL_LOAD_SUMMARY=%s\n' "$export_dir/matrix-summary.json"
printf 'PRODUCTION_EXTERNAL_LOAD_RUN_ROOT=%s\n' "$run_root"
printf 'PRODUCTION_EXTERNAL_LOAD_EXIT_CODE=%s\n' "$qa_status"
exit "$qa_status"
