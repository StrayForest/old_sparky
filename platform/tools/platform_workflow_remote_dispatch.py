#!/usr/bin/env python3
"""Fixed-argv remote entry point for production workflow SSH calls.

The SSH command line is deliberately constant.  Dispatch data is read from
stdin as a bounded JSON document and validated before any production helper or
filesystem mutation is reached.  Validated values cross only closed argv or
stdin boundaries; they are never interpolated into a remote shell command.
"""

from __future__ import annotations

import importlib.util
import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess  # nosec B404 - all argv below is fixed or validated data.
import sys
import time
from typing import Any


def _is_immutable_host_tools_dispatcher(path: Path) -> bool:
    """Recognize the release-independent host-tools dispatcher path."""

    try:
        resolved = path.resolve()
    except OSError:
        return False
    return bool(
        resolved.name == "platform_workflow_remote_dispatch.py"
        and re.fullmatch(r"[0-9a-f]{40}", resolved.parent.name) is not None
        and resolved.parent.parent.name == "host-tools"
    )


def _invoked_with_explicit_bytecode_flag() -> bool:
    """Require a literal interpreter ``-B`` flag for immutable generations.

    ``sys.dont_write_bytecode`` is also enabled by ``PYTHONDONTWRITEBYTECODE``
    (and therefore cannot prove that the caller supplied the required
    interpreter flag).  The production host is Linux, so inspect the kernel's
    immutable process command line before importing any sibling module.  A
    missing or unreadable command line fails closed.
    """

    try:
        argv = Path("/proc/self/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    argv = [argument for argument in argv if argument]
    if len(argv) < 2:
        return False
    script_argument = os.fsencode(str(Path(__file__)))
    try:
        script_index = argv.index(script_argument, 1)
    except ValueError:
        # The regression test executes the fixed source through ``-c`` so it
        # can patch only local metadata checks.  Keep the same explicit-flag
        # contract for that interpreter contour.
        try:
            script_index = argv.index(b"-c", 1)
        except ValueError:
            return False
    return b"-B" in argv[1:script_index]


# ``-I`` isolates imports, but it does not disable Python's implicit
# ``__pycache__`` writes.  A generation is root-owned and immutable by
# contract; fail before importing the sibling guard if an operator invokes
# this entrypoint without ``-B``.  This also prevents a truncated pyc from
# being left behind when the caller applies a tight output/file-size limit.
if _is_immutable_host_tools_dispatcher(Path(__file__)) and not _invoked_with_explicit_bytecode_flag():
    raise SystemExit(2)

try:
    from platform_workflow_input_guard import (
        DELETE_CONFIRMATION,
        CPU_DIAGNOSTIC_OFF_WINDOW_MS,
        CPU_DIAGNOSTIC_GAP_WINDOW_MS,
        CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD,
        TOURNAMENT_LIFECYCLE_KIND,
        WorkflowInputError,
        load_stdin_payload,
        validate_external_payload,
    )
except ModuleNotFoundError:  # Imported as ``tools.*`` by local tests.
    try:
        from tools.platform_workflow_input_guard import (
            DELETE_CONFIRMATION,
            CPU_DIAGNOSTIC_OFF_WINDOW_MS,
            CPU_DIAGNOSTIC_GAP_WINDOW_MS,
            CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD,
            TOURNAMENT_LIFECYCLE_KIND,
            WorkflowInputError,
            load_stdin_payload,
            validate_external_payload,
        )
    except ModuleNotFoundError:
        # Isolated staged execution deliberately removes the script directory
        # from sys.path.  Load only the fixed sibling guard in that contour.
        guard_path = Path(__file__).with_name("platform_workflow_input_guard.py")
        guard_spec = importlib.util.spec_from_file_location(
            "platform_workflow_input_guard_staged", guard_path
        )
        if guard_spec is None or guard_spec.loader is None:
            raise
        guard_module = importlib.util.module_from_spec(guard_spec)
        guard_spec.loader.exec_module(guard_module)
        DELETE_CONFIRMATION = guard_module.DELETE_CONFIRMATION
        CPU_DIAGNOSTIC_OFF_WINDOW_MS = guard_module.CPU_DIAGNOSTIC_OFF_WINDOW_MS
        CPU_DIAGNOSTIC_GAP_WINDOW_MS = guard_module.CPU_DIAGNOSTIC_GAP_WINDOW_MS
        CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD = (
            guard_module.CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD
        )
        TOURNAMENT_LIFECYCLE_KIND = guard_module.TOURNAMENT_LIFECYCLE_KIND
        WorkflowInputError = guard_module.WorkflowInputError
        load_stdin_payload = guard_module.load_stdin_payload
        validate_external_payload = guard_module.validate_external_payload


RUNTIME_ROOT = Path("/opt/oldsparky/platform")
ACTIVE_TOOLS_DIR = Path(__file__).parent
HOST_TOOLS_ROOT = RUNTIME_ROOT / "shared" / "host-tools"
EXTERNAL_HELPER = ACTIVE_TOOLS_DIR / "platform_production_external_fixture_qa.sh"
RETAINED_LOAD_CLEANUP_HELPER_NAME = "platform_production_retained_load_cleanup_qa.sh"
LIVE_HELPER = ACTIVE_TOOLS_DIR / "platform_live_launch_supervisor.sh"
LIVE_USER_QA_HELPER = ACTIVE_TOOLS_DIR / "platform_live_user_qa_dispatch.py"
CPU_DIAGNOSTIC_PLAN_HELPER = ACTIVE_TOOLS_DIR / "platform_cpu_diagnostic_plan.py"
CANDIDATE_ACCEPTANCE_RECEIPT_HELPER = ACTIVE_TOOLS_DIR / "platform_candidate_acceptance_receipt.py"
CPU_DIAGNOSTIC_OUTPUT_CAP = 32_768
CPU_DIAGNOSTIC_FAILURE_CAP = 512
CPU_DIAGNOSTIC_FAILURE_NGINX_MAX_RECORDS = 8
CPU_DIAGNOSTIC_FAILURE_PREFIX = "CPU_DIAGNOSTIC_PLAN_FAILURE "
CPU_DIAGNOSTIC_FAILURE_STAGES = frozenset({
    "helper_spawn", "helper_io", "helper_timeout",
    "helper_output_limit", "unrecognized_rc2", "inner_exit",
    "response_framing", "response_parse", "response_summary",
    "usage_rows", "usage_aggregate", "profile_rows", "profile_categories",
    "profile_function_details",
    "profile_aggregate", "memory_rows", "memory_metrics", "memory_aggregate",
    "cgroup_aggregate", "summary_bound",
})
EXPORT_REMOVE_STDOUT_CAP = 128
EXPORT_REMOVE_ERROR_CLASSES = frozenset({
    "dispatcher_preflight", "dispatcher_spawn_failed", "dispatcher_protocol",
    "dispatcher_timeout", "dispatcher_output_limit", "dispatcher_transport",
    "account_contract_invalid", "account_identity_collision", "account_lookup_failed",
    "account_password_unlocked", "account_shadow_changed", "account_shadow_encoding",
    "account_shadow_entry", "account_shadow_metadata", "account_shadow_unavailable",
    "complete_marker_create_failed", "complete_marker_invalid",
    "complete_marker_metadata_invalid", "complete_marker_sync_failed",
    "entry_metadata_invalid", "entry_open_failed", "entry_stat_failed",
    "export_entry_changed", "export_entry_unlink_failed", "export_root_changed",
    "export_root_inventory_changed", "export_root_inventory_invalid",
    "export_root_list_failed", "export_root_metadata_invalid", "export_root_not_empty",
    "export_root_open_failed", "export_root_remove_failed", "filesystem_operation_failed",
    "input_invalid", "input_too_large", "owner_check_requires_root",
    "sudo_access_present_or_unknown", "sudo_binary_metadata", "sudo_policy_check_failed",
    "sudo_policy_unavailable", "tmp_root_changed", "tmp_root_metadata",
    "tmp_root_unavailable", "worker_capabilities_invalid", "worker_capabilities_unavailable",
    "worker_descriptors_unavailable", "worker_identity_malformed", "worker_identity_mismatch",
    "worker_identity_unavailable",
})
# Legacy observer requests retain their 130-second deadline. The typed 120s
# phase can span 60s plan lead + 20s OFF + 5s gap + 120s ON = 205s. The
# producer caps its absolute deadline by the worker cutoff minus 10s for one
# TERM/KILL group-cleanup attempt, 2s for local response handling, and the
# remote-clock lag bound. The latter is 60s max validated plan lead minus the
# producer's fixed 52s lead, plus the full measured prepare interval from the
# pre-Popen plan timestamp through the validated response. It includes startup,
# input-write, and response time; it is not truncated to the SSH read-loop
# timeout. This keeps the remote helper's actual cutoff inside the worker's
# monotonic budget even when the server clock lags. If the resulting terminal
# window is insufficient, the worker receives a fail-closed control before its
# first request. Local handling reserves 6s for the bounded wait/terminate path;
# the supervisor reserves its own 2s teardown outside the worker deadline. No
# timeout extends that budget. The resulting maximum observer timeouts are
# 207s for capacity120 and107s for profile20. At 250ms/sample the capacity
# timeout admits at most 828 intervals; allow terminal/framing rows. Both raw
# helper bytes and projected output stay
# bounded by this cap; projection also reserves the error marker.
CAPACITY_MEMORY_WATCH_OUTPUT_CAP = 2 * 1024 * 1024
CAPACITY_MEMORY_WATCH_LINE_CAP = 2048
CAPACITY_MEMORY_WATCH_TIMEOUT_SECONDS = 130
CAPACITY_MEMORY_WATCH_TYPED_120S_TIMEOUT_SECONDS = 225 - 2 - 10 - 6
CAPACITY_MEMORY_WATCH_TYPED_PROFILE_TIMEOUT_SECONDS = 125 - 2 - 10 - 6
CAPACITY_MEMORY_WATCH_TIMEOUT_SECONDS_BY_WORKLOAD = {
    "authenticated_html_ssr_capacity_120s_v1": CAPACITY_MEMORY_WATCH_TYPED_120S_TIMEOUT_SECONDS,
    "authenticated_html_ssr_cpu_profile_20s_v1": CAPACITY_MEMORY_WATCH_TYPED_PROFILE_TIMEOUT_SECONDS,
}
CAPACITY_MEMORY_WATCH_ERROR_RESERVE = 256
CAPACITY_MEMORY_WATCH_ROW_PREFIX = "CAPACITY_MEMORY_GUARD "
CAPACITY_MEMORY_WATCH_ERROR_PREFIX = "CAPACITY_MEMORY_GUARD_ERROR "
CAPACITY_MEMORY_WATCH_FAILURE_PAIRS = frozenset({
    ("helper_validation", "refused"), ("helper_spawn", "spawn_error"),
    ("input_write", "write_error"), ("watch_timeout", "timeout"),
    ("helper_read", "read_error"), ("output_limit", "limit"),
    ("row_framing", "malformed"), ("row_protocol", "malformed"),
    ("helper_exit", "nonzero_exit"), ("helper_exit", "missing_terminal"),
    ("helper_exit", "unexpected"), ("unknown", "unknown"),
})
CPU_USAGE_ROW_FIELDS = {
    "service", "phase", "expected_targets", "observed_targets", "event_count",
    "cpu_ns", "window_ms_min", "window_ms_max", "start_lag_ms_min",
    "start_lag_ms_max", "end_lag_ms_min", "end_lag_ms_max", "duplicate_count",
    "timing_complete",
}
CPU_PROFILE_ROW_FIELDS = {
    "service", "expected_targets", "observed_targets", "event_count", "timer",
    "observation_unit", "total_cpu_us", "sample_count", "start_lag_ms_min",
    "start_lag_ms_max", "elapsed_ms_min", "elapsed_ms_max", "end_lag_ms_min",
    "end_lag_ms_max", "categories", "function_details",
    "sample_class_counts",
}
CPU_PROFILE_SAMPLE_CLASS_KEYS = {
    "idle", "garbage_collector", "program", "unmapped_busy", "known_category",
    "unclassified",
}
CPU_PROFILE_CATEGORY_FIELDS = {"category", "cpu_us", "observations"}
CPU_PROFILE_FUNCTION_IDS = {
    "api.orm.session_execute", "api.orm.session_scalars", "api.orm.loading_instances",
    "api.orm.loading_instance", "api.db.execute_context", "api.orm.result_all",
    "api.orm.result_scalars", "api.db.asyncpg_fetch", "api.db.asyncpg_fetchrow",
    "api.db.asyncpg_execute", "api.db.asyncpg_bind_execute",
    "api.serialization.pydantic_init", "api.serialization.pydantic_validate",
    "api.serialization.pydantic_dump", "api.serialization.fastapi_response",
    "api.serialization.fastapi_encode", "api.serialization.json_encode",
    "web.workspace.api_fetch", "web.workspace.page_load", "web.workspace.page_render",
    "web.react.render_stream", "web.react.render_string", "web.react.serialize_model",
    "web.react.serialize_row", "web.serialization.json_parse",
    "web.serialization.json_stringify", "web.serialization.schema_parse",
    "web.next.render_route", "web.next.render_response", "web.next.flight_payload",
    "web.next.metadata", "web.http.fetch", "web.http.request", "web.react.render_work",
}
CPU_PROFILE_FUNCTION_DETAIL_FIELDS = {
    "top_self", "top_cumulative", "top_samples", "mapped_self_cpu_us", "mapped_sample_count",
}
CPU_PROFILE_REJECTION_CODES = frozenset({
    "malformed_record", "release_identity", "plan_identity", "plan_targets",
    "systemd_identity", "preflight_exception", "identity_pid", "identity_start_ticks",
    "identity_invocation", "identity_unit", "identity_cgroup",
    "journal_timestamp", "journal_window", "profile_start_lag", "profile_elapsed",
    "profile_end_lag", "profile_numeric", "profile_category",
    "profile_function_detail",
    "profile_aggregate", "profile_parser", "summary_exception", "summary_validation",
    "missing", "duplicate", "unexpected",
})
CPU_PROFILE_CAPTURE_REASONS = frozenset({
    "not_started", "complete", "journal_failed", "timeout", "byte_cap",
    "line_cap", "invalid_event", "summary_exception", "summary_validation",
})
CPU_PROFILE_REJECTION_SERVICES = ("api", "web", "unattributed")
CPU_PROFILE_REJECTION_COUNT_MAX = 640


def _valid_cpu_profile_rejections(value: Any, *, profile_status: str) -> bool:
    if (not isinstance(value, dict)
            or set(value) != {"capture_reason", "service_counts"}
            or value.get("capture_reason") not in CPU_PROFILE_CAPTURE_REASONS):
        return False
    services = value.get("service_counts")
    if not isinstance(services, dict) or set(services) != set(CPU_PROFILE_REJECTION_SERVICES):
        return False
    for service in CPU_PROFILE_REJECTION_SERVICES:
        counts = services.get(service)
        if (not isinstance(counts, dict) or set(counts) != CPU_PROFILE_REJECTION_CODES
                or any(type(count) is not int or not 0 <= count <= CPU_PROFILE_REJECTION_COUNT_MAX
                       for count in counts.values())):
            return False
        if service == "unattributed" and any(
            count for code, count in counts.items()
            if code not in {
                "malformed_record", "release_identity", "preflight_exception",
                "summary_exception", "summary_validation",
            }
        ):
            return False
    if profile_status == "complete" and (
        value["capture_reason"] != "complete"
        or any(count for counts in services.values() for count in counts.values())
    ):
        return False
    return True
CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD = {
    "authenticated_workspace_read_pair_v1": 20_000,
    "authenticated_workspace_read_capacity_v1": 20_000,
    "authenticated_html_ssr_capacity_v1": 20_000,
    "authenticated_html_ssr_capacity_120s_v1": 120_000,
    "authenticated_html_ssr_cpu_profile_20s_v1": 20_000,
}
CPU_DIAGNOSTIC_PROFILE_WORKLOADS = {
    "authenticated_workspace_read_pair_v1",
    "authenticated_html_ssr_cpu_profile_20s_v1",
}
CPU_DIAGNOSTIC_NO_PROFILE_WORKLOADS = (
    set(CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD) - CPU_DIAGNOSTIC_PROFILE_WORKLOADS
)
CPU_MEMORY_ROW_FIELDS = {
    "service", "run_id", "phase", "expected_targets", "observed_targets",
    "event_count", "duplicate_count", "status", "gc_status", "gc_overflow",
    "cgroup_memory_status", "cgroup_memory_reason",
    "sample_count", "rss_min_bytes", "rss_max_bytes", "rss_mean_bytes",
    "heap_total_min_bytes", "heap_total_max_bytes", "heap_total_mean_bytes",
    "heap_used_min_bytes", "heap_used_max_bytes", "heap_used_mean_bytes",
    "heap_limit_min_bytes", "heap_limit_max_bytes", "heap_limit_mean_bytes",
    "external_min_bytes", "external_max_bytes", "external_mean_bytes",
    "array_buffers_min_bytes", "array_buffers_max_bytes", "array_buffers_mean_bytes",
    "sampled_window_start_elapsed_ms", "sampled_window_end_elapsed_ms",
    "sampled_window_duration_ms", "cgroup_sample_count",
    "cgroup_memory_current_start_bytes", "cgroup_memory_current_end_bytes",
    "cgroup_memory_current_sampled_max_bytes", "cgroup_memory_peak_start_bytes",
    "cgroup_memory_peak_end_bytes", "cgroup_memory_peak_sampled_max_bytes",
    "memory_events_low_sampled_delta", "memory_events_high_sampled_delta",
    "memory_events_max_sampled_delta", "memory_events_oom_sampled_delta",
    "memory_events_oom_kill_sampled_delta", "memory_events_oom_group_kill_sampled_delta",
    "gc_count", "gc_duration_ms", "gc_major_count", "gc_minor_count",
    "gc_incremental_count", "gc_weakcb_count", "gc_other_count",
}
CPU_MEMORY_METRIC_FIELDS = CPU_MEMORY_ROW_FIELDS - {
    "service", "run_id", "phase", "expected_targets", "observed_targets",
    "event_count", "duplicate_count", "status", "gc_status", "gc_overflow",
    "cgroup_memory_status", "cgroup_memory_reason", "gc_duration_ms",
}
CPU_PROFILE_CATEGORIES = {
    "repo.get_tournament_workspace", "repo.get_tournament_workspace_by_slug",
    "repo.get_auth_bootstrap", "repo.build_auth_bootstrap",
    "repo.workspace_conditional_preflight", "repo.ensure_workspace_private_membership",
    "repo.ensure_tournament_workspace_visible",
    "repo.build_tournament_workspace_detail_bracket_response",
    "repo.build_tournament_workspace_bracket_summary_response",
    "repo._workspace_response_etag", "repo._serialized_model_response",
    "repo.get_current_user",
    "repo.get_current_user_optional", "repo.get_server_request_correlation_headers",
    "repo.run_with_ssr_trace", "repo.workspace_api_fetch", "repo.workspace_page",
    "orm_result", "db_driver", "async_event_loop", "serialization_validation",
    "crypto", "web_framework", "http_client", "react_server_render",
    "repo.ssr_route_module", "compiled_server_chunk", "other",
}
TRUSTED_LIVE_ROOT = Path("/root/.oldsparky/liveqa")
TRUSTED_LIVE_LAUNCH = TRUSTED_LIVE_ROOT / "platform_live_launch_trusted.sh"
DEPLOY_HELPER = ACTIVE_TOOLS_DIR / "platform_production_deploy_supervisor.sh"
ARTIFACT_DIR_HELPER = ACTIVE_TOOLS_DIR / "platform_prepare_artifact_dir.py"
RETAINED_LOAD_EXPORT_EXECUTOR = (
    ACTIVE_TOOLS_DIR / "platform_retained_load_export_executor.py"
)
EXTERNAL_EXPORT_PREFIX = "/tmp/old-sparky-production-retained-load-"
CLEANUP_EXPORT_PREFIX = "/tmp/old-sparky-production-retained-cleanup-"
SUDO = "/usr/bin/sudo"
SETPRIV = "/usr/bin/setpriv"
SYSTEM_PYTHON = "/usr/bin/python3.12"
EXPORT_EXECUTOR_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "LC_CTYPE": "C.UTF-8",
}
DEPLOY_OPERATION_TIMEOUT_SECONDS = 1950.0
RUNTIME_PROFILE_SWITCH_TIMEOUT_SECONDS = 300.0
CLEANUP_OPERATION_TIMEOUT_SECONDS = 300.0
ARTIFACT_PREP_OPERATION_TIMEOUT_SECONDS = 120.0
LIVE_USER_QA_OPERATION_TIMEOUT_SECONDS = 2400.0
LIVE_LAUNCH_OPERATION_TIMEOUT_SECONDS = 2400.0
CHILD_TERMINATION_GRACE_SECONDS = 5.0
LIVE_LAUNCH_STATUS_MAX_BYTES = 256
LIVE_LAUNCH_STREAM_MAX_BYTES = 20 * 1024
LIVE_LAUNCH_PROTOCOL_MAX_BYTES = LIVE_LAUNCH_STREAM_MAX_BYTES
LIVE_QA_DIAGNOSTIC_LINE_MAX_BYTES = 512
LIVE_LAUNCH_FAILURE_SUMMARY_MAX_TOKEN_CHARS = 16 * 1024
LIVE_QA_DIAGNOSTIC_BYTE_COUNT_MAX = 9_999_999_999_999_999
LIVE_LAUNCH_FAILURE_SUMMARY_IDS = frozenset(
    {
        "route_root_overflow", "route_info_overflow", "route_tournaments_overflow",
        "route_tournaments_new_overflow", "route_profile_me_overflow",
        "route_profile_lisalexy_overflow", "chromium_sandbox", "csp_nonce_rotation",
        "csp_negative_probes", "tournament_hub", "tournament_catalog_containment",
        "tournament_detail_bracket", "admin_anonymous_protection", "home_steps_overflow",
        "contact_recipient_privacy", "objective_icons", "patch_owner_sections_slot_1",
        "patch_owner_sections_slot_2", "patch_owner_sections_slot_3",
        "patch_owner_sections_slot_4",
        "analytics_csp", "image_csp_hosts",
    }
)
LIVE_QA_DIAGNOSTIC_RE = re.compile(
    rb"LIVE_QA_CHILD_DIAGNOSTIC schema=(?P<schema>1|2) kind=(?P<kind>none|playwright_cli_usage|"
    rb"node_module_missing|browser_executable_missing|browser_launch_error|"
    rb"child_timeout|cleanup_failure|failure_report_unavailable|failure_report_published|unclassified|"
    rb"dispatch_failure|protocol_failure)"
    rb"(?: stage=(?P<stage>validation|identity|trusted_generation|dispatch) "
    rb"check=(?P<check>input_shape|source_binding|source_binding_io|source_binding_schema|"
    rb"source_binding_recheck|root_uid|generation_manifest|trusted_entry|"
    rb"active_manifest|bundle_mailbox|wrapper|release_lock|dispatch|child_spawn|"
    rb"qa_preflight|runtime_setup|root_state|session_setup|browser_gate|"
    rb"live_identity|marker_digest|child_protocol|cleanup))? "
    rb"stdout_bytes=(?P<stdout_bytes>[0-9]{1,16}) "
    rb"stderr_bytes=(?P<stderr_bytes>[0-9]{1,16}) "
    rb"truncated=(?P<truncated>true|false) child_exit=(?P<child_exit>[0-9]{1,3})"
    rb"(?: failure_reason=(?P<failure_reason>identity_summary_unavailable|private_store_unavailable|private_store_available) "
    rb"failure_summary=(?P<failure_summary>[A-Za-z0-9_-]{1,16384}|none))?\n"
)
LIVE_QA_DISPATCH_FAILURE_CHECKS = {
    "validation": frozenset(
        {"input_shape", "source_binding", "source_binding_io", "source_binding_schema", "source_binding_recheck"}
    ),
    "identity": frozenset({"root_uid"}),
    "trusted_generation": frozenset(
        {"generation_manifest", "trusted_entry", "active_manifest", "bundle_mailbox", "wrapper"}
    ),
    "dispatch": frozenset(
        {
            "release_lock", "dispatch", "child_spawn", "qa_preflight", "runtime_setup",
            "root_state", "session_setup", "browser_gate", "live_identity",
            "marker_digest", "child_protocol", "cleanup",
        }
    ),
}


def _valid_live_qa_diagnostic(line: bytes, child_status: int) -> bool:
    match = LIVE_QA_DIAGNOSTIC_RE.fullmatch(line)
    if match is None:
        return False
    schema = match.group("schema")
    reason = match.group("failure_reason")
    summary = match.group("failure_summary")
    if schema == b"1" and (
        reason is not None
        or summary is not None
        or match.group("kind") == b"failure_report_published"
    ):
        return False
    if schema == b"2" and (
        reason is None
        or summary is None
        or (
            match.group("kind") == b"failure_report_unavailable"
            and (
                summary == b"none" and reason != b"identity_summary_unavailable"
                or summary != b"none" and reason != b"private_store_unavailable"
            )
        )
        or (
            match.group("kind") == b"failure_report_published"
            and (
                summary == b"none" and reason != b"identity_summary_unavailable"
                or summary != b"none" and reason != b"private_store_available"
            )
        )
        or match.group("kind") not in {b"failure_report_unavailable", b"failure_report_published"}
    ):
        return False
    diagnostic_child_exit = int(match.group("child_exit"))
    if diagnostic_child_exit != child_status and not (
        match.group("kind") == b"failure_report_unavailable"
        and diagnostic_child_exit == 0
        and child_status == 1
    ) and not (
        match.group("kind") == b"failure_report_published"
        and diagnostic_child_exit == 0
        and child_status == 1
    ) and not (
        match.group("kind") == b"protocol_failure"
        and match.group("stage") == b"dispatch"
        and match.group("check") == b"child_protocol"
        and diagnostic_child_exit == 0
        and child_status == 2
    ):
        return False
    if match.group("kind") == b"protocol_failure":
        return (
            match.group("stage") == b"dispatch"
            and match.group("check") == b"child_protocol"
            and diagnostic_child_exit == 0
            and child_status == 2
        )
    if match.group("kind") == b"child_timeout":
        return (
            match.group("stage") is None
            and match.group("check") is None
            and diagnostic_child_exit == 124
            and child_status == 124
        )
    if match.group("kind") != b"dispatch_failure":
        return match.group("stage") is None and match.group("check") is None
    stage = match.group("stage")
    check = match.group("check")
    return (
        stage is not None
        and check is not None
        and check.decode("ascii") in LIVE_QA_DISPATCH_FAILURE_CHECKS.get(
            stage.decode("ascii"), frozenset()
        )
        and child_status in {1, 2}
        and match.group("stdout_bytes") == b"0"
        and match.group("stderr_bytes") == b"0"
        and match.group("truncated") == b"false"
    )


def _live_qa_diagnostic_line(
    *,
    kind: str,
    child_exit: int,
    stage: str | None = None,
    check: str | None = None,
    stdout_bytes: int = 0,
    stderr_bytes: int = 0,
    truncated: bool = False,
) -> bytes:
    """Build one fixed diagnostic line without retaining child text."""

    stdout_bytes = max(0, stdout_bytes)
    stderr_bytes = max(0, stderr_bytes)
    did_truncate = truncated or max(stdout_bytes, stderr_bytes) > LIVE_QA_DIAGNOSTIC_BYTE_COUNT_MAX
    stdout_bytes = min(stdout_bytes, LIVE_QA_DIAGNOSTIC_BYTE_COUNT_MAX)
    stderr_bytes = min(stderr_bytes, LIVE_QA_DIAGNOSTIC_BYTE_COUNT_MAX)
    location = "" if stage is None or check is None else f" stage={stage} check={check}"
    return (
        "LIVE_QA_CHILD_DIAGNOSTIC schema=1 "
        f"kind={kind}{location} stdout_bytes={stdout_bytes} stderr_bytes={stderr_bytes} "
        f"truncated={'true' if did_truncate else 'false'} child_exit={child_exit}\n"
    ).encode("ascii")


def _emit_live_qa_diagnostic(
    *,
    kind: str,
    child_exit: int,
    stage: str | None = None,
    check: str | None = None,
    stdout_bytes: int = 0,
    stderr_bytes: int = 0,
    truncated: bool = False,
) -> None:
    sys.stdout.buffer.write(
        _live_qa_diagnostic_line(
            kind=kind,
            child_exit=child_exit,
            stage=stage,
            check=check,
            stdout_bytes=stdout_bytes,
            stderr_bytes=stderr_bytes,
            truncated=truncated,
        )
    )
    sys.stdout.buffer.flush()
LIVE_LAUNCH_CHECK_IDS = frozenset(
    {
        "none",
        "input_shape",
        "input_validation",
        "source_binding",
        "source_binding_io",
        "source_binding_schema",
        "source_binding_recheck",
        "root_uid",
        "source_identity",
        "install_root_format",
        "origin",
        "install_root_target",
        "provision_mode",
        "provision_marker",
        "marker_absent",
        "marker_digest",
        "generation_members",
        "generation_supervisor_path",
        "generation_supervisor_metadata",
        "generation_manifest",
        "identity",
        "engine_preflight",
        "account_install",
        "provision",
        "browser_qa",
        "release_lock",
        "trusted_entry",
        "supervisor_exec",
        "dispatch",
        "timeout",
        "stream_limit",
        "protocol",
    }
)
LIVE_BROWSER_COUNTS_MAX_BYTES = 768
LIVE_USER_QA_MARKER_MAX_BYTES = LIVE_BROWSER_COUNTS_MAX_BYTES
LIVE_BROWSER_COUNT_FIELDS = (
    "logical_total",
    "logical_pass",
    "logical_fail",
    "logical_expected_fail",
    "logical_flaky",
    "logical_skip",
    "logical_interrupted",
    "attempt_total",
    "attempt_pass",
    "attempt_fail",
    "attempt_skip",
    "attempt_interrupted",
    "attempt_timedout",
)
LIVE_LAUNCH_SUPERVISOR_FAILURE_STAGES = frozenset(
    {
        "validation",
        "trusted_generation",
        "identity",
        "engine_preflight",
        "account_install",
        "provision",
        "browser_qa",
    }
)
LIVE_LAUNCH_PRE_SUPERVISOR_FAILURE_STAGES = frozenset({"dispatch"})
LIVE_LAUNCH_FAILURE_STAGES = LIVE_LAUNCH_SUPERVISOR_FAILURE_STAGES | frozenset(
    {
        "dispatch",
        "trusted_entry",
        "timeout",
    }
)
LIVE_LAUNCH_STATUS_RE = re.compile(
    rb"LIVE_LAUNCH_STATUS schema=2 status=(?P<status>passed|failed) "
    rb"stage=(?P<stage>validation|trusted_generation|identity|engine_preflight|account_install|"
    rb"provision|browser_qa|dispatch|trusted_entry|timeout|complete) "
    rb"check=(?P<check>none|input_shape|input_validation|source_binding|"
    rb"source_binding_io|source_binding_schema|source_binding_recheck|root_uid|"
    rb"source_identity|install_root_format|origin|install_root_target|"
    rb"provision_mode|provision_marker|marker_absent|marker_digest|"
    rb"generation_members|generation_supervisor_path|"
    rb"generation_supervisor_metadata|generation_manifest|identity|engine_preflight|"
    rb"account_install|provision|browser_qa|release_lock|trusted_entry|"
    rb"supervisor_exec|dispatch|timeout|stream_limit|protocol) "
    rb"child_exit=(?P<child_exit>0|[1-9][0-9]{0,2}) "
    rb"source_sha=(?P<source_sha>[0-9a-f]{40})\n"
)
LIVE_PUBLIC_FAILURE_CLEANUP_RE = re.compile(
    rb"LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status="
    rb"(?P<status>cleaned|not_attempted)\n"
    rb"|LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
    rb"state=(?P<state>live-user-qa\.[A-Za-z0-9]{6}|"
    rb"\.live-user-qa\.setup-[a-f0-9]{32})\n"
)
LIVE_BROWSER_COUNTS_RE = re.compile(
    rb"LIVE_BROWSER_COUNTS schema=1 run_status="
    rb"(?P<run_status>passed|failed|timedout|interrupted) "
    + b" ".join(
        rf"{field}=(?P<{field}>(?:0|[1-9][0-9]{{0,4}}))".encode("ascii")
        for field in LIVE_BROWSER_COUNT_FIELDS
    )
    + rb" source_sha=(?P<source_sha>[0-9a-f]{40}) "
    + rb"app_sha=(?P<app_sha>[0-9a-f]{40}) "
    + rb"marker_sha256=(?P<marker_sha256>[0-9a-f]{64})\n"
)
RELEASE_MARKER_MAX_BYTES = 512
RELEASE_MARKER_OBSERVED_BYTES_MAX = RELEASE_MARKER_MAX_BYTES + 1
RELEASE_TIMING_MAX_BYTES = 32 * 1024
RELEASE_TRANSPORT_MAX_BYTES = RELEASE_MARKER_MAX_BYTES + RELEASE_TIMING_MAX_BYTES + 256
RETAINED_CLEANUP_MARKER_MAX_BYTES = 256
RETAINED_CLEANUP_STAGES = frozenset(
    {
        "lock",
        "input",
        "identity",
        "release_binding",
        "run_root",
        "external_vote_recovery",
        "orphan_cleanup",
        "matrix_cleanup",
        "export_cleanup",
        "complete",
    }
)
RETAINED_CLEANUP_DIAGNOSTIC_STAGES = RETAINED_CLEANUP_STAGES | {
    "dispatcher",
    "timeout",
    "unknown",
}
RETAINED_CLEANUP_MARKER_RE = re.compile(
    rb"RETAINED_CLEANUP_STAGE schema=1 stage="
    rb"(?P<stage>lock|input|identity|release_binding|run_root|"
    rb"external_vote_recovery|orphan_cleanup|matrix_cleanup|export_cleanup|complete) "
    rb"exit_code=(?P<exit_code>0|[1-9][0-9]{0,2})"
)
RELEASE_MARKER_RE = re.compile(
    rb"RELEASE_DEPLOY schema=1 status=(?P<status>passed|failed) "
    rb"class=(?P<class>preflight|artifact|deployment)"
    rb"(?: phase=(?P<phase>preflight|artifact|provenance|candidate|readiness)"
    rb" reason=(?P<reason>internal|host_tools_invalid|lock|environment|"
    rb"service_state|nginx_config|preflight_failed|artifact_missing|"
    rb"artifact_count_invalid|checksum_missing|provenance_missing|"
    rb"artifact_name_invalid|release_slug_mismatch|checksum_mismatch|"
    rb"validation_failed|provenance_invalid|candidate_missing|"
    rb"activation_failed|lock_lost|runtime_profile_identity|runtime_profile_failed|runtime_profile_restored|baseline_changed)"
    rb"(?: lock_stage=(?P<lock_stage>helper_metadata|release_supervise|"
    rb"release_open|retained_supervise|retained_open))?"
    rb"(?: candidate_diag_state=(?P<candidate_diag_state>classified|unknown)"
    rb" candidate_diag_reason=(?P<candidate_diag_reason>matched|missing|malformed|"
    rb"duplicate|truncated|capture_incomplete|status_mismatch)"
    rb" candidate_class=(?P<candidate_class>argument|privilege|artifact|checksum|"
    rb"environment|layout|production_guard|pending_operation|duplicate|pointer|"
    rb"cleanup|liveqa_runtime_recovery|recovery|venv_policy|venv|rollback_metadata|"
    rb"wheelhouse|liveqa_runtime|unknown)"
    rb" candidate_stage=(?P<candidate_stage>artifact_validation|wheelhouse_validation|"
    rb"venv_policy_parse|venv_policy_preconditions|venv_policy_proof|venv_policy_space|"
    rb"disk_guard|environment_prepare|venv_setup|transaction_stage|runtime_prepare|"
    rb"runtime_preflight_lock|runtime_preflight_bootstrap_identity|"
    rb"runtime_preflight_candidate_metadata|runtime_preflight_artifact|"
    rb"runtime_preflight_runtime_inventory|runtime_preflight_runtime_manifest|"
    rb"runtime_preflight_runtime_filemap|runtime_preflight_runtime_members|"
    rb"runtime_preflight_active_runtime_inventory|runtime_preflight_active_runtime_manifest|"
    rb"runtime_preflight_active_runtime_filemap|runtime_preflight_active_runtime_members|"
    rb"runtime_preflight_active_manifest|runtime_preflight_active_payload|"
    rb"runtime_preflight_provider_binding|runtime_preflight_provider_protection|"
    rb"runtime_preflight_provider_tree|runtime_preflight_tool_inventory|"
    rb"runtime_preflight_source_trees|runtime_preflight_source_apparmor|"
    rb"runtime_preflight_capacity|runtime_preflight_artifact_reserve|unknown)"
    rb" candidate_exit_status=(?P<candidate_exit_status>0|[1-9][0-9]{0,2}))?)? "
    rb"release_slug=(?P<release_slug>[A-Za-z0-9][A-Za-z0-9._-]{0,179}) "
    rb"source_sha=(?P<source_sha>[0-9a-f]{40,64})\n\Z"
)
RELEASE_FAILURE_REASONS = {
    ("preflight", "preflight"): frozenset(
        {
            "internal",
            "host_tools_invalid",
            "lock",
            "environment",
            "service_state",
            "nginx_config",
            "preflight_failed",
            "baseline_changed",
        }
    ),
    ("artifact", "artifact"): frozenset(
        {
            "artifact_missing",
            "artifact_count_invalid",
            "checksum_missing",
            "artifact_name_invalid",
            "checksum_mismatch",
            "validation_failed",
        }
    ),
    ("artifact", "provenance"): frozenset(
        {"provenance_missing", "release_slug_mismatch", "provenance_invalid"}
    ),
    ("deployment", "candidate"): frozenset(
        {"candidate_missing", "activation_failed", "lock_lost"}
    ),
    ("deployment", "readiness"): frozenset(
        {
            "activation_failed",
            "runtime_profile_identity",
            "runtime_profile_failed",
            "runtime_profile_restored",
        }
    ),
}
RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,31}$")
EXTERNAL_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HOST_GENERATION_RE = re.compile(r"^[0-9a-f]{40}$")
HOST_TOOL_FILES = (
    "platform_workflow_remote_dispatch.py",
    "platform_workflow_input_guard.py",
    "platform_prepare_artifact_dir.py",
    "platform_retained_load_export_executor.py",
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
    "platform_cpu_diagnostic_plan.py",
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
)
HOST_TOOLS_INVENTORY = frozenset((*HOST_TOOL_FILES, "manifest.json", "capabilities.txt"))
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
SOURCE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RELEASE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$")
MAX_RELEASE_JSON_BYTES = 64 * 1024
SOURCE_BINDING_ARGUMENT_MAX_BYTES = 16 * 1024
INCIDENT_PREDECESSOR_SOURCE_SHA = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
INCIDENT_PREDECESSOR_RELEASE_SLUG = "gha-49409072065-1-1b3b150bd0b6"
INCIDENT_PREDECESSOR_RELEASE_JSON_SHA256 = "97939583340f031fcc605df8a52da46d628880967f703bfd9546040ec0d7012c"
INCIDENT_PREDECESSOR_PROOF_KEYS = frozenset({
    "schema", "status", "source_sha", "release_slug", "release_json_sha256",
    "archive_sha256", "outer_artifact_id", "outer_artifact_digest",
    "candidate_receipt_sha256", "security_provenance_digest", "security_run_id",
    "security_run_attempt", "baseline_source_sha", "baseline_release_slug",
    "baseline_archive_sha256", "baseline_receipt_sha256",
    "baseline_compatibility_receipt_sha256", "operation_id", "gate_closed_unix_ns",
    "gate_opened_unix_ns", "closed_receipt_sha256", "opened_receipt_sha256",
    "stage_receipt_sha256", "host_proof_sha256", "preopen_smoke_sha256",
    "host_checks_passed", "preopen_checks_passed", "transaction_pending",
    "historical_candidate_unit_config_sha256",
    "historical_candidate_unit_config_reproducible",
    "current_candidate_unit_config_sha256", "current_candidate_unit_config_validated",
    "current_candidate_unit_config_policy",
    "current_candidate_unit_config_host_tools_sha",
    "deploy_workflow_conclusion_attested", "historical_closed_receipt_preimage_available",
})


def _parse_active_release_receipt(raw: bytes, *, release_slug: str) -> dict[str, object]:
    """Validate the live receipt with the pinned artifact validator contract."""

    validator_path = ACTIVE_TOOLS_DIR / "platform_validate_release_artifact.py"
    validator_mode = _active_release_validator_mode()
    validator_source = _stable_host_file(validator_path, mode=validator_mode)
    if validator_source is None:
        raise OSError("pinned release validator is unavailable")
    namespace: dict[str, object] = {"__file__": str(validator_path), "__name__": "_pinned_release_validator"}
    try:
        exec(compile(validator_source, str(validator_path), "exec"), namespace)
        parser = namespace.get("_parse_release_json")
        if not callable(parser):
            raise OSError("pinned release validator is invalid")
        parsed = parser(
            raw,
            release_slug=release_slug,
            allow_legacy_runtime_layout=True,
        )
    except Exception as exc:
        raise OSError("active release receipt is invalid") from exc
    if not isinstance(parsed, dict):
        raise OSError("active release receipt is invalid")
    return parsed


def _active_release_validator_mode() -> int:
    """Return the exact validator mode for the fixed dispatcher installation.

    The same dispatcher source is installed in three immutable contexts:
    host-tools generations and the live-QA runtime use 0555 files, while app
    release tools preserve their 0755 executable mode.  Select only those
    canonical layouts and fail closed for every other path.
    """

    if (
        ACTIVE_TOOLS_DIR.parent == HOST_TOOLS_ROOT
        and HOST_GENERATION_RE.fullmatch(ACTIVE_TOOLS_DIR.name) is not None
    ):
        return 0o555
    if ACTIVE_TOOLS_DIR == TRUSTED_LIVE_ROOT:
        return 0o555
    release = ACTIVE_TOOLS_DIR.parent
    if (
        ACTIVE_TOOLS_DIR.name == "tools"
        and release.parent == RUNTIME_ROOT / "releases"
        and RELEASE_SLUG_RE.fullmatch(release.name) is not None
    ):
        return 0o755
    raise OSError("active release validator context is invalid")


def _release_baseline() -> dict[str, object]:
    """Read the exact active release identity without trusting release code."""

    if os.geteuid() != 0:
        raise OSError("baseline query requires root")
    runtime = RUNTIME_ROOT
    shared = runtime / "shared"
    releases = runtime / "releases"
    current = runtime / "current"
    pending_paths = (
        shared / ".release-operation.json",
        shared / ".release-systemd-state.json",
    )

    def trusted_directory(path: Path) -> os.stat_result:
        metadata = path.lstat()
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or metadata.st_nlink < 2
            or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            or stat.S_IMODE(metadata.st_mode) & 0o022
        ):
            raise OSError("baseline directory metadata is unsafe")
        return metadata

    def pending_absent() -> None:
        for pending in pending_paths:
            try:
                pending.lstat()
            except FileNotFoundError:
                continue
            raise OSError("pending release transaction exists")

    if runtime == Path("/opt/oldsparky/platform"):
        trusted_directory(Path("/"))
        trusted_directory(Path("/opt"))
        trusted_directory(Path("/opt/oldsparky"))
    trusted_directory(runtime)
    trusted_directory(releases)
    trusted_directory(shared)
    pending_absent()

    link_before = current.lstat()
    if (
        not stat.S_ISLNK(link_before.st_mode)
        or link_before.st_uid != 0
        or link_before.st_gid != 0
        or link_before.st_nlink != 1
    ):
        raise OSError("active release pointer is unsafe")
    release = current.resolve(strict=True)
    if release.parent != releases or RELEASE_SLUG_RE.fullmatch(release.name) is None:
        raise OSError("active release path is invalid")
    release_before = trusted_directory(release)
    shared_before = shared.lstat()
    release_json = release / "RELEASE.json"
    json_before = release_json.lstat()
    if (
        not stat.S_ISREG(json_before.st_mode)
        or stat.S_ISLNK(json_before.st_mode)
        or json_before.st_uid != 0
        or json_before.st_gid != 0
        or json_before.st_nlink != 1
        or json_before.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
        or stat.S_IMODE(json_before.st_mode) & 0o022
        or stat.S_IMODE(json_before.st_mode) != 0o444
        or json_before.st_size > MAX_RELEASE_JSON_BYTES
    ):
        raise OSError("active release receipt is unsafe")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        raise OSError("no-follow opens are unavailable")
    descriptor = os.open(
        release_json,
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow,
    )
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_uid != 0
            or opened.st_gid != 0
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            != (json_before.st_dev, json_before.st_ino, json_before.st_size, json_before.st_mtime_ns, json_before.st_ctime_ns)
        ):
            raise OSError("active release receipt changed while opening")
        chunks: list[bytes] = []
        remaining = MAX_RELEASE_JSON_BYTES + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(descriptor)
        if (
            len(raw) > MAX_RELEASE_JSON_BYTES
            or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            or release_json.lstat().st_ino != opened.st_ino
        ):
            raise OSError("active release receipt changed while reading")
    finally:
        os.close(descriptor)
    payload = _parse_active_release_receipt(raw, release_slug=release.name)
    source_sha = payload.get("source_git_commit")
    if not isinstance(source_sha, str) or SOURCE_SHA_RE.fullmatch(source_sha) is None:
        raise OSError("active release source SHA is malformed")

    link_after = current.lstat()
    release_after = release.lstat()
    shared_after = shared.lstat()
    if (
        (link_before.st_dev, link_before.st_ino, link_before.st_ctime_ns)
        != (link_after.st_dev, link_after.st_ino, link_after.st_ctime_ns)
        or (
            release_before.st_dev,
            release_before.st_ino,
            release_before.st_uid,
            release_before.st_gid,
            release_before.st_nlink,
            release_before.st_mode,
            release_before.st_ctime_ns,
        )
        != (
            release_after.st_dev,
            release_after.st_ino,
            release_after.st_uid,
            release_after.st_gid,
            release_after.st_nlink,
            release_after.st_mode,
            release_after.st_ctime_ns,
        )
        or (
            shared_before.st_dev,
            shared_before.st_ino,
            shared_before.st_uid,
            shared_before.st_gid,
            shared_before.st_mode,
            shared_before.st_ctime_ns,
        )
        != (
            shared_after.st_dev,
            shared_after.st_ino,
            shared_after.st_uid,
            shared_after.st_gid,
            shared_after.st_mode,
            shared_after.st_ctime_ns,
        )
    ):
        raise OSError("active release identity changed during query")
    pending_absent()
    return {
        "schema": 1,
        "source_sha": source_sha,
        "release_slug": release.name,
        "release_json_sha256": hashlib.sha256(raw).hexdigest(),
        "current_link_dev": link_after.st_dev,
        "current_link_ino": link_after.st_ino,
        "release_dev": release_after.st_dev,
        "release_ino": release_after.st_ino,
        "pending_operation": False,
    }


def _committed_predecessor_proof() -> int:
    """Emit one fixed, read-only attestation for the retained P host proof."""

    if os.geteuid() != 0 or not _host_baseline_generation_ready():
        return _fail()
    try:
        baseline = _release_baseline()
        if (
            baseline.get("schema") != 1
            or baseline.get("source_sha") != INCIDENT_PREDECESSOR_SOURCE_SHA
            or baseline.get("release_slug") != INCIDENT_PREDECESSOR_RELEASE_SLUG
            or baseline.get("release_json_sha256") != INCIDENT_PREDECESSOR_RELEASE_JSON_SHA256
            or baseline.get("pending_operation") is not False
        ):
            return _fail()
        helper_path = ACTIVE_TOOLS_DIR / "platform_candidate_acceptance_receipt.py"
        helper_source = _stable_host_file(helper_path, mode=0o555)
        if helper_source is None:
            return _fail()
        namespace: dict[str, object] = {
            "__file__": str(helper_path),
            "__name__": "_pinned_candidate_acceptance_receipt",
        }
        exec(compile(helper_source, str(helper_path), "exec"), namespace)
        verifier = namespace.get("verify_historical_opened_gate_incident")
        if not callable(verifier):
            return _fail()
        proof = verifier()
        baseline_after = _release_baseline()
        if (
            baseline_after != baseline
            or not isinstance(proof, dict)
            or set(proof) != INCIDENT_PREDECESSOR_PROOF_KEYS
            or type(proof.get("schema")) is not int
            or proof.get("schema") != 1
            or proof.get("status") != "committed_host_predecessor"
            or proof.get("source_sha") != INCIDENT_PREDECESSOR_SOURCE_SHA
            or proof.get("release_slug") != INCIDENT_PREDECESSOR_RELEASE_SLUG
            or proof.get("release_json_sha256") != INCIDENT_PREDECESSOR_RELEASE_JSON_SHA256
            or proof.get("transaction_pending") is not False
            or proof.get("deploy_workflow_conclusion_attested") is not False
            or proof.get("historical_closed_receipt_preimage_available") is not False
            or proof.get("host_checks_passed") != 14
            or proof.get("preopen_checks_passed") != 33
            or proof.get("historical_candidate_unit_config_sha256")
            != "60340eaf8b124be7e071251bc54b2b97955db1a5cb55dbba7d96a5dc937b6299"
            or proof.get("historical_candidate_unit_config_reproducible") is not False
            or proof.get("current_candidate_unit_config_sha256")
            != "d9f28bafd37c4a5abbf8e74fdb4aa00159a41c072450cb8f86f88c3eeb4b1c69"
            or proof.get("current_candidate_unit_config_policy") != "stable-config-v2"
            or proof.get("current_candidate_unit_config_validated") is not True
            or proof.get("current_candidate_unit_config_host_tools_sha")
            != "968017b49ddbd8b7acef64ab3cb6a94fc18b2c98"
            or type(proof.get("gate_closed_unix_ns")) is not int
            or type(proof.get("gate_opened_unix_ns")) is not int
            or proof["gate_opened_unix_ns"] <= proof["gate_closed_unix_ns"]
            or any(
                not isinstance(proof.get(key), str)
                or HEX_DIGEST_RE.fullmatch(proof[key]) is None
                for key in (
                    "release_json_sha256", "archive_sha256", "candidate_receipt_sha256",
                    "security_provenance_digest", "baseline_archive_sha256",
                    "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
                    "closed_receipt_sha256", "opened_receipt_sha256", "stage_receipt_sha256",
                    "host_proof_sha256", "preopen_smoke_sha256",
                    "historical_candidate_unit_config_sha256",
                    "current_candidate_unit_config_sha256",
                )
            )
            or not isinstance(proof.get("outer_artifact_digest"), str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", proof["outer_artifact_digest"]) is None
            or not isinstance(proof.get("outer_artifact_id"), str)
            or re.fullmatch(r"[1-9][0-9]{0,31}", proof["outer_artifact_id"]) is None
            or not isinstance(proof.get("operation_id"), str)
            or re.fullmatch(r"[0-9a-f]{32}", proof["operation_id"]) is None
            or proof.get("current_candidate_unit_config_host_tools_sha")
            != "968017b49ddbd8b7acef64ab3cb6a94fc18b2c98"
            or type(proof.get("host_checks_passed")) is not int
            or type(proof.get("preopen_checks_passed")) is not int
        ):
            return _fail()
    except Exception:
        return _fail()
    try:
        output = json.dumps(
            proof, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        return _fail()
    if len(output) > 4096:
        return _fail()
    sys.stdout.buffer.write(output + b"\n")
    return 0


def _baseline_identity_matches(expected: object, actual: object) -> bool:
    """Require the exact, typed, closed tuple returned by the pinned reader."""

    keys = {
        "schema",
        "source_sha",
        "release_slug",
        "release_json_sha256",
        "current_link_dev",
        "current_link_ino",
        "release_dev",
        "release_ino",
        "pending_operation",
    }

    def valid(payload: object) -> bool:
        if not isinstance(payload, dict) or set(payload) != keys:
            return False
        if type(payload.get("schema")) is not int or payload["schema"] != 1:
            return False
        if payload.get("pending_operation") is not False:
            return False
        if (
            type(payload.get("source_sha")) is not str
            or SOURCE_SHA_RE.fullmatch(payload["source_sha"]) is None
            or type(payload.get("release_slug")) is not str
            or RELEASE_SLUG_RE.fullmatch(payload["release_slug"]) is None
            or type(payload.get("release_json_sha256")) is not str
            or HEX_DIGEST_RE.fullmatch(payload["release_json_sha256"]) is None
        ):
            return False
        return all(
            type(payload.get(name)) is int
            and 0 <= payload[name] <= 2**63 - 1
            for name in (
                "current_link_dev",
                "current_link_ino",
                "release_dev",
                "release_ino",
            )
        )

    return valid(expected) and valid(actual) and expected == actual


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _strict_baseline_json(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("ascii"), object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        raise OSError("baseline tuple is malformed") from None


def _fail() -> int:
    # Never include payload, parser details, or command output in the public
    # workflow stream.  The caller may retain a separate fixed summary.
    print("remote workflow input is invalid", file=sys.stderr)
    return 2


def _store_candidate_gate_receipt(
    payload: dict[str, object],
    *,
    slot: str,
    expected_source_sha: str,
    expected_release_slug: str,
) -> dict[str, str] | None:
    """Persist one already-validated receipt through the fixed root helper."""

    envelope = payload.get(slot)
    if not isinstance(envelope, dict) or not _trusted_helper(CANDIDATE_ACCEPTANCE_RECEIPT_HELPER):
        return None
    receipt = envelope.get("receipt")
    archive = envelope.get("archive_origin")
    if not isinstance(receipt, dict) or not isinstance(archive, dict):
        return None
    try:
        raw = (
            json.dumps(receipt, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
            + "\n"
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        return None
    expected = {
        "source_sha": expected_source_sha,
        "release_slug": expected_release_slug,
        "archive_sha256": archive.get("artifact_sha256"),
        "outer_artifact_id": archive.get("outer_artifact_id"),
        "outer_artifact_digest": archive.get("outer_artifact_digest"),
        "archive_origin_run_id": archive.get("run_id"),
        "archive_origin_run_attempt": archive.get("run_attempt"),
        "workflow_run_id": envelope.get("workflow_run_id"),
        "workflow_run_attempt": envelope.get("workflow_run_attempt"),
        "classifier_run_id": payload.get("classifier_run_id"),
        "classifier_run_attempt": payload.get("classifier_run_attempt"),
        "security_provenance_digest": payload.get("security_provenance_digest"),
        "baseline_proof_digest": payload.get("baseline_runtime_proof_digest"),
        "candidate_receipt_sha256": envelope.get("receipt_sha256"),
    }
    baseline_database_binding: tuple[int, str] | None = None
    is_baseline_schema2 = (
        slot == "baseline_candidate_gate"
        and type(receipt.get("schema_version")) is int
        and receipt["schema_version"] == 2
    )
    if is_baseline_schema2:
        compatibility = payload.get("baseline_compatibility_receipt")
        compatibility_digest = payload.get("baseline_compatibility_receipt_sha256")
        runtime = compatibility.get("runtime") if isinstance(compatibility, dict) else None
        if not isinstance(compatibility_digest, str) or not isinstance(runtime, dict):
            return None
        try:
            compatibility_raw = (
                json.dumps(
                    compatibility, ensure_ascii=True, allow_nan=False,
                    sort_keys=True, separators=(",", ":"),
                )
                + "\n"
            ).encode("ascii")
        except (TypeError, ValueError, UnicodeError):
            return None
        database_oid = runtime.get("database_oid")
        database_binding_sha256 = runtime.get("database_binding_sha256")
        if (
            hashlib.sha256(compatibility_raw).hexdigest() != compatibility_digest
            or type(compatibility.get("schema_version")) is not int
            or compatibility.get("schema_version") != 2
            or type(runtime.get("schema_version")) is not int
            or runtime.get("schema_version") != 1
            or runtime.get("baseline_acceptance_receipt_sha256") != expected["candidate_receipt_sha256"]
            or type(database_oid) is not int
            or not 1 <= database_oid <= 0xFFFFFFFF
            or not isinstance(database_binding_sha256, str)
            or HEX_DIGEST_RE.fullmatch(database_binding_sha256) is None
        ):
            return None
        baseline_database_binding = (database_oid, database_binding_sha256)
    arguments = [
        SUDO, "-n", "--", SYSTEM_PYTHON, "-I", "-B",
        str(CANDIDATE_ACCEPTANCE_RECEIPT_HELPER),
        (
            "verify-and-store-baseline-stdin"
            if baseline_database_binding is not None else "verify-and-store-stdin"
        ),
        "--app-dir", str(RUNTIME_ROOT),
        "--expected-source-sha", str(expected["source_sha"]),
        "--expected-release-slug", str(expected["release_slug"]),
        "--expected-archive-sha256", str(expected["archive_sha256"]),
        "--expected-outer-artifact-id", str(expected["outer_artifact_id"]),
        "--expected-outer-artifact-digest", str(expected["outer_artifact_digest"]),
        "--expected-archive-origin-run-id", str(expected["archive_origin_run_id"]),
        "--expected-archive-origin-run-attempt", str(expected["archive_origin_run_attempt"]),
        "--expected-workflow-run-id", str(expected["workflow_run_id"]),
        "--expected-workflow-run-attempt", str(expected["workflow_run_attempt"]),
        "--expected-classifier-run-id", str(expected["classifier_run_id"]),
        "--expected-classifier-run-attempt", str(expected["classifier_run_attempt"]),
        "--expected-security-provenance-digest", str(expected["security_provenance_digest"]),
        "--expected-baseline-proof-digest", str(expected["baseline_proof_digest"]),
        "--expected-candidate-receipt-sha256", str(expected["candidate_receipt_sha256"]),
    ]
    if baseline_database_binding is not None:
        database_oid, database_binding_sha256 = baseline_database_binding
        arguments.extend([
            "--expected-database-oid", str(database_oid),
            "--expected-database-binding-sha256", database_binding_sha256,
        ])
    try:
        completed = subprocess.run(
            arguments,
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
            timeout=30,
            check=False,
            close_fds=True,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or len(completed.stdout) > 4096:
        return None
    try:
        stored = json.loads(completed.stdout.decode("ascii"), object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        return None
    expected_digest = hashlib.sha256(raw).hexdigest()
    expected_path = f"{RUNTIME_ROOT}/shared/candidate-acceptance/{expected_release_slug}/{expected_digest}.json"
    if (
        not isinstance(stored, dict)
        or set(stored) != {"path", "sha256", "source_sha", "release_slug", "artifact_sha256"}
        or stored.get("path") != expected_path
        or stored.get("sha256") != expected_digest
        or stored.get("source_sha") != expected_source_sha
        or stored.get("release_slug") != expected_release_slug
        or stored.get("artifact_sha256") != archive.get("artifact_sha256")
    ):
        return None
    return {
        "path": expected_path,
        "sha256": expected_digest,
        "source_sha": expected_source_sha,
        "release_slug": expected_release_slug,
        "artifact_sha256": str(archive["artifact_sha256"]),
    }


def _store_baseline_compatibility_receipt(payload: dict[str, object]) -> dict[str, str] | None:
    """Persist the exact authenticated baseline-to-candidate compatibility proof."""
    receipt = payload.get("baseline_compatibility_receipt")
    digest = payload.get("baseline_compatibility_receipt_sha256")
    baseline_envelope = payload.get("baseline_candidate_gate")
    candidate_envelope = payload.get("candidate_gate")
    if (
        not isinstance(receipt, dict) or not isinstance(digest, str)
        or not isinstance(baseline_envelope, dict) or not isinstance(candidate_envelope, dict)
        or not _trusted_helper(CANDIDATE_ACCEPTANCE_RECEIPT_HELPER)
    ):
        return None
    baseline_archive = baseline_envelope.get("archive_origin")
    candidate_archive = candidate_envelope.get("archive_origin")
    if not isinstance(baseline_archive, dict) or not isinstance(candidate_archive, dict):
        return None
    try:
        raw = (json.dumps(receipt, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        fields = ("source_sha", "release_slug", "artifact_sha256", "release_json_sha256", "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt")
        baseline_expected = {field: baseline_archive[field] for field in fields}
        candidate_expected = {field: candidate_archive[field] for field in fields}
        baseline_encoded = base64.b64encode(json.dumps(baseline_expected, sort_keys=True, separators=(",", ":")).encode("ascii")).decode("ascii")
        candidate_encoded = base64.b64encode(json.dumps(candidate_expected, sort_keys=True, separators=(",", ":")).encode("ascii")).decode("ascii")
    except (KeyError, TypeError, ValueError, UnicodeError):
        return None
    arguments = [
        SUDO, "-n", "--", SYSTEM_PYTHON, "-I", "-B",
        str(CANDIDATE_ACCEPTANCE_RECEIPT_HELPER), "verify-baseline-compatibility-stdin",
        "--app-dir", str(RUNTIME_ROOT), "--expected-baseline-b64", baseline_encoded,
        "--expected-candidate-b64", candidate_encoded, "--expected-receipt-sha256", digest,
    ]
    try:
        completed = subprocess.run(
            arguments, input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd="/", env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
            timeout=30, check=False, close_fds=True, start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or len(completed.stdout) > 4096:
        return None
    try:
        stored = json.loads(completed.stdout.decode("ascii"), object_pairs_hook=_reject_duplicate_json_keys)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        return None
    expected_digest = hashlib.sha256(raw).hexdigest()
    expected_path = f"{RUNTIME_ROOT}/shared/baseline-compatibility/{baseline_expected['release_slug']}/{expected_digest}.json"
    if (
        not isinstance(stored, dict) or set(stored) != {"path", "sha256"}
        or stored.get("path") != expected_path or stored.get("sha256") != expected_digest
        or expected_digest != digest
    ):
        return None
    return {"path": expected_path, "sha256": expected_digest}


def _run_sudo(
    helper: Path,
    arguments: list[str],
    *,
    timeout_seconds: float,
    expected_release_marker: tuple[str, str, str] | None = None,
) -> int:
    if not _trusted_helper(helper):
        return 2
    command = [SUDO, "-n", "--", str(helper), *arguments]
    return _run_bounded_child(
        command,
        timeout_seconds=timeout_seconds,
        expected_release_marker=expected_release_marker,
    )


def _cpu_failure_nginx_projection_is_closed(value: Any) -> bool:
    if (not isinstance(value, dict)
            or set(value) != {
                "failure_count", "records_truncated", "nginx_source_truncated", "records",
            }
            or type(value.get("failure_count")) is not int
            or not 0 <= value["failure_count"] <= 100_000
            or type(value.get("records_truncated")) is not bool
            or value["records_truncated"] != (
                value["failure_count"] > CPU_DIAGNOSTIC_FAILURE_NGINX_MAX_RECORDS
            )
            or type(value.get("nginx_source_truncated")) is not bool
            or not isinstance(value.get("records"), list)
            or len(value["records"]) != min(
                value["failure_count"], CPU_DIAGNOSTIC_FAILURE_NGINX_MAX_RECORDS,
            )):
        return False
    for ordinal, item in enumerate(value["records"], start=1):
        if (not isinstance(item, dict)
                or set(item) != {
                    "ordinal", "phase", "id_status", "window_status", "sample_membership",
                    "lookup", "status", "request_completion", "body_bytes",
                }
                or type(item.get("ordinal")) is not int or item["ordinal"] != ordinal
                or any(not isinstance(item.get(key), str) for key in (
                    "phase", "id_status", "window_status", "sample_membership", "lookup",
                    "request_completion",
                ))
                or item.get("phase") not in {"off_probe", "on_worker"}
                or item.get("id_status") not in {"missing", "malformed", "ambiguous", "valid_unique"}
                or item.get("window_status") not in {"off_probe", "unknown", "outside_window", "on_window"}
                or item.get("sample_membership") not in {"regular_sample", "failure_only", "unavailable"}
                or item.get("lookup") not in {
                    "not_attempted", "matched", "missing", "source_truncated", "ambiguous",
                }
                or (item.get("status") is not None and (
                    type(item["status"]) is not int or not 100 <= item["status"] <= 599
                ))
                or item.get("request_completion") not in {"complete", "incomplete", "unknown"}
                or (item.get("body_bytes") is not None and (
                    type(item["body_bytes"]) is not int or not 0 <= item["body_bytes"] <= 10**12
                ))):
            return False
        usable_id = (
            item["id_status"] == "valid_unique"
            and item["phase"] == "on_worker"
            and item["window_status"] == "on_window"
        )
        if (usable_id == (item["lookup"] == "not_attempted")
                or (item["lookup"] == "source_truncated" and not value["nginx_source_truncated"])
                or (item["lookup"] == "missing" and value["nginx_source_truncated"])
                or (item["lookup"] != "matched" and (
                    item["status"] is not None
                    or item["request_completion"] != "unknown"
                    or item["body_bytes"] is not None
                ))):
            return False
    return True


def _cpu_request_telemetry_summary_is_closed(value: Any) -> bool:
    base_fields = {
        "schema_version", "phase", "cohort", "join", "timing_ms", "coverage",
        "ssr_stream_coverage",
    }
    if not isinstance(value, dict) or type(value.get("schema_version")) is not int:
        return False
    schema_version = value["schema_version"]
    if schema_version == 1:
        return set(value) == base_fields
    return (
        schema_version == 2
        and set(value) == base_fields | {"failure_nginx"}
        and _cpu_failure_nginx_projection_is_closed(value.get("failure_nginx"))
    )


def _run_cpu_diagnostic_plan(payload: dict[str, Any]) -> int:
    """Cross the pinned root boundary for one fixed, bounded plan operation."""

    operation = payload.get("operation")

    def emit_failure(
        stage: str, *, process: subprocess.Popen[bytes] | None = None,
        output: bytes | bytearray = b"",
    ) -> int:
        if operation != "cleanup":
            return 2
        if stage not in CPU_DIAGNOSTIC_FAILURE_STAGES:
            stage = "helper_io"
        raw_output = bytes(output)
        child_code = process.poll() if process is not None else None
        if type(child_code) is not int or not -255 <= child_code <= 255:
            child_code = None
        shape = (
            "none" if not raw_output
            else "single_line" if raw_output.endswith(b"\n") and raw_output.count(b"\n") == 1
            else "malformed"
        )
        value = {
            "child_return_code": child_code,
            "child_stdout_bytes": min(len(raw_output), CPU_DIAGNOSTIC_OUTPUT_CAP + 1),
            "child_stdout_shape": shape,
            "schema": 1,
            "stage": stage,
        }
        marker = CPU_DIAGNOSTIC_FAILURE_PREFIX + json.dumps(
            value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
        if len(marker.encode("ascii")) + 1 > CPU_DIAGNOSTIC_FAILURE_CAP:
            value["stage"] = "helper_io"
            marker = CPU_DIAGNOSTIC_FAILURE_PREFIX + json.dumps(
                value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
            )
        print(marker, flush=True)
        return 2

    if not _trusted_python_helper(CPU_DIAGNOSTIC_PLAN_HELPER):
        print("CPU_DIAGNOSTIC_PLAN status=refused class=UntrustedHelper")
        return 2
    if operation == "prepare":
        helper_command = "prepare-stdin"
        expected_keys = {"status", "api_target_count", "web_target_count", "release_slug"}
        helper_payload = {key: value for key, value in payload.items() if key != "operation"}
    elif operation == "cleanup":
        helper_command = "cleanup-stdin"
        cleanup_expected_keys = {
            "status", "service_count", "workload", "usage_status", "usage_reason", "usage_rows",
            "profile_status", "profile_reason", "profile_rows", "profile_rejections", "memory_status",
            "memory_reason", "cgroup_memory_status", "cgroup_memory_reason", "memory_rows",
        }
        expected_keys = cleanup_expected_keys
        helper_payload = {
            "schema": payload["schema"], "run_id": payload["run_id"],
            **({"client_request_ids": payload["client_request_ids"]}
               if "client_request_ids" in payload else {}),
            **({"client_cohort_counts": payload["client_cohort_counts"]}
               if "client_cohort_counts" in payload else {}),
        }
    else:
        return 2
    helper_payload = {"schema": helper_payload["schema"], **helper_payload}
    child_input = json.dumps(
        helper_payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("ascii") + b"\n"
    if len(child_input) > 64 * 1024:
        return 2
    try:
        process = subprocess.Popen(  # nosec B603
            [SUDO, "-n", "--", SYSTEM_PYTHON, "-I", "-B",
             str(CPU_DIAGNOSTIC_PLAN_HELPER), helper_command],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            umask=0o077,
        )
    except OSError:
        return emit_failure("helper_spawn")
    assert process.stdin is not None and process.stdout is not None
    output = bytearray()
    failure_stage = "helper_io"
    try:
        process.stdin.write(child_input)
        process.stdin.flush()
        process.stdin.close()
        deadline = time.monotonic() + 30
        descriptor = process.stdout.fileno()
        os.set_blocking(descriptor, False)
        selector = selectors.DefaultSelector()
        selector.register(descriptor, selectors.EVENT_READ)
        eof = False
        while process.poll() is None or not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                if operation != "cleanup":
                    return 124
                return emit_failure("helper_timeout", process=process, output=output)
            for key, _mask in selector.select(min(remaining, 0.1)):
                try:
                    chunk = os.read(key.fd, CPU_DIAGNOSTIC_OUTPUT_CAP + 1 - len(output))
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    eof = True
                    continue
                output.extend(chunk)
                if len(output) > CPU_DIAGNOSTIC_OUTPUT_CAP:
                    _terminate_process_group(process)
                    return emit_failure("helper_output_limit", process=process, output=output)
        child_status = process.wait(timeout=0)
        if child_status == 2:
            refusal = re.fullmatch(
                rb"CPU_DIAGNOSTIC_PLAN status=refused class=(PlanError|OSError|ValueError|KeyError|unexpected)\n",
                bytes(output),
            )
            if refusal is None:
                return emit_failure("unrecognized_rc2", process=process, output=output)
            print(bytes(output[:-1]).decode("ascii"))
            return 2
        if child_status != 0:
            return emit_failure("inner_exit", process=process, output=output)
        failure_stage = "response_framing"
        if not output.endswith(b"\n") or output.count(b"\n") != 1:
            return emit_failure("response_framing", process=process, output=output)
        helper_prefix = b"CPU_DIAGNOSTIC_PLAN "
        if not output.startswith(helper_prefix):
            return emit_failure("response_summary", process=process, output=output)
        failure_stage = "response_parse"
        try:
            result = _strict_baseline_json(output[len(helper_prefix):-1])
        except (OSError, ValueError, TypeError):
            return emit_failure("response_parse", process=process, output=output)
        if operation == "prepare":
            if (
                not isinstance(result, dict)
                or set(result) != expected_keys
                or result.get("status") != "prepared"
                or result.get("api_target_count") != 2
                or result.get("web_target_count") != 1
                or not isinstance(result.get("release_slug"), str)
                or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", result["release_slug"]) is None
            ):
                return 2
            target_count = 3
            marker = (
                f"CPU_DIAGNOSTIC_PLAN status=prepared targets={target_count} "
                f"release_slug={result['release_slug']}"
            )
        else:
            failure_stage = "response_summary"
            has_request_telemetry = isinstance(result, dict) and "request_telemetry" in result
            expected_cleanup_keys = cleanup_expected_keys | (
                {"request_telemetry"} if has_request_telemetry else set()
            )
            result_keys_valid = (
                isinstance(result, dict)
                and set(result) == expected_cleanup_keys
                and has_request_telemetry == ("client_request_ids" in payload)
            )
            request_telemetry = result.get("request_telemetry") if isinstance(result, dict) else None
            telemetry_summary = (
                request_telemetry.get("summary")
                if isinstance(request_telemetry, dict) else None
            )
            telemetry_coverage = (
                telemetry_summary.get("coverage")
                if isinstance(telemetry_summary, dict) else None
            )
            collection_reason = (
                telemetry_coverage.get("source_collection_reason")
                if isinstance(telemetry_coverage, dict) else None
            )
            source_truncated = (
                telemetry_coverage.get("source_rows_truncated")
                if isinstance(telemetry_coverage, dict) else None
            )
            valid_collection_reasons = {
                "complete", "invalid_request", "spawn_failed", "timeout",
                "byte_cap", "line_cap", "row_cap", "invalid_event",
                "invalid_identity", "journal_failed", "trailing_partial_line",
                "journal_sync_failed",
            }
            source_collection_reason_valid = (
                isinstance(collection_reason, dict)
                and set(collection_reason) == {"api", "web"}
                and all(isinstance(reason, str) and reason in valid_collection_reasons
                        for reason in collection_reason.values())
                and isinstance(source_truncated, dict)
                and set(source_truncated) == {"api", "ssr", "stream", "nginx"}
                and all(type(item) is bool for item in source_truncated.values())
                and (
                    collection_reason["api"] == "complete"
                    or source_truncated["api"]
                )
                and (
                    collection_reason["web"] == "complete"
                    or (source_truncated["ssr"] and source_truncated["stream"])
                )
                and (
                    all(reason == "complete" for reason in collection_reason.values())
                    or (
                        isinstance(telemetry_coverage, dict)
                        and telemetry_coverage.get("complete") is False
                        and telemetry_coverage.get("full_cohort") is False
                    )
                )
            )
            request_telemetry_valid = (
                not has_request_telemetry
                or (
                    isinstance(request_telemetry, dict)
                    and set(request_telemetry) == {"status", "summary"}
                    and request_telemetry.get("status") in {"complete", "incomplete"}
                    and (
                        request_telemetry.get("summary") is None
                        and request_telemetry.get("status") == "incomplete"
                        or (
                            _cpu_request_telemetry_summary_is_closed(
                                request_telemetry.get("summary")
                            )
                            and isinstance(request_telemetry["summary"].get("coverage"), dict)
                            and source_collection_reason_valid
                            and isinstance(request_telemetry["summary"].get("ssr_stream_coverage"), dict)
                            and (
                                request_telemetry.get("status") == "incomplete"
                                or (
                                    request_telemetry.get("status") == "complete"
                                    and request_telemetry["summary"]["coverage"].get("complete") is True
                                    and request_telemetry["summary"]["ssr_stream_coverage"].get("status") == "none"
                                )
                            )
                        )
                    )
                )
            )
            if (
                not isinstance(result, dict)
                or not result_keys_valid
                or not request_telemetry_valid
                or result.get("status") != "expired_plans_removed"
                or type(result.get("service_count")) is not int
                or result["service_count"] not in {0, 1, 2}
                or (result.get("workload") is not None
                    and result.get("workload") not in CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD)
                or (result["service_count"] == 2
                    and result.get("workload") not in CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD)
                or (result["service_count"] in {0, 1}
                    and result.get("workload") is None
                    and result["service_count"] != 0)
                or result.get("usage_status") not in {"complete", "incomplete", "unavailable"}
                or result.get("usage_reason") not in {
                    "none", "missing", "duplicate", "identity_changed", "journal_failed",
                    "byte_cap", "line_cap", "timeout", "invalid_event", "timing_incomplete",
                }
                or not isinstance(result.get("usage_rows"), list)
                or len(result["usage_rows"]) not in {0, 4}
                or result.get("profile_status") not in {"complete", "incomplete", "unavailable"}
                or result.get("profile_reason") not in {
                    "none", "missing", "duplicate", "identity_changed", "journal_failed",
                    "byte_cap", "line_cap", "timeout", "invalid_profile",
                }
                or not _valid_cpu_profile_rejections(
                    result.get("profile_rejections"),
                    profile_status=result.get("profile_status"),
                )
                or not isinstance(result.get("profile_rows"), list)
                or len(result["profile_rows"]) not in {0, 2}
                or result.get("memory_status") not in {"complete", "incomplete", "unavailable"}
                or result.get("memory_reason") not in {"none", "incomplete", "unavailable"}
                or result.get("cgroup_memory_status") not in {"complete", "unknown", "invalid"}
                or result.get("cgroup_memory_reason") not in {
                    "none", "hierarchy_unavailable", "file_unavailable", "invalid_snapshot",
                }
                or not isinstance(result.get("memory_rows"), list)
                or len(result["memory_rows"]) not in {0, 2}
                or (len(result["usage_rows"]) == 0 and not (
                    result["service_count"] in {0, 1}
                    and result["usage_status"] == "unavailable"
                    and result["usage_reason"] == "missing"
                ))
                or (len(result["usage_rows"]) == 4 and result["service_count"] != 2)
                or (len(result["profile_rows"]) == 0 and not (
                    result["service_count"] in {0, 1}
                    and result["profile_status"] == "unavailable"
                    and result["profile_reason"] == "missing"
                ))
                or (len(result["profile_rows"]) == 2 and result["service_count"] != 2)
                or (result["service_count"] in {0, 1} and not (
                    result["usage_status"] == "unavailable"
                    and result["usage_reason"] == "missing"
                    and result["usage_rows"] == []
                    and result["profile_status"] == "unavailable"
                    and result["profile_reason"] == "missing"
                    and result["profile_rows"] == []
                    and result["memory_status"] == "unavailable"
                    and result["memory_reason"] == "unavailable"
                    and result["memory_rows"] == []
                    and result["cgroup_memory_status"] == "unknown"
                    and result["cgroup_memory_reason"] == "hierarchy_unavailable"
                ))
            ):
                return emit_failure("response_summary", process=process, output=output)
            failure_stage = "usage_rows"
            expected_rows = (
                ("api", "off", 2), ("api", "on", 2),
                ("web", "off", 1), ("web", "on", 1),
            )
            projected_rows: list[dict[str, Any]] = []
            for row, (service, phase, expected_targets) in zip(result["usage_rows"], expected_rows):
                if (
                    not isinstance(row, dict)
                    or set(row) != CPU_USAGE_ROW_FIELDS
                    or row.get("service") != service
                    or row.get("phase") != phase
                    or row.get("expected_targets") != expected_targets
                    or type(row.get("observed_targets")) is not int
                    or not 0 <= row["observed_targets"] <= expected_targets
                    or type(row.get("event_count")) is not int
                    or not 0 <= row["event_count"] <= 8
                    or type(row.get("duplicate_count")) is not int
                    or not 0 <= row["duplicate_count"] <= 8
                    or type(row.get("timing_complete")) is not bool
                ):
                    return emit_failure("usage_rows", process=process, output=output)
                for name in (
                    "cpu_ns", "window_ms_min", "window_ms_max", "start_lag_ms_min",
                    "start_lag_ms_max", "end_lag_ms_min", "end_lag_ms_max",
                ):
                    value = row.get(name)
                    if value is not None and (type(value) is not int or abs(value) > 10**13):
                        return emit_failure("usage_rows", process=process, output=output)
                if row["cpu_ns"] is not None and row["cpu_ns"] < 0:
                    return emit_failure("usage_rows", process=process, output=output)
                projected_rows.append({key: row[key] for key in (
                    "service", "phase", "expected_targets", "observed_targets", "event_count",
                    "cpu_ns", "window_ms_min", "window_ms_max", "start_lag_ms_min",
                    "start_lag_ms_max", "end_lag_ms_min", "end_lag_ms_max", "duplicate_count",
                    "timing_complete",
                )})
            if result["usage_status"] == "complete" and (
                result["usage_reason"] != "none"
                or len(projected_rows) != 4
                or any(
                    row["observed_targets"] != row["expected_targets"]
                    or row["event_count"] != row["expected_targets"]
                    or row["duplicate_count"] != 0
                    or row["cpu_ns"] is None
                    or row["timing_complete"] is not True
                    or type(row["window_ms_min"]) is not int
                    or type(row["window_ms_max"]) is not int
                    or not (
                        (20_000 if row["phase"] == "off"
                         else CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD[result["workload"]]) - 250
                        <= row["window_ms_min"] <= row["window_ms_max"]
                        <= (20_000 if row["phase"] == "off"
                            else CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD[result["workload"]]) + 500
                    )
                    or type(row["start_lag_ms_min"]) is not int
                    or type(row["start_lag_ms_max"]) is not int
                    or not 0 <= row["start_lag_ms_min"] <= row["start_lag_ms_max"] <= 250
                    or type(row["end_lag_ms_min"]) is not int
                    or type(row["end_lag_ms_max"]) is not int
                    or not -250 <= row["end_lag_ms_min"] <= row["end_lag_ms_max"] <= 250
                    for row in projected_rows
                )
            ):
                return emit_failure("usage_aggregate", process=process, output=output)
            failure_stage = "profile_rows"
            expected_profiles = (("api", 2, "thread_cpu", "calls"), ("web", 1, "v8_cpu", "samples"))
            projected_profiles: list[dict[str, Any]] = []
            for row, (service, expected_targets, timer, observation_unit) in zip(
                result["profile_rows"], expected_profiles
            ):
                if (
                    not isinstance(row, dict)
                    or set(row) != CPU_PROFILE_ROW_FIELDS
                    or row.get("service") != service
                    or row.get("expected_targets") != expected_targets
                    or type(row.get("observed_targets")) is not int
                    or not 0 <= row["observed_targets"] <= expected_targets
                    or type(row.get("event_count")) is not int
                    or not 0 <= row["event_count"] <= 8
                    or row.get("timer") != timer
                    or row.get("observation_unit") != observation_unit
                    or not isinstance(row.get("categories"), list)
                    or len(row["categories"]) > 16
                ):
                    return emit_failure("profile_rows", process=process, output=output)
                for numeric in (
                    "total_cpu_us", "sample_count", "start_lag_ms_min", "start_lag_ms_max",
                    "elapsed_ms_min", "elapsed_ms_max", "end_lag_ms_min", "end_lag_ms_max",
                ):
                    value = row.get(numeric)
                    if value is None:
                        continue
                    if numeric in {"end_lag_ms_min", "end_lag_ms_max"}:
                        valid_numeric = type(value) is int and -250 <= value <= 250
                    else:
                        valid_numeric = type(value) is int and 0 <= value <= 10**10
                    if not valid_numeric:
                        return emit_failure("profile_rows", process=process, output=output)
                if service == "web" and row["sample_count"] is not None and row["sample_count"] > 2400:
                    return emit_failure("profile_rows", process=process, output=output)
                sample_classes = row.get("sample_class_counts")
                if service == "api":
                    if sample_classes is not None:
                        return emit_failure("profile_rows", process=process, output=output)
                elif row["sample_count"] is None or row["sample_count"] == 0:
                    if sample_classes not in (None, {key: 0 for key in CPU_PROFILE_SAMPLE_CLASS_KEYS}):
                        return emit_failure("profile_rows", process=process, output=output)
                elif (not isinstance(sample_classes, dict)
                      or set(sample_classes) != CPU_PROFILE_SAMPLE_CLASS_KEYS
                      or any(type(count) is not int or not 0 <= count <= 2400
                             for count in sample_classes.values())
                      or sum(sample_classes.values()) != row["sample_count"]):
                    return emit_failure("profile_rows", process=process, output=output)
                categories: list[dict[str, Any]] = []
                category_names: list[str] = []
                failure_stage = "profile_categories"
                for category in row["categories"]:
                    if (
                        not isinstance(category, dict)
                        or set(category) != CPU_PROFILE_CATEGORY_FIELDS
                        or category.get("category") not in CPU_PROFILE_CATEGORIES
                        or type(category.get("cpu_us")) is not int
                        or not 0 <= category["cpu_us"] <= 10**10
                        or type(category.get("observations")) is not int
                        or not 0 <= category["observations"] <= 10**10
                    ):
                        return emit_failure("profile_categories", process=process, output=output)
                    category_names.append(category["category"])
                    categories.append({
                        "category": category["category"],
                        "cpu_us": category["cpu_us"],
                        "observations": category["observations"],
                    })
                if category_names != sorted(category_names) or len(set(category_names)) != len(category_names):
                    return emit_failure("profile_categories", process=process, output=output)
                detail = row.get("function_details")
                if (not isinstance(detail, dict) or set(detail) != CPU_PROFILE_FUNCTION_DETAIL_FIELDS
                        or any(not isinstance(detail.get(name), list) for name in (
                            "top_self", "top_cumulative", "top_samples",
                        ))
                        or any(len(detail[name]) > 20 for name in (
                            "top_self", "top_cumulative", "top_samples",
                        ))
                        or type(detail.get("mapped_self_cpu_us")) is not int
                        or not 0 <= detail["mapped_self_cpu_us"] <= 10**10
                        or type(detail.get("mapped_sample_count")) is not int
                        or not 0 <= detail["mapped_sample_count"] <= 2400):
                    return emit_failure("profile_function_details", process=process, output=output)
                clean_detail = {
                    "top_self": [], "top_cumulative": [], "top_samples": [],
                    "mapped_self_cpu_us": detail["mapped_self_cpu_us"],
                    "mapped_sample_count": detail["mapped_sample_count"],
                }
                for list_name in ("top_self", "top_cumulative", "top_samples"):
                    names_seen: list[str] = []
                    for item in detail[list_name]:
                        is_api_detail = service == "api" and list_name != "top_samples"
                        expected_fields = ({"function_id", "cpu_us", "calls", "primitive_calls"}
                                           if is_api_detail else {"function_id", "samples"})
                        function_id = item.get("function_id") if isinstance(item, dict) else None
                        if (not isinstance(item, dict) or set(item) != expected_fields
                                or not isinstance(function_id, str)
                                or function_id not in CPU_PROFILE_FUNCTION_IDS
                                or (service == "api" and not function_id.startswith("api."))
                                or (service == "web" and not function_id.startswith("web."))):
                            return emit_failure("profile_function_details", process=process, output=output)
                        names_seen.append(function_id)
                        if is_api_detail:
                            maximum_cpu = 240_000_000 if list_name == "top_cumulative" else 60_000_000
                            if (type(item["cpu_us"]) is not int or not 0 <= item["cpu_us"] <= maximum_cpu
                                    or type(item["calls"]) is not int
                                    or not 0 <= item["calls"] <= 20_000_000
                                    or type(item["primitive_calls"]) is not int
                                    or not 0 <= item["primitive_calls"] <= item["calls"]):
                                return emit_failure("profile_function_details", process=process, output=output)
                            clean_detail[list_name].append({
                                "function_id": function_id, "cpu_us": item["cpu_us"],
                                "calls": item["calls"], "primitive_calls": item["primitive_calls"],
                            })
                        else:
                            if (type(item["samples"]) is not int or not 1 <= item["samples"] <= 2400):
                                return emit_failure("profile_function_details", process=process, output=output)
                            clean_detail[list_name].append({
                                "function_id": function_id, "samples": item["samples"],
                            })
                    if len(set(names_seen)) != len(names_seen):
                        return emit_failure("profile_function_details", process=process, output=output)
                if service == "api":
                    if (detail["top_samples"] or detail["mapped_sample_count"] != 0
                            or sum(item["cpu_us"] for item in clean_detail["top_self"])
                            != detail["mapped_self_cpu_us"]
                            or detail["mapped_self_cpu_us"] > (row["total_cpu_us"] or 0)):
                        return emit_failure("profile_function_details", process=process, output=output)
                elif (detail["top_self"] or detail["top_cumulative"]
                      or detail["mapped_self_cpu_us"] != 0
                      or sum(item["samples"] for item in clean_detail["top_samples"])
                      != detail["mapped_sample_count"]
                      or detail["mapped_sample_count"] > (row["sample_count"] or 0)):
                    return emit_failure("profile_function_details", process=process, output=output)
                failure_stage = "profile_rows"
                projected_profiles.append({
                    "service": service,
                    "expected_targets": expected_targets,
                    "observed_targets": row["observed_targets"],
                    "event_count": row["event_count"],
                    "timer": timer,
                    "observation_unit": observation_unit,
                    "total_cpu_us": row["total_cpu_us"],
                    "sample_count": row["sample_count"],
                    "sample_class_counts": sample_classes,
                    "start_lag_ms_min": row["start_lag_ms_min"],
                    "start_lag_ms_max": row["start_lag_ms_max"],
                    "elapsed_ms_min": row["elapsed_ms_min"],
                    "elapsed_ms_max": row["elapsed_ms_max"],
                    "end_lag_ms_min": row["end_lag_ms_min"],
                    "end_lag_ms_max": row["end_lag_ms_max"],
                    "categories": categories,
                    "function_details": clean_detail,
                })
            if (result["profile_status"] == "complete"
                    and result.get("workload") in CPU_DIAGNOSTIC_NO_PROFILE_WORKLOADS):
                if (result["profile_reason"] != "none"
                        or any(
                            row["observed_targets"] != 0
                            or row["event_count"] != 0
                            or row["total_cpu_us"] != 0
                            or row["sample_count"] != (None if row["service"] == "api" else 0)
                            or row["categories"] != []
                            or row["function_details"] != {
                                "top_self": [], "top_cumulative": [], "top_samples": [],
                                "mapped_self_cpu_us": 0, "mapped_sample_count": 0,
                            }
                            or any(row[field] is not None for field in (
                                "start_lag_ms_min", "start_lag_ms_max", "elapsed_ms_min",
                                "elapsed_ms_max", "end_lag_ms_min", "end_lag_ms_max",
                            ))
                            for row in projected_profiles
                        )):
                    return emit_failure("profile_aggregate", process=process, output=output)
            elif result["profile_status"] == "complete" and (
                result["profile_reason"] != "none"
                or len(projected_profiles) != 2
                or any(
                    row["observed_targets"] != row["expected_targets"]
                    or row["event_count"] != row["expected_targets"]
                    or not isinstance(row["total_cpu_us"], int)
                    or row["total_cpu_us"] <= 0
                    or type(row["start_lag_ms_min"]) is not int
                    or type(row["start_lag_ms_max"]) is not int
                    or not 0 <= row["start_lag_ms_min"] <= row["start_lag_ms_max"] <= 250
                    or type(row["elapsed_ms_min"]) is not int
                    or type(row["elapsed_ms_max"]) is not int
                    or not CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD[result["workload"]] - 250
                    <= row["elapsed_ms_min"] <= row["elapsed_ms_max"]
                    <= CPU_DIAGNOSTIC_USAGE_WINDOW_MS_BY_WORKLOAD[result["workload"]] + 500
                    or type(row["end_lag_ms_min"]) is not int
                    or type(row["end_lag_ms_max"]) is not int
                    or not -250 <= row["end_lag_ms_min"] <= row["end_lag_ms_max"] <= 250
                    or (row["service"] == "api" and row["sample_count"] is not None)
                    or (row["service"] == "web" and (
                        not isinstance(row["sample_count"], int) or row["sample_count"] <= 0
                    ))
                    or not row["categories"]
                    for row in projected_profiles
                )
            ):
                return emit_failure("profile_aggregate", process=process, output=output)
            failure_stage = "memory_rows"
            projected_memory: list[dict[str, Any]] = []
            memory_phases = (("off",), ("on",))
            if result["memory_rows"] and len(result["memory_rows"]) != 2:
                return emit_failure("memory_rows", process=process, output=output)
            for row, (phase,) in zip(result["memory_rows"], memory_phases):
                failure_stage = "memory_rows"
                if (
                    not isinstance(row, dict)
                    or set(row) != CPU_MEMORY_ROW_FIELDS
                    or row.get("service") != "web"
                    or row.get("phase") != phase
                    or row.get("expected_targets") != 1
                    or type(row.get("observed_targets")) is not int
                    or row["observed_targets"] not in {0, 1}
                    or type(row.get("event_count")) is not int
                    or not 0 <= row["event_count"] <= 8
                    or type(row.get("duplicate_count")) is not int
                    or not 0 <= row["duplicate_count"] <= 8
                    or not isinstance(row.get("run_id"), str)
                    or re.fullmatch(r"[0-9a-f]{32}", row["run_id"]) is None
                    or row.get("status") not in {"complete", "incomplete"}
                    or row.get("gc_status") not in {"complete", "incomplete", "unavailable"}
                    or type(row.get("gc_overflow")) is not bool
                    or row.get("cgroup_memory_status") not in {"complete", "unknown", "invalid"}
                    or row.get("cgroup_memory_reason") not in {
                        "none", "hierarchy_unavailable", "file_unavailable", "invalid_snapshot",
                    }
                ):
                    return emit_failure("memory_rows", process=process, output=output)
                clean = {key: row[key] for key in CPU_MEMORY_ROW_FIELDS
                         if key not in {"service", "phase"}}
                clean.update({"service": "web", "phase": phase})
                failure_stage = "memory_metrics"
                for field in CPU_MEMORY_METRIC_FIELDS:
                    item = row[field]
                    if item is not None and (type(item) is not int or not 0 <= item <= 10**16):
                        return emit_failure("memory_metrics", process=process, output=output)
                duration = row["gc_duration_ms"]
                if (duration is not None and
                        (type(duration) not in {int, float} or isinstance(duration, bool)
                         or not 0 <= duration <= 20_000)):
                    return emit_failure("memory_metrics", process=process, output=output)
                projected_memory.append(clean)
            failure_stage = "memory_aggregate"
            if result["memory_status"] == "complete" and (
                result["memory_reason"] != "none" or len(projected_memory) != 2
                or any(row["status"] != "complete" or row["sample_count"] != 5
                       or row["gc_status"] != "complete" or row["gc_overflow"]
                       for row in projected_memory)
            ):
                return emit_failure("memory_aggregate", process=process, output=output)
            failure_stage = "cgroup_aggregate"
            if result["cgroup_memory_status"] == "complete" and (
                result["cgroup_memory_reason"] != "none"
                or len(projected_memory) != 2
                or any(row["cgroup_memory_status"] != "complete"
                       or row["cgroup_memory_reason"] != "none"
                       or row["cgroup_sample_count"] != 5
                       for row in projected_memory)
            ):
                return emit_failure("cgroup_aggregate", process=process, output=output)
            target_count = result["service_count"]
            cleanup_projection = {
                "status": "expired_plans_removed",
                "service_count": target_count,
                "workload": result["workload"],
                "usage_status": result["usage_status"],
                "usage_reason": result["usage_reason"],
                "usage_rows": projected_rows,
                "profile_status": result["profile_status"],
                "profile_reason": result["profile_reason"],
                "profile_rows": projected_profiles,
                "profile_rejections": result["profile_rejections"],
                "memory_status": result["memory_status"],
                "memory_reason": result["memory_reason"],
                "cgroup_memory_status": result["cgroup_memory_status"],
                "cgroup_memory_reason": result["cgroup_memory_reason"],
                "memory_rows": projected_memory,
            }
            if has_request_telemetry:
                cleanup_projection["request_telemetry"] = request_telemetry
            marker = "CPU_DIAGNOSTIC_PLAN " + json.dumps(
                cleanup_projection, ensure_ascii=True, allow_nan=False,
                sort_keys=True, separators=(",", ":"),
            )
            if len(marker.encode("ascii")) > CPU_DIAGNOSTIC_OUTPUT_CAP - 1:
                return emit_failure("summary_bound", process=process, output=output)
        print(marker)
        return 0
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        _terminate_process_group(process)
        return emit_failure(failure_stage, process=process, output=output)
    finally:
        try:
            process.stdout.close()
        except OSError:
            pass


def _run_cpu_diagnostic_memory_watch(payload: dict[str, Any]) -> int:
    """Stream only the fixed, validated SSR cgroup memory-watch projection."""

    termination_attempted = False
    process_group_identity_fd: int | None = None

    def terminate_once(process) -> None:
        nonlocal termination_attempted
        if (not termination_attempted and process is not None
                and (process.poll() is None or process_group_identity_fd is not None)):
            termination_attempted = True
            # Popen uses start_new_session=True, so its PID is the private
            # process-group/session ID. Keep a pidfd open through this single
            # killpg attempt; this prevents numeric PID/session reuse even if
            # the leader exited while a descendant still owns stdout.
            _terminate_process_group(process)

    def emit_failure(stage: str, reason: str, process=None) -> int:
        terminate_once(process)
        if (stage, reason) not in CAPACITY_MEMORY_WATCH_FAILURE_PAIRS:
            stage, reason = "unknown", "unknown"
        marker = {"schema": 1, "stage": stage, "reason": reason}
        marker_line = (
            CAPACITY_MEMORY_WATCH_ERROR_PREFIX
            + json.dumps(marker, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        )
        if len(marker_line.encode("ascii")) + 1 > CAPACITY_MEMORY_WATCH_ERROR_RESERVE:
            marker_line = CAPACITY_MEMORY_WATCH_ERROR_PREFIX + "{\"schema\":1,\"stage\":\"helper_exit\",\"reason\":\"malformed\"}"
        print(marker_line, flush=True)
        return 2

    if not _trusted_python_helper(CPU_DIAGNOSTIC_PLAN_HELPER):
        return emit_failure("helper_validation", "refused")
    helper_payload = {
        "schema": payload["schema"], "run_id": payload["run_id"],
        "source_sha": payload["source_sha"], "workload": payload["workload"],
    }
    child_input = json.dumps(
        helper_payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode("ascii") + b"\n"
    maximum_timeout_seconds = CAPACITY_MEMORY_WATCH_TIMEOUT_SECONDS_BY_WORKLOAD.get(
        payload["workload"], CAPACITY_MEMORY_WATCH_TIMEOUT_SECONDS,
    )
    remaining_deadline_ms = payload["observer_deadline_ms"] - time.time_ns() // 1_000_000
    if not 0 < remaining_deadline_ms <= maximum_timeout_seconds * 1_000:
        return emit_failure("helper_validation", "refused")
    deadline = time.monotonic() + remaining_deadline_ms / 1000
    try:
        process = subprocess.Popen(  # nosec B603
            [SUDO, "-n", "--", SYSTEM_PYTHON, "-I", "-B",
             str(CPU_DIAGNOSTIC_PLAN_HELPER), "memory-watch-stdin"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True, close_fds=True, umask=0o077,
        )
    except OSError:
        return emit_failure("helper_spawn", "spawn_error")
    assert process.stdin is not None and process.stdout is not None
    try:
        process_group_identity_fd = os.pidfd_open(process.pid, 0)
    except (AttributeError, OSError):
        # The child was started in a new session and no poll/wait has reaped
        # it yet. Signal its original process group before any API call can
        # reap the leader and free its numeric session ID; after this single
        # attempt, report the bounded failure without retrying against a stale
        # numeric ID.
        termination_attempted = True
        _terminate_process_group(process)
        try:
            process.stdin.close()
            process.stdout.close()
        except OSError:
            pass
        return emit_failure("helper_spawn", "spawn_error", process)
    selector: selectors.BaseSelector | None = None
    pending = bytearray()
    total = 0
    projected_total = 0
    expected_sequence = 1
    terminal_seen = False
    stage = "helper_read"
    try:
        selector = selectors.DefaultSelector()
        descriptor = process.stdout.fileno()
        os.set_blocking(descriptor, False)
        selector.register(descriptor, selectors.EVENT_READ)
        stage = "input_write"
        process.stdin.write(child_input)
        process.stdin.flush()
        process.stdin.close()
        eof = False
        stage = "helper_read"
        while process.poll() is None or not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return emit_failure("watch_timeout", "timeout", process)
            try:
                ready = selector.select(min(remaining, 0.1))
            except OSError:
                return emit_failure("helper_read", "read_error", process)
            for key, _mask in ready:
                try:
                    chunk = os.read(key.fd, min(4096, CAPACITY_MEMORY_WATCH_OUTPUT_CAP + 1 - total))
                except BlockingIOError:
                    continue
                except OSError:
                    return emit_failure("helper_read", "read_error", process)
                if not chunk:
                    selector.unregister(key.fd)
                    eof = True
                    continue
                total += len(chunk)
                if total > CAPACITY_MEMORY_WATCH_OUTPUT_CAP:
                    return emit_failure("output_limit", "limit", process)
                pending.extend(chunk)
                while b"\n" in pending:
                    line, _, rest = pending.partition(b"\n")
                    pending[:] = rest
                    if not line or len(line) > CAPACITY_MEMORY_WATCH_LINE_CAP:
                        return emit_failure("row_framing", "malformed", process)
                    helper_row_prefix = CAPACITY_MEMORY_WATCH_ROW_PREFIX.encode("ascii")
                    if not line.startswith(helper_row_prefix):
                        return emit_failure("row_protocol", "malformed", process)
                    try:
                        sample = _strict_baseline_json(line[len(helper_row_prefix):])
                    except (OSError, ValueError, TypeError, UnicodeError):
                        return emit_failure("row_protocol", "malformed", process)
                    expected_fields = {
                        "schema", "run_id", "source_sha", "workload", "sequence", "elapsed_ms",
                        "phase", "sampled_at_ms", "plan_off_start_ms", "plan_on_start_ms", "plan_on_end_ms",
                        "decision", "reason", "memory_current_bytes", "memory_peak_bytes",
                        "memory_max_bytes", "memory_events_delta", "target_pid",
                        "target_start_ticks", "target_invocation_id", "identity_status",
                    }
                    if (not isinstance(sample, dict) or set(sample) != expected_fields
                            or type(sample.get("schema")) is not int or sample["schema"] != 1
                            or sample.get("run_id") != payload["run_id"]
                            or sample.get("source_sha") != payload["source_sha"]
                            or sample.get("workload") != payload["workload"]
                            or type(sample.get("sequence")) is not int or sample["sequence"] != expected_sequence
                            or type(sample.get("elapsed_ms")) is not int or sample["elapsed_ms"] < 0
                            or sample.get("phase") not in {"off", "idle", "on", "complete", "abort"}
                            or any(type(sample.get(key)) is not int for key in (
                                "sampled_at_ms", "plan_off_start_ms", "plan_on_start_ms", "plan_on_end_ms"
                            ))
                            or sample["plan_off_start_ms"] >= sample["plan_on_start_ms"]
                            or sample["plan_on_start_ms"] >= sample["plan_on_end_ms"]
                            or sample["plan_on_start_ms"] - sample["plan_off_start_ms"]
                            != CPU_DIAGNOSTIC_OFF_WINDOW_MS + CPU_DIAGNOSTIC_GAP_WINDOW_MS
                            or sample["plan_on_end_ms"] - sample["plan_on_start_ms"]
                            != CPU_DIAGNOSTIC_ON_WINDOW_MS_BY_WORKLOAD[payload["workload"]]
                            or sample["elapsed_ms"] != max(0, sample["sampled_at_ms"] - sample["plan_off_start_ms"])
                            or sample["phase"] != (
                                "off" if sample["sampled_at_ms"]
                                < sample["plan_off_start_ms"] + CPU_DIAGNOSTIC_OFF_WINDOW_MS
                                else "idle" if sample["sampled_at_ms"] < sample["plan_on_start_ms"]
                                else "on" if sample["sampled_at_ms"] < sample["plan_on_end_ms"]
                                else "complete" if sample.get("decision") == "complete"
                                else "abort"
                            )
                            or sample.get("decision") not in {"continue", "abort", "complete"}
                            or sample.get("reason") not in {
                                "none", "memory_floor", "memory_event", "identity_changed", "collection_error",
                            }
                            or sample.get("identity_status") not in {"complete", "invalid"}
                            or type(sample.get("target_pid")) is not int or sample["target_pid"] <= 1
                            or type(sample.get("target_start_ticks")) is not int or sample["target_start_ticks"] <= 0
                            or not isinstance(sample.get("target_invocation_id"), str)
                            or re.fullmatch(r"(?:[0-9a-f]{32}|[0-9a-f-]{36})", sample["target_invocation_id"]) is None):
                        return emit_failure("row_protocol", "malformed", process)
                    for name in ("memory_current_bytes", "memory_peak_bytes", "memory_max_bytes"):
                        value = sample[name]
                        if value is not None and (type(value) is not int or value < 0):
                            return emit_failure("row_protocol", "malformed", process)
                    events = sample.get("memory_events_delta")
                    if events is not None and (
                        not isinstance(events, dict)
                        or set(events) != {"low", "high", "max", "oom", "oom_kill", "oom_group_kill"}
                        or any(type(value) is not int or value < 0 for value in events.values())
                    ):
                        return emit_failure("row_protocol", "malformed", process)
                    if ((sample["decision"] == "continue" and sample["reason"] != "none")
                            or (sample["decision"] == "complete" and (
                                sample["reason"] != "none" or sample["identity_status"] != "complete"
                            ))
                            or (sample["decision"] == "abort" and sample["reason"] == "none")
                            or (sample["identity_status"] != "complete" and sample["decision"] != "abort")
                            or terminal_seen):
                        return emit_failure("row_protocol", "malformed", process)
                    if sample["decision"] in {"abort", "complete"}:
                        terminal_seen = True
                    projected_line = (
                        CAPACITY_MEMORY_WATCH_ROW_PREFIX
                        + json.dumps(sample, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
                    )
                    projected_bytes = projected_line.encode("ascii") + b"\n"
                    if (projected_total + len(projected_bytes)
                            + CAPACITY_MEMORY_WATCH_ERROR_RESERVE > CAPACITY_MEMORY_WATCH_OUTPUT_CAP):
                        return emit_failure("output_limit", "limit", process)
                    projected_total += len(projected_bytes)
                    print(projected_line, flush=True)
                    expected_sequence += 1
        stage = "helper_exit"
        try:
            child_status = process.wait(timeout=0)
        except subprocess.SubprocessError:
            return emit_failure("helper_exit", "nonzero_exit", process)
        if child_status != 0:
            return emit_failure("helper_exit", "nonzero_exit")
        if pending or not terminal_seen:
            return emit_failure("helper_exit", "missing_terminal")
        return 0
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return emit_failure(
            stage,
            "write_error" if stage == "input_write"
            else "read_error" if stage == "helper_read"
            else "unexpected" if stage == "helper_exit"
            else "malformed",
            process,
        )
    finally:
        if selector is not None:
            try:
                selector.close()
            except OSError:
                pass
        try:
            process.stdout.close()
        except OSError:
            pass
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        terminate_once(process)
        if process_group_identity_fd is not None:
            os.close(process_group_identity_fd)


def _run_live_user_qa_sudo(
    arguments: list[str], *, expected_sha: str, expected_app_sha: str
) -> int:
    """Capture only a fixed QA diagnostic from the trusted browser wrapper."""

    if not _trusted_helper(LIVE_USER_QA_HELPER):
        _emit_live_qa_diagnostic(
            kind="dispatch_failure",
            stage="trusted_generation",
            check="trusted_entry",
            stdout_bytes=0,
            stderr_bytes=0,
            child_exit=2,
        )
        return 2
    try:
        process = subprocess.Popen(  # nosec B603
            [SUDO, "-n", "--", str(LIVE_USER_QA_HELPER), *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        _emit_live_qa_diagnostic(
            kind="dispatch_failure",
            stage="dispatch",
            check="child_spawn",
            stdout_bytes=0,
            stderr_bytes=0,
            child_exit=2,
        )
        return 2
    streams = {"stdout": process.stdout, "stderr": process.stderr}
    selector: selectors.BaseSelector | None = None
    buffers: dict[int, bytearray] = {}
    line_too_long: set[int] = set()
    total = {"stdout": 0, "stderr": 0}
    diagnostic: bytes | None = None
    diagnostic_count = 0
    browser_counts: bytes | None = None
    browser_counts_payload: dict[str, object] | None = None
    browser_counts_count = 0
    deadline = time.monotonic() + LIVE_USER_QA_OPERATION_TIMEOUT_SECONDS
    try:
        selector = selectors.DefaultSelector()
        for name, stream in streams.items():
            if stream is None:
                raise OSError("QA child pipe is unavailable")
            descriptor = stream.fileno()
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ, name)
            buffers[descriptor] = bytearray()
        while selector.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                _emit_live_qa_diagnostic(
                    kind="child_timeout",
                    stdout_bytes=total["stdout"],
                    stderr_bytes=total["stderr"],
                    truncated=True,
                    child_exit=124,
                )
                return 124
            for key, _ in selector.select(min(remaining, 0.1)):
                try:
                    chunk = os.read(key.fd, 8192)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                channel = key.data
                total[channel] += len(chunk)
                if channel != "stdout":
                    continue
                line_buffer = buffers[key.fd]
                for byte in chunk:
                    if byte == 10:
                        if key.fd not in line_too_long:
                            line = bytes(line_buffer) + b"\n"
                            if line.startswith(b"LIVE_QA_CHILD_DIAGNOSTIC "):
                                diagnostic_count += 1
                                if len(line) <= LIVE_QA_DIAGNOSTIC_LINE_MAX_BYTES:
                                    diagnostic = line if LIVE_QA_DIAGNOSTIC_RE.fullmatch(line) else None
                                else:
                                    diagnostic = None
                            elif line.startswith(b"LIVE_BROWSER_COUNTS "):
                                browser_counts_count += 1
                                parsed_counts = (
                                    _parse_live_browser_counts(
                                        line,
                                        expected_sha=expected_sha,
                                        expected_app_sha=expected_app_sha,
                                        expected_marker_sha256=None,
                                    )
                                    if len(line) <= LIVE_USER_QA_MARKER_MAX_BYTES
                                    else None
                                )
                                browser_counts = line if parsed_counts is not None else None
                                browser_counts_payload = parsed_counts
                        line_buffer.clear()
                        line_too_long.discard(key.fd)
                    elif key.fd not in line_too_long:
                        if len(line_buffer) < LIVE_USER_QA_MARKER_MAX_BYTES:
                            line_buffer.append(byte)
                        else:
                            line_buffer.clear()
                            line_too_long.add(key.fd)
        child_status = process.returncode if process.returncode is not None else 2
        valid_diagnostic = (
            diagnostic
            if diagnostic_count == 1
            and diagnostic is not None
            and _valid_live_qa_diagnostic(diagnostic, child_status)
            else None
        )
        counts_valid = browser_counts_count == 1 and browser_counts is not None
        if counts_valid and browser_counts is not None:
            sys.stdout.buffer.write(browser_counts)
            sys.stdout.buffer.flush()
        if child_status == 0 and (not counts_valid or valid_diagnostic is None):
            _emit_live_qa_diagnostic(
                kind="protocol_failure",
                stage="dispatch",
                check="child_protocol",
                stdout_bytes=total["stdout"],
                stderr_bytes=total["stderr"],
                child_exit=0,
            )
            return 2
        if valid_diagnostic is not None:
            sys.stdout.buffer.write(valid_diagnostic)
            sys.stdout.buffer.flush()
        normalized_status = child_status if 0 <= child_status <= 255 else 2
        if child_status != 0 and valid_diagnostic is None:
            _emit_live_qa_diagnostic(
                kind="unclassified",
                stdout_bytes=total["stdout"],
                stderr_bytes=total["stderr"],
                child_exit=normalized_status,
            )
        counts_passed = bool(
            browser_counts_payload is not None
            and browser_counts_payload["run_status"] == "passed"
            and browser_counts_payload["logical_total"] == 1
            and browser_counts_payload["logical_pass"] == 1
            and browser_counts_payload["logical_total"] == sum(
                int(browser_counts_payload[field])
                for field in (
                    "logical_pass", "logical_fail", "logical_expected_fail",
                    "logical_flaky", "logical_skip", "logical_interrupted",
                )
            )
            and browser_counts_payload["attempt_total"] == 1
            and browser_counts_payload["attempt_pass"] == 1
            and browser_counts_payload["attempt_total"] == sum(
                int(browser_counts_payload[field])
                for field in (
                    "attempt_pass", "attempt_fail", "attempt_skip",
                    "attempt_interrupted", "attempt_timedout",
                )
            )
            and all(
                browser_counts_payload[field] == 0
                for field in (
                    "logical_fail", "logical_expected_fail", "logical_flaky",
                    "logical_skip", "logical_interrupted", "attempt_fail", "attempt_interrupted",
                    "attempt_timedout",
                )
            )
        )
        if child_status == 0 and counts_passed:
            diagnostic_match = (
                None
                if valid_diagnostic is None
                else LIVE_QA_DIAGNOSTIC_RE.fullmatch(valid_diagnostic)
            )
            if diagnostic_match is not None and diagnostic_match.group("kind") == b"none":
                print("LIVE_USER_QA_SUCCESS")
                return 0
            # A complete count record cannot authorize success without the
            # fixed child success diagnostic.  The valid non-success child
            # marker remains the sole diagnosis; omit the success marker.
            return 0
        if child_status == 0:
            # The browser process itself succeeded, but the bound report may
            # describe failed/skipped tests.  Leave the actual child status
            # intact and omit the success marker; the workflow validator
            # rejects the sanitized report while preserving its counts.
            return 0
        return normalized_status
    except (OSError, ValueError):
        _terminate_process_group(process)
        child_status = process.poll()
        normalized_status = (
            child_status if child_status is not None and 0 < child_status <= 255 else 2
        )
        if child_status == 0:
            _emit_live_qa_diagnostic(
                kind="protocol_failure",
                stage="dispatch",
                check="child_protocol",
                stdout_bytes=total["stdout"],
                stderr_bytes=total["stderr"],
                truncated=True,
                child_exit=0,
            )
            return 2
        _emit_live_qa_diagnostic(
            kind="unclassified",
            stdout_bytes=total["stdout"],
            stderr_bytes=total["stderr"],
            truncated=True,
            child_exit=normalized_status,
        )
        return normalized_status
    finally:
        if selector is not None:
            selector.close()
        for stream in streams.values():
            if stream is not None:
                stream.close()


def _control_email_stdin(control_email: str) -> bytes:
    """Serialize the only identity field passed to fixed cleanup helpers."""

    if not isinstance(control_email, str) or len(control_email) > 254:
        raise ValueError("control identity is invalid")
    return (
        json.dumps(
            {"schema": 1, "control_email": control_email},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("ascii")


def _run_retained_cleanup_sudo(
    helper: Path | None,
    arguments: list[str],
    *,
    control_email: str,
    diagnostic_binding: dict[str, str] | None = None,
    expected_app_sha: str | None = None,
    expected_baseline: object | None = None,
) -> int:
    """Run exact cleanup while retaining only its fixed stage marker."""

    def emit_diagnostic(
        *,
        stage: str,
        dispatcher_exit: int,
        child_state: str,
        child_exit: int | str,
        stdout_eof: str,
        timed_out: bool,
    ) -> None:
        if diagnostic_binding is None:
            print(
                "RETAINED_CLEANUP_DIAGNOSTIC schema=1 "
                f"stage={stage} child_exit={dispatcher_exit}"
            )
            return
        binding_keys = {
            "source_sha", "app_sha", "run_id", "load_run_id", "run_attempt", "profile"
        }
        if (
            set(diagnostic_binding) != binding_keys
            or SOURCE_SHA_RE.fullmatch(diagnostic_binding.get("source_sha", "")) is None
            or SOURCE_SHA_RE.fullmatch(diagnostic_binding.get("app_sha", "")) is None
            or RUN_ID_RE.fullmatch(diagnostic_binding.get("run_id", "")) is None
            or RUN_ID_RE.fullmatch(diagnostic_binding.get("load_run_id", "")) is None
            or RUN_ID_RE.fullmatch(diagnostic_binding.get("run_attempt", "")) is None
            or EXTERNAL_PROFILE_ID_RE.fullmatch(
                diagnostic_binding.get("profile", "")
            ) is None
            or stage not in RETAINED_CLEANUP_DIAGNOSTIC_STAGES
            or child_state not in {"not_started", "running", "exited", "unknown"}
            or stdout_eof not in {"true", "false", "unknown"}
            or type(timed_out) is not bool
            or type(dispatcher_exit) is not int
            or not 0 <= dispatcher_exit <= 255
            or (
                child_exit != "unknown"
                and (type(child_exit) is not int or not 0 <= child_exit <= 255)
            )
        ):
            print("RETAINED_CLEANUP_DIAGNOSTIC schema=1 stage=dispatcher child_exit=2")
            return
        print(
            "RETAINED_CLEANUP_DIAGNOSTIC schema=2 "
            f"stage={stage} dispatcher_exit={dispatcher_exit} "
            f"child_state={child_state} child_exit={child_exit} "
            f"stdout_eof={stdout_eof} timed_out={'true' if timed_out else 'false'} "
            f"source_sha={diagnostic_binding['source_sha']} "
            f"app_sha={diagnostic_binding['app_sha']} "
            f"run_id={diagnostic_binding['run_id']} "
            f"run_attempt={diagnostic_binding['run_attempt']} "
            f"load_run_id={diagnostic_binding['load_run_id']} "
            f"profile={diagnostic_binding['profile']}"
        )

    def return_code(value: int) -> int:
        return min(255, 128 + abs(value)) if value < 0 else min(255, value)

    app_release_helper = helper is None and expected_app_sha is not None
    if app_release_helper:
        helper = _active_app_retained_cleanup_helper(
            expected_app_sha,
            expected_baseline=expected_baseline,
        )
    helper_trusted = helper is not None and (
        app_release_helper or (expected_app_sha is None and _trusted_helper(helper))
    )
    if not helper_trusted:
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="not_started",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2
    try:
        input_bytes = _control_email_stdin(control_email)
    except (TypeError, ValueError, UnicodeEncodeError):
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="not_started",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2
    command = [SUDO, "-n", "--", str(helper), *arguments]
    try:
        process = subprocess.Popen(  # nosec B603 - fixed helper and validated inputs.
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="not_started",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2
    stream = process.stdout
    input_stream = process.stdin
    if stream is None or input_stream is None:
        _terminate_process_group(process)
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="unknown",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2
    try:
        input_stream.write(input_bytes)
        input_stream.flush()
    except BrokenPipeError:
        # Preserve the child marker/status if it rejected input before reading.
        pass
    except OSError:
        _terminate_process_group(process)
        input_stream.close()
        stream.close()
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="unknown",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2
    finally:
        try:
            input_stream.close()
        except OSError:
            pass
    try:
        descriptor = stream.fileno()
        os.set_blocking(descriptor, False)
    except (OSError, ValueError):
        _terminate_process_group(process)
        stream.close()
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="unknown",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2

    selector: selectors.BaseSelector | None = None
    pending = bytearray()
    oversized_line = False
    marker: tuple[str, int] | None = None
    marker_invalid = False
    try:
        selector = selectors.DefaultSelector()
        selector.register(descriptor, selectors.EVENT_READ)
        deadline = time.monotonic() + CLEANUP_OPERATION_TIMEOUT_SECONDS
        eof = False
        while process.poll() is None or not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                deadline_returncode = process.poll()
                deadline_child_state = (
                    "exited" if deadline_returncode is not None else "running"
                )
                _terminate_process_group(process)
                emit_diagnostic(
                    stage="timeout",
                    dispatcher_exit=124,
                    child_state=deadline_child_state,
                    child_exit=(
                        return_code(deadline_returncode)
                        if deadline_returncode is not None
                        else "unknown"
                    ),
                    stdout_eof="true" if eof else "false",
                    timed_out=True,
                )
                return 124
            for key, _ in selector.select(min(remaining, 0.1)):
                try:
                    chunk = os.read(key.fd, 4096)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    eof = True
                    continue
                for byte in chunk:
                    if byte == 10:
                        if not oversized_line:
                            match = RETAINED_CLEANUP_MARKER_RE.fullmatch(pending)
                            if match is not None:
                                stage = match.group("stage").decode("ascii")
                                code = int(match.group("exit_code"))
                                candidate = (stage, code)
                                if code > 255 or marker is not None:
                                    marker_invalid = True
                                else:
                                    marker = candidate
                        pending.clear()
                        oversized_line = False
                    elif not oversized_line:
                        if len(pending) >= RETAINED_CLEANUP_MARKER_MAX_BYTES:
                            pending.clear()
                            oversized_line = True
                        else:
                            pending.append(byte)
        raw_child_status = process.returncode
        child_status = 2 if raw_child_status is None else return_code(raw_child_status)
        if (
            marker is None
            or marker_invalid
            or marker[1] != child_status
            or child_status > 255
        ):
            emit_diagnostic(
                stage="unknown",
                dispatcher_exit=child_status if child_status != 0 else 2,
                child_state="exited" if raw_child_status is not None else "unknown",
                child_exit=child_status if raw_child_status is not None else "unknown",
                stdout_eof="true" if eof else "false",
                timed_out=False,
            )
            return child_status if child_status != 0 else 2
        stage, _ = marker
        emit_diagnostic(
            stage=stage,
            dispatcher_exit=child_status,
            child_state="exited",
            child_exit=child_status,
            stdout_eof="true",
            timed_out=False,
        )
        return child_status
    except (OSError, ValueError):
        _terminate_process_group(process)
        emit_diagnostic(
            stage="dispatcher",
            dispatcher_exit=2,
            child_state="unknown",
            child_exit="unknown",
            stdout_eof="unknown",
            timed_out=False,
        )
        return 2
    finally:
        if selector is not None:
            selector.close()
        stream.close()


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate a timed-out dispatcher child and every process it spawned."""

    process_group = process.pid
    try:
        os.killpg(process_group, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.terminate()
        except OSError:
            pass

    def group_exists() -> bool:
        try:
            os.killpg(process_group, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True

    deadline = time.monotonic() + CHILD_TERMINATION_GRACE_SECONDS
    while time.monotonic() < deadline:
        process.poll()  # Reap the leader when it exits; descendants may remain.
        if not group_exists():
            return
        time.sleep(0.05)

    try:
        os.killpg(process_group, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except OSError:
            pass

    deadline = time.monotonic() + CHILD_TERMINATION_GRACE_SECONDS
    while time.monotonic() < deadline:
        process.poll()
        if not group_exists():
            return
        time.sleep(0.05)
    # The caller remains on a failure path if a hostile process group cannot
    # be proven gone within the bounded termination window.
    try:
        process.wait(timeout=0)
    except (subprocess.TimeoutExpired, ChildProcessError):
        pass


def _run_bounded_child(
    command: list[str],
    *,
    timeout_seconds: float,
    expected_release_marker: tuple[str, str, str] | None = None,
    expected_live_launch_sha: str | None = None,
    expected_live_app_sha: str | None = None,
    expected_live_marker_sha256: str | None = None,
) -> int:
    """Run one synchronous privileged child with process-group cleanup."""

    try:
        process = subprocess.Popen(  # nosec B603
            command,
            stdin=subprocess.DEVNULL,
            stdout=(
                subprocess.PIPE
                if expected_release_marker is not None
                or expected_live_launch_sha is not None
                else subprocess.DEVNULL
            ),
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        if expected_live_launch_sha is not None:
            _emit_live_launch_status(
                status="failed",
                stage="dispatch",
                child_exit=2,
                source_sha=expected_live_launch_sha,
            )
        return 2
    if expected_release_marker is not None:
        return _wait_for_release_marker(
            process,
            timeout_seconds=timeout_seconds,
            expected=expected_release_marker,
        )
    if expected_live_launch_sha is not None:
        return _wait_for_live_launch_status(
            process,
            timeout_seconds=timeout_seconds,
            expected_sha=expected_live_launch_sha,
            expected_app_sha=expected_live_app_sha,
            expected_marker_sha256=expected_live_marker_sha256,
        )
    try:
        return process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        _terminate_process_group(process)
        return 124


def _release_marker_is_valid(
    output: bytes,
    *,
    child_status: int,
    expected: tuple[str, str, str],
) -> bool:
    """Validate the one public deploy marker against its exact handoff."""

    if len(output) > RELEASE_MARKER_MAX_BYTES:
        return False
    match = RELEASE_MARKER_RE.fullmatch(output)
    if match is None:
        return False
    mode, release_slug, source_sha = expected
    if (
        match.group("release_slug").decode("ascii") != release_slug
        or match.group("source_sha").decode("ascii") != source_sha
    ):
        return False

    status = match.group("status").decode("ascii")
    marker_class = match.group("class").decode("ascii")
    phase = match.group("phase")
    reason = match.group("reason")
    lock_stage = match.group("lock_stage")
    candidate_diag_state = match.group("candidate_diag_state")
    candidate_diag_reason = match.group("candidate_diag_reason")
    candidate_class = match.group("candidate_class")
    candidate_stage = match.group("candidate_stage")
    candidate_exit_status = match.group("candidate_exit_status")
    candidate_fields = (
        candidate_diag_state,
        candidate_diag_reason,
        candidate_class,
        candidate_stage,
        candidate_exit_status,
    )
    has_candidate_fields = any(value is not None for value in candidate_fields)
    if has_candidate_fields:
        if (
            any(value is None for value in candidate_fields)
            or status != "failed"
            or marker_class != "deployment"
            or phase is None
            or phase.decode("ascii") != "candidate"
            or reason is None
            or reason.decode("ascii") != "activation_failed"
            or child_status == 0
        ):
            return False
        try:
            candidate_status = int(candidate_exit_status)
        except (TypeError, ValueError):
            return False
        if candidate_status < 0 or candidate_status > 255:
            return False
        if candidate_diag_state == b"classified":
            if candidate_diag_reason != b"matched" or candidate_status == 0:
                return False
        elif (
            candidate_diag_state != b"unknown"
            or candidate_diag_reason == b"matched"
            or candidate_class != b"unknown"
            or candidate_stage != b"unknown"
        ):
            return False
    if status == "passed":
        expected_class = "preflight" if mode == "preflight" else "deployment"
        return (
            marker_class == expected_class
            and phase is None
            and reason is None
            and lock_stage is None
            and child_status == 0
        )
    if child_status == 0 or (mode == "preflight" and marker_class != "preflight"):
        return False
    if phase is None or reason is None:
        return False
    if lock_stage is not None and (
        marker_class != "preflight"
        or phase.decode("ascii") != "preflight"
        or reason.decode("ascii") != "lock"
    ):
        return False
    return reason.decode("ascii") in RELEASE_FAILURE_REASONS.get(
        (marker_class, phase.decode("ascii")), frozenset()
    )


def _release_timing_marker_is_valid(
    line: bytes, *, expected: tuple[str, str, str]
) -> bool:
    """Validate the optional, non-authoritative phase-timing projection."""

    if len(line) > RELEASE_TIMING_MAX_BYTES or not line.endswith(b"\n"):
        return False
    match = re.fullmatch(
        rb"RELEASE_PHASE_TIMING schema=1 payload_b64=(?P<payload>[A-Za-z0-9+/]+={0,2})\n",
        line,
    )
    if match is None:
        return False
    try:
        raw = base64.b64decode(match.group("payload"), validate=True)
        payload = json.loads(raw.decode("ascii"), object_pairs_hook=_strict_object_pairs)
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return False
    mode, release_slug, source_sha = expected
    slug_match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})", release_slug)
    if slug_match is None:
        return False
    phases = payload.get("phases") if isinstance(payload, dict) else None
    allowed_phases = {
        "quiesce", "stage", "migration", "pointer_activation", "restart",
        "readiness", "nginx", "smoke", "commit", "recovery",
    }
    if (
        not isinstance(payload, dict)
        or set(payload) != {
            "schema", "run_id", "run_attempt", "source_sha", "release_slug",
            "operation_id", "outcome", "phase_status", "phases",
        }
        or payload.get("schema") != 1
        or payload.get("run_id") != slug_match.group(1)
        or payload.get("run_attempt") != slug_match.group(2)
        or payload.get("source_sha") != source_sha
        or payload.get("release_slug") != release_slug
        or payload.get("outcome") not in {"passed", "failed", "review"}
        or payload.get("phase_status") not in {"complete", "partial"}
        or not isinstance(payload.get("operation_id"), str)
        or re.fullmatch(r"[0-9a-f]{32}", payload["operation_id"]) is None
        or not isinstance(phases, dict)
        or not 0 < len(phases) <= len(allowed_phases)
        or not set(phases) <= allowed_phases
    ):
        return False
    try:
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
                return False
            start = datetime.fromisoformat(phase["start_at"].replace("Z", "+00:00"))
            if start.tzinfo is None:
                return False
            if phase["end_at"] is not None:
                end = datetime.fromisoformat(phase["end_at"].replace("Z", "+00:00"))
                if end.tzinfo is None or end < start:
                    return False
    except (AttributeError, TypeError, ValueError):
        return False
    return mode in {"deploy", "recovery-deploy", "baseline-reconcile"}


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate release timing JSON key")
        result[key] = value
    return result


def _wait_for_release_marker(
    process: subprocess.Popen[bytes],
    *,
    timeout_seconds: float,
    expected: tuple[str, str, str],
) -> int:
    """Drain a bounded supervisor marker while discarding all other bytes."""

    stdout = process.stdout
    if stdout is None:
        _terminate_process_group(process)
        return 2
    output = bytearray()
    oversized = False
    observed_bytes = 0
    eof = False
    try:
        descriptor = stdout.fileno()
        os.set_blocking(descriptor, False)
    except (OSError, ValueError):
        _terminate_process_group(process)
        return 2

    selector: selectors.BaseSelector | None = None
    try:
        selector = selectors.DefaultSelector()
        selector.register(descriptor, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout_seconds
        while True:
            child_status = process.poll()
            if child_status is not None and eof:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                return 124
            events = selector.select(min(remaining, 0.1))
            for key, _ in events:
                try:
                    chunk = os.read(key.fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    raise
                if not chunk:
                    try:
                        selector.unregister(key.fd)
                    except (KeyError, ValueError):
                        pass
                    eof = True
                    continue
                observed_bytes = min(
                    RELEASE_TRANSPORT_MAX_BYTES + 1,
                    observed_bytes + len(chunk),
                )
                if not oversized:
                    if len(output) + len(chunk) > RELEASE_TRANSPORT_MAX_BYTES:
                        output.clear()
                        oversized = True
                    else:
                        output.extend(chunk)
        child_status = process.returncode
        if child_status is None:
            return 2
        lines = bytes(output).splitlines(keepends=True)
        status_lines = [line for line in lines if line.startswith(b"RELEASE_DEPLOY ")]
        timing_lines = [line for line in lines if line.startswith(b"RELEASE_PHASE_TIMING ")]
        unknown_lines = [
            line for line in lines
            if not line.startswith((b"RELEASE_DEPLOY ", b"RELEASE_PHASE_TIMING "))
        ]
        status_valid = (
            not oversized
            and len(status_lines) == 1
            and not unknown_lines
            and _release_marker_is_valid(
                status_lines[0], child_status=child_status, expected=expected
            )
        )
        timing_valid = len(timing_lines) == 1 and _release_timing_marker_is_valid(
            timing_lines[0], expected=expected
        )
        if not status_valid:
            reason = (
                "oversized_marker"
                if oversized
                else "missing_marker"
                if observed_bytes == 0
                else "invalid_marker"
            )
            dispatcher_status = (
                child_status
                if child_status > 0
                else 256 + child_status
                if child_status < 0
                else 2
            )
            # Keep the failure boundary observable without exposing child
            # output.  513 means 513 bytes or more; the collector stops
            # retaining data once the public marker bound is exceeded.
            print(
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                f"reason={reason} child_exit={child_status} "
                f"observed_bytes={observed_bytes} "
                f"dispatcher_exit={dispatcher_status}"
            )
            return child_status if child_status != 0 else 2
        sys.stdout.write(status_lines[0].decode("ascii"))
        if expected[0] in {"deploy", "recovery-deploy", "baseline-reconcile"}:
            if timing_valid:
                sys.stdout.write(timing_lines[0].decode("ascii"))
            else:
                slug_match = re.fullmatch(
                    r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-[0-9a-f]{12}",
                    expected[1],
                )
                if slug_match is not None:
                    unavailable_reason = "invalid" if timing_lines else "missing"
                    sys.stdout.write(
                        "RELEASE_PHASE_TIMING schema=1 status=unavailable "
                        f"reason={unavailable_reason} run_id={slug_match.group(1)} "
                        f"run_attempt={slug_match.group(2)} source_sha={expected[2]} "
                        f"release_slug={expected[1]}\n"
                    )
        sys.stdout.flush()
        return child_status
    except (OSError, ValueError):
        _terminate_process_group(process)
        return 2
    finally:
        if selector is not None:
            selector.close()
        stdout.close()


def _emit_live_launch_status(
    *, status: str, stage: str, child_exit: int, source_sha: str, check: str = "none"
) -> None:
    """Write one closed live-launch result without forwarding child output."""

    if (
        status not in {"passed", "failed"}
        or stage not in LIVE_LAUNCH_FAILURE_STAGES | {"complete"}
        or check not in LIVE_LAUNCH_CHECK_IDS
        or not 0 <= child_exit <= 255
        or re.fullmatch(r"[0-9a-f]{40}", source_sha) is None
    ):
        return
    print(
        "LIVE_LAUNCH_STATUS schema=2 "
        f"status={status} stage={stage} check={check} child_exit={child_exit} "
        f"source_sha={source_sha}"
    )


def _parse_live_launch_status(
    output: bytes, *, child_status: int, expected_sha: str
) -> tuple[str, str, str, int] | None:
    """Accept only the exact status marker emitted by the trusted supervisor."""

    if len(output) > LIVE_LAUNCH_STATUS_MAX_BYTES:
        return None
    match = LIVE_LAUNCH_STATUS_RE.fullmatch(output)
    if match is None or match.group("source_sha").decode("ascii") != expected_sha:
        return None
    status = match.group("status").decode("ascii")
    stage = match.group("stage").decode("ascii")
    check = match.group("check").decode("ascii")
    child_exit = int(match.group("child_exit"))
    if child_status < 0:
        return None
    if status == "passed":
        if stage != "complete" or child_exit != 0 or child_status != 0:
            return None
    elif (
        stage
        not in (
            LIVE_LAUNCH_SUPERVISOR_FAILURE_STAGES
            | LIVE_LAUNCH_PRE_SUPERVISOR_FAILURE_STAGES
        )
        or child_exit == 0
        or child_status != child_exit
    ):
        return None
    return status, stage, check, child_exit


def _parse_live_browser_counts(
    line: bytes,
    *,
    expected_sha: str,
    expected_app_sha: str | None,
    expected_marker_sha256: str | None,
) -> dict[str, object] | None:
    if len(line) > LIVE_BROWSER_COUNTS_MAX_BYTES:
        return None
    match = LIVE_BROWSER_COUNTS_RE.fullmatch(line)
    if match is None:
        return None
    marker_sha256 = match.group("marker_sha256").decode("ascii")
    if (
        match.group("source_sha").decode("ascii") != expected_sha
        or expected_app_sha is None
        or match.group("app_sha").decode("ascii") != expected_app_sha
        or (
            expected_marker_sha256 is not None
            and marker_sha256 != expected_marker_sha256
        )
    ):
        return None
    counts: dict[str, object] = {
        "run_status": match.group("run_status").decode("ascii"),
        "source_sha": expected_sha,
        "app_sha": expected_app_sha,
        "marker_sha256": marker_sha256,
    }
    counts.update(
        {
            field: int(match.group(field))
            for field in LIVE_BROWSER_COUNT_FIELDS
        }
    )
    if (
        any(counts[field] > 32768 for field in LIVE_BROWSER_COUNT_FIELDS)
        or
        counts["logical_total"] > 4096
        or sum(
            counts[field]
            for field in (
                "logical_pass",
                "logical_fail",
                "logical_expected_fail",
                "logical_flaky",
                "logical_skip",
                "logical_interrupted",
            )
        )
        != counts["logical_total"]
        or sum(
            counts[field]
            for field in (
                "attempt_pass",
                "attempt_fail",
                "attempt_skip",
                "attempt_interrupted",
                "attempt_timedout",
            )
        )
        != counts["attempt_total"]
    ):
        return None
    return counts


def _parse_live_launch_protocol(
    output: bytes,
    *,
    child_status: int,
    expected_sha: str,
    expected_app_sha: str | None = None,
    expected_marker_sha256: str | None = None,
) -> tuple[tuple[str, str, str, int], dict[str, object] | None] | None:
    if len(output) > LIVE_LAUNCH_PROTOCOL_MAX_BYTES:
        return None
    lines = output.splitlines(keepends=True)
    if len(lines) == 1:
        status_line = lines[0]
        counts = None
    elif len(lines) == 2:
        if not lines[0].startswith(b"LIVE_BROWSER_COUNTS schema=1 "):
            return None
        counts = _parse_live_browser_counts(
            lines[0],
            expected_sha=expected_sha,
            expected_app_sha=expected_app_sha,
            expected_marker_sha256=expected_marker_sha256,
        )
        status_line = lines[1]
    else:
        return None
    status = _parse_live_launch_status(
        status_line,
        child_status=child_status,
        expected_sha=expected_sha,
    )
    if status is None:
        return None
    return status, counts


def _valid_browser_failure_summary(
    diagnostic: bytes,
    counts: dict[str, object] | None,
    *,
    expected_sha: str,
    expected_app_sha: str,
    expected_marker_sha256: str,
) -> bool:
    match = LIVE_QA_DIAGNOSTIC_RE.fullmatch(diagnostic)
    if match is None or match.group("schema") != b"2":
        return True
    token = match.group("failure_summary")
    if token is None:
        return False
    if token == b"none":
        if match.group("failure_reason") != b"identity_summary_unavailable":
            return False
        if match.group("kind") == b"failure_report_unavailable":
            return True
        return bool(
            match.group("kind") == b"failure_report_published"
            and counts is not None
            and (
                counts.get("run_status") != "passed"
                or any(
                    counts.get(field, 0) > 0
                    for field in (
                        "logical_fail", "logical_expected_fail", "logical_flaky",
                        "logical_interrupted", "attempt_fail", "attempt_interrupted",
                        "attempt_timedout",
                    )
                )
            )
        )
    if counts is None or len(token) > LIVE_LAUNCH_FAILURE_SUMMARY_MAX_TOKEN_CHARS:
        return False
    try:
        decoded = base64.urlsafe_b64decode(token + b"=" * ((4 - len(token) % 4) % 4))

        def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
            result: dict[str, object] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate summary key")
                result[key] = value
            return result

        payload = json.loads(decoded.decode("ascii"), object_pairs_hook=unique_object)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if (
        not isinstance(payload, dict)
        or set(payload) != {
            "schema", "gate", "source_sha", "app_sha", "marker_sha256",
            "run_status", "failure_reason", "failures",
        }
        or type(payload.get("schema")) is not int
        or payload.get("schema") != 1
        or not isinstance(payload.get("gate"), str)
        or re.fullmatch(r"public-live-qa\.[a-z0-9_]{8}", payload["gate"]) is None
        or payload.get("source_sha") != expected_sha
        or payload.get("app_sha") != expected_app_sha
        or payload.get("marker_sha256") != expected_marker_sha256
        or payload.get("run_status") != counts.get("run_status")
        or payload.get("failure_reason") not in {"private_store_unavailable", "private_store_available"}
        or payload.get("failure_reason") != match.group("failure_reason").decode("ascii")
        or (
            payload.get("failure_reason") == "private_store_unavailable"
            and match.group("kind") != b"failure_report_unavailable"
        )
        or (
            payload.get("failure_reason") == "private_store_available"
            and match.group("kind") != b"failure_report_published"
        )
        or not isinstance(payload.get("failures"), list)
        or not 1 <= len(payload["failures"]) <= 128
    ):
        return False
    seen: set[tuple[str, str, str, int]] = set()
    status_counts = {"failed": 0, "interrupted": 0, "timedOut": 0}
    for failure in payload["failures"]:
        if (
            not isinstance(failure, list)
            or len(failure) != 4
            or failure[0] not in LIVE_LAUNCH_FAILURE_SUMMARY_IDS
            or failure[1] not in {"live-desktop", "live-mobile", "live-webkit-mobile"}
            or failure[2] not in status_counts
            or type(failure[3]) is not int
            or not 1 <= failure[3] <= 32768
        ):
            return False
        key = (failure[0], failure[1], failure[2], failure[3])
        if key in seen:
            return False
        seen.add(key)
        status_counts[failure[2]] += 1
    return status_counts == {
        "failed": counts["attempt_fail"],
        "interrupted": counts["attempt_interrupted"],
        "timedOut": counts["attempt_timedout"],
    }


def _extract_live_qa_diagnostic(output: bytes) -> tuple[bytes, bytes | None] | None:
    """Remove one exact diagnostic marker while keeping the status protocol strict."""

    extracted = _extract_live_qa_protocol_markers(output)
    if extracted is None or extracted[2] is not None:
        return None
    return extracted[0], extracted[1]


def _extract_live_qa_protocol_markers(
    output: bytes,
) -> tuple[bytes, bytes | None, bytes | None] | None:
    """Remove the exact child diagnostic and optional cleanup status marker."""

    lines = output.splitlines(keepends=True)
    markers = [line for line in lines if line.startswith(b"LIVE_QA_CHILD_DIAGNOSTIC ")]
    cleanup_markers = [
        line for line in lines if line.startswith(b"LIVE_PUBLIC_FAILURE_CLEANUP ")
    ]
    if len(markers) > 1 or len(cleanup_markers) > 1:
        return None
    diagnostic = markers[0] if markers else None
    cleanup = cleanup_markers[0] if cleanup_markers else None
    if diagnostic is not None and LIVE_QA_DIAGNOSTIC_RE.fullmatch(diagnostic) is None:
        return None
    if cleanup is not None and LIVE_PUBLIC_FAILURE_CLEANUP_RE.fullmatch(cleanup) is None:
        return None
    remainder = b"".join(
        line for line in lines if line is not diagnostic and line is not cleanup
    )
    return remainder, diagnostic, cleanup


def _emit_live_browser_counts(counts: dict[str, object]) -> None:
    fields = [
        f"run_status={counts['run_status']}",
        *(f"{field}={counts[field]}" for field in LIVE_BROWSER_COUNT_FIELDS),
        f"source_sha={counts['source_sha']}",
        f"app_sha={counts['app_sha']}",
        f"marker_sha256={counts['marker_sha256']}",
    ]
    print("LIVE_BROWSER_COUNTS schema=1 " + " ".join(fields))


def _wait_for_live_launch_status(
    process: subprocess.Popen[bytes],
    *,
    timeout_seconds: float,
    expected_sha: str,
    expected_app_sha: str | None = None,
    expected_marker_sha256: str | None = None,
) -> int:
    """Drain output while retaining only one status and an optional count line."""

    stdout = process.stdout
    if stdout is None:
        _terminate_process_group(process)
        _emit_live_launch_status(
            status="failed", stage="dispatch", child_exit=2,
            source_sha=expected_sha, check="protocol",
        )
        return 2
    output = bytearray()
    oversized = False
    drained_bytes = 0
    eof = False
    try:
        descriptor = stdout.fileno()
        os.set_blocking(descriptor, False)
    except (OSError, ValueError):
        _terminate_process_group(process)
        _emit_live_launch_status(
            status="failed", stage="dispatch", child_exit=2,
            source_sha=expected_sha, check="dispatch",
        )
        stdout.close()
        return 2

    selector: selectors.BaseSelector | None = None
    try:
        selector = selectors.DefaultSelector()
        selector.register(descriptor, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout_seconds
        while True:
            child_status = process.poll()
            if child_status is not None and eof:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                _emit_live_launch_status(
                    status="failed",
                    stage="timeout",
                    child_exit=124,
                    source_sha=expected_sha,
                    check="timeout",
                )
                return 124
            events = selector.select(min(remaining, 0.1))
            for key, _ in events:
                try:
                    chunk = os.read(key.fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    raise
                if not chunk:
                    try:
                        selector.unregister(key.fd)
                    except (KeyError, ValueError):
                        pass
                    eof = True
                    continue
                drained_bytes += len(chunk)
                if drained_bytes > LIVE_LAUNCH_STREAM_MAX_BYTES:
                    oversized = True
                    _terminate_process_group(process)
                    _emit_live_launch_status(
                        status="failed",
                        stage="trusted_entry",
                        child_exit=2,
                        source_sha=expected_sha,
                        check="stream_limit",
                    )
                    return 2
                if not oversized:
                    if len(output) + len(chunk) > LIVE_LAUNCH_PROTOCOL_MAX_BYTES:
                        output.clear()
                        oversized = True
                    else:
                        output.extend(chunk)
        child_status = process.returncode
        if child_status is None:
            _emit_live_launch_status(
                status="failed", stage="dispatch", child_exit=2,
                source_sha=expected_sha, check="dispatch",
            )
            return 2
        extracted = None if oversized else _extract_live_qa_protocol_markers(bytes(output))
        parsed = None
        child_diagnostic = None
        public_cleanup = None
        if extracted is not None:
            protocol_output, child_diagnostic, public_cleanup = extracted
            parsed = _parse_live_launch_protocol(
                protocol_output,
                child_status=child_status,
                expected_sha=expected_sha,
                expected_app_sha=expected_app_sha,
                expected_marker_sha256=expected_marker_sha256,
            )
        if (
            parsed is not None
            and child_diagnostic is not None
            and not _valid_browser_failure_summary(
                child_diagnostic,
                parsed[1],
                expected_sha=expected_sha,
                expected_app_sha=expected_app_sha,
                expected_marker_sha256=expected_marker_sha256,
            )
        ):
            parsed = None
        if parsed is not None and child_diagnostic is not None:
            diagnostic_match = LIVE_QA_DIAGNOSTIC_RE.fullmatch(child_diagnostic)
            if diagnostic_match is not None and diagnostic_match.group("kind") == b"failure_report_unavailable":
                diagnostic_status, diagnostic_counts = parsed
                report_failure_counts = diagnostic_counts is not None and (
                    diagnostic_counts["run_status"] != "passed"
                    or any(
                        diagnostic_counts[field] > 0
                        for field in (
                            "logical_fail", "logical_expected_fail", "logical_flaky",
                            "logical_interrupted", "attempt_fail", "attempt_interrupted",
                            "attempt_timedout",
                        )
                    )
                )
                if not (
                    report_failure_counts
                    or (
                        diagnostic_counts is None
                        and len(protocol_output.splitlines(keepends=True)) == 1
                        and diagnostic_status[0] == "failed"
                    )
                ):
                    parsed = None
        if parsed is not None and public_cleanup is not None:
            cleanup_match = LIVE_PUBLIC_FAILURE_CLEANUP_RE.fullmatch(public_cleanup)
            parsed_status = parsed[0]
            if (
                cleanup_match is None
                or parsed_status[0] != "failed"
                or parsed_status[1] != "browser_qa"
            ):
                parsed = None
        if parsed is None:
            safe_exit = child_status if 0 < child_status <= 255 else 2
            _emit_live_launch_status(
                status="failed",
                stage="trusted_entry",
                child_exit=safe_exit,
                source_sha=expected_sha,
                check="protocol",
            )
            return safe_exit
        (status, stage, check, child_exit), counts = parsed
        if child_diagnostic is not None:
            sys.stdout.write(child_diagnostic.decode("ascii"))
            sys.stdout.flush()
        if counts is not None:
            _emit_live_browser_counts(counts)
        if public_cleanup is not None:
            sys.stdout.write(public_cleanup.decode("ascii"))
            sys.stdout.flush()
        _emit_live_launch_status(
            status=status,
            stage=stage,
            check=check,
            child_exit=child_exit,
            source_sha=expected_sha,
        )
        return child_status
    except (OSError, ValueError):
        _terminate_process_group(process)
        _emit_live_launch_status(
            status="failed", stage="dispatch", child_exit=2,
            source_sha=expected_sha, check="dispatch",
        )
        return 2
    finally:
        if selector is not None:
            selector.close()
        stdout.close()


def _run_trusted_live_launch(
    arguments: list[str], *, expected_app_sha: str, expected_marker_sha256: str
) -> int:
    if not _trusted_live_launch_helper():
        _emit_live_launch_status(
            status="failed", stage="dispatch", child_exit=2,
            source_sha=arguments[-1], check="trusted_entry",
        )
        return 2
    command = [SUDO, "-n", "--", str(TRUSTED_LIVE_LAUNCH), *arguments]
    # The trusted helper performs the synchronous handoff to its supervisor.
    # Its only output allowed across this boundary is the bounded, source-bound
    # live-launch status marker; all ordinary stdout/stderr stays discarded.
    return _run_bounded_child(
        command,
        timeout_seconds=LIVE_LAUNCH_OPERATION_TIMEOUT_SECONDS,
        expected_live_launch_sha=arguments[-1],
        expected_live_app_sha=expected_app_sha,
        expected_live_marker_sha256=expected_marker_sha256,
    )


def _trusted_helper(helper: Path) -> bool:
    """Check the installed helper inode before crossing the sudo boundary."""

    if helper.parent != ACTIVE_TOOLS_DIR:
        return False
    try:
        metadata = helper.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 1
        and not stat.S_IMODE(metadata.st_mode) & 0o022
        and stat.S_IMODE(metadata.st_mode) & 0o111
    )


def _active_app_retained_cleanup_helper(
    app_target_sha: str,
    *,
    expected_baseline: object | None,
) -> Path | None:
    """Return the fixed root-side active-app cleanup entrypoint.

    This dispatcher runs as the SSH account, so it must not call the
    root-only release-baseline reader. The fixed cleanup script is invoked
    through the existing sudo boundary; that root-owned script validates its
    active immutable release, source binding, file ownership and locks before
    any cleanup work.
    """

    if (
        not isinstance(app_target_sha, str)
        or SOURCE_SHA_RE.fullmatch(app_target_sha) is None
    ):
        return None

    if expected_baseline is not None and (
        not isinstance(expected_baseline, dict)
        or not _baseline_identity_matches(expected_baseline, expected_baseline)
        or expected_baseline.get("source_sha") != app_target_sha
    ):
        return None
    return RUNTIME_ROOT / "current" / "tools" / RETAINED_LOAD_CLEANUP_HELPER_NAME


def _trusted_python_helper(helper: Path) -> bool:
    """Validate an immutable Python helper run by the fixed system interpreter.

    Release tool sources are intentionally installed as root-owned 0644 data,
    not executable programs.  This predicate keeps the same parent, owner,
    link-count, and write-protection checks as `_trusted_helper`, while
    requiring a read bit instead of an execute bit because the caller uses
    `/usr/bin/python3.12 -I -B` explicitly.
    """

    if helper.parent != ACTIVE_TOOLS_DIR:
        return False
    try:
        metadata = helper.lstat()
    except OSError:
        return False
    mode = stat.S_IMODE(metadata.st_mode)
    return bool(
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 1
        and not mode & 0o022
        and mode & 0o400
    )


def _trusted_data(path: Path) -> bool:
    if path.parent != ACTIVE_TOOLS_DIR:
        return False
    try:
        metadata = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 1
        and stat.S_IMODE(metadata.st_mode) == 0o444
    )


def _stable_host_file(
    path: Path, *, mode: int, maximum: int = 512 * 1024,
    expected_uid: int = 0, expected_gid: int = 0,
) -> bytes | None:
    """Read one immutable generation member through a stable descriptor."""

    try:
        before = path.lstat()
        if (
            not stat.S_ISREG(before.st_mode)
            or stat.S_ISLNK(before.st_mode)
            or before.st_uid != expected_uid
            or before.st_gid != expected_gid
            or before.st_nlink != 1
            or stat.S_IMODE(before.st_mode) != mode
            or before.st_size > maximum
        ):
            return None
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        opened = os.fstat(descriptor)
        if (
            opened.st_dev != before.st_dev
            or opened.st_ino != before.st_ino
            or opened.st_size != before.st_size
            or opened.st_nlink != 1
            or stat.S_IMODE(opened.st_mode) != mode
        ):
            return None
        data = bytearray()
        while len(data) <= maximum:
            chunk = os.read(descriptor, min(1024 * 1024, maximum + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        final = os.fstat(descriptor)
        if (
            len(data) != final.st_size
            or final.st_dev != opened.st_dev
            or final.st_ino != opened.st_ino
            or final.st_uid != opened.st_uid
            or final.st_gid != opened.st_gid
            or final.st_nlink != opened.st_nlink
            or final.st_mode != opened.st_mode
            or final.st_mtime_ns != opened.st_mtime_ns
            or final.st_ctime_ns != opened.st_ctime_ns
        ):
            return None
        return bytes(data)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _verify_host_tools_contract(payload: dict[str, object]) -> bool:
    """Rebind the dispatcher to the exact handoff and immutable generation."""

    handoff = payload.get("host_tools")
    if handoff is None:
        # Preflight mode remains a read-only compatibility caller, but every
        # deploy-side privileged entrypoint must carry the closed handoff.
        return False
    if not isinstance(handoff, dict):
        return False
    generation_sha = handoff.get("host_tools_sha")
    manifest_sha = handoff.get("manifest_sha256")
    capabilities_sha = handoff.get("capabilities_sha256")
    if (
        not isinstance(generation_sha, str)
        or HOST_GENERATION_RE.fullmatch(generation_sha) is None
        or not isinstance(manifest_sha, str)
        or not isinstance(capabilities_sha, str)
        or HEX_DIGEST_RE.fullmatch(manifest_sha) is None
        or HEX_DIGEST_RE.fullmatch(capabilities_sha) is None
        or ACTIVE_TOOLS_DIR != HOST_TOOLS_ROOT / generation_sha
    ):
        return False
    try:
        if {entry.name for entry in ACTIVE_TOOLS_DIR.iterdir()} != HOST_TOOLS_INVENTORY:
            return False
    except OSError:
        return False
    members: dict[str, bytes] = {}
    for name in HOST_TOOL_FILES:
        data = _stable_host_file(ACTIVE_TOOLS_DIR / name, mode=0o555)
        if data is None:
            return False
        members[name] = data
    manifest_bytes = _stable_host_file(ACTIVE_TOOLS_DIR / "manifest.json", mode=0o444)
    capabilities_bytes = _stable_host_file(ACTIVE_TOOLS_DIR / "capabilities.txt", mode=0o444)
    if manifest_bytes is None or capabilities_bytes is None:
        return False
    if hashlib.sha256(manifest_bytes).hexdigest() != manifest_sha:
        return False
    if hashlib.sha256(capabilities_bytes).hexdigest() != capabilities_sha:
        return False
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    records = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != 1
        or manifest.get("source_sha") != generation_sha
        or manifest.get("generation") != generation_sha
        or not isinstance(records, list)
        or len(records) != len(HOST_TOOL_FILES) + 1
    ):
        return False
    seen: set[str] = set()
    expected = set(HOST_TOOL_FILES) | {"capabilities.txt"}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "mode"}:
            return False
        name = record.get("path")
        digest = record.get("sha256")
        mode = record.get("mode")
        if (
            not isinstance(name, str)
            or name not in expected
            or name in seen
            or not isinstance(digest, str)
            or HEX_DIGEST_RE.fullmatch(digest) is None
            or type(mode) is not int
            or mode not in {0o444, 0o555}
        ):
            return False
        seen.add(name)
        data = capabilities_bytes if name == "capabilities.txt" else members.get(name)
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            return False
    return seen == expected


def _trusted_host_helper(path: Path) -> bool:
    if not _trusted_helper(path):
        return False
    try:
        metadata = path.lstat()
    except OSError:
        return False
    return stat.S_IMODE(metadata.st_mode) == 0o555


def _trusted_export_executor(path: Path) -> bool:
    """Check the data-mode helper executed only by the fixed Python runtime."""

    if path.parent != ACTIVE_TOOLS_DIR or ACTIVE_TOOLS_DIR.parent != HOST_TOOLS_ROOT:
        return False
    try:
        metadata = path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 1
        and stat.S_IMODE(metadata.st_mode) == 0o555
        and metadata.st_size <= 512 * 1024
    )


def _trusted_generation() -> bool:
    dispatcher_path = Path(__file__)
    if (
        not ACTIVE_TOOLS_DIR.is_absolute()
        or ACTIVE_TOOLS_DIR.parent != HOST_TOOLS_ROOT
        or dispatcher_path.parent != ACTIVE_TOOLS_DIR
        or dispatcher_path.name != "platform_workflow_remote_dispatch.py"
    ):
        return False
    if HOST_GENERATION_RE.fullmatch(ACTIVE_TOOLS_DIR.name) is None:
        return False
    try:
        metadata = ACTIVE_TOOLS_DIR.lstat()
        dispatcher_metadata = dispatcher_path.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISDIR(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 2
        and stat.S_IMODE(metadata.st_mode) == 0o555
        and stat.S_ISREG(dispatcher_metadata.st_mode)
        and dispatcher_metadata.st_uid == 0
        and dispatcher_metadata.st_gid == 0
        and dispatcher_metadata.st_nlink == 1
        and stat.S_IMODE(dispatcher_metadata.st_mode) == 0o555
    )


def _host_capabilities() -> int:
    """Return one bounded token only from an exact immutable generation."""

    try:
        inventory = {entry.name for entry in ACTIVE_TOOLS_DIR.iterdir()}
    except OSError:
        return 2
    if (
        not _trusted_generation()
        or inventory != HOST_TOOLS_INVENTORY
        or not all(
            _trusted_host_helper(ACTIVE_TOOLS_DIR / name)
            for name in HOST_TOOL_FILES
        )
        or not _trusted_data(ACTIVE_TOOLS_DIR / "manifest.json")
        or not _trusted_data(ACTIVE_TOOLS_DIR / "capabilities.txt")
        or _retained_load_export_owner() is None
    ):
        return 2
    print(
        "HOST_TOOLS schema=1 "
        f"source_sha={ACTIVE_TOOLS_DIR.name} generation={ACTIVE_TOOLS_DIR.name} "
        "dispatcher=5 artifact_prepare=2 supervisor=4 input_guard=3 "
        "release_baseline=1 retained_load_export_cleanup=1 "
        "retained_load_source_binding=1 "
        "cpu_diagnostic_plan_control=1 "
        "candidate_acceptance_receipt=1 candidate_public_gate=1 trusted_release_control=1 "
        "python_isolated=1 python_bytecode_disabled=1"
    )
    return 0


def _host_baseline_generation_ready() -> bool:
    if (
        not _trusted_generation()
        or not _trusted_data(ACTIVE_TOOLS_DIR / "manifest.json")
        or not _trusted_data(ACTIVE_TOOLS_DIR / "capabilities.txt")
    ):
        return False
    manifest_bytes = _stable_host_file(ACTIVE_TOOLS_DIR / "manifest.json", mode=0o444)
    capability_bytes = _stable_host_file(ACTIVE_TOOLS_DIR / "capabilities.txt", mode=0o444)
    if manifest_bytes is None or capability_bytes is None:
        return False
    return _verify_host_tools_contract(
        {
            "host_tools": {
                "host_tools_sha": ACTIVE_TOOLS_DIR.name,
                "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
                "capabilities_sha256": hashlib.sha256(capability_bytes).hexdigest(),
            }
        }
    ) and {
        b"capability=release_baseline",
        b"capability=retained_load_export_cleanup",
        b"capability=retained_load_source_binding",
        b"capability=cpu_diagnostic_plan_control",
    } <= set(capability_bytes.splitlines())


def _source_binding_context(
    payload: dict[str, object],
) -> tuple[str, dict[str, object] | None, list[str]]:
    """Return the verified app target, tuple, and fixed helper argv suffix."""

    runner_sha = payload.get("target_sha")
    if not isinstance(runner_sha, str) or SOURCE_SHA_RE.fullmatch(runner_sha) is None:
        raise ValueError("runner source identity is invalid")
    binding = payload.get("source_binding")
    if binding is None:
        return runner_sha, None, []
    if (
        not isinstance(binding, dict)
        or binding.get("binding_mode") != "verified-noop"
        or binding.get("runner_sha") != runner_sha
        or not isinstance(binding.get("app_target_sha"), str)
        or SOURCE_SHA_RE.fullmatch(binding["app_target_sha"]) is None
        or binding["app_target_sha"] == runner_sha
    ):
        raise ValueError("verified no-op source identity is invalid")
    baseline = binding.get("baseline_identity")
    if (
        not _baseline_identity_matches(baseline, baseline)
        or baseline.get("source_sha") != binding["app_target_sha"]
    ):
        raise ValueError("verified no-op baseline tuple is invalid")
    raw = json.dumps(
        binding,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    if not raw or len(raw) > SOURCE_BINDING_ARGUMENT_MAX_BYTES:
        raise ValueError("verified no-op binding exceeds its fixed argument bound")
    encoded = base64.b64encode(raw).decode("ascii")
    return binding["app_target_sha"], baseline, ["--source-binding-base64", encoded]


def _source_binding_arguments(payload: dict[str, object]) -> list[str]:
    """Build the fixed helper suffix after revalidating the closed binding."""

    _target_sha, _baseline, arguments = _source_binding_context(payload)
    return arguments


def _trusted_live_launch_helper() -> bool:
    """Check the fixed installed launch entrypoint before crossing sudo."""

    try:
        root_metadata = TRUSTED_LIVE_ROOT.lstat()
        metadata = TRUSTED_LIVE_LAUNCH.lstat()
    except OSError:
        return False
    return bool(
        stat.S_ISDIR(root_metadata.st_mode)
        and root_metadata.st_uid == 0
        and root_metadata.st_gid == 0
        and not stat.S_IMODE(root_metadata.st_mode) & 0o022
        and stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 1
        and stat.S_IMODE(metadata.st_mode) == 0o755
    )


def _external_fixture(
    payload: dict[str, object], *, run_id: str, run_attempt: str, finalize: bool = False
) -> int:
    lifecycle = payload.get("fixture_kind") == TOURNAMENT_LIFECYCLE_KIND
    if finalize and not lifecycle:
        return 2
    try:
        if lifecycle:
            payload = validate_external_payload(payload)
            if (
                payload["run_attempt"] != run_attempt
                or ACTIVE_TOOLS_DIR != RUNTIME_ROOT / "current" / "tools"
                or not _trusted_helper(EXTERNAL_HELPER)
            ):
                return 2
        source_arguments = _source_binding_arguments(payload)
        canonical_payload = json.dumps(
            payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("ascii") + b"\n"
    except (TypeError, ValueError, UnicodeEncodeError):
        return 2
    if (
        RUN_ID_RE.fullmatch(run_id) is None
        or not re.fullmatch(r"[1-9][0-9]{0,8}", run_attempt)
        or payload.get("run_id") != run_id
    ):
        return 2
    input_handoff_sha256 = hashlib.sha256(canonical_payload).hexdigest()
    if finalize:
        # Only the active supervisor can authenticate the live attempt. Its
        # private stop signal is independent of the legacy export marker.
        return _run_sudo(
            EXTERNAL_HELPER,
            [
                "--finalize-tournament-lifecycle-v1", payload["target_sha"],
                run_id, run_attempt, input_handoff_sha256, *source_arguments,
            ],
            timeout_seconds=30,
        )
    fixture_kind = payload.get("fixture_kind", "external_load")
    if not isinstance(fixture_kind, str) or fixture_kind not in {
        TOURNAMENT_LIFECYCLE_KIND,
        "external_load",
        "cpu_diagnostic_only_v1",
        "ssr_capacity_diagnostic_v1",
        "ssr_html_capacity_diagnostic_v1",
        "ssr_html_capacity_composite_diagnostic_v1",
    }:
        return 2
    arguments = [
        payload["confirmation"],
        payload["target_sha"],
        payload["setup_concurrency"],
        payload["run_id"],
        payload["profile"],
        payload["tournament_count"],
        payload["users_per_tournament"],
        payload["timeout_diagnostics"],
        *source_arguments,
        "--run-attempt", run_attempt,
        "--input-handoff-sha256", input_handoff_sha256,
    ]
    if fixture_kind in {
        TOURNAMENT_LIFECYCLE_KIND,
        "cpu_diagnostic_only_v1",
        "ssr_capacity_diagnostic_v1",
        "ssr_html_capacity_diagnostic_v1",
        "ssr_html_capacity_composite_diagnostic_v1",
    }:
        arguments.extend(("--fixture-kind", fixture_kind))
    fixture_schedule = payload.get("fixture_schedule")
    if fixture_schedule is not None:
        if fixture_schedule != "read-mix-concurrency-ramp-v1":
            return 2
        arguments.extend(("--fixture-schedule", fixture_schedule))
    if (
        EXTERNAL_HELPER.parent != ACTIVE_TOOLS_DIR
        or not EXTERNAL_HELPER.is_file()
        or EXTERNAL_HELPER.is_symlink()
    ):
        return 2
    # The SSH caller must return immediately while the origin supervisor owns
    # the long-running fixture.  ``start_new_session`` severs the SSH session;
    # the helper publishes its fixed supervisor.exit barrier on completion.
    command = [SUDO, "-n", "--", str(EXTERNAL_HELPER), *arguments]
    try:
        control_input = _control_email_stdin(payload["control_email"])
        process = subprocess.Popen(  # nosec B603 - fixed helper and validated inputs.
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        if process.stdin is None:
            _terminate_process_group(process)
            return 2
        try:
            process.stdin.write(control_input)
            process.stdin.flush()
        except BrokenPipeError:
            _terminate_process_group(process)
            return 2
        except OSError:
            _terminate_process_group(process)
            return 2
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
    except (OSError, TypeError, ValueError, UnicodeEncodeError):
        return 2
    del process
    return 0


def _run_id_path(prefix: str, run_id: str, leaf: str) -> Path:
    # Keep this guard here as well as in the JSON parser because this function
    # owns a filesystem boundary and is directly unit-testable.  Construct the
    # path from constants only; no input is treated as an arbitrary fragment.
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return Path(f"{prefix}{run_id}") / leaf


def _pin_closure_matches_generation(
    pin: dict[str, object], manifest: dict[str, object], *,
    expected_files: tuple[str, ...] = HOST_TOOL_FILES,
) -> bool:
    """Match source-pin records to the installed generation by exact path.

    The repository pin records Git tree modes (0644/0755). The host-tools
    builder deliberately installs every executable member as immutable 0555,
    so source modes validate against that closed source-mode set while the
    generation manifest validates the installed 0555 mode. Record ordering is
    not a trust boundary; exact unique path sets and per-path digests are.
    """

    expected_paths = {f"platform/tools/{name}" for name in expected_files}
    expected_manifest_paths = set(expected_files) | {"capabilities.txt"}
    pin_records = pin.get("closure")
    manifest_records = manifest.get("files")
    if (
        not isinstance(pin_records, list)
        or len(pin_records) != len(expected_paths)
        or not isinstance(manifest_records, list)
        or len(manifest_records) != len(expected_manifest_paths)
    ):
        return False

    pin_by_path: dict[str, dict[str, object]] = {}
    for record in pin_records:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "mode"}:
            return False
        path = record.get("path")
        digest = record.get("sha256")
        mode = record.get("mode")
        if (
            not isinstance(path, str)
            or path not in expected_paths
            or path in pin_by_path
            or not isinstance(digest, str)
            or HEX_DIGEST_RE.fullmatch(digest) is None
            or type(mode) is not int
            or mode not in {0o644, 0o755}
        ):
            return False
        pin_by_path[path] = record
    if set(pin_by_path) != expected_paths:
        return False

    manifest_by_path: dict[str, dict[str, object]] = {}
    for record in manifest_records:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "mode"}:
            return False
        path = record.get("path")
        digest = record.get("sha256")
        mode = record.get("mode")
        if (
            not isinstance(path, str)
            or path not in expected_manifest_paths
            or path in manifest_by_path
            or not isinstance(digest, str)
            or HEX_DIGEST_RE.fullmatch(digest) is None
            or type(mode) is not int
        ):
            return False
        installed_mode = 0o444 if path == "capabilities.txt" else 0o555
        if mode != installed_mode:
            return False
        manifest_by_path[path] = record
    if set(manifest_by_path) != expected_manifest_paths:
        return False

    return all(
        pin_by_path[f"platform/tools/{name}"]["sha256"]
        == manifest_by_path[name]["sha256"]
        for name in expected_files
    )


def _read_pinned_release_file(
    path: Path, *, mode: int, maximum: int,
    expected_uid: int = 0, expected_gid: int = 0,
) -> bytes | None:
    """Read a bounded root-owned release file with its expected immutable mode."""

    try:
        before = path.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or before.st_uid != expected_uid
        or before.st_gid != expected_gid
        or before.st_nlink != 1
        or stat.S_IMODE(before.st_mode) != mode
        or before.st_size > maximum
    ):
        return None
    return _stable_host_file(
        path, mode=mode, maximum=maximum,
        expected_uid=expected_uid, expected_gid=expected_gid,
    )


def _same_stable_directory_metadata(
    before: os.stat_result, after: os.stat_result,
) -> bool:
    """Compare directory identity and mutable metadata without access time."""

    fields = (
        "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
        "st_size", "st_mtime_ns", "st_ctime_ns",
    )
    return all(getattr(before, field) == getattr(after, field) for field in fields)


def _verify_pinned_release_generation(
    release_slug: str, *, expected_uid: int = 0, expected_gid: int = 0,
) -> tuple[str, str] | None:
    """Verify one immutable release pin against its exact installed generation."""

    if RELEASE_SLUG_RE.fullmatch(release_slug) is None:
        return None
    release = RUNTIME_ROOT / "releases" / release_slug
    try:
        metadata = release.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != expected_uid
            or metadata.st_gid != expected_gid
            or stat.S_IMODE(metadata.st_mode) & 0o022
            or release.resolve(strict=True) != release
        ):
            return None
    except OSError:
        return None
    contracts = release / "contracts"
    try:
        contracts_meta = contracts.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISDIR(contracts_meta.st_mode)
        or stat.S_ISLNK(contracts_meta.st_mode)
        or contracts_meta.st_uid != expected_uid
        or contracts_meta.st_gid != expected_gid
        or stat.S_IMODE(contracts_meta.st_mode) & 0o022
    ):
        return None
    pin_bytes = _read_pinned_release_file(
        contracts / "host_tools_pin.json", mode=0o644, maximum=256 * 1024,
        expected_uid=expected_uid, expected_gid=expected_gid,
    )
    if pin_bytes is None:
        return None
    try:
        pin = json.loads(pin_bytes.decode("ascii"), object_pairs_hook=_strict_object_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if (
        not isinstance(pin, dict)
        or set(pin) != {"schema", "repository", "host_tools_sha", "closure"}
        or type(pin.get("schema")) is not int
        or pin.get("schema") != 1
        or pin.get("repository") != "StrayForest/old_sparky"
        or not isinstance(pin.get("host_tools_sha"), str)
        or HOST_GENERATION_RE.fullmatch(pin["host_tools_sha"]) is None
    ):
        return None
    generation_sha = pin["host_tools_sha"]
    generation = HOST_TOOLS_ROOT / generation_sha
    try:
        generation_meta = generation.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISDIR(generation_meta.st_mode)
        or stat.S_ISLNK(generation_meta.st_mode)
        or generation_meta.st_uid != expected_uid
        or generation_meta.st_gid != expected_gid
        or generation_meta.st_nlink != 2
        or stat.S_IMODE(generation_meta.st_mode) != 0o555
    ):
        return None
    manifest_bytes = _read_pinned_release_file(
        generation / "manifest.json", mode=0o444, maximum=128 * 1024,
        expected_uid=expected_uid, expected_gid=expected_gid,
    )
    capabilities_bytes = _read_pinned_release_file(
        generation / "capabilities.txt", mode=0o444, maximum=16 * 1024,
        expected_uid=expected_uid, expected_gid=expected_gid,
    )
    if manifest_bytes is None or capabilities_bytes is None:
        return None
    try:
        manifest = json.loads(manifest_bytes.decode("ascii"), object_pairs_hook=_strict_object_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    version = manifest.get("toolset_version") if isinstance(manifest, dict) else None
    supported_capabilities = {
        "production-host-tools-v3": {
            "artifact_prepare", "input_guard", "production_dispatcher", "production_supervisor",
            "production_deploy_control", "release_baseline", "retained_load_export_cleanup",
            "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",
        },
        "production-host-tools-v4": {
            "artifact_prepare", "input_guard", "production_dispatcher", "production_supervisor",
            "production_deploy_control", "release_baseline", "retained_load_export_cleanup",
            "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",
            "cpu_diagnostic_plan_control",
        },
        "production-host-tools-v5": {
            "artifact_prepare", "input_guard", "production_dispatcher", "production_supervisor",
            "production_deploy_control", "release_baseline", "retained_load_export_cleanup",
            "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",
            "cpu_diagnostic_plan_control", "candidate_acceptance_receipt", "candidate_public_gate",
            "trusted_release_control",
        },
    }
    expected_files = (
        HOST_TOOL_FILES[:14] if version == "production-host-tools-v3"
        else HOST_TOOL_FILES[:15] if version == "production-host-tools-v4"
        else HOST_TOOL_FILES
    )
    capability_order = {
        "production-host-tools-v3": (
            "artifact_prepare", "input_guard", "production_dispatcher", "production_supervisor",
            "production_deploy_control", "release_baseline", "retained_load_export_cleanup",
            "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",
        ),
        "production-host-tools-v4": (
            "artifact_prepare", "input_guard", "production_dispatcher", "production_supervisor",
            "production_deploy_control", "release_baseline", "retained_load_export_cleanup",
            "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",
            "cpu_diagnostic_plan_control",
        ),
        "production-host-tools-v5": (
            "artifact_prepare", "input_guard", "production_dispatcher", "production_supervisor",
            "production_deploy_control", "release_baseline", "retained_load_export_cleanup",
            "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",
            "cpu_diagnostic_plan_control", "candidate_acceptance_receipt", "candidate_public_gate",
            "trusted_release_control",
        ),
    }
    all_names = HOST_TOOL_FILES[:len(expected_files)]
    component_files: dict[str, list[str]] = {
        "prepare_artifact": list(all_names[:3]),
        "production_deploy_control": [*all_names[4:11], all_names[12], all_names[11], all_names[13]],
        "retained_load_artifact_cleanup": [all_names[3]],
    }
    if version in {"production-host-tools-v4", "production-host-tools-v5"}:
        component_files["cpu_diagnostic_control"] = [all_names[14]]
    if version == "production-host-tools-v5":
        component_files["candidate_release_control"] = list(all_names[15:])
    expected_inventory = frozenset((*expected_files, "manifest.json", "capabilities.txt"))
    try:
        if {entry.name for entry in generation.iterdir()} != expected_inventory:
            return None
    except OSError:
        return None
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != 1
        or manifest.get("source_sha") != generation_sha
        or manifest.get("generation") != generation_sha
        or version not in supported_capabilities
        or manifest.get("capabilities") != list(capability_order[version])
        or manifest.get("components") != component_files
        or manifest.get("limits") != {
            "max_bundle_bytes": 4 * 1024 * 1024,
            "max_file_bytes": 512 * 1024,
            "max_file_count": len(expected_files) if version == "production-host-tools-v5" else 32,
        }
        or not _pin_closure_matches_generation(pin, manifest, expected_files=expected_files)
    ):
        return None
    installed_by_path = {
        record["path"]: record["sha256"]
        for record in manifest["files"]
        if isinstance(record, dict) and isinstance(record.get("path"), str)
    }
    for member in expected_files:
        installed = _stable_host_file(
            generation / member, mode=0o555,
            expected_uid=expected_uid, expected_gid=expected_gid,
        )
        if (
            installed is None
            or hashlib.sha256(installed).hexdigest() != installed_by_path.get(member)
        ):
            return None
    if hashlib.sha256(capabilities_bytes).hexdigest() != installed_by_path.get("capabilities.txt"):
        return None
    expected_capabilities = [
        "schema=1", f"toolset_version={version}", f"source_sha={generation_sha}",
        *(f"capability={capability}" for capability in capability_order[version]),
        *(f"component={component}" for component in component_files),
        *(
            f"component_file={component}:{name}"
            for component, names in component_files.items()
            for name in names
        ),
    ]
    if capabilities_bytes != ("\n".join(expected_capabilities) + "\n").encode("ascii"):
        return None
    source_tools = release / "tools"
    try:
        source_tools_meta = source_tools.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISDIR(source_tools_meta.st_mode)
        or stat.S_ISLNK(source_tools_meta.st_mode)
        or source_tools_meta.st_uid != expected_uid
        or source_tools_meta.st_gid != expected_gid
        or stat.S_IMODE(source_tools_meta.st_mode) & 0o022
    ):
        return None
    records = pin.get("closure")
    if not isinstance(records, list):
        return None
    total_bytes = 0
    for record in records:
        if not isinstance(record, dict):
            return None
        path = record.get("path")
        mode = record.get("mode")
        digest = record.get("sha256")
        if (
            not isinstance(path, str)
            or not path.startswith("platform/tools/")
            or path.removeprefix("platform/tools/") not in expected_files
            or type(mode) is not int
            or mode not in {0o644, 0o755}
            or not isinstance(digest, str)
            or HEX_DIGEST_RE.fullmatch(digest) is None
        ):
            return None
        source = _read_pinned_release_file(
            source_tools / path.removeprefix("platform/tools/"), mode=mode, maximum=512 * 1024,
            expected_uid=expected_uid, expected_gid=expected_gid,
        )
        if source is None:
            return None
        total_bytes += len(source)
        if total_bytes > 4 * 1024 * 1024 or hashlib.sha256(source).hexdigest() != digest:
            return None
    try:
        if (
            not _same_stable_directory_metadata(metadata, release.lstat())
            or not _same_stable_directory_metadata(contracts_meta, contracts.lstat())
            or not _same_stable_directory_metadata(generation_meta, generation.lstat())
            or not _same_stable_directory_metadata(source_tools_meta, source_tools.lstat())
            or _read_pinned_release_file(
                contracts / "host_tools_pin.json", mode=0o644, maximum=256 * 1024,
                expected_uid=expected_uid, expected_gid=expected_gid,
            ) != pin_bytes
        ):
            return None
    except OSError:
        return None
    return generation_sha, version


def _current_pin_matches_host_generation(
    *, target_sha: str, expected_baseline_identity: object | None = None
) -> bool:
    """Bind cleanup authority to the active release's exact C6 pin."""

    if SOURCE_SHA_RE.fullmatch(target_sha) is None or not _host_baseline_generation_ready():
        return False
    try:
        baseline = _release_baseline()
        if (
            baseline.get("source_sha") != target_sha
            or (
                expected_baseline_identity is not None
                and not _baseline_identity_matches(expected_baseline_identity, baseline)
            )
        ):
            return False
        release_slug = baseline.get("release_slug")
        if not isinstance(release_slug, str) or RELEASE_SLUG_RE.fullmatch(release_slug) is None:
            return False
        release = RUNTIME_ROOT / "releases" / release_slug
        if release.resolve(strict=True) != release:
            return False
        release_metadata = release.lstat()
        contracts = release / "contracts"
        contracts_metadata = contracts.lstat()
        pin_path = contracts / "host_tools_pin.json"
        pin_before = pin_path.lstat()
        if (
            not stat.S_ISDIR(release_metadata.st_mode)
            or release_metadata.st_uid != 0
            or release_metadata.st_gid != 0
            or stat.S_IMODE(release_metadata.st_mode) & 0o022
            or not stat.S_ISDIR(contracts_metadata.st_mode)
            or contracts_metadata.st_uid != 0
            or contracts_metadata.st_gid != 0
            or stat.S_IMODE(contracts_metadata.st_mode) & 0o022
            or not stat.S_ISREG(pin_before.st_mode)
            or pin_before.st_uid != 0
            or pin_before.st_gid != 0
            or pin_before.st_nlink != 1
            or stat.S_IMODE(pin_before.st_mode) != 0o644
            or pin_before.st_size > 16 * 1024
        ):
            return False
        descriptor = os.open(pin_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            opened = os.fstat(descriptor)
            if (
                (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                != (pin_before.st_dev, pin_before.st_ino, pin_before.st_size, pin_before.st_mtime_ns, pin_before.st_ctime_ns)
            ):
                return False
            chunks: list[bytes] = []
            remaining = 16 * 1024 + 1
            while remaining:
                chunk = os.read(descriptor, min(4096, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(descriptor)
            if (
                len(raw) > 16 * 1024
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                or pin_path.lstat().st_ino != opened.st_ino
            ):
                return False
        finally:
            os.close(descriptor)
        pin = _strict_baseline_json(raw)
        if (
            not isinstance(pin, dict)
            or set(pin) != {"schema", "repository", "host_tools_sha", "closure"}
            or type(pin.get("schema")) is not int
            or pin.get("schema") != 1
            or pin.get("repository") != "StrayForest/old_sparky"
            or pin.get("host_tools_sha") != ACTIVE_TOOLS_DIR.name
            or not isinstance(pin.get("closure"), list)
        ):
            return False
        manifest_raw = _stable_host_file(ACTIVE_TOOLS_DIR / "manifest.json", mode=0o444)
        if manifest_raw is None:
            return False
        manifest = _strict_baseline_json(manifest_raw)
        if not isinstance(manifest, dict) or manifest.get("source_sha") != ACTIVE_TOOLS_DIR.name:
            return False
        return _pin_closure_matches_generation(pin, manifest)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _run_retained_export_executor(operation: str, payload: dict[str, object]) -> int:
    if (
        operation not in {"touch-complete", "remove"}
        or os.geteuid() != 0
        or not _trusted_generation()
        or not _trusted_export_executor(RETAINED_LOAD_EXPORT_EXECUTOR)
    ):
        if operation == "remove":
            print("ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_preflight")
        return 1
    owner = _retained_load_export_owner()
    if owner is None:
        if operation == "remove":
            print("ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_preflight")
        return 1
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
    if len(raw) > 256:
        if operation == "remove":
            print("ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_preflight")
        return 1
    command = [
        SETPRIV,
        f"--reuid={owner['uid']}",
        f"--regid={owner['gid']}",
        "--clear-groups",
        "--no-new-privs",
        "--bounding-set=-all",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--",
        SYSTEM_PYTHON,
        "-I",
        "-B",
        str(RETAINED_LOAD_EXPORT_EXECUTOR),
        operation,
    ]
    try:
        process = subprocess.Popen(  # nosec B603 - fixed command and closed JSON schemas.
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE if operation == "remove" else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=EXPORT_EXECUTOR_ENV,
            umask=0o077,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        if operation == "remove":
            print("ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_spawn_failed")
        return 1
    if operation == "remove":
        return _wait_for_export_remove(process, raw)
    try:
        process.communicate(input=raw, timeout=CLEANUP_OPERATION_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        if "process" in locals() and process.poll() is None:
            _terminate_process_group(process)
        return 1
    return 0 if process.returncode == 0 else 1


def _wait_for_export_remove(process: subprocess.Popen[bytes], payload: bytes) -> int:
    """Forward one bounded, fixed export-removal result marker."""

    def fail(error_class: str) -> int:
        print(f"ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class={error_class}")
        return 1

    if process.stdin is None or process.stdout is None:
        _terminate_process_group(process)
        return fail("dispatcher_protocol")
    output = bytearray()
    selector: selectors.BaseSelector | None = None
    try:
        process.stdin.write(payload)
        process.stdin.flush()
        process.stdin.close()
        selector = selectors.DefaultSelector()
        descriptor = process.stdout.fileno()
        os.set_blocking(descriptor, False)
        selector.register(descriptor, selectors.EVENT_READ)
        deadline = time.monotonic() + CLEANUP_OPERATION_TIMEOUT_SECONDS
        eof = False
        while process.poll() is None or not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                return fail("dispatcher_timeout")
            for key, _mask in selector.select(min(remaining, 0.1)):
                try:
                    block = os.read(key.fd, EXPORT_REMOVE_STDOUT_CAP + 1 - len(output))
                except BlockingIOError:
                    continue
                if not block:
                    selector.unregister(key.fd)
                    eof = True
                    continue
                output.extend(block)
                if len(output) > EXPORT_REMOVE_STDOUT_CAP:
                    _terminate_process_group(process)
                    return fail("dispatcher_output_limit")
        process.wait(timeout=0)
    except (OSError, subprocess.SubprocessError):
        if process.poll() is None:
            _terminate_process_group(process)
        return fail("dispatcher_transport")
    finally:
        if selector is not None:
            selector.close()
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    raw_output = bytes(output)
    if process.returncode == 0:
        match = re.fullmatch(
            rb"ARTIFACT_EXPORT_REMOVE schema=1 status=passed removed_roots=[0-2]\n",
            raw_output,
        )
        if match is not None:
            print(raw_output[:-1].decode("ascii"))
            return 0
        return fail("dispatcher_protocol")
    if process.returncode == 1:
        match = re.fullmatch(
            rb"ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=([a-z_]+)\n",
            raw_output,
        )
        if match is not None and match.group(1).decode("ascii") in EXPORT_REMOVE_ERROR_CLASSES:
            print(raw_output[:-1].decode("ascii"))
            return 1
    return fail("dispatcher_protocol")


def _touch_complete(payload: dict[str, object]) -> int:
    try:
        app_target_sha, expected_baseline, _source_arguments = _source_binding_context(payload)
    except (TypeError, ValueError, UnicodeEncodeError):
        return 1
    if not _current_pin_matches_host_generation(
        target_sha=app_target_sha,
        expected_baseline_identity=expected_baseline,
    ):
        return 1
    return _run_retained_export_executor(
        "touch-complete", {"schema": 1, "load_run_id": payload["run_id"]}
    )


def _remove_exports(
    *,
    load_run_id: str,
    cleanup_run_id: str,
    target_sha: str,
    expected_baseline_identity: object | None = None,
) -> int:
    if (
        RUN_ID_RE.fullmatch(load_run_id) is None
        or RUN_ID_RE.fullmatch(cleanup_run_id) is None
        or not _current_pin_matches_host_generation(
            target_sha=target_sha,
            expected_baseline_identity=expected_baseline_identity,
        )
    ):
        print("ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_preflight")
        return 1
    return _run_retained_export_executor(
        "remove",
        {
            "schema": 1,
            "load_run_id": load_run_id,
            "cleanup_run_id": cleanup_run_id,
        },
    )


def _retained_load_export_owner() -> dict[str, int] | None:
    """Resolve the one provisioned export identity through the pinned helper."""

    if os.geteuid() != 0 or not _trusted_export_executor(RETAINED_LOAD_EXPORT_EXECUTOR):
        return None
    try:
        completed = subprocess.run(
            [SYSTEM_PYTHON, "-I", "-B", str(RETAINED_LOAD_EXPORT_EXECUTOR), "owner"],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=EXPORT_EXECUTOR_ENV,
            timeout=10,
            umask=0o077,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or len(completed.stdout) > 128:
        return None
    try:
        payload = _strict_baseline_json(completed.stdout)
    except OSError:
        return None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"uid", "gid"}
        or type(payload["uid"]) is not int
        or type(payload["gid"]) is not int
        or not 0 < payload["uid"] < 2**31
        or not 0 < payload["gid"] < 2**31
    ):
        return None
    return {"uid": payload["uid"], "gid": payload["gid"]}


def _prepare_deployment(payload: dict[str, str]) -> int:
    if payload["mode"] != "deploy" or not _trusted_generation():
        return 2
    if not _verify_host_tools_contract(payload):
        return 2
    if not _trusted_host_helper(ARTIFACT_DIR_HELPER):
        return 2
    # The host helper performs the privileged directory-relative open/mkdir
    # and inode recheck.  Do not replace it with ``sudo install -d``: a
    # pathname-only privileged mkdir leaves a symlink race at the final leaf.
    command = [
        SUDO,
        "-n",
        "--",
        sys.executable,
        "-I",
        "-B",
        str(ARTIFACT_DIR_HELPER),
        payload["artifact_remote_dir"],
    ]
    return _run_bounded_child(
        command,
        timeout_seconds=ARTIFACT_PREP_OPERATION_TIMEOUT_SECONDS,
    )


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    external_fixture_identity: tuple[str, str] | None = None
    if len(arguments) == 2 and arguments[0] == "host-verify-release-pin":
        verified = _verify_pinned_release_generation(arguments[1])
        if verified is None:
            return _fail()
        generation_sha, toolset_version = verified
        print(
            "HOST_RELEASE_PIN status=verified "
            f"release_slug={arguments[1]} host_tools_sha={generation_sha} "
            f"toolset_version={toolset_version}"
        )
        return 0
    reconciliation_identity: tuple[str, str] | None = None
    if len(arguments) == 4 and arguments[0] == "host-contract":
        generation_sha, manifest_sha, capabilities_sha = arguments[1:]
        if (
            HOST_GENERATION_RE.fullmatch(generation_sha) is None
            or HEX_DIGEST_RE.fullmatch(manifest_sha) is None
            or HEX_DIGEST_RE.fullmatch(capabilities_sha) is None
            or not _trusted_generation()
            or not _verify_host_tools_contract(
                {
                    "host_tools": {
                        "host_tools_sha": generation_sha,
                        "manifest_sha256": manifest_sha,
                        "capabilities_sha256": capabilities_sha,
                    }
                }
            )
        ):
            return _fail()
        print(
            "HOST_TOOLS_CONTRACT "
            f"source_sha={generation_sha} generation={generation_sha} "
            f"manifest_sha256={manifest_sha} capabilities_sha256={capabilities_sha}"
        )
        return 0
    if arguments == ["host-capabilities"]:
        return _host_capabilities()
    if arguments == ["host-active-predecessor-proof"]:
        return _committed_predecessor_proof()
    if arguments == ["host-release-baseline"] or (
        arguments and arguments[0] == "host-release-baseline-match"
    ):
        if not _host_baseline_generation_ready():
            return _fail()
        try:
            actual = _release_baseline()
            if arguments == ["host-release-baseline"]:
                print(json.dumps(actual, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
                return 0
            if len(arguments) != 2 or not isinstance(arguments[1], str) or len(arguments[1]) > 4096:
                return _fail()
            expected_raw = base64.b64decode(arguments[1], validate=True)
            expected = _strict_baseline_json(expected_raw)
        except (OSError, RuntimeError, ValueError, TypeError):
            return _fail()
        if not _baseline_identity_matches(expected, actual):
            return _fail()
        print("HOST_RELEASE_BASELINE status=match")
        return 0
    if (
        len(arguments) == 5
        and arguments[0] == "host-verify-opened-release"
        and arguments[1] == "--run-id"
        and RUN_ID_RE.fullmatch(arguments[2]) is not None
        and arguments[3] == "--run-attempt"
        and RUN_ID_RE.fullmatch(arguments[4]) is not None
    ):
        mode = "deployment"
        reconciliation_identity = (arguments[2], arguments[4])
    elif arguments == ["cpu-diagnostic-plan"]:
        mode = "cpu-diagnostic"
    elif arguments == ["cpu-diagnostic-memory-watch"]:
        mode = "cpu-memory-watch"
    elif (
        len(arguments) == 5
        and arguments[0] in {"external-fixture", "external-finalize"}
        and arguments[1] == "--run-id"
        and RUN_ID_RE.fullmatch(arguments[2]) is not None
        and arguments[3] == "--run-attempt"
        and re.fullmatch(r"[1-9][0-9]{0,8}", arguments[4]) is not None
    ):
        mode = "external"
        external_fixture_identity = (arguments[2], arguments[4])
    elif arguments == ["external-finalize"]:
        mode = "external"
    elif (
        len(arguments) == 5
        and arguments[:2] == ["external-cleanup", "--run-attempt"]
        and RUN_ID_RE.fullmatch(arguments[2]) is not None
        and arguments[3] == "--profile-id"
        and EXTERNAL_PROFILE_ID_RE.fullmatch(arguments[4]) is not None
    ):
        # Cleanup gets its own reduced identity document.  It must remain
        # usable when the measurement handoff (which also carries load
        # parameters and temporary session material) is unavailable or has
        # failed revalidation after fixture setup.
        mode = "cleanup"
    elif (
        len(arguments) == 5
        and arguments[:2] == ["retained-cleanup", "--run-attempt"]
        and RUN_ID_RE.fullmatch(arguments[2]) is not None
        and arguments[3] == "--load-run-id"
        and RUN_ID_RE.fullmatch(arguments[4]) is not None
    ):
        mode = "cleanup"
    elif arguments == ["external-cleanup-exports"]:
        mode = "cleanup"
    elif arguments == ["retained-cleanup"]:
        mode = "cleanup"
    elif arguments == ["retained-cleanup-exports"]:
        mode = "cleanup"
    elif arguments == ["live-launch"]:
        mode = "live"
    elif arguments == ["live-user-qa"]:
        mode = "live"
    elif arguments in (["production-deploy"], ["production-prepare-artifact"]):
        mode = "deployment"
    elif arguments == ["runtime-profile-switch"]:
        mode = "runtime-profile-switch"
    else:
        return _fail()

    try:
        if mode in {"deployment", "runtime-profile-switch"} and not _trusted_generation():
            return _fail()
        try:
            payload = load_stdin_payload(mode=mode)
        except (
            WorkflowInputError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            subprocess.SubprocessError,
        ):
            if arguments == ["live-user-qa"]:
                _emit_live_qa_diagnostic(
                    kind="dispatch_failure",
                    stage="validation",
                    check="input_shape",
                    child_exit=2,
                )
                return 2
            raise
        if arguments == ["cpu-diagnostic-plan"]:
            return _run_cpu_diagnostic_plan(payload)
        if arguments == ["cpu-diagnostic-memory-watch"]:
            return _run_cpu_diagnostic_memory_watch(payload)
        if external_fixture_identity is not None:
            return _external_fixture(
                payload,
                run_id=external_fixture_identity[0],
                run_attempt=external_fixture_identity[1],
                finalize=arguments[0] == "external-finalize",
            )
        if arguments == ["external-finalize"]:
            # The legacy stop marker identifies only a run, not its attempt.
            if payload.get("fixture_kind") == TOURNAMENT_LIFECYCLE_KIND:
                return 2
            return _touch_complete(payload)
        if len(arguments) == 5 and arguments[:2] == ["external-cleanup", "--run-attempt"]:
            app_target_sha, _expected_baseline, source_arguments = _source_binding_context(payload)
            if payload["load_run_id"] != payload["cleanup_run_id"]:
                return _fail()
            return _run_retained_cleanup_sudo(
                None,
                [
                    DELETE_CONFIRMATION,
                    payload["target_sha"],
                    payload["load_run_id"],
                    payload["cleanup_run_id"],
                    *source_arguments,
                ],
                control_email=payload["control_email"],
                expected_app_sha=app_target_sha,
                expected_baseline=_expected_baseline,
                diagnostic_binding={
                    "source_sha": payload["target_sha"],
                    "app_sha": app_target_sha,
                    "run_id": payload["cleanup_run_id"],
                    "load_run_id": payload["load_run_id"],
                    "run_attempt": arguments[2],
                    "profile": arguments[4],
                },
            )
        if len(arguments) == 5 and arguments[:2] == ["retained-cleanup", "--run-attempt"]:
            app_target_sha, _expected_baseline, source_arguments = _source_binding_context(payload)
            if payload["load_run_id"] != arguments[4]:
                return _fail()
            cleanup_arguments = [
                DELETE_CONFIRMATION,
                payload["target_sha"],
                payload["load_run_id"],
                payload["cleanup_run_id"],
                *source_arguments,
            ]
            never_started_proof = payload.get("never_started_proof")
            if never_started_proof is not None:
                proof_bytes = json.dumps(
                    never_started_proof,
                    ensure_ascii=True,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("ascii")
                cleanup_arguments.extend(
                    [
                        "--never-started-proof-base64",
                        base64.b64encode(proof_bytes).decode("ascii"),
                    ]
                )
            return _run_retained_cleanup_sudo(
                None,
                cleanup_arguments,
                control_email=payload["control_email"],
                expected_app_sha=app_target_sha,
                expected_baseline=_expected_baseline,
                diagnostic_binding={
                    "source_sha": payload["target_sha"],
                    "app_sha": app_target_sha,
                    "run_id": payload["cleanup_run_id"],
                    "load_run_id": payload["load_run_id"],
                    "run_attempt": arguments[2],
                    "profile": "retained-load-cleanup",
                },
            )
        if arguments == ["external-cleanup-exports"]:
            app_target_sha, expected_baseline, _source_arguments = _source_binding_context(payload)
            return _remove_exports(
                load_run_id=payload["load_run_id"],
                cleanup_run_id=payload["cleanup_run_id"],
                target_sha=app_target_sha,
                expected_baseline_identity=expected_baseline,
            )
        if arguments and arguments[0] == "host-verify-opened-release":
            if (
                reconciliation_identity is None
                or not _host_baseline_generation_ready()
                or not _verify_host_tools_contract(payload)
                or payload.get("mode") != "deploy"
            ):
                return _fail()
            run_id, run_attempt = reconciliation_identity
            candidate_gate = payload.get("candidate_gate")
            baseline_gate = payload.get("baseline_candidate_gate")
            baseline = payload.get("baseline_identity")
            if (
                not isinstance(candidate_gate, dict) or not isinstance(baseline_gate, dict)
                or not isinstance(baseline, dict)
                or candidate_gate.get("workflow_run_id") != run_id
                or candidate_gate.get("workflow_run_attempt") != run_attempt
                or payload.get("release_slug") != f"gha-{run_id}-{run_attempt}-{str(payload.get('target_sha'))[:12]}"
            ):
                return _fail()
            candidate_origin = candidate_gate.get("archive_origin")
            baseline_origin = baseline_gate.get("archive_origin")
            if not isinstance(candidate_origin, dict) or not isinstance(baseline_origin, dict):
                return _fail()
            helper_arguments = [
                SUDO, "-n", "--", SYSTEM_PYTHON, "-I", "-B",
                str(CANDIDATE_ACCEPTANCE_RECEIPT_HELPER), "verify-active-release",
            ]
            expected_values = {
                "app-dir": str(RUNTIME_ROOT),
                "expected-source-sha": payload["target_sha"],
                "expected-release-slug": payload["release_slug"],
                "expected-release-json-sha256": candidate_origin.get("release_json_sha256"),
                "expected-archive-sha256": candidate_origin.get("artifact_sha256"),
                "expected-candidate-receipt-sha256": candidate_gate.get("receipt_sha256"),
                "expected-baseline-source-sha": baseline.get("source_sha"),
                "expected-baseline-release-slug": baseline.get("release_slug"),
                "expected-baseline-release-json-sha256": baseline.get("release_json_sha256"),
                "expected-baseline-archive-sha256": baseline_origin.get("artifact_sha256"),
                "expected-baseline-receipt-sha256": baseline_gate.get("receipt_sha256"),
                "expected-baseline-compatibility-receipt-sha256": payload.get("baseline_compatibility_receipt_sha256"),
                "expected-run-id": run_id,
                "expected-run-attempt": run_attempt,
                "expected-classifier-run-id": payload["classifier_run_id"],
                "expected-classifier-run-attempt": payload["classifier_run_attempt"],
            }
            for name, value in expected_values.items():
                if not isinstance(value, str) or not value:
                    return _fail()
                helper_arguments.extend([f"--{name}", value])
            try:
                result = subprocess.run(
                    helper_arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, timeout=90, check=False,
                    env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C"},
                )
                if result.returncode != 0 or len(result.stdout) > 16_384:
                    return _fail()
                verified = json.loads(
                    result.stdout.decode("ascii", errors="strict").rstrip("\n"),
                    object_pairs_hook=_reject_duplicate_json_keys,
                )
            except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError):
                return _fail()
            if not isinstance(verified, dict):
                return _fail()
            expected_result = {
                "schema": 1,
                "status": "opened_release_verified",
                "source_sha": payload["target_sha"],
                "release_slug": payload["release_slug"],
                "release_json_sha256": candidate_origin.get("release_json_sha256"),
                "archive_sha256": candidate_origin.get("artifact_sha256"),
                "candidate_receipt_sha256": candidate_gate.get("receipt_sha256"),
                "candidate_unit_config_sha256": verified.get("candidate_unit_config_sha256"),
                "baseline_source_sha": baseline.get("source_sha"),
                "baseline_release_slug": baseline.get("release_slug"),
                "baseline_release_json_sha256": baseline.get("release_json_sha256"),
                "baseline_receipt_sha256": baseline_gate.get("receipt_sha256"),
                "baseline_compatibility_receipt_sha256": payload.get("baseline_compatibility_receipt_sha256"),
                "workflow_run_id": run_id,
                "workflow_run_attempt": run_attempt,
                "classifier_run_id": payload["classifier_run_id"],
                "classifier_run_attempt": payload["classifier_run_attempt"],
                "transaction_pending": False,
                "systemd_runtime_policy_validated": True,
                "http_health_validated": True,
                "write_performed": False,
            }
            verified_keys = set(expected_result) | {
                "operation_id", "opened_receipt_sha256", "host_proof_sha256",
            }
            if (
                not isinstance(verified, dict) or set(verified) != verified_keys
                or any(verified.get(key) != value for key, value in expected_result.items())
            ):
                return _fail()
            operation_id = verified.get("operation_id")
            opened_digest = verified.get("opened_receipt_sha256")
            if not isinstance(operation_id, str) or re.fullmatch(r"[0-9a-f]{32}", operation_id) is None:
                return _fail()
            if not isinstance(opened_digest, str) or HEX_DIGEST_RE.fullmatch(opened_digest) is None:
                return _fail()
            if not isinstance(verified.get("host_proof_sha256"), str) or HEX_DIGEST_RE.fullmatch(
                verified["host_proof_sha256"]
            ) is None:
                return _fail()
            if not isinstance(verified.get("candidate_unit_config_sha256"), str) or HEX_DIGEST_RE.fullmatch(
                verified["candidate_unit_config_sha256"]
            ) is None:
                return _fail()
            print(
                "HOST_RELEASE_RECONCILIATION schema=1 status=passed "
                f"release_slug={payload['release_slug']} source_sha={payload['target_sha']} "
                f"run_id={run_id} run_attempt={run_attempt} operation_id={operation_id} "
                f"candidate_receipt_sha256={candidate_gate['receipt_sha256']} "
                f"candidate_unit_config_sha256={verified['candidate_unit_config_sha256']} "
                f"opened_receipt_sha256={opened_digest} "
                f"host_proof_sha256={verified['host_proof_sha256']}"
            )
            return 0
        if arguments == ["production-prepare-artifact"]:
            if payload["mode"] != "deploy":
                return _fail()
            return _prepare_deployment(payload)
        if arguments == ["retained-cleanup"]:
            app_target_sha, expected_baseline, source_arguments = _source_binding_context(payload)
            return _run_retained_cleanup_sudo(
                None,
                [
                    DELETE_CONFIRMATION,
                    payload["target_sha"],
                    payload["load_run_id"],
                    payload["cleanup_run_id"],
                    *source_arguments,
                ],
                control_email=payload["control_email"],
                expected_app_sha=app_target_sha,
                expected_baseline=expected_baseline,
            )
        if arguments == ["retained-cleanup-exports"]:
            app_target_sha, expected_baseline, _source_arguments = _source_binding_context(payload)
            return _remove_exports(
                load_run_id=payload["load_run_id"],
                cleanup_run_id=payload["cleanup_run_id"],
                target_sha=app_target_sha,
                expected_baseline_identity=expected_baseline,
            )
        if arguments == ["production-deploy"]:
            if payload["mode"] == "deploy" and not _verify_host_tools_contract(payload):
                return _fail()
            baseline_argument: list[str] = []
            if "baseline_identity" in payload:
                if payload["mode"] != "deploy" or "host_tools" not in payload:
                    return _fail()
                baseline_json = json.dumps(
                    payload["baseline_identity"],
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("ascii")
                baseline_argument = [base64.b64encode(baseline_json).decode("ascii")]
            candidate_gate_arguments: list[str] = []
            if payload["mode"] == "deploy":
                baseline_identity = payload.get("baseline_identity")
                if not isinstance(baseline_identity, dict):
                    return _fail()
                candidate_receipt = _store_candidate_gate_receipt(
                    payload,
                    slot="candidate_gate",
                    expected_source_sha=str(payload["target_sha"]),
                    expected_release_slug=str(payload["release_slug"]),
                )
                baseline_receipt = _store_candidate_gate_receipt(
                    payload,
                    slot="baseline_candidate_gate",
                    expected_source_sha=str(baseline_identity["source_sha"]),
                    expected_release_slug=str(baseline_identity["release_slug"]),
                )
                compatibility_receipt = _store_baseline_compatibility_receipt(payload)
                if candidate_receipt is None or baseline_receipt is None or compatibility_receipt is None:
                    return _fail()
                candidate_gate_arguments = [
                    candidate_receipt["path"],
                    candidate_receipt["sha256"],
                    candidate_receipt["artifact_sha256"],
                    baseline_receipt["path"],
                    baseline_receipt["sha256"],
                    baseline_receipt["artifact_sha256"],
                    baseline_receipt["source_sha"],
                    baseline_receipt["release_slug"],
                    compatibility_receipt["path"],
                    compatibility_receipt["sha256"],
                ]
            return _run_sudo(
                DEPLOY_HELPER,
                [
                    payload["target_sha"],
                    payload["release_slug"],
                    payload["mode"],
                    payload["artifact_remote_dir"],
                    payload["runtime_profile"],
                    *(
                        [
                            payload["host_tools"]["host_tools_sha"],
                            payload["host_tools"]["manifest_sha256"],
                            payload["host_tools"]["capabilities_sha256"],
                        ]
                        if "host_tools" in payload
                        else []
                    ),
                    *baseline_argument,
                    *candidate_gate_arguments,
                ],
                timeout_seconds=DEPLOY_OPERATION_TIMEOUT_SECONDS,
                expected_release_marker=(
                    payload["mode"],
                    payload["release_slug"],
                    payload["target_sha"],
                ),
            )
        if arguments == ["runtime-profile-switch"]:
            if (
                not _host_baseline_generation_ready()
                or payload["host_tools_sha"] != ACTIVE_TOOLS_DIR.name
            ):
                return _fail()
            run_id = payload["run_id"]
            run_attempt = payload["run_attempt"]
            release_slug = f"gha-{run_id}-{run_attempt}-{payload['target_sha'][:12]}"
            artifact_dir = f"/tmp/old-sparky-platform-artifact-{run_id}-{run_attempt}"
            return _run_sudo(
                DEPLOY_HELPER,
                [
                    payload["target_sha"],
                    release_slug,
                    "profile-switch",
                    artifact_dir,
                    payload["target_profile"],
                    payload["expected_profile"],
                    payload["host_tools_sha"],
                ],
                timeout_seconds=RUNTIME_PROFILE_SWITCH_TIMEOUT_SECONDS,
                expected_release_marker=("deploy", release_slug, payload["target_sha"]),
            )
        if arguments == ["live-user-qa"]:
            if (
                payload["base_url"] != "https://old-sparky.com"
                or payload["provision"] != "false"
                or payload["marker"] != ""
            ):
                _emit_live_qa_diagnostic(
                    kind="dispatch_failure",
                    stage="validation",
                    check="input_shape",
                    child_exit=2,
                )
                return 2
            try:
                app_target_sha, _expected_baseline, source_arguments = _source_binding_context(payload)
            except (
                WorkflowInputError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
                subprocess.SubprocessError,
            ):
                _emit_live_qa_diagnostic(
                    kind="dispatch_failure",
                    stage="validation",
                    check="source_binding",
                    child_exit=2,
                )
                return 2
            return _run_live_user_qa_sudo(
                [payload["target_sha"], *source_arguments],
                expected_sha=payload["target_sha"],
                expected_app_sha=app_target_sha,
            )
        app_target_sha, _expected_baseline, source_arguments = _source_binding_context(payload)
        return _run_trusted_live_launch(
            [
                payload["base_url"],
                payload["provision"],
                payload["marker"],
                *source_arguments,
                payload["target_sha"],
            ],
            expected_app_sha=app_target_sha,
            expected_marker_sha256=hashlib.sha256(
                payload["marker"].encode("ascii")
            ).hexdigest(),
        )
    except (WorkflowInputError, OSError, ValueError, subprocess.SubprocessError):
        if arguments in (["external-cleanup-exports"], ["retained-cleanup-exports"]):
            print("ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_preflight")
            return 1
        if arguments == ["live-user-qa"]:
            # This catches only otherwise-unclassified parent exceptions.  The
            # child may already have reached app work, so expose no stage.
            _emit_live_qa_diagnostic(kind="unclassified", child_exit=2)
            return 2
        return _fail()


if __name__ == "__main__":
    raise SystemExit(main())
