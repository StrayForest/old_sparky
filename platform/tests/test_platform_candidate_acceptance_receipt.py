from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import platform_candidate_acceptance_receipt as receipt
from tools import platform_candidate_baseline as candidate_baseline
from tools import platform_candidate_host_smoke as host_smoke
from tools import platform_nginx_public_gate as public_gate
from tools import platform_release_systemd_state as systemd_state
from tools import platform_release_transaction as release_transaction
from tools import platform_workflow_input_guard as input_guard
from tools import platform_workflow_remote_dispatch as dispatcher


SOURCE_SHA = "a" * 40
RELEASE_SLUG = "gha-123-2-" + SOURCE_SHA[:12]
ARCHIVE_SHA = "b" * 64
OUTER_DIGEST = "sha256:" + "c" * 64
EXPECTED = {
    "source_sha": SOURCE_SHA,
    "release_slug": RELEASE_SLUG,
    "archive_sha256": ARCHIVE_SHA,
    "outer_artifact_id": "456",
    "outer_artifact_digest": OUTER_DIGEST,
    "archive_origin_run_id": "123",
    "archive_origin_run_attempt": "2",
    "workflow_run_id": "123",
    "workflow_run_attempt": "2",
    "classifier_run_id": "789",
    "classifier_run_attempt": "1",
    "security_provenance_digest": "d" * 64,
    "baseline_proof_digest": "none",
}


def _candidate_receipt() -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "platform-candidate-acceptance",
        "status": "passed",
        "source_sha": SOURCE_SHA,
        "release_slug": RELEASE_SLUG,
        "artifact_sha256": ARCHIVE_SHA,
        "outer_artifact_id": "456",
        "outer_artifact_digest": OUTER_DIGEST,
        "workflow_run_id": "123",
        "workflow_run_attempt": "2",
        "classifier_run_id": "789",
        "classifier_run_attempt": "1",
        "security_provenance_digest": "d" * 64,
        "baseline_runtime_proof_digest": None,
        "public_source_id": receipt.PUBLIC_SOURCE,
        "public_fixture_manifest_sha256": "e" * 64,
        "journey_report_sha256": "f" * 64,
        "cleanup_receipt_sha256": "0" * 64,
        "journeys": list(receipt.EXPECTED_JOURNEYS),
        "test_counts": dict(receipt.EXPECTED_COUNTS),
        "checks": {key: "passed" for key in receipt.EXPECTED_CHECKS},
    }


def _bytes(value: dict[str, object]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _workflow_receipt_artifact_digest_normalizer() -> tuple[Callable[..., str], str]:
    workflow = Path(__file__).parents[2] / ".github/workflows/platform-production-deploy.yml"
    source = workflow.read_text(encoding="utf-8")
    start_marker = "          def _normalise_receipt_artifact_digest(value, metadata_path, label):\n"
    end_marker = '          if os.environ.get("RECONCILE_MODE") == "true"'
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    namespace = {"Path": Path, "json": json, "re": re}
    code = textwrap.dedent(source[start:end])
    exec(compile(code, str(workflow), "exec"), namespace)
    return namespace["_normalise_receipt_artifact_digest"], source


def _expected_for(raw: bytes, **overrides: str) -> dict[str, str]:
    return {
        **EXPECTED,
        "candidate_receipt_sha256": hashlib.sha256(raw).hexdigest(),
        **overrides,
    }


def _gate_envelope(
    *, source_sha: str, release_slug: str, archive_sha256: str,
    outer_id: str, outer_digest: str, origin_run_id: str, origin_attempt: str,
    qa_run_id: str, qa_attempt: str, classifier_run_id: str,
    classifier_attempt: str, security_digest: str, baseline_proof_digest: str,
) -> dict[str, object]:
    value = _candidate_receipt()
    value.update({
        "source_sha": source_sha,
        "release_slug": release_slug,
        "artifact_sha256": archive_sha256,
        "outer_artifact_id": outer_id,
        "outer_artifact_digest": outer_digest,
        "workflow_run_id": qa_run_id,
        "workflow_run_attempt": qa_attempt,
        "classifier_run_id": classifier_run_id,
        "classifier_run_attempt": classifier_attempt,
        "security_provenance_digest": security_digest,
        "baseline_runtime_proof_digest": None if baseline_proof_digest == "none" else baseline_proof_digest,
    })
    raw = _bytes(value)
    origin = {
        "source_sha": source_sha,
        "release_slug": release_slug,
        "release_json_sha256": "9" * 64,
        "artifact_sha256": archive_sha256,
        "outer_artifact_id": outer_id,
        "outer_artifact_digest": outer_digest,
        "run_id": origin_run_id,
        "run_attempt": origin_attempt,
    }
    return {
        "schema_version": 1,
        "receipt": value,
        "receipt_sha256": hashlib.sha256(raw).hexdigest(),
        "receipt_artifact_id": "222",
        "receipt_artifact_digest": "sha256:" + "8" * 64,
        "workflow_run_id": qa_run_id,
        "workflow_run_attempt": qa_attempt,
        "archive_origin": origin,
    }


def _baseline_compatibility_receipt(
    baseline_archive: dict[str, object], candidate_archive: dict[str, object],
) -> tuple[dict[str, object], str]:
    value: dict[str, object] = {
        "schema_version": 1,
        "kind": "platform-candidate-baseline-compatibility",
        "status": "passed",
        "baseline": dict(baseline_archive),
        "candidate": dict(candidate_archive),
        "alembic": {
            "baseline_head": "revision_1", "candidate_head": "revision_1",
            "baseline_revisions_sha256": "a" * 64, "candidate_revisions_sha256": "a" * 64,
            "revision_count": 0,
        },
        "checks": dict(input_guard.BASELINE_COMPATIBILITY_CHECKS),
    }
    raw = _bytes(value)
    return value, hashlib.sha256(raw).hexdigest()


def _baseline_compatibility_v2_fixture() -> tuple[
    dict[str, object], str, dict[str, object], dict[str, object], bytes, dict[str, object], str,
]:
    baseline_archive: dict[str, object] = {
        "source_sha": "9" * 40, "release_slug": "gha-987-1-" + "9" * 12,
        "artifact_sha256": "6" * 64, "release_json_sha256": "5" * 64,
        "outer_artifact_id": "654", "outer_artifact_digest": "sha256:" + "4" * 64,
        "run_id": "987", "run_attempt": "1",
    }
    candidate_archive: dict[str, object] = {
        "source_sha": SOURCE_SHA, "release_slug": RELEASE_SLUG,
        "artifact_sha256": ARCHIVE_SHA, "release_json_sha256": "3" * 64,
        "outer_artifact_id": "456", "outer_artifact_digest": OUTER_DIGEST,
        "run_id": "123", "run_attempt": "2",
    }
    database_oid = 16384
    postgres_service_id_sha256 = "a" * 64
    binding = candidate_baseline.compute_database_binding_sha256(
        workflow_run_id="3000", workflow_run_attempt="1",
        job_id="baseline-candidate-acceptance",
        postgres_service_id_sha256=postgres_service_id_sha256,
        database_name="platformdb_test", database_schema="platform", database_oid=database_oid,
    )
    baseline_receipt: dict[str, object] = _candidate_receipt()
    baseline_receipt.update({
        "schema_version": 2,
        "source_sha": baseline_archive["source_sha"],
        "release_slug": baseline_archive["release_slug"],
        "artifact_sha256": baseline_archive["artifact_sha256"],
        "outer_artifact_id": baseline_archive["outer_artifact_id"],
        "outer_artifact_digest": baseline_archive["outer_artifact_digest"],
        "workflow_run_id": "3000", "workflow_run_attempt": "1",
        "database_oid": database_oid, "database_binding_sha256": binding,
    })
    baseline_raw = _bytes(baseline_receipt)
    baseline_receipt_sha = hashlib.sha256(baseline_raw).hexdigest()
    runtime: dict[str, object] = {
        "schema_version": 1,
        "kind": "platform-candidate-baseline-runtime-compatibility",
        "status": "passed",
        "workflow_run_id": "3000",
        "workflow_run_attempt": "1",
        "job_id": "baseline-candidate-acceptance",
        "database_name": "platformdb_test",
        "database_schema": "platform",
        "database_oid": database_oid,
        "postgres_service_id_sha256": postgres_service_id_sha256,
        "database_binding_sha256": binding,
        "baseline_acceptance_receipt_sha256": baseline_receipt_sha,
        "baseline_source_sha": baseline_archive["source_sha"],
        "baseline_archive_sha256": baseline_archive["artifact_sha256"],
        "baseline_head": "revision_0056",
        "pre_migration_head": "revision_0056",
        "candidate_source_sha": candidate_archive["source_sha"],
        "candidate_archive_sha256": candidate_archive["artifact_sha256"],
        "candidate_head": "revision_0057",
        "post_migration_head": "revision_0057",
        "candidate_migration_receipt_sha256": "1" * 64,
        "post_migration_acceptance_receipt_sha256": "2" * 64,
        "journey_report_sha256": "3" * 64,
        "cleanup_receipt_sha256": "4" * 64,
        "journeys": list(receipt.EXPECTED_JOURNEYS),
        "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0},
    }
    value: dict[str, object] = {
        "schema_version": 2,
        "kind": "platform-candidate-baseline-compatibility",
        "status": "passed",
        "baseline": dict(baseline_archive),
        "candidate": dict(candidate_archive),
        "alembic": {
            "baseline_head": "revision_0056",
            "candidate_head": "revision_0057",
            "baseline_revisions_sha256": "5" * 64,
            "candidate_revisions_sha256": "6" * 64,
            "revision_count": 56,
            "candidate_revision_count": 57,
            "added_revision": {
                "revision": "revision_0057",
                "down_revision": ["revision_0056"],
                "path": "alembic/versions/20261220_0057_admin_bans.py",
                "sha256": "7" * 64,
            },
        },
        "runtime_proof_sha256": hashlib.sha256(_bytes(runtime)).hexdigest(),
        "runtime": runtime,
        "checks": {
            "authenticated_archive_metadata": "passed",
            "release_manifest_identity": "passed",
            "single_alembic_head": "passed",
            "unchanged_baseline_revision_prefix": "passed",
            "single_direct_candidate_child": "passed",
            "candidate_migration_applied": "passed",
            "baseline_runtime_on_candidate_schema": "passed",
            "fixture_cleanup": "passed",
        },
    }
    raw = _bytes(value)
    return (
        baseline_archive, baseline_receipt_sha, candidate_archive, baseline_receipt,
        baseline_raw, value, hashlib.sha256(raw).hexdigest(),
    )


def _opened_install_fixture(
    *,
    app: Path,
    candidate: Path,
    current_before: Path,
    previous_before: Path,
    candidate_source_sha: str,
    candidate_archive_sha: str,
    candidate_receipt_sha: str,
    baseline_archive_sha: str,
    baseline_receipt_sha: str,
    compatibility_sha: str,
    nginx_root: Path,
) -> tuple[Path, Path, Path, Path, Path]:
    """Write a complete, opened install proof set under caller-owned temp roots."""
    shared = app / "shared"
    nginx_available = nginx_root / "sites-available"
    nginx_snippets = nginx_root / "snippets"
    nginx_available.mkdir(parents=True, exist_ok=True)
    nginx_snippets.mkdir(parents=True, exist_ok=True)
    vhost_path = nginx_available / "deadlock-platform"
    gate_snippet_path = nginx_snippets / "oldsparky-public-gate.conf"
    vhost_raw = b"candidate-vhost\n"
    gate_raw = b"# Public-origin maintenance gate open.\n"
    vhost_path.write_bytes(vhost_raw)
    gate_snippet_path.write_bytes(gate_raw)
    vhost_path.chmod(0o644)
    gate_snippet_path.chmod(0o644)
    operation_id = "1" * 32
    closed = {
        "schema_version": 2,
        "state": "closed",
        "operation": "install",
        "operation_id": operation_id,
        "app_dir": str(app),
        "current_before": str(current_before),
        "previous_before": str(previous_before),
        "candidate_release": str(candidate),
        "candidate_source_sha": candidate_source_sha,
        "candidate_artifact_sha256": candidate_archive_sha,
        "candidate_ci_receipt_sha256": candidate_receipt_sha,
        "baseline_ci_receipt_sha256": baseline_receipt_sha,
        "baseline_compatibility_receipt_sha256": compatibility_sha,
        "prior_open_receipt_sha256": None,
        "quiesce_state_sha256": "2" * 64,
        "vhost_path": str(vhost_path),
        "vhost_before": None,
        "gate_snippet_before": None,
        "maintenance_sha256": "3" * 64,
        "nginx_master_pid": 123,
        "old_workers": [],
        "drain_timeout_seconds": 120,
        "created_unix_ns": 1,
        "closed_unix_ns": 2,
        # The close operation hashes its persisted closing intent before it
        # finalizes the closed receipt. The opened receipt retains that digest
        # separately from the finalized closed-file digest.
        "closed_receipt_sha256": "d" * 64,
        "maintenance_vhost_identity": {
            "sha256": "4" * 64, "mode": 0o644, "owner": 0,
        },
        "gate_snippet_current_identity": {
            "sha256": hashlib.sha256(public_gate.PUBLIC_GATE_CLOSED_BYTES).hexdigest(),
            "mode": 0o644,
            "owner": 0,
        },
        "nginx_generation_stop_proof": {
            "unit": "nginx.service",
            "unit_sha256": "5" * 64,
            "old_master_pid": 123,
            "stopped_control_group": "/system.slice/nginx.service",
            "generation_absent": True,
            "listeners_absent": [80, 443, 8443],
            "new_master_pid": 124,
            "verified_unix_ns": 2,
        },
    }
    closed_digest = hashlib.sha256(_bytes(closed)).hexdigest()
    stage_fields = {
        "candidate_vhost_sha256": hashlib.sha256(vhost_raw).hexdigest(),
        "candidate_source_vhost_sha256": "a" * 64,
        "candidate_renderer_sha256": "b" * 64,
        "candidate_nginx_dependencies_sha256": "6" * 64,
        "candidate_static_sha256": "7" * 64,
        "public_listener_inventory_sha256": "8" * 64,
        "candidate_unit_config_sha256": "9" * 64,
    }
    stage = {
        "schema_version": 1,
        "kind": "platform-public-gate-stage",
        "operation_id": operation_id,
        "closed_receipt_sha256": closed_digest,
        "candidate_release": str(candidate),
        "candidate_source_sha": candidate_source_sha,
        "candidate_artifact_sha256": candidate_archive_sha,
        "candidate_ci_receipt_sha256": candidate_receipt_sha,
        **stage_fields,
    }
    stage_raw = _bytes(stage)
    preopen = {
        "schema_version": 1,
        "kind": "platform-candidate-preopen-deploy-smoke",
        "status": "passed",
        "operation_id": operation_id,
        "candidate_release": str(candidate),
        "candidate_source_sha": candidate_source_sha,
        "candidate_artifact_sha256": candidate_archive_sha,
        "candidate_ci_receipt_sha256": candidate_receipt_sha,
        "expected_csp_mode": "enforce",
        "check_set_version": public_gate.PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION,
        "check_ids": list(public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS),
        "checks": {key: True for key in public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS},
        "result_sha256": "a" * 64,
        "private_edge": {
            "scheme": "https",
            "host": "old-sparky.com",
            "connect_address": "127.0.0.1",
            "port": 8443,
            "tls_server_name": "old-sparky.com",
            "certificate_sha256": "b" * 64,
            "readiness_policy_sha256": "c" * 64,
        },
    }
    proof = {
        "schema_version": 2,
        "kind": "platform-candidate-host-gate",
        "status": "passed",
        "operation_id": operation_id,
        "gate_receipt_sha256": closed_digest,
        "candidate_release": str(candidate),
        "candidate_source_sha": candidate_source_sha,
        "candidate_artifact_sha256": candidate_archive_sha,
        "candidate_ci_receipt_sha256": candidate_receipt_sha,
        "current_before": str(current_before),
        "previous_before": str(previous_before),
        "checks": {key: True for key in public_gate.REQUIRED_HOST_CHECKS},
        "public_gate_stage_receipt_sha256": hashlib.sha256(stage_raw).hexdigest(),
        "baseline_compatibility_receipt_sha256": compatibility_sha,
        "baseline_ci_receipt_sha256": baseline_receipt_sha,
        "preopen_deploy_smoke": preopen,
        "preopen_deploy_smoke_sha256": hashlib.sha256(_bytes(preopen)).hexdigest(),
        **stage_fields,
    }
    proof_raw = _bytes(proof)
    gate_path = shared / ".release-public-gate.json"
    stage_path = shared / ".release-public-gate-stage.json"
    proof_path = shared / ".candidate-host-gate.json"
    gate_path.write_bytes(_bytes(closed))
    stage_path.write_bytes(stage_raw)
    proof_path.write_bytes(proof_raw)
    for path in (gate_path, stage_path, proof_path):
        path.chmod(0o600)
    host_smoke._write_content_addressed(
        shared / "candidate-host-evidence" / f"{hashlib.sha256(proof_raw).hexdigest()}.json",
        proof_raw,
    )
    with (
        mock.patch.object(public_gate, "VHOST_AVAILABLE", vhost_path),
        mock.patch.object(public_gate, "PUBLIC_GATE_SNIPPET", gate_snippet_path),
    ):
        public_gate._record_opened(
            gate_path, closed, closed_digest, hashlib.sha256(proof_raw).hexdigest(),
        )
    return gate_path, stage_path, proof_path, vhost_path, gate_snippet_path


class CandidateAcceptanceReceiptTests(unittest.TestCase):
    def test_cloudflare_exec_start_runtime_metadata_is_validated_and_canonicalized(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary)
            expected = systemd_state._trusted_cloudflare_exec_start(app)
            argv = " ".join(shlex.quote(value) for value in expected)
            fields = {
                "path": expected[0],
                "argv[]": argv,
                "ignore_errors": "no",
                "start_time": "[Tue 2026-12-15 02:57:30 EET]",
                "stop_time": "[Tue 2026-12-15 02:57:31 EET]",
                "pid": "1137031",
                "code": "exited",
                "status": "0/SUCCESS",
            }
            rendered = "{ " + " ; ".join(
                f"{key}={fields[key]}" for key in systemd_state.CLOUDFLARE_EXEC_START_FIELDS
            ) + " }"
            parsed, canonical = systemd_state._canonical_cloudflare_exec_start(rendered, app)
            self.assertEqual(parsed, expected)
            self.assertIn("start_time=[n/a]", canonical)
            self.assertIn("stop_time=[n/a]", canonical)
            self.assertIn("pid=0", canonical)
            self.assertIn("code=(null)", canonical)
            self.assertIn("status=0/0", canonical)
            self.assertEqual(systemd_state._cloudflare_exec_start(canonical, app), expected)
            later = dict(fields)
            later.update(
                start_time="[Tue 2026-12-15 03:57:30 EET]",
                stop_time="[Tue 2026-12-15 03:57:31 EET]",
                pid="1137999",
            )
            later_rendered = "{ " + " ; ".join(
                f"{key}={later[key]}" for key in systemd_state.CLOUDFLARE_EXEC_START_FIELDS
            ) + " }"
            _later_argv, later_canonical = systemd_state._canonical_cloudflare_exec_start(
                later_rendered, app,
            )
            self.assertEqual(later_canonical, canonical)

    def test_cloudflare_exec_start_rejects_runtime_or_command_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary)
            expected = systemd_state._trusted_cloudflare_exec_start(app)
            fields = {
                "path": expected[0],
                "argv[]": " ".join(shlex.quote(value) for value in expected),
                "ignore_errors": "no",
                "start_time": "[Tue 2026-12-15 02:57:30 EET]",
                "stop_time": "[Tue 2026-12-15 02:57:31 EET]",
                "pid": "1137031",
                "code": "exited",
                "status": "0/SUCCESS",
            }
            fields["argv[]"] += " --unexpected"
            rendered = "{ " + " ; ".join(
                f"{key}={fields[key]}" for key in systemd_state.CLOUDFLARE_EXEC_START_FIELDS
            ) + " }"
            with self.assertRaisesRegex(systemd_state.StateError, "command identity"):
                systemd_state._canonical_cloudflare_exec_start(rendered, app)
            fields["argv[]"] = " ".join(shlex.quote(value) for value in expected)
            fields["pid"] = "not-a-pid"
            rendered = "{ " + " ; ".join(
                f"{key}={fields[key]}" for key in systemd_state.CLOUDFLARE_EXEC_START_FIELDS
            ) + " }"
            with self.assertRaisesRegex(systemd_state.StateError, "runtime PID"):
                systemd_state._canonical_cloudflare_exec_start(rendered, app)

    def test_host_proof_rotation_archives_exact_bytes_and_recovers_partial_canonical(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            shared = Path(temporary) / "shared"
            shared.mkdir(mode=0o700)
            canonical = shared / ".candidate-host-gate.json"
            first = {
                "schema_version": 1, "kind": "platform-candidate-host-gate",
                "status": "passed", "operation_id": "1" * 32,
            }
            second = {**first, "operation_id": "2" * 32}
            third = {**first, "operation_id": "3" * 32}
            raw_first = (json.dumps(first, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
            host_smoke._write_proof(canonical, first)
            first_digest = hashlib.sha256(raw_first).hexdigest()
            host_smoke._write_proof(canonical, second)
            archive = shared / "candidate-host-evidence" / f"{first_digest}.json"
            self.assertEqual(archive.read_bytes(), raw_first)
            self.assertEqual(
                receipt.read_bound_host_proof(
                    shared, proof_name=canonical.name, proof_sha256=first_digest,
                    operation_id=first["operation_id"], kind=first["kind"],
                ),
                raw_first,
            )

            partial = b'{"kind":"platform-candidate-host-gate"'
            canonical.write_bytes(partial)
            canonical.chmod(0o600)
            host_smoke._write_proof(canonical, third)
            partial_digest = hashlib.sha256(partial).hexdigest()
            self.assertEqual(
                (shared / "candidate-host-evidence" / f"{partial_digest}.json").read_bytes(),
                partial,
            )
            self.assertEqual(canonical.read_bytes(), (json.dumps(
                third, sort_keys=True, separators=(",", ":")
            ) + "\n").encode("ascii"))

    def test_validates_exact_closed_receipt_with_separate_inner_and_outer_digests(self) -> None:
        raw = _bytes(_candidate_receipt())
        value = receipt.validate_receipt(raw, expected=_expected_for(raw))
        self.assertEqual(value["artifact_sha256"], ARCHIVE_SHA)
        self.assertEqual(value["outer_artifact_digest"], OUTER_DIGEST)

    def test_rejects_duplicate_keys_noncanonical_json_and_unexpected_fields(self) -> None:
        duplicate = b'{"schema_version":1,"schema_version":1}\n'
        with self.assertRaisesRegex(receipt.ReceiptError, "duplicate_key"):
            receipt.validate_receipt(duplicate, expected=_expected_for(duplicate))
        noncanonical = json.dumps(_candidate_receipt(), indent=2).encode()
        with self.assertRaisesRegex(receipt.ReceiptError, "encoding_invalid"):
            receipt.validate_receipt(noncanonical, expected=_expected_for(noncanonical))
        extra = _candidate_receipt()
        extra["caller_claim"] = True
        with self.assertRaisesRegex(receipt.ReceiptError, "fields_invalid"):
            raw = _bytes(extra)
            receipt.validate_receipt(raw, expected=_expected_for(raw))

    def test_binds_inner_archive_digest_and_exact_run_attempt_independently(self) -> None:
        value = _candidate_receipt()
        value["artifact_sha256"] = "9" * 64
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "source_or_run_binding"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))
        value = _candidate_receipt()
        value["outer_artifact_digest"] = "sha256:" + "9" * 64
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "source_or_run_binding"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))
        value = _candidate_receipt()
        value["workflow_run_attempt"] = "1"
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "source_or_run_binding"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))

    def test_requires_all_ten_journeys_integer_counts_and_nine_passing_checks(self) -> None:
        value = _candidate_receipt()
        value["journeys"] = list(receipt.EXPECTED_JOURNEYS[:-1])
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "journey_coverage"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))
        value = _candidate_receipt()
        value["test_counts"] = {**receipt.EXPECTED_COUNTS, "passed": True}
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "test_counts"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))
        value = _candidate_receipt()
        value["checks"] = dict(value["checks"], fixture_cleanup="failed")
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "checks_invalid"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))

    def test_optional_proof_digests_are_bound_without_normalizing_receipt_bytes(self) -> None:
        value = _candidate_receipt()
        value["security_provenance_digest"] = "sha256:" + "d" * 64
        raw = _bytes(value)
        expected = _expected_for(raw, security_provenance_digest="sha256:" + "d" * 64)
        self.assertEqual(receipt.validate_receipt(raw, expected=expected)["status"], "passed")
        value["security_provenance_digest"] = "d" * 64
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "proof_binding"):
            receipt.validate_receipt(raw, expected=_expected_for(raw, security_provenance_digest="sha256:" + "d" * 64))

    def test_content_addressed_storage_is_idempotent_and_never_overwrites(self) -> None:
        raw = _bytes(_candidate_receipt())
        digest = hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            shared = Path(temporary) / "shared"
            shared.mkdir(mode=0o755)
            first = receipt._persist(raw, store_dir=shared, slug=RELEASE_SLUG, digest=digest)
            metadata = first.lstat()
            self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o600)
            self.assertEqual(metadata.st_uid, 0)
            self.assertEqual(first.read_bytes(), raw)
            self.assertEqual(receipt._persist(raw, store_dir=shared, slug=RELEASE_SLUG, digest=digest), first)
            with self.assertRaisesRegex(receipt.ReceiptError, "existing_entry_unsafe|content_address_collision"):
                receipt._persist(raw + b" ", store_dir=shared, slug=RELEASE_SLUG, digest=digest)
            self.assertEqual(first.read_bytes(), raw)

    def test_private_input_rejects_symlink_and_wrong_mode(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            root = Path(temporary)
            actual = root / "receipt.json"
            actual.write_bytes(_bytes(_candidate_receipt()))
            actual.chmod(0o600)
            link = root / "link.json"
            link.symlink_to(actual)
            with self.assertRaisesRegex(receipt.ReceiptError, "input_unavailable"):
                receipt.read_private_input(link)
            actual.chmod(0o644)
            with self.assertRaisesRegex(receipt.ReceiptError, "input_unsafe"):
                receipt.read_private_input(actual)

    def test_cli_result_is_closed_and_production_root_is_fixed(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            root = Path(temporary)
            app = root / "app"
            shared = app / "shared"
            shared.mkdir(parents=True, mode=0o755)
            source = root / "input.json"
            raw = _bytes(_candidate_receipt())
            source.write_bytes(raw)
            source.chmod(0o600)
            with mock.patch.object(receipt, "APP_DIR", app), mock.patch.object(receipt.os, "geteuid", return_value=0):
                result = receipt.verify_and_store(app_dir=app, receipt_input=source, expected=_expected_for(raw))
            self.assertEqual(set(result), {"path", "sha256", "source_sha", "release_slug", "artifact_sha256"})
            self.assertEqual(result["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(Path(result["path"]).read_bytes(), raw)
            parsed = receipt._parse_args(["verify-incident-gate-repair-precheck"])
            self.assertEqual(parsed.command, "verify-incident-gate-repair-precheck")
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                receipt._parse_args(["verify-incident-gate-repair-precheck", "--app-dir", "/tmp/x"])
            incident = mock.Mock(return_value={"status": "committed_host_predecessor"})
            with mock.patch.object(receipt, "verify_historical_opened_gate_incident", incident):
                result = receipt.verify_incident_gate_repair_precheck()
            incident.assert_called_once_with(_allow_exact_closed_snippet=True)
            self.assertTrue(result["repair_precheck"])
            closed = public_gate.PUBLIC_GATE_CLOSED_BYTES
            opened_identity = {"sha256": "a8e87d6b47e842d6451a63624ce715fdd1a65935244d486e89bb7e58843b904b", "mode": 0o644, "owner": 0}
            file_info = os.stat_result((stat.S_IFREG | 0o644, 2, 1, 1, 0, 0, len(closed), 0, 0, 0))
            self.assertTrue(receipt._incident_closed_snippet_matches(closed, file_info, opened_identity))
            for raw, info, identity in (
                (closed.replace(b"\n", b"\r\n"), file_info, opened_identity),
                (closed, os.stat_result((stat.S_IFREG | 0o640, 2, 1, 1, 0, 0, len(closed), 0, 0, 0)), opened_identity),
                (closed, os.stat_result((stat.S_IFREG | 0o644, 2, 1, 1, 5, 0, len(closed), 0, 0, 0)), opened_identity),
                (closed, os.stat_result((stat.S_IFREG | 0o644, 2, 1, 2, 0, 0, len(closed), 0, 0, 0)), opened_identity),
                (closed, file_info, {**opened_identity, "sha256": "35859d7866f306bdafd4c29ccb0758da66871e2f765c4856650cdedd9d8b21de"}),
            ):
                self.assertFalse(receipt._incident_closed_snippet_matches(raw, info, identity))
            runtime = {}
            for unit in ("deadlock-api.service", "deadlock-web.service", "deadlock-worker.service"):
                runtime[unit] = {"Id": unit, "ActiveState": "active", "SubState": "running", "UnitFileState": "enabled"}
            for unit in ("deadlock-maintenance.service", "deadlock-logrotate.service", "deadlock-offsite-backup.service", "deadlock-health-monitor.service", "deadlock-operator-storage-retention.service"):
                runtime[unit] = {"Id": unit, "ActiveState": "inactive", "SubState": "dead", "UnitFileState": "static", "Result": "success", "ExecMainCode": "0", "ExecMainStatus": "0"}
            for unit in ("deadlock-cloudflare-ips.timer", "deadlock-maintenance.timer", "deadlock-logrotate.timer", "deadlock-health-monitor.timer", "deadlock-operator-storage-retention.timer"):
                runtime[unit] = {"Id": unit, "ActiveState": "active", "SubState": "waiting", "UnitFileState": "enabled"}
            runtime["deadlock-offsite-backup.timer"] = {"Id": "deadlock-offsite-backup.timer", "ActiveState": "inactive", "SubState": "dead", "UnitFileState": "disabled"}
            runtime["deadlock-cloudflare-ips.service"] = {
                "Id": "deadlock-cloudflare-ips.service", "ActiveState": "failed", "SubState": "failed",
                "UnitFileState": "static", "Result": "exit-code", "ExecMainCode": "1",
                "ExecMainStatus": "1", "MainPID": "0", "ControlPID": "0",
                "ControlGroup": "", "TasksCurrent": "[not set]",
            }
            with tempfile.TemporaryDirectory(dir="/root") as temporary:
                cgroup = Path(temporary) / "system.slice" / "deadlock-cloudflare-ips.service"
                cgroup.mkdir(parents=True)
                (cgroup / "cgroup.events").write_text("populated 0\nfrozen 0\n")
                (cgroup / "cgroup.procs").write_text("")
                module = {"_fixed_show": lambda unit, fields: runtime[unit], "_fixed_jobs": lambda: []}
                with mock.patch.object(receipt, "CGROUP_ROOT", Path(temporary)):
                    receipt._validate_incident_runtime_with_quiescent_cf_failure(module)
                    runtime["deadlock-cloudflare-ips.service"]["ControlGroup"] = "/system.slice/deadlock-cloudflare-ips.service"
                    runtime["deadlock-cloudflare-ips.service"]["TasksCurrent"] = "0"
                    receipt._validate_incident_runtime_with_quiescent_cf_failure(module)
                    (cgroup / "cgroup.procs").write_text("4321\n")
                    with self.assertRaises(receipt.ReceiptError):
                        receipt._validate_incident_runtime_with_quiescent_cf_failure(module)
            with tempfile.TemporaryDirectory(dir="/root") as temporary:
                app = Path(temporary) / "platform"
                shared = app / "shared"
                releases = app / "releases"
                current = releases / receipt.INCIDENT_P_RELEASE_SLUG
                previous = releases / receipt.INCIDENT_E_RELEASE_SLUG
                candidate = releases / "gha-123-1-123456789abc"
                shared.mkdir(parents=True, mode=0o700)
                current.mkdir(parents=True, mode=0o700)
                previous.mkdir(mode=0o700)
                (app / "current").symlink_to(current)
                (app / "previous").symlink_to(previous)
                captured: list[dict[str, object]] = []

                def capture_quiesce(_path: Path, record: dict[str, object], *, creating: bool) -> None:
                    self.assertTrue(creating)
                    captured.append(dict(record))

                state_path = shared / ".release-operation.json"
                with (
                    mock.patch.object(release_transaction.os, "geteuid", return_value=0),
                    mock.patch.object(release_transaction, "_safe_directory", side_effect=lambda path, *, label: path.lstat()),
                    mock.patch.object(release_transaction, "_write_record", side_effect=capture_quiesce),
                ):
                    release_transaction.prepare_quiesce(
                        state_path,
                        app_dir=app,
                        candidate_release=candidate,
                        service_states=["deadlock-api=active", "deadlock-worker=active", "deadlock-web=active"],
                        timer_active_before="active",
                        service_enabled=["deadlock-api=enabled", "deadlock-worker=enabled", "deadlock-web=enabled"],
                        timer_enabled_before="enabled",
                        candidate_may_exist=False,
                        candidate_source_sha="a" * 40,
                        candidate_artifact_sha256="b" * 64,
                        candidate_ci_receipt_sha256="c" * 64,
                        baseline_ci_receipt_sha256="d" * 64,
                        baseline_compatibility_receipt_sha256="e" * 64,
                    )
                self.assertEqual(len(captured), 1)
                record = captured[0]
                self.assertNotIn("operation_id", record)
                transaction_path = shared / ".release-operation.json"
                transaction_raw = _bytes(record)
                transaction_path.write_bytes(transaction_raw)
                transaction_path.chmod(0o600)
                digest = hashlib.sha256(transaction_raw).hexdigest()
                with mock.patch.object(receipt, "APP_DIR", app):
                    verified = receipt._validate_historical_prior_open_transaction(shared, digest)
                    self.assertEqual(verified, record)
                    malformed = {**record, "operation_id": "a" * 32}
                    invalid_raw = _bytes(malformed)
                    transaction_path.write_bytes(invalid_raw)
                    with self.assertRaises(receipt.ReceiptError):
                        receipt._validate_historical_prior_open_transaction(
                            shared, hashlib.sha256(invalid_raw).hexdigest(),
                        )
                    transaction_path.write_bytes(transaction_raw)
                    rollback = {**record, "operation": "rollback", "phase": "prepared"}
                    rollback_raw = _bytes(rollback)
                    transaction_path.write_bytes(rollback_raw)
                    with self.assertRaises(receipt.ReceiptError):
                        receipt._validate_historical_prior_open_transaction(
                            shared, hashlib.sha256(rollback_raw).hexdigest(),
                        )
                    transaction_path.write_bytes(transaction_raw)
                    legacy_path = shared / ".release-transaction.json"
                    legacy_path.write_bytes(transaction_raw)
                    legacy_path.chmod(0o600)
                    with self.assertRaises(receipt.ReceiptError):
                        receipt._validate_historical_prior_open_transaction(shared, digest)

    def test_readonly_opened_gate_verifier_binds_gate_host_proof_and_ci_receipt(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            root = Path(temporary)
            app = root / "platform"
            shared = app / "shared"
            releases = app / "releases"
            shared.mkdir(parents=True, mode=0o700)
            releases.mkdir(mode=0o755)
            candidate = releases / RELEASE_SLUG
            candidate.mkdir(mode=0o555)
            raw_candidate = _bytes(_candidate_receipt())
            candidate_receipt_sha = hashlib.sha256(raw_candidate).hexdigest()
            receipt._persist(raw_candidate, store_dir=shared, slug=RELEASE_SLUG, digest=candidate_receipt_sha)
            baseline_source_sha = "9" * 40
            baseline_release_slug = "gha-789-1-" + baseline_source_sha[:12]
            baseline_archive_sha = "8" * 64
            baseline_value = _candidate_receipt()
            baseline_value.update({
                "source_sha": baseline_source_sha, "release_slug": baseline_release_slug,
                "artifact_sha256": baseline_archive_sha, "outer_artifact_id": "654",
                "outer_artifact_digest": "sha256:" + "7" * 64,
            })
            baseline_raw = _bytes(baseline_value)
            baseline_receipt_sha = hashlib.sha256(baseline_raw).hexdigest()
            receipt._persist(baseline_raw, store_dir=shared, slug=baseline_release_slug, digest=baseline_receipt_sha)
            baseline_origin = {
                "source_sha": baseline_source_sha, "release_slug": baseline_release_slug,
                "artifact_sha256": baseline_archive_sha, "release_json_sha256": "5" * 64,
                "outer_artifact_id": "654", "outer_artifact_digest": "sha256:" + "7" * 64,
                "run_id": "789", "run_attempt": "1",
            }
            candidate_origin = {
                "source_sha": SOURCE_SHA, "release_slug": RELEASE_SLUG,
                "artifact_sha256": ARCHIVE_SHA, "release_json_sha256": "4" * 64,
                "outer_artifact_id": "456", "outer_artifact_digest": OUTER_DIGEST,
                "run_id": "123", "run_attempt": "2",
            }
            compatibility, compatibility_sha = _baseline_compatibility_receipt(baseline_origin, candidate_origin)
            compatibility_raw = _bytes(compatibility)
            receipt._persist(
                compatibility_raw, store_dir=shared, slug=baseline_release_slug,
                digest=compatibility_sha, collection="baseline-compatibility",
            )

            gate_path, stage_path, proof_path, vhost_path, gate_snippet_path = _opened_install_fixture(
                app=app,
                candidate=candidate,
                current_before=releases / "old",
                previous_before=releases / "older",
                candidate_source_sha=SOURCE_SHA,
                candidate_archive_sha=ARCHIVE_SHA,
                candidate_receipt_sha=candidate_receipt_sha,
                baseline_archive_sha=baseline_archive_sha,
                baseline_receipt_sha=baseline_receipt_sha,
                compatibility_sha=compatibility_sha,
                nginx_root=root / "etc" / "nginx",
            )
            opened_raw = gate_path.read_bytes()
            opened = json.loads(gate_path.read_bytes())
            self.assertEqual(public_gate._load_receipt(gate_path), opened)
            stage_raw = stage_path.read_bytes()
            stage = json.loads(stage_raw)
            closed_digest = opened["closed_receipt_sha256"]
            self.assertEqual(opened["closing_intent_sha256"], "d" * 64)
            proof_raw = proof_path.read_bytes()
            proof = json.loads(proof_raw)
            # The archive is an exact fallback if the canonical slot has since
            # been rotated by a later operation.
            proof_path.write_bytes(b'{"status":"passed"}\n')

            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                mock.patch.object(receipt, "_candidate_unit_config_digest", return_value="9" * 64),
            ):
                result = receipt.verify_opened_gate(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                    archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                    baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                    baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                    baseline_compatibility_receipt_sha256=compatibility_sha,
                )
            self.assertEqual(result["state"], "opened")
            self.assertEqual(result["closed_receipt_sha256"], closed_digest)

            legacy = copy.deepcopy(proof)
            legacy["schema_version"] = 1
            legacy.pop("preopen_deploy_smoke")
            legacy.pop("preopen_deploy_smoke_sha256")
            legacy["checks"] = {
                key: value for key, value in proof["checks"].items()
                if key in public_gate.LEGACY_REQUIRED_HOST_CHECKS
            }
            legacy_raw = _bytes(legacy)
            legacy_digest = hashlib.sha256(legacy_raw).hexdigest()
            legacy_evidence = shared / "candidate-host-evidence" / f"{legacy_digest}.json"
            host_smoke._write_content_addressed(legacy_evidence, legacy_raw)
            legacy_opened = copy.deepcopy(opened)
            legacy_opened["candidate_host_proof_sha256"] = legacy_digest
            gate_path.write_bytes(_bytes(legacy_opened))
            gate_path.chmod(0o600)
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                mock.patch.object(receipt, "_candidate_unit_config_digest", return_value="9" * 64),
            ):
                legacy_result = receipt.verify_opened_gate(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                    archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                    baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                    baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                    baseline_compatibility_receipt_sha256=compatibility_sha,
                )
            self.assertEqual(legacy_result["state"], "opened")
            self.assertEqual(legacy_result["closed_receipt_sha256"], closed_digest)
            gate_path.write_bytes(opened_raw)
            gate_path.chmod(0o600)
            legacy_evidence.unlink()

            stable_stage = copy.deepcopy(stage)
            stable_stage.update({
                "schema_version": 2,
                "candidate_unit_config_policy": "stable-config-v1",
            })
            stable_stage_raw = _bytes(stable_stage)
            stable_proof = copy.deepcopy(proof)
            stable_proof.update({
                "schema_version": 3,
                "candidate_unit_config_policy": "stable-config-v1",
                "public_gate_stage_receipt_sha256": hashlib.sha256(stable_stage_raw).hexdigest(),
            })
            stable_proof_raw = _bytes(stable_proof)
            stable_proof_digest = hashlib.sha256(stable_proof_raw).hexdigest()
            stable_evidence = shared / "candidate-host-evidence" / f"{stable_proof_digest}.json"
            host_smoke._write_content_addressed(stable_evidence, stable_proof_raw)
            stable_opened = copy.deepcopy(opened)
            stable_opened["candidate_host_proof_sha256"] = stable_proof_digest
            stage_path.write_bytes(stable_stage_raw)
            stage_path.chmod(0o600)
            gate_path.write_bytes(_bytes(stable_opened))
            gate_path.chmod(0o600)
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                mock.patch.object(receipt, "_candidate_unit_stable_config_digest", return_value="9" * 64),
                mock.patch.object(receipt, "_validate_candidate_unit_runtime_state") as validate_runtime,
            ):
                stable_result = receipt.verify_opened_gate(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                    archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                    baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                    baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                    baseline_compatibility_receipt_sha256=compatibility_sha,
                )
            self.assertEqual(stable_result["state"], "opened")
            validate_runtime.assert_called_once_with()

            stable_v2_stage = copy.deepcopy(stage)
            stable_v2_stage.update({
                "schema_version": 2,
                "candidate_unit_config_policy": "stable-config-v2",
            })
            stable_v2_stage_raw = _bytes(stable_v2_stage)
            stable_v2_proof = copy.deepcopy(proof)
            stable_v2_proof.update({
                "schema_version": 3,
                "candidate_unit_config_policy": "stable-config-v2",
                "public_gate_stage_receipt_sha256": hashlib.sha256(stable_v2_stage_raw).hexdigest(),
            })
            stable_v2_proof_raw = _bytes(stable_v2_proof)
            stable_v2_digest = hashlib.sha256(stable_v2_proof_raw).hexdigest()
            stable_v2_evidence = shared / "candidate-host-evidence" / f"{stable_v2_digest}.json"
            host_smoke._write_content_addressed(stable_v2_evidence, stable_v2_proof_raw)
            stable_v2_opened = copy.deepcopy(opened)
            stable_v2_opened["candidate_host_proof_sha256"] = stable_v2_digest
            stage_path.write_bytes(stable_v2_stage_raw)
            stage_path.chmod(0o600)
            gate_path.write_bytes(_bytes(stable_v2_opened))
            gate_path.chmod(0o600)
            candidate_unit = mock.Mock(return_value="9" * 64)
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                mock.patch.object(receipt, "_candidate_unit_stable_config_v2_digest", candidate_unit),
                mock.patch.object(receipt, "_validate_candidate_unit_runtime_state") as validate_v2_runtime,
            ):
                stable_v2_result = receipt.verify_opened_gate(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                    archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                    baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                    baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                    baseline_compatibility_receipt_sha256=compatibility_sha,
                )
            self.assertEqual(stable_v2_result["candidate_unit_config_policy"], "stable-config-v2")
            candidate_unit.assert_called_once_with(app, candidate)
            validate_v2_runtime.assert_called_once_with()

            stage_path.write_bytes(stable_stage_raw)
            stage_path.chmod(0o600)
            gate_path.write_bytes(_bytes(stable_opened))
            gate_path.chmod(0o600)
            stable_v2_evidence.unlink()
            incident_runtime = mock.Mock()
            incident_digest = mock.Mock(return_value="8" * 64)
            incident_module = {
                "validate_candidate_unit_runtime_state": incident_runtime,
                "candidate_unit_config_digest": incident_digest,
            }
            incident_release = app / "releases" / receipt.INCIDENT_P_RELEASE_SLUG
            self.assertEqual(
                receipt._incident_current_unit_config_digest(incident_module, app, incident_release),
                "8" * 64,
            )
            incident_runtime.assert_called_once_with()
            incident_digest.assert_called_once_with(
                app,
                trusted_tools_dir=receipt.INCIDENT_C968_TOOLS_DIR,
                stable_policy="stable-config-v2",
                expected_release=incident_release,
            )
            rejected_runtime = mock.Mock(side_effect=systemd_state.StateError("unsupported"))
            rejected_digest = mock.Mock(return_value="8" * 64)
            with self.assertRaisesRegex(
                receipt.ReceiptError, "candidate_gate_incident_runtime_state_invalid",
            ):
                receipt._incident_current_unit_config_digest(
                    {
                        "validate_candidate_unit_runtime_state": rejected_runtime,
                        "candidate_unit_config_digest": rejected_digest,
                    },
                    app,
                    incident_release,
                )
            rejected_digest.assert_not_called()
            gate_path.write_bytes(opened_raw)
            gate_path.chmod(0o600)
            stage_path.write_bytes(stage_raw)
            stage_path.chmod(0o600)
            stable_evidence.unlink()

            def reject_gate_mutation(
                mutate: Callable[[dict[str, object]], object], reason: str,
            ) -> None:
                changed_gate = copy.deepcopy(opened)
                mutate(changed_gate)
                gate_path.write_bytes(_bytes(changed_gate))
                gate_path.chmod(0o600)
                with (
                    mock.patch.object(receipt, "APP_DIR", app),
                    mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                    mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                    mock.patch.object(receipt, "_candidate_unit_config_digest", return_value="9" * 64),
                    self.assertRaisesRegex(receipt.ReceiptError, reason),
                ):
                    receipt.verify_opened_gate(
                        app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                        archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                        baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                        baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                        baseline_compatibility_receipt_sha256=compatibility_sha,
                    )
                gate_path.write_bytes(_bytes(opened))
                gate_path.chmod(0o600)

            def reject_stage_mutation(
                mutate: Callable[[dict[str, object]], object],
            ) -> None:
                changed_stage = copy.deepcopy(stage)
                mutate(changed_stage)
                changed_stage_raw = _bytes(changed_stage)
                changed_proof = copy.deepcopy(proof)
                changed_proof["public_gate_stage_receipt_sha256"] = hashlib.sha256(
                    changed_stage_raw
                ).hexdigest()
                changed_proof_raw = _bytes(changed_proof)
                changed_proof_sha = hashlib.sha256(changed_proof_raw).hexdigest()
                evidence_path = (
                    shared / "candidate-host-evidence" / f"{changed_proof_sha}.json"
                )
                host_smoke._write_content_addressed(evidence_path, changed_proof_raw)
                changed_gate = copy.deepcopy(opened)
                changed_gate["candidate_host_proof_sha256"] = changed_proof_sha
                stage_path.write_bytes(changed_stage_raw)
                stage_path.chmod(0o600)
                gate_path.write_bytes(_bytes(changed_gate))
                gate_path.chmod(0o600)
                try:
                    with (
                        mock.patch.object(receipt, "APP_DIR", app),
                        mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                        mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                        mock.patch.object(receipt, "_candidate_unit_config_digest", return_value="9" * 64),
                        self.assertRaisesRegex(
                            receipt.ReceiptError, "candidate_gate_stage_binding_invalid"
                        ),
                    ):
                        receipt.verify_opened_gate(
                            app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                            archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                            baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                            baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                            baseline_compatibility_receipt_sha256=compatibility_sha,
                        )
                finally:
                    gate_path.write_bytes(opened_raw)
                    gate_path.chmod(0o600)
                    stage_path.write_bytes(stage_raw)
                    stage_path.chmod(0o600)
                    evidence_path.unlink()

            reject_stage_mutation(
                lambda value: value.pop("candidate_ci_receipt_sha256"),
            )
            wrong_candidate_receipt_sha = "f" * 64
            if wrong_candidate_receipt_sha == candidate_receipt_sha:
                wrong_candidate_receipt_sha = "e" * 64
            reject_stage_mutation(
                lambda value: value.update(
                    candidate_ci_receipt_sha256=wrong_candidate_receipt_sha
                ),
            )

            reject_gate_mutation(
                lambda value: value.pop("prior_open_receipt_sha256"),
                "candidate_gate_receipt_binding_invalid",
            )
            reject_gate_mutation(
                lambda value: value.pop("nginx_generation_stop_proof"),
                "candidate_gate_receipt_binding_invalid",
            )
            reject_gate_mutation(
                lambda value: value.update(closing_intent_sha256="e" * 64),
                "candidate_gate_closed_receipt_digest_invalid",
            )
            reject_gate_mutation(
                lambda value: value["nginx_generation_stop_proof"].update(
                    listeners_absent=[80, 443]
                ),
                "candidate_gate_generation_proof_invalid",
            )
            reject_gate_mutation(
                lambda value: value["nginx_generation_stop_proof"].update(
                    old_master_pid=999
                ),
                "candidate_gate_generation_proof_invalid",
            )

            changed_proof = copy.deepcopy(proof)
            changed_proof["preopen_deploy_smoke"]["candidate_source_sha"] = "f" * 40
            changed_proof["preopen_deploy_smoke_sha256"] = hashlib.sha256(
                _bytes(changed_proof["preopen_deploy_smoke"])
            ).hexdigest()
            changed_proof_raw = _bytes(changed_proof)
            changed_proof_digest = hashlib.sha256(changed_proof_raw).hexdigest()
            changed_proof_path = (
                shared / "candidate-host-evidence" / f"{changed_proof_digest}.json"
            )
            host_smoke._write_content_addressed(changed_proof_path, changed_proof_raw)
            changed_opened = copy.deepcopy(opened)
            changed_opened["candidate_host_proof_sha256"] = changed_proof_digest
            gate_path.write_bytes(_bytes(changed_opened))
            gate_path.chmod(0o600)
            try:
                with (
                    mock.patch.object(receipt, "APP_DIR", app),
                    mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                    mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                    mock.patch.object(receipt, "_candidate_unit_config_digest", return_value="9" * 64),
                    self.assertRaisesRegex(
                        receipt.ReceiptError, "candidate_host_proof_binding_invalid"
                    ),
                ):
                    receipt.verify_opened_gate(
                        app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                        archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                        baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                        baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                        baseline_compatibility_receipt_sha256=compatibility_sha,
                    )
            finally:
                gate_path.write_bytes(opened_raw)
                gate_path.chmod(0o600)
                changed_proof_path.unlink()

            (shared / "candidate-host-evidence" / f"{hashlib.sha256(proof_raw).hexdigest()}.json").unlink()
            proof["checks"][next(iter(public_gate.REQUIRED_HOST_CHECKS))] = False
            proof_path.write_bytes(_bytes(proof))
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "PUBLIC_VHOST_PATH", vhost_path),
                mock.patch.object(receipt, "PUBLIC_GATE_SNIPPET_PATH", gate_snippet_path),
                mock.patch.object(receipt, "_candidate_unit_config_digest", return_value="9" * 64),
                self.assertRaisesRegex(receipt.ReceiptError, "candidate_gate_file_unavailable"),
            ):
                receipt.verify_opened_gate(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                    archive_sha256=ARCHIVE_SHA, candidate_receipt_sha256=candidate_receipt_sha,
                    baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
                    baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
                    baseline_compatibility_receipt_sha256=compatibility_sha,
                )
        self._active_release_reconciliation_binds_exact_run_and_is_read_only()
        self._active_release_reconciliation_rejects_other_workflow_attempt()
        self._active_release_reconciliation_projects_retained_receipts()
        self._active_release_reconciliation_projects_retained_receipts(baseline_schema2=True)

    def test_historical_digest_exception_rejects_non_incident_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            with mock.patch.object(receipt, "APP_DIR", app):
                with self.assertRaisesRegex(
                    receipt.ReceiptError,
                    "candidate_gate_historical_digest_exception_identity_invalid",
                ):
                    receipt.verify_opened_gate(
                        app_dir=app,
                        source_sha=SOURCE_SHA,
                        release_slug=RELEASE_SLUG,
                        archive_sha256=ARCHIVE_SHA,
                        candidate_receipt_sha256="a" * 64,
                        baseline_source_sha="9" * 40,
                        baseline_release_slug="gha-987-1-" + "9" * 12,
                        baseline_archive_sha256="8" * 64,
                        baseline_receipt_sha256="7" * 64,
                        baseline_compatibility_receipt_sha256="6" * 64,
                        _allow_anchored_historical_closed_digest=True,
                        _historical_unit_config_tools_dir=receipt.INCIDENT_C968_TOOLS_DIR,
                    )

    def _active_release_reconciliation_binds_exact_run_and_is_read_only(self) -> None:
        def healthy_unit_state(unit: str, _properties: tuple[str, ...]) -> dict[str, str]:
            if unit in {"deadlock-api.service", "deadlock-web.service", "deadlock-worker.service"}:
                return {"Id": unit, "ActiveState": "active", "SubState": "running", "UnitFileState": "enabled"}
            if unit.endswith(".timer"):
                if unit == "deadlock-offsite-backup.timer":
                    return {"Id": unit, "ActiveState": "inactive", "SubState": "dead", "UnitFileState": "disabled"}
                return {"Id": unit, "ActiveState": "active", "SubState": "waiting", "UnitFileState": "enabled"}
            return {
                "Id": unit, "ActiveState": "inactive", "SubState": "dead", "UnitFileState": "static",
                "Result": "success", "ExecMainCode": "1", "ExecMainStatus": "0",
            }

        with mock.patch.object(systemd_state, "_fixed_show", side_effect=healthy_unit_state):
            systemd_state.validate_candidate_unit_runtime_state()
        with mock.patch.object(
            systemd_state, "_fixed_show",
            side_effect=lambda unit, properties: (
                {**healthy_unit_state(unit, properties), "UnitFileState": "disabled"}
                if unit == "deadlock-api.service" else healthy_unit_state(unit, properties)
            ),
        ), self.assertRaisesRegex(systemd_state.StateError, "candidate runtime service state is unsupported"):
            systemd_state.validate_candidate_unit_runtime_state()

        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            app = Path(temporary) / "platform"
            release_lock = Path(temporary) / "release.lock"
            retained_lock = Path(temporary) / "retained-load.lock"
            for lock_path in (release_lock, retained_lock):
                lock_path.write_bytes(b"")
                lock_path.chmod(0o600)
            shared = app / "shared"
            releases = app / "releases"
            candidate_slug = RELEASE_SLUG
            baseline_sha = "9" * 40
            baseline_slug = "gha-789-1-" + baseline_sha[:12]
            candidate_path = releases / candidate_slug
            baseline_path = releases / baseline_slug
            (shared / "candidate-acceptance" / candidate_slug).mkdir(parents=True, mode=0o700)
            candidate_path.mkdir(parents=True, mode=0o755)
            baseline_path.mkdir(parents=True, mode=0o755)
            (shared / "candidate-acceptance" / baseline_slug).mkdir(parents=True, mode=0o700)
            candidate_manifest = _bytes({"source_git_commit": SOURCE_SHA, "release_slug": candidate_slug})
            baseline_manifest = _bytes({"source_git_commit": baseline_sha, "release_slug": baseline_slug})
            for path, raw in (
                (candidate_path / "RELEASE.json", candidate_manifest),
                (baseline_path / "RELEASE.json", baseline_manifest),
            ):
                path.write_bytes(raw)
                path.chmod(0o644)
            candidate_raw = _bytes(_candidate_receipt())
            candidate_digest = hashlib.sha256(candidate_raw).hexdigest()
            candidate_receipt_path = shared / "candidate-acceptance" / candidate_slug / f"{candidate_digest}.json"
            candidate_receipt_path.write_bytes(candidate_raw)
            candidate_receipt_path.chmod(0o600)
            opened = shared / ".release-public-gate.json"
            proof = shared / ".candidate-host-gate.json"
            opened.write_bytes(b'{"state":"opened"}\n')
            proof.write_bytes(b'{"status":"passed"}\n')
            opened.chmod(0o600)
            proof.chmod(0o600)
            baseline_archive = "8" * 64
            baseline_receipt = "7" * 64
            compatibility = "6" * 64
            expected_pointer = (1, 2, 3, 4, "target")
            gate_module = {
                "_origin_certificate_der": lambda: b"certificate",
                "_https_response": lambda _address, route, _certificate: (
                    (200, b'{"status":"ok","service":"deadlock-platform-api"}', {"content-type":"application/json"})
                    if route.endswith("/health/ready") else
                    (200, b"ok", {"content-type":"text/plain"})
                    if route.endswith("/health/live") else
                    (200, b"<html></html>", {"content-type":"text/html"})
                ),
            }
            systemd_module = {
                "candidate_unit_config_digest": lambda _app_dir, *, stable_policy=False: "9" * 64,
                "validate_candidate_unit_runtime_state": lambda: None,
            }
            def trusted_helper(path: str) -> dict[str, object]:
                if path.endswith("platform_nginx_public_gate.py"):
                    return gate_module
                if path.endswith("platform_release_systemd_state.py"):
                    return systemd_module
                raise AssertionError("unexpected helper path")
            before_bytes = {
                path: path.read_bytes()
                for path in (opened, proof, candidate_receipt_path, release_lock, retained_lock)
            }
            verification = {
                "app_dir": app, "source_sha": SOURCE_SHA, "release_slug": candidate_slug,
                "release_json_sha256": hashlib.sha256(candidate_manifest).hexdigest(),
                "archive_sha256": ARCHIVE_SHA, "candidate_receipt_sha256": candidate_digest,
                "baseline_source_sha": baseline_sha, "baseline_release_slug": baseline_slug,
                "baseline_release_json_sha256": hashlib.sha256(baseline_manifest).hexdigest(),
                "baseline_archive_sha256": baseline_archive, "baseline_receipt_sha256": baseline_receipt,
                "baseline_compatibility_receipt_sha256": compatibility,
                "run_id": "123", "run_attempt": "2", "classifier_run_id": "789",
                "classifier_run_attempt": "1",
            }
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                mock.patch.object(receipt, "_stable_release_pointer", return_value=expected_pointer) as verify_pointer,
                mock.patch.object(receipt, "verify_opened_gate", return_value={
                    "operation_id": "a" * 32, "candidate_unit_config_sha256": "9" * 64,
                }),
                mock.patch.object(receipt.runpy, "run_path", side_effect=trusted_helper),
            ):
                result = receipt.verify_active_release(**verification)
            self.assertEqual(result["status"], "opened_release_verified")
            self.assertIs(result["write_performed"], False)
            self.assertEqual(result["operation_id"], "a" * 32)
            self.assertEqual({path: path.read_bytes() for path in before_bytes}, before_bytes)
            self.assertEqual(verify_pointer.call_count, 4)
            self.assertEqual(verify_pointer.call_args_list[0].args[:2], (app / "current", candidate_path))
            self.assertEqual(verify_pointer.call_args_list[1].args[:2], (app / "previous", baseline_path))
            self.assertEqual(verify_pointer.call_args_list[2].args[:2], (app / "current", candidate_path))
            self.assertEqual(verify_pointer.call_args_list[3].args[:2], (app / "previous", baseline_path))

            for active_lock in (release_lock, retained_lock):
                lock_holder = subprocess.Popen(
                    [
                        sys.executable, "-I", "-c",
                        "import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_RDONLY); "
                        "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); "
                        "print('locked', flush=True); sys.stdin.readline(); os.close(fd)",
                        str(active_lock),
                    ],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    self.assertEqual(lock_holder.stdout.readline(), "locked\n")
                    with (
                        mock.patch.object(receipt, "APP_DIR", app),
                        mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                        mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                        mock.patch.object(receipt.os, "geteuid", return_value=0),
                        self.assertRaisesRegex(receipt.ReceiptError, "active_release_lock_busy"),
                    ):
                        receipt.verify_active_release(**verification)
                finally:
                    if lock_holder.stdin is not None:
                        lock_holder.stdin.write("release\n")
                        lock_holder.stdin.flush()
                        lock_holder.stdin.close()
                    self.assertEqual(lock_holder.wait(timeout=5), 0)
                    if lock_holder.stdout is not None:
                        lock_holder.stdout.close()
                    if lock_holder.stderr is not None:
                        lock_holder.stderr.close()

            wrong_attempt = {**verification, "run_attempt": "3"}
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                mock.patch.object(receipt, "_stable_release_pointer", return_value=expected_pointer),
                mock.patch.object(receipt, "verify_opened_gate", return_value={
                    "operation_id": "a" * 32, "candidate_unit_config_sha256": "9" * 64,
                }),
                mock.patch.object(receipt.runpy, "run_path", side_effect=trusted_helper),
                self.assertRaisesRegex(receipt.ReceiptError, "active_release_verification_expected_identity_invalid"),
            ):
                receipt.verify_active_release(**wrong_attempt)

            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                mock.patch.object(receipt, "_stable_release_pointer", return_value=expected_pointer),
                self.assertRaisesRegex(receipt.ReceiptError, "active_release_manifest_digest_invalid"),
            ):
                receipt.verify_active_release(**{
                    **verification, "release_json_sha256": "4" * 64,
                })

            pending = shared / ".release-operation.json"
            pending.write_bytes(b"{}\n")
            pending.chmod(0o600)
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                mock.patch.object(receipt, "_stable_release_pointer", return_value=expected_pointer),
                self.assertRaisesRegex(receipt.ReceiptError, "active_release_transaction_pending"),
            ):
                receipt.verify_active_release(**verification)
            pending.unlink()

            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                mock.patch.object(receipt, "_stable_release_pointer", return_value=expected_pointer),
                mock.patch.object(receipt, "verify_opened_gate", return_value={
                    "operation_id": "a" * 32, "candidate_unit_config_sha256": "9" * 64,
                }),
                mock.patch.object(receipt.runpy, "run_path", side_effect=trusted_helper),
                self.assertRaisesRegex(receipt.ReceiptError, "active_release_http_health_invalid"),
            ):
                gate_module["_https_response"] = lambda *_args: (503, b"", {})
                receipt.verify_active_release(**verification)

    def _active_release_reconciliation_rejects_other_workflow_attempt(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            app = Path(temporary) / "platform"
            release_lock = Path(temporary) / "release.lock"
            retained_lock = Path(temporary) / "retained-load.lock"
            for lock_path in (release_lock, retained_lock):
                lock_path.write_bytes(b"")
                lock_path.chmod(0o600)
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                self.assertRaisesRegex(receipt.ReceiptError, "active_release_verification_expected_identity_invalid"),
            ):
                receipt.verify_active_release(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                    release_json_sha256="4" * 64, archive_sha256=ARCHIVE_SHA,
                    candidate_receipt_sha256="5" * 64, baseline_source_sha="9" * 40,
                    baseline_release_slug="gha-789-1-" + "9" * 12,
                    baseline_release_json_sha256="4" * 64, baseline_archive_sha256="8" * 64,
                    baseline_receipt_sha256="7" * 64,
                    baseline_compatibility_receipt_sha256="6" * 64,
                    run_id="123", run_attempt="3", classifier_run_id="789", classifier_run_attempt="1",
                )

    def _active_release_reconciliation_projects_retained_receipts(
        self, *, baseline_schema2: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            root = Path(temporary)
            app = root / "platform"
            shared = app / "shared"
            candidate_slug = RELEASE_SLUG
            baseline_sha = "9" * 40
            baseline_slug = "gha-789-1-" + baseline_sha[:12]
            candidate_path = app / "releases" / candidate_slug
            baseline_path = app / "releases" / baseline_slug
            candidate_path.mkdir(parents=True)
            baseline_path.mkdir(parents=True)
            (shared / "candidate-acceptance" / candidate_slug).mkdir(parents=True, mode=0o700)
            (shared / "candidate-acceptance" / baseline_slug).mkdir(parents=True, mode=0o700)
            candidate_manifest = _bytes({"source_git_commit": SOURCE_SHA, "release_slug": candidate_slug})
            baseline_manifest = _bytes({"source_git_commit": baseline_sha, "release_slug": baseline_slug})
            for path, raw in (
                (candidate_path / "RELEASE.json", candidate_manifest),
                (baseline_path / "RELEASE.json", baseline_manifest),
            ):
                path.write_bytes(raw)
                path.chmod(0o644)
            (app / "current").symlink_to(candidate_path)
            (app / "previous").symlink_to(baseline_path)

            candidate_raw = _bytes(_candidate_receipt())
            candidate_digest = hashlib.sha256(candidate_raw).hexdigest()
            candidate_receipt_path = shared / "candidate-acceptance" / candidate_slug / f"{candidate_digest}.json"
            candidate_receipt_path.write_bytes(candidate_raw)
            candidate_receipt_path.chmod(0o600)
            baseline_value = {
                **_candidate_receipt(),
                "source_sha": baseline_sha,
                "release_slug": baseline_slug,
                "artifact_sha256": "8" * 64,
                "workflow_run_id": "789",
                "workflow_run_attempt": "1",
                "classifier_run_id": "789",
                "classifier_run_attempt": "1",
            }
            if baseline_schema2:
                baseline_value.update({
                    "schema_version": 2,
                    "database_oid": 16384,
                    "database_binding_sha256": "a" * 64,
                })
            baseline_raw = _bytes(baseline_value)
            baseline_digest = hashlib.sha256(baseline_raw).hexdigest()
            baseline_receipt_path = shared / "candidate-acceptance" / baseline_slug / f"{baseline_digest}.json"
            baseline_receipt_path.write_bytes(baseline_raw)
            baseline_receipt_path.chmod(0o600)
            compatibility_digest = "6" * 64
            gate_path = shared / ".release-public-gate.json"
            gate_path.write_bytes(_bytes({
                "state": "opened",
                "candidate_source_sha": SOURCE_SHA,
                "candidate_release": str(candidate_path),
                "candidate_artifact_sha256": ARCHIVE_SHA,
                "candidate_ci_receipt_sha256": candidate_digest,
                "baseline_ci_receipt_sha256": baseline_digest,
                "baseline_compatibility_receipt_sha256": compatibility_digest,
            }))
            gate_path.chmod(0o600)

            release_lock = root / "release.lock"
            retained_lock = root / "retained-load.lock"
            for lock_path in (release_lock, retained_lock):
                lock_path.write_bytes(b"")
                lock_path.chmod(0o600)
            before = {
                path: path.read_bytes()
                for path in (gate_path, candidate_path / "RELEASE.json", baseline_path / "RELEASE.json",
                             candidate_receipt_path, baseline_receipt_path)
            }
            expected_projection = {
                "app_dir": app,
                "source_sha": SOURCE_SHA,
                "release_slug": candidate_slug,
                "release_json_sha256": hashlib.sha256(candidate_manifest).hexdigest(),
                "archive_sha256": ARCHIVE_SHA,
                "candidate_receipt_sha256": candidate_digest,
                "baseline_source_sha": baseline_sha,
                "baseline_release_slug": baseline_slug,
                "baseline_release_json_sha256": hashlib.sha256(baseline_manifest).hexdigest(),
                "baseline_archive_sha256": "8" * 64,
                "baseline_receipt_sha256": baseline_digest,
                "baseline_compatibility_receipt_sha256": compatibility_digest,
                "run_id": "123",
                "run_attempt": "2",
                "classifier_run_id": "789",
                "classifier_run_attempt": "1",
            }
            core_result = {
                "schema": 1,
                "status": "opened_release_verified",
                "source_sha": SOURCE_SHA,
                "release_slug": candidate_slug,
                "operation_id": "a" * 32,
                "opened_receipt_sha256": "b" * 64,
                "host_proof_sha256": "c" * 64,
                "write_performed": False,
            }
            with (
                mock.patch.object(receipt, "APP_DIR", app),
                mock.patch.object(receipt, "RELEASE_LOCK_PATH", release_lock),
                mock.patch.object(receipt, "RETAINED_LOAD_LOCK_PATH", retained_lock),
                mock.patch.object(receipt.os, "geteuid", return_value=0),
                mock.patch.object(receipt, "_verify_active_release_under_lock", return_value=core_result) as verify,
            ):
                result = receipt.verify_active_release_from_receipts(
                    app_dir=app, source_sha=SOURCE_SHA, release_slug=candidate_slug,
                    run_id="123", run_attempt="2",
                )
                self.assertEqual(verify.call_args.kwargs, expected_projection)
                self.assertIs(result["workflow_conclusion_attested"], False)
                self.assertEqual(result["status"], "opened_release_verified")
                self.assertEqual({path: path.read_bytes() for path in before}, before)
                cli_output = io.StringIO()
                with (
                    mock.patch.object(receipt, "verify_active_release_from_receipts", return_value=result),
                    redirect_stdout(cli_output),
                ):
                    cli_status = receipt.main([
                        "verify-active-release-from-receipts",
                        "--app-dir", str(app),
                        "--expected-source-sha", SOURCE_SHA,
                        "--expected-release-slug", candidate_slug,
                        "--expected-run-id", "123",
                        "--expected-run-attempt", "2",
                    ])
                self.assertEqual(cli_status, 0)
                self.assertEqual(json.loads(cli_output.getvalue()), result)
                verify.reset_mock()
                with self.assertRaisesRegex(receipt.ReceiptError, "active_release_verification_expected_identity_invalid"):
                    receipt.verify_active_release_from_receipts(
                        app_dir=app, source_sha=SOURCE_SHA, release_slug=candidate_slug,
                        run_id="123", run_attempt="3",
                    )
                verify.assert_not_called()

    def test_baseline_compatibility_proof_is_private_content_addressed_and_bound_to_both_archives(self) -> None:
        baseline_archive = {
            "source_sha": "9" * 40, "release_slug": "gha-987-1-" + "9" * 12,
            "artifact_sha256": "6" * 64, "release_json_sha256": "5" * 64,
            "outer_artifact_id": "654", "outer_artifact_digest": "sha256:" + "4" * 64,
            "run_id": "987", "run_attempt": "1",
        }
        candidate_archive = {
            "source_sha": SOURCE_SHA, "release_slug": RELEASE_SLUG,
            "artifact_sha256": ARCHIVE_SHA, "release_json_sha256": "3" * 64,
            "outer_artifact_id": "456", "outer_artifact_digest": OUTER_DIGEST,
            "run_id": "123", "run_attempt": "2",
        }
        value, digest = _baseline_compatibility_receipt(baseline_archive, candidate_archive)
        raw = _bytes(value)
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True, mode=0o750)
            with mock.patch.object(receipt, "APP_DIR", app), mock.patch.object(receipt.os, "geteuid", return_value=0):
                result = receipt.verify_and_store_baseline_compatibility(
                    app_dir=app, raw=raw, receipt_sha256=digest,
                    baseline=baseline_archive, candidate=candidate_archive,
                )
                same = receipt.verify_and_store_baseline_compatibility(
                    app_dir=app, raw=raw, receipt_sha256=digest,
                    baseline=baseline_archive, candidate=candidate_archive,
                )
                changed = dict(candidate_archive, artifact_sha256="7" * 64)
                with self.assertRaisesRegex(receipt.ReceiptError, "identity_binding_invalid"):
                    receipt.verify_and_store_baseline_compatibility(
                        app_dir=app, raw=raw, receipt_sha256=digest,
                        baseline=baseline_archive, candidate=changed,
                    )
                changed_head = copy.deepcopy(value)
                changed_head["alembic"]["candidate_head"] = "revision_2"
                changed_head_raw = _bytes(changed_head)
                with self.assertRaisesRegex(receipt.ReceiptError, "alembic_binding_invalid"):
                    receipt.verify_and_store_baseline_compatibility(
                        app_dir=app, raw=changed_head_raw,
                        receipt_sha256=hashlib.sha256(changed_head_raw).hexdigest(),
                        baseline=baseline_archive, candidate=candidate_archive, persist=False,
                    )
            self.assertEqual(result, same)
            self.assertEqual(result["path"], str(shared / "baseline-compatibility" / baseline_archive["release_slug"] / f"{digest}.json"))
            stored = Path(result["path"])
            self.assertEqual(stored.read_bytes(), raw)
            self.assertEqual(stat.S_IMODE(stored.stat().st_mode), 0o600)
            self.assertEqual(stored.stat().st_uid, 0)

    def test_baseline_migration_compatibility_binds_direct_child_runtime_and_same_database(self) -> None:
        (
            baseline_archive, baseline_receipt_sha, candidate_archive,
            _baseline_receipt, baseline_raw, compatibility, compatibility_sha,
        ) = _baseline_compatibility_v2_fixture()
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True, mode=0o750)
            receipt._persist(
                baseline_raw, store_dir=shared, slug=str(baseline_archive["release_slug"]),
                digest=baseline_receipt_sha,
            )
            raw = _bytes(compatibility)
            with mock.patch.object(receipt, "APP_DIR", app), mock.patch.object(receipt.os, "geteuid", return_value=0):
                stored = receipt.verify_and_store_baseline_compatibility(
                    app_dir=app, raw=raw, receipt_sha256=compatibility_sha,
                    baseline=baseline_archive, candidate=candidate_archive,
                )
                self.assertEqual(
                    stored["path"],
                    str(shared / "baseline-compatibility" / str(baseline_archive["release_slug"])
                        / f"{compatibility_sha}.json"),
                )

                bad_binding = copy.deepcopy(compatibility)
                bad_binding["runtime"]["postgres_service_id_sha256"] = "8" * 64
                bad_binding["runtime_proof_sha256"] = hashlib.sha256(_bytes(bad_binding["runtime"])).hexdigest()
                bad_binding_raw = _bytes(bad_binding)
                with self.assertRaisesRegex(receipt.ReceiptError, "database_binding_invalid"):
                    receipt.verify_and_store_baseline_compatibility(
                        app_dir=app, raw=bad_binding_raw,
                        receipt_sha256=hashlib.sha256(bad_binding_raw).hexdigest(),
                        baseline=baseline_archive, candidate=candidate_archive, persist=False,
                    )

                bad_parent = copy.deepcopy(compatibility)
                bad_parent["alembic"]["added_revision"]["down_revision"] = ["older_revision"]
                bad_parent_raw = _bytes(bad_parent)
                with self.assertRaisesRegex(receipt.ReceiptError, "direct_child_invalid"):
                    receipt.verify_and_store_baseline_compatibility(
                        app_dir=app, raw=bad_parent_raw,
                        receipt_sha256=hashlib.sha256(bad_parent_raw).hexdigest(),
                        baseline=baseline_archive, candidate=candidate_archive, persist=False,
                    )

                bad_oid = copy.deepcopy(compatibility)
                bad_oid["runtime"]["database_oid"] += 1
                bad_oid["runtime"]["database_binding_sha256"] = candidate_baseline.compute_database_binding_sha256(
                    workflow_run_id="3000", workflow_run_attempt="1",
                    job_id="baseline-candidate-acceptance",
                    postgres_service_id_sha256=bad_oid["runtime"]["postgres_service_id_sha256"],
                    database_name="platformdb_test", database_schema="platform",
                    database_oid=bad_oid["runtime"]["database_oid"],
                )
                bad_oid["runtime_proof_sha256"] = hashlib.sha256(_bytes(bad_oid["runtime"])).hexdigest()
                bad_oid_raw = _bytes(bad_oid)
                with self.assertRaisesRegex(receipt.ReceiptError, "candidate_receipt_database_binding_invalid"):
                    receipt.verify_and_store_baseline_compatibility(
                        app_dir=app, raw=bad_oid_raw,
                        receipt_sha256=hashlib.sha256(bad_oid_raw).hexdigest(),
                        baseline=baseline_archive, candidate=candidate_archive, persist=False,
                    )

    def test_candidate_receipt_v2_database_binding_is_closed_to_baseline_envelopes(self) -> None:
        value = _candidate_receipt()
        value["schema_version"] = 2
        value["database_oid"] = 16384
        value["database_binding_sha256"] = "a" * 64
        raw = _bytes(value)
        with self.assertRaisesRegex(receipt.ReceiptError, "fields_invalid"):
            receipt.validate_receipt(raw, expected=_expected_for(raw))
        validated = receipt.validate_receipt(
            raw, expected=_expected_for(raw), allow_database_binding=True,
        )
        self.assertEqual(validated["database_oid"], 16384)
        with self.assertRaisesRegex(receipt.ReceiptError, "fields_invalid"):
            receipt.validate_receipt(raw, expected=_expected_for(raw), allow_database_binding=False)
        for field, invalid in (("database_oid", True), ("database_binding_sha256", "bad")):
            changed = dict(value)
            changed[field] = invalid
            changed_raw = _bytes(changed)
            with self.subTest(field=field), self.assertRaises(receipt.ReceiptError):
                receipt.validate_receipt(changed_raw, expected=_expected_for(changed_raw))

    def test_baseline_v2_receipt_cli_store_requires_exact_database_binding(self) -> None:
        (
            baseline_archive, _baseline_receipt_sha, _candidate_archive,
            baseline_receipt, baseline_raw, _compatibility, _compatibility_sha,
        ) = _baseline_compatibility_v2_fixture()
        expected = _expected_for(
            baseline_raw,
            source_sha=str(baseline_archive["source_sha"]),
            release_slug=str(baseline_archive["release_slug"]),
            archive_sha256=str(baseline_archive["artifact_sha256"]),
            outer_artifact_id=str(baseline_archive["outer_artifact_id"]),
            outer_artifact_digest=str(baseline_archive["outer_artifact_digest"]),
            archive_origin_run_id=str(baseline_archive["run_id"]),
            archive_origin_run_attempt=str(baseline_archive["run_attempt"]),
            workflow_run_id=str(baseline_receipt["workflow_run_id"]),
            workflow_run_attempt=str(baseline_receipt["workflow_run_attempt"]),
            classifier_run_id=str(baseline_receipt["classifier_run_id"]),
            classifier_run_attempt=str(baseline_receipt["classifier_run_attempt"]),
            security_provenance_digest=str(baseline_receipt["security_provenance_digest"]),
            baseline_proof_digest="none",
        )
        database_oid = int(baseline_receipt["database_oid"])
        database_binding_sha256 = str(baseline_receipt["database_binding_sha256"])

        def invoke(
            command: str, *, expected_oid: int, expected_binding: str,
        ) -> tuple[int, str, bytes | None, bool]:
            with tempfile.TemporaryDirectory(dir="/root") as temporary:
                app = Path(temporary) / "platform"
                (app / "shared").mkdir(parents=True, mode=0o755)
                arguments = [
                    command,
                    "--app-dir", str(app),
                    "--expected-source-sha", expected["source_sha"],
                    "--expected-release-slug", expected["release_slug"],
                    "--expected-archive-sha256", expected["archive_sha256"],
                    "--expected-outer-artifact-id", expected["outer_artifact_id"],
                    "--expected-outer-artifact-digest", expected["outer_artifact_digest"],
                    "--expected-archive-origin-run-id", expected["archive_origin_run_id"],
                    "--expected-archive-origin-run-attempt", expected["archive_origin_run_attempt"],
                    "--expected-workflow-run-id", expected["workflow_run_id"],
                    "--expected-workflow-run-attempt", expected["workflow_run_attempt"],
                    "--expected-classifier-run-id", expected["classifier_run_id"],
                    "--expected-classifier-run-attempt", expected["classifier_run_attempt"],
                    "--expected-security-provenance-digest", expected["security_provenance_digest"],
                    "--expected-baseline-proof-digest", expected["baseline_proof_digest"],
                    "--expected-candidate-receipt-sha256", expected["candidate_receipt_sha256"],
                ]
                if command == "verify-and-store-baseline-stdin":
                    arguments.extend([
                        "--expected-database-oid", str(expected_oid),
                        "--expected-database-binding-sha256", expected_binding,
                    ])
                output = io.StringIO()
                with (
                    mock.patch.object(receipt, "APP_DIR", app),
                    mock.patch.object(receipt.os, "geteuid", return_value=0),
                    mock.patch.object(receipt.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(baseline_raw))),
                    redirect_stdout(output), redirect_stderr(io.StringIO()),
                ):
                    status = receipt.main(arguments)
                output_text = output.getvalue()
                stored_path = Path(json.loads(output_text)["path"]) if status == 0 else None
                stored_bytes = stored_path.read_bytes() if stored_path is not None else None
                store_created = (app / "shared" / "candidate-acceptance").exists()
                return status, output_text, stored_bytes, store_created

        status, output, stored_bytes, store_created = invoke(
            "verify-and-store-baseline-stdin",
            expected_oid=database_oid,
            expected_binding=database_binding_sha256,
        )
        self.assertEqual(status, 0)
        stored = json.loads(output)
        expected_path = (
            f"/platform/shared/candidate-acceptance/{baseline_archive['release_slug']}"
            f"/{hashlib.sha256(baseline_raw).hexdigest()}.json"
        )
        self.assertTrue(stored["path"].endswith(expected_path))
        self.assertEqual(stored_bytes, baseline_raw)
        self.assertTrue(store_created)

        for expected_oid, expected_binding in (
            (database_oid + 1, database_binding_sha256),
            (database_oid, "f" * 64),
        ):
            with self.subTest(expected_oid=expected_oid, expected_binding=expected_binding[:8]):
                status, output, stored_bytes, store_created = invoke(
                    "verify-and-store-baseline-stdin",
                    expected_oid=expected_oid,
                    expected_binding=expected_binding,
                )
                self.assertEqual(status, 1)
                self.assertEqual(output, "")
                self.assertIsNone(stored_bytes)
                self.assertFalse(store_created)

        status, output, stored_bytes, store_created = invoke(
            "verify-and-store-stdin",
            expected_oid=database_oid,
            expected_binding=database_binding_sha256,
        )
        self.assertEqual(status, 1)
        self.assertEqual(output, "")
        self.assertIsNone(stored_bytes)
        self.assertFalse(store_created)

    def test_deploy_receipt_artifact_digests_normalize_both_verified_envelopes(self) -> None:
        normalize, workflow = _workflow_receipt_artifact_digest_normalizer()
        observed = {
            "candidate_gate": (
                "3e8610563de1db1561655605ca126a349a878c34fe8a01494bd382a349f6c37b",
                "CANDIDATE_GATE_RECEIPT_ARTIFACT_DIGEST",
                "candidate-gate-proof/artifact-metadata.json",
            ),
            "baseline_candidate_gate": (
                "a64fcf16bc6ee6a69b4b790ae7e14705395d5037c8811ae8ecbeac80371f28e6",
                "BASELINE_CANDIDATE_GATE_RECEIPT_ARTIFACT_DIGEST",
                "baseline-candidate-gate-proof/artifact-metadata.json",
            ),
        }
        for slot, (raw_digest, env_name, metadata_path) in observed.items():
            self.assertRegex(
                workflow,
                rf'"receipt_artifact_digest": _normalise_receipt_artifact_digest\(\s*os\.environ\["{env_name}"\]',
            )
            self.assertIn(metadata_path, workflow)
            expected = f"sha256:{raw_digest}"
            with tempfile.TemporaryDirectory() as temporary:
                metadata = Path(temporary) / f"{slot}.json"
                metadata.write_text(json.dumps({"digest": expected}), encoding="ascii")
                self.assertEqual(normalize(raw_digest, metadata, slot), expected)
                self.assertEqual(normalize(expected, metadata, slot), expected)
                encoded = json.dumps(
                    {"digest": expected, "description": "Проверка"}, ensure_ascii=False,
                ).encode("utf-8")
                metadata.write_bytes(encoded)
                self.assertEqual(normalize(raw_digest, metadata, slot), expected)
                wrong = next(value[0] for other_slot, value in observed.items() if other_slot != slot)
                for bad in ("", raw_digest.upper(), f"sha256:sha256:{raw_digest}", "g" * 64, wrong):
                    with self.subTest(slot=slot, bad=bad), self.assertRaises(SystemExit):
                        normalize(bad, metadata, slot)
                metadata.write_bytes(encoded.replace("П".encode("utf-8"), b"\xff"))
                with self.assertRaisesRegex(SystemExit, "receipt artifact metadata is unavailable"):
                    normalize(raw_digest, metadata, slot)

    def test_runtime_deploy_binds_target_and_baseline_archive_slots_separately(self) -> None:
        target_sha = "a" * 40
        target_slug = "gha-123-2-" + target_sha[:12]
        baseline_sha = "87547df2abd4aa06a07f4dd4b4f730e9912707e1"
        baseline_slug = "gha-987-1-" + baseline_sha[:12]
        qa_run_id, qa_attempt = "37120000000", "1"
        classifier_id, classifier_attempt = "789", "1"
        security_digest = "d" * 64
        target_release_json_sha256 = "8" * 64
        baseline_release_json_sha256 = "9" * 64
        target_gate = _gate_envelope(
            source_sha=target_sha, release_slug=target_slug, archive_sha256="b" * 64,
            outer_id="456", outer_digest="sha256:" + "c" * 64,
            origin_run_id="123", origin_attempt="2", qa_run_id=qa_run_id,
            qa_attempt=qa_attempt, classifier_run_id=classifier_id,
            classifier_attempt=classifier_attempt, security_digest=security_digest,
            baseline_proof_digest="none",
        )
        target_gate["archive_origin"]["release_json_sha256"] = target_release_json_sha256
        baseline_gate = _gate_envelope(
            source_sha=baseline_sha, release_slug=baseline_slug, archive_sha256="6" * 64,
            outer_id="654", outer_digest="sha256:" + "5" * 64,
            origin_run_id="987", origin_attempt="1", qa_run_id=qa_run_id,
            qa_attempt=qa_attempt, classifier_run_id=classifier_id,
            classifier_attempt=classifier_attempt, security_digest=security_digest,
            baseline_proof_digest="none",
        )
        baseline_gate["archive_origin"]["release_json_sha256"] = baseline_release_json_sha256
        baseline = {
            "schema": 1,
            "source_sha": baseline_sha,
            "release_slug": baseline_slug,
            "release_json_sha256": baseline_release_json_sha256,
            "current_link_dev": 7,
            "current_link_ino": 8,
            "release_dev": 7,
            "release_ino": 9,
            "pending_operation": False,
        }
        host_tools = {
            "schema": "1", "target_sha": target_sha, "host_tools_sha": "b" * 40,
            "artifact_id": "123456", "artifact_name": "platform-host-tools-bundle-123456-2",
            "artifact_size": "4096", "artifact_digest": "c" * 64,
            "bundle_sha256": "d" * 64, "manifest_sha256": "e" * 64,
            "capabilities_sha256": "f" * 64, "files_contract_sha256": "0" * 64,
            "modes_contract_sha256": "1" * 64,
            "producer_workflow_path": input_guard.HOST_TOOLS_PRODUCER_WORKFLOW_PATH,
            "source_ref": "refs/heads/dev", "source_digest": target_sha,
            "producer_run_id": "123456", "producer_run_attempt": "2",
            "producer_job_id": "123457",
        }
        compatibility, compatibility_sha = _baseline_compatibility_receipt(
            baseline_gate["archive_origin"], target_gate["archive_origin"],
        )
        payload = {
            "schema": 6, "mode": "deploy", "runtime_profile": "baseline",
            "release_slug": target_slug, "target_sha": target_sha,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-37120000000-1",
            "classifier_run_id": classifier_id,
            "classifier_run_attempt": classifier_attempt,
            "web_compression": "enabled", "host_tools": host_tools,
            "baseline_identity": baseline, "candidate_gate": target_gate,
            "baseline_candidate_gate": baseline_gate,
            "security_provenance_digest": security_digest,
            "baseline_runtime_proof_digest": "none",
            "baseline_compatibility_receipt": compatibility,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
        }
        validated = input_guard.validate_deployment_payload(payload)
        self.assertEqual(validated["candidate_gate"]["receipt"]["source_sha"], target_sha)
        self.assertEqual(validated["baseline_candidate_gate"]["receipt"]["source_sha"], baseline_sha)
        self.assertEqual(validated["candidate_gate"]["archive_origin"]["run_id"], "123")
        self.assertEqual(validated["baseline_candidate_gate"]["archive_origin"]["run_id"], "987")
        self.assertEqual(validated["baseline_compatibility_receipt_sha256"], compatibility_sha)

        for slot, field, bad in (
            ("candidate_gate", "receipt_sha256", "0" * 64),
            ("candidate_gate", "receipt_artifact_digest", "sha256:bad"),
            ("baseline_candidate_gate", "archive_origin", {"run_id": "987"}),
            ("baseline_compatibility_receipt_sha256", None, "0" * 64),
        ):
            invalid = dict(payload)
            if field is None:
                invalid[slot] = bad
            else:
                invalid[slot] = {**payload[slot], field: bad}
            with self.subTest(slot=slot, field=field), self.assertRaises(input_guard.WorkflowInputError):
                input_guard.validate_deployment_payload(invalid)

    def test_runtime_deploy_accepts_schema2_only_for_exact_migration_baseline_proof(self) -> None:
        (
            baseline_archive, baseline_receipt_sha, candidate_archive,
            baseline_receipt, _baseline_raw, compatibility, compatibility_sha,
        ) = _baseline_compatibility_v2_fixture()
        target_sha = str(candidate_archive["source_sha"])
        target_slug = str(candidate_archive["release_slug"])
        baseline_sha = str(baseline_archive["source_sha"])
        baseline_slug = str(baseline_archive["release_slug"])
        qa_run_id, qa_attempt = "3000", "1"
        classifier_id, classifier_attempt = "789", "1"
        security_digest = "d" * 64
        target_gate = _gate_envelope(
            source_sha=target_sha, release_slug=target_slug,
            archive_sha256=str(candidate_archive["artifact_sha256"]),
            outer_id=str(candidate_archive["outer_artifact_id"]),
            outer_digest=str(candidate_archive["outer_artifact_digest"]),
            origin_run_id=str(candidate_archive["run_id"]), origin_attempt=str(candidate_archive["run_attempt"]),
            qa_run_id=qa_run_id, qa_attempt=qa_attempt, classifier_run_id=classifier_id,
            classifier_attempt=classifier_attempt, security_digest=security_digest,
            baseline_proof_digest="none",
        )
        baseline_gate = _gate_envelope(
            source_sha=baseline_sha, release_slug=baseline_slug,
            archive_sha256=str(baseline_archive["artifact_sha256"]),
            outer_id=str(baseline_archive["outer_artifact_id"]),
            outer_digest=str(baseline_archive["outer_artifact_digest"]),
            origin_run_id=str(baseline_archive["run_id"]), origin_attempt=str(baseline_archive["run_attempt"]),
            qa_run_id=qa_run_id, qa_attempt=qa_attempt, classifier_run_id=classifier_id,
            classifier_attempt=classifier_attempt, security_digest=security_digest,
            baseline_proof_digest="none",
        )
        target_gate["archive_origin"]["release_json_sha256"] = candidate_archive["release_json_sha256"]
        baseline_gate["archive_origin"]["release_json_sha256"] = baseline_archive["release_json_sha256"]
        baseline_receipt_raw = _bytes(baseline_receipt)
        baseline_gate["receipt"] = baseline_receipt
        baseline_gate["receipt_sha256"] = baseline_receipt_sha
        self.assertEqual(hashlib.sha256(baseline_receipt_raw).hexdigest(), baseline_receipt_sha)
        baseline_identity = {
            "schema": 1, "source_sha": baseline_sha, "release_slug": baseline_slug,
            "release_json_sha256": baseline_archive["release_json_sha256"],
            "current_link_dev": 7, "current_link_ino": 8, "release_dev": 7,
            "release_ino": 9, "pending_operation": False,
        }
        host_tools = {
            "schema": "1", "target_sha": target_sha, "host_tools_sha": "b" * 40,
            "artifact_id": "123456", "artifact_name": "platform-host-tools-bundle-123456-2",
            "artifact_size": "4096", "artifact_digest": "c" * 64,
            "bundle_sha256": "d" * 64, "manifest_sha256": "e" * 64,
            "capabilities_sha256": "f" * 64, "files_contract_sha256": "0" * 64,
            "modes_contract_sha256": "1" * 64,
            "producer_workflow_path": input_guard.HOST_TOOLS_PRODUCER_WORKFLOW_PATH,
            "source_ref": "refs/heads/dev", "source_digest": target_sha,
            "producer_run_id": "123456", "producer_run_attempt": "2",
            "producer_job_id": "123457",
        }
        payload = {
            "schema": 6, "mode": "deploy", "runtime_profile": "baseline",
            "release_slug": target_slug, "target_sha": target_sha,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-37120000000-1",
            "classifier_run_id": classifier_id, "classifier_run_attempt": classifier_attempt,
            "web_compression": "enabled", "host_tools": host_tools,
            "baseline_identity": baseline_identity,
            "candidate_gate": target_gate, "baseline_candidate_gate": baseline_gate,
            "security_provenance_digest": security_digest,
            "baseline_runtime_proof_digest": "none",
            "baseline_compatibility_receipt": compatibility,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
        }
        validated = input_guard.validate_deployment_payload(payload)
        self.assertEqual(validated["baseline_compatibility_receipt"]["schema_version"], 2)
        self.assertEqual(
            validated["baseline_compatibility_receipt"]["runtime"]["baseline_acceptance_receipt_sha256"],
            baseline_gate["receipt_sha256"],
        )

        candidate_v2 = copy.deepcopy(payload)
        p_receipt = candidate_v2["candidate_gate"]["receipt"]
        p_receipt["schema_version"] = 2
        p_receipt["database_oid"] = 16384
        p_receipt["database_binding_sha256"] = "8" * 64
        p_receipt_raw = _bytes(p_receipt)
        candidate_v2["candidate_gate"]["receipt_sha256"] = hashlib.sha256(p_receipt_raw).hexdigest()
        with self.assertRaises(input_guard.WorkflowInputError):
            input_guard.validate_deployment_payload(candidate_v2)

        altered_binding = copy.deepcopy(payload)
        altered = altered_binding["baseline_compatibility_receipt"]
        altered["runtime"]["postgres_service_id_sha256"] = "9" * 64
        altered["runtime_proof_sha256"] = hashlib.sha256(_bytes(altered["runtime"])).hexdigest()
        altered_binding["baseline_compatibility_receipt_sha256"] = hashlib.sha256(_bytes(altered)).hexdigest()
        with self.assertRaises(input_guard.WorkflowInputError):
            input_guard.validate_deployment_payload(altered_binding)

        altered_attempt = copy.deepcopy(payload)
        attempt_compatibility = altered_attempt["baseline_compatibility_receipt"]
        self.assertIsInstance(attempt_compatibility, dict)
        attempt_runtime = attempt_compatibility["runtime"]
        self.assertIsInstance(attempt_runtime, dict)
        attempt_runtime["workflow_run_attempt"] = "2"
        attempt_runtime["database_binding_sha256"] = candidate_baseline.compute_database_binding_sha256(
            workflow_run_id=str(attempt_runtime["workflow_run_id"]), workflow_run_attempt="2",
            job_id=str(attempt_runtime["job_id"]),
            postgres_service_id_sha256=str(attempt_runtime["postgres_service_id_sha256"]),
            database_name=str(attempt_runtime["database_name"]),
            database_schema=str(attempt_runtime["database_schema"]),
            database_oid=int(attempt_runtime["database_oid"]),
        )
        attempt_compatibility["runtime_proof_sha256"] = hashlib.sha256(
            _bytes(attempt_runtime),
        ).hexdigest()
        altered_attempt["baseline_compatibility_receipt_sha256"] = hashlib.sha256(
            _bytes(attempt_compatibility),
        ).hexdigest()
        with self.assertRaises(input_guard.WorkflowInputError):
            input_guard.validate_deployment_payload(altered_attempt)

        altered_archive = copy.deepcopy(payload)
        archive_compatibility = altered_archive["baseline_compatibility_receipt"]
        self.assertIsInstance(archive_compatibility, dict)
        archive_runtime = archive_compatibility["runtime"]
        self.assertIsInstance(archive_runtime, dict)
        archive_runtime["candidate_archive_sha256"] = "7" * 64
        archive_compatibility["runtime_proof_sha256"] = hashlib.sha256(
            _bytes(archive_runtime),
        ).hexdigest()
        altered_archive["baseline_compatibility_receipt_sha256"] = hashlib.sha256(
            _bytes(archive_compatibility),
        ).hexdigest()
        with self.assertRaises(input_guard.WorkflowInputError):
            input_guard.validate_deployment_payload(altered_archive)

    def test_runtime_deploy_without_both_gate_slots_is_refused(self) -> None:
        # Legacy deployment-shaped inputs remain readable for preflight, but
        # app activation must carry both candidate and baseline acceptance.
        payload = {
            "schema": 3, "mode": "deploy", "runtime_profile": "baseline",
            "release_slug": "gha-123-1-aaaaaaaaaaaa", "target_sha": "a" * 40,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-123-1",
            "classifier_run_id": "123", "classifier_run_attempt": "1",
            "web_compression": "enabled",
            "host_tools": {
                "schema": "1", "target_sha": "a" * 40, "host_tools_sha": "b" * 40,
                "artifact_id": "123456", "artifact_name": "platform-host-tools-bundle-123456-2",
                "artifact_size": "4096", "artifact_digest": "c" * 64,
                "bundle_sha256": "d" * 64, "manifest_sha256": "e" * 64,
                "capabilities_sha256": "f" * 64, "files_contract_sha256": "0" * 64,
                "modes_contract_sha256": "1" * 64,
                "producer_workflow_path": input_guard.HOST_TOOLS_PRODUCER_WORKFLOW_PATH,
                "source_ref": "refs/heads/dev", "source_digest": "a" * 40,
                "producer_run_id": "123456", "producer_run_attempt": "2",
                "producer_job_id": "123457",
            },
            "baseline_identity": {
                "schema": 1, "source_sha": "87547df2abd4aa06a07f4dd4b4f730e9912707e1",
                "release_slug": "gha-987-1-87547df2abd4",
                "release_json_sha256": "2" * 64, "current_link_dev": 7,
                "current_link_ino": 8, "release_dev": 7, "release_ino": 9,
                "pending_operation": False,
            },
        }
        with self.assertRaises(input_guard.WorkflowInputError):
            input_guard.validate_deployment_payload(payload)

    def test_dispatcher_sends_exact_receipt_bytes_to_fixed_root_store_helper(self) -> None:
        source_sha = SOURCE_SHA
        release_slug = RELEASE_SLUG
        envelope = _gate_envelope(
            source_sha=source_sha, release_slug=release_slug,
            archive_sha256=ARCHIVE_SHA, outer_id="456", outer_digest=OUTER_DIGEST,
            origin_run_id="123", origin_attempt="2", qa_run_id="3000", qa_attempt="1",
            classifier_run_id="789", classifier_attempt="1",
            security_digest="d" * 64, baseline_proof_digest="none",
        )
        raw = _bytes(envelope["receipt"])
        digest = hashlib.sha256(raw).hexdigest()
        expected_path = f"{dispatcher.RUNTIME_ROOT}/shared/candidate-acceptance/{release_slug}/{digest}.json"
        result = {
            "path": expected_path,
            "sha256": digest,
            "source_sha": source_sha,
            "release_slug": release_slug,
            "artifact_sha256": ARCHIVE_SHA,
        }
        with (
            mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
            mock.patch.object(dispatcher.subprocess, "run", return_value=SimpleNamespace(
                returncode=0,
                stdout=(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"),
            )) as run,
        ):
            stored = dispatcher._store_candidate_gate_receipt(
                {
                    "candidate_gate": envelope,
                    "classifier_run_id": "789",
                    "classifier_run_attempt": "1",
                    "security_provenance_digest": "d" * 64,
                    "baseline_runtime_proof_digest": "none",
                },
                slot="candidate_gate",
                expected_source_sha=source_sha,
                expected_release_slug=release_slug,
            )
        self.assertIsNotNone(stored)
        self.assertEqual(stored["path"], expected_path)
        self.assertEqual(run.call_args.kwargs["input"], raw)
        self.assertIn(str(dispatcher.CANDIDATE_ACCEPTANCE_RECEIPT_HELPER), run.call_args.args[0])
        self.assertNotIn("--receipt-input", run.call_args.args[0])

    def test_dispatcher_uses_database_bound_cli_only_for_schema2_baseline_receipt(self) -> None:
        (
            baseline_archive, baseline_receipt_sha, candidate_archive,
            baseline_receipt, baseline_raw, compatibility, compatibility_sha,
        ) = _baseline_compatibility_v2_fixture()
        baseline_envelope = _gate_envelope(
            source_sha=str(baseline_archive["source_sha"]),
            release_slug=str(baseline_archive["release_slug"]),
            archive_sha256=str(baseline_archive["artifact_sha256"]),
            outer_id=str(baseline_archive["outer_artifact_id"]),
            outer_digest=str(baseline_archive["outer_artifact_digest"]),
            origin_run_id=str(baseline_archive["run_id"]),
            origin_attempt=str(baseline_archive["run_attempt"]),
            qa_run_id="3000", qa_attempt="1", classifier_run_id="789",
            classifier_attempt="1", security_digest="d" * 64,
            baseline_proof_digest="none",
        )
        baseline_envelope["archive_origin"]["release_json_sha256"] = baseline_archive["release_json_sha256"]
        baseline_envelope["receipt"] = baseline_receipt
        baseline_envelope["receipt_sha256"] = baseline_receipt_sha
        raw = _bytes(baseline_receipt)
        self.assertEqual(raw, baseline_raw)
        expected_path = (
            f"{dispatcher.RUNTIME_ROOT}/shared/candidate-acceptance/{baseline_archive['release_slug']}"
            f"/{baseline_receipt_sha}.json"
        )
        result = {
            "path": expected_path,
            "sha256": baseline_receipt_sha,
            "source_sha": baseline_archive["source_sha"],
            "release_slug": baseline_archive["release_slug"],
            "artifact_sha256": baseline_archive["artifact_sha256"],
        }
        payload = {
            "baseline_candidate_gate": baseline_envelope,
            "classifier_run_id": "789",
            "classifier_run_attempt": "1",
            "security_provenance_digest": "d" * 64,
            "baseline_runtime_proof_digest": "none",
            "baseline_compatibility_receipt": compatibility,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
        }
        with (
            mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
            mock.patch.object(dispatcher.subprocess, "run", return_value=SimpleNamespace(
                returncode=0,
                stdout=(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"),
            )) as run,
        ):
            stored = dispatcher._store_candidate_gate_receipt(
                payload,
                slot="baseline_candidate_gate",
                expected_source_sha=str(baseline_archive["source_sha"]),
                expected_release_slug=str(baseline_archive["release_slug"]),
            )
        self.assertIsNotNone(stored)
        self.assertEqual(stored["path"], expected_path)
        self.assertEqual(run.call_args.kwargs["input"], baseline_raw)
        arguments = run.call_args.args[0]
        helper_index = arguments.index(str(dispatcher.CANDIDATE_ACCEPTANCE_RECEIPT_HELPER))
        cli_arguments = arguments[helper_index + 1:]
        self.assertEqual(cli_arguments[0], "verify-and-store-baseline-stdin")
        runtime = compatibility["runtime"]
        self.assertEqual(
            cli_arguments[cli_arguments.index("--expected-database-oid") + 1],
            str(runtime["database_oid"]),
        )
        self.assertEqual(
            cli_arguments[cli_arguments.index("--expected-database-binding-sha256") + 1],
            runtime["database_binding_sha256"],
        )

        malformed_compatibility = {
            **payload,
            "baseline_compatibility_receipt_sha256": "0" * 64,
        }
        with (
            mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
            mock.patch.object(dispatcher.subprocess, "run") as run,
        ):
            stored = dispatcher._store_candidate_gate_receipt(
                malformed_compatibility,
                slot="baseline_candidate_gate",
                expected_source_sha=str(baseline_archive["source_sha"]),
                expected_release_slug=str(baseline_archive["release_slug"]),
            )
        self.assertIsNone(stored)
        run.assert_not_called()

        legacy_compatibility = copy.deepcopy(compatibility)
        legacy_compatibility["schema_version"] = 1
        legacy_compatibility_raw = _bytes(legacy_compatibility)
        legacy_compatibility_payload = {
            **payload,
            "baseline_compatibility_receipt": legacy_compatibility,
            "baseline_compatibility_receipt_sha256": hashlib.sha256(
                legacy_compatibility_raw
            ).hexdigest(),
        }
        with (
            mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
            mock.patch.object(dispatcher.subprocess, "run") as run,
        ):
            stored = dispatcher._store_candidate_gate_receipt(
                legacy_compatibility_payload,
                slot="baseline_candidate_gate",
                expected_source_sha=str(baseline_archive["source_sha"]),
                expected_release_slug=str(baseline_archive["release_slug"]),
            )
        self.assertIsNone(stored)
        run.assert_not_called()

        baseline_v1 = _gate_envelope(
            source_sha=str(baseline_archive["source_sha"]),
            release_slug=str(baseline_archive["release_slug"]),
            archive_sha256=str(baseline_archive["artifact_sha256"]),
            outer_id=str(baseline_archive["outer_artifact_id"]),
            outer_digest=str(baseline_archive["outer_artifact_digest"]),
            origin_run_id=str(baseline_archive["run_id"]),
            origin_attempt=str(baseline_archive["run_attempt"]),
            qa_run_id="3000", qa_attempt="1", classifier_run_id="789",
            classifier_attempt="1", security_digest="d" * 64,
            baseline_proof_digest="none",
        )
        baseline_v1_raw = _bytes(baseline_v1["receipt"])
        baseline_v1_digest = hashlib.sha256(baseline_v1_raw).hexdigest()
        baseline_v1_result = {
            **result,
            "path": (
                f"{dispatcher.RUNTIME_ROOT}/shared/candidate-acceptance/{baseline_archive['release_slug']}"
                f"/{baseline_v1_digest}.json"
            ),
            "sha256": baseline_v1_digest,
        }
        with (
            mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
            mock.patch.object(dispatcher.subprocess, "run", return_value=SimpleNamespace(
                returncode=0,
                stdout=(json.dumps(baseline_v1_result, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"),
            )) as run,
        ):
            stored = dispatcher._store_candidate_gate_receipt(
                {"baseline_candidate_gate": baseline_v1,
                 "classifier_run_id": "789", "classifier_run_attempt": "1",
                 "security_provenance_digest": "d" * 64,
                 "baseline_runtime_proof_digest": "none"},
                slot="baseline_candidate_gate",
                expected_source_sha=str(baseline_archive["source_sha"]),
                expected_release_slug=str(baseline_archive["release_slug"]),
            )
        self.assertIsNotNone(stored)
        self.assertEqual(stored["sha256"], baseline_v1_digest)
        cli_arguments = run.call_args.args[0]
        self.assertIn("verify-and-store-stdin", cli_arguments)
        self.assertNotIn("verify-and-store-baseline-stdin", cli_arguments)
        self.assertNotIn("--expected-database-oid", cli_arguments)

    def test_dispatcher_persists_baseline_compatibility_into_fixed_content_addressed_slot(self) -> None:
        target = _gate_envelope(
            source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG, archive_sha256=ARCHIVE_SHA,
            outer_id="456", outer_digest=OUTER_DIGEST, origin_run_id="123", origin_attempt="2",
            qa_run_id="3000", qa_attempt="1", classifier_run_id="789", classifier_attempt="1",
            security_digest="d" * 64, baseline_proof_digest="none",
        )
        baseline_sha = "9" * 40
        baseline_slug = "gha-987-1-" + baseline_sha[:12]
        baseline = _gate_envelope(
            source_sha=baseline_sha, release_slug=baseline_slug, archive_sha256="6" * 64,
            outer_id="654", outer_digest="sha256:" + "5" * 64, origin_run_id="987", origin_attempt="1",
            qa_run_id="3000", qa_attempt="1", classifier_run_id="789", classifier_attempt="1",
            security_digest="d" * 64, baseline_proof_digest="none",
        )
        value, digest = _baseline_compatibility_receipt(
            baseline["archive_origin"], target["archive_origin"]
        )
        raw = _bytes(value)
        path = f"{dispatcher.RUNTIME_ROOT}/shared/baseline-compatibility/{baseline_slug}/{digest}.json"
        result = {"path": path, "sha256": digest}
        with (
            mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
            mock.patch.object(dispatcher.subprocess, "run", return_value=SimpleNamespace(
                returncode=0,
                stdout=(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"),
            )) as run,
        ):
            stored = dispatcher._store_baseline_compatibility_receipt({
                "candidate_gate": target, "baseline_candidate_gate": baseline,
                "baseline_compatibility_receipt": value,
                "baseline_compatibility_receipt_sha256": digest,
            })
        self.assertEqual(stored, result)
        self.assertEqual(run.call_args.kwargs["input"], raw)
        argv = run.call_args.args[0]
        self.assertIn("verify-baseline-compatibility-stdin", argv)
        self.assertIn("--expected-baseline-b64", argv)
        self.assertNotIn("--receipt-input", argv)

    def test_dispatcher_compatibility_command_runs_the_real_helper_cli(self) -> None:
        target = _gate_envelope(
            source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG, archive_sha256=ARCHIVE_SHA,
            outer_id="456", outer_digest=OUTER_DIGEST, origin_run_id="123", origin_attempt="2",
            qa_run_id="3000", qa_attempt="1", classifier_run_id="789", classifier_attempt="1",
            security_digest="d" * 64, baseline_proof_digest="none",
        )
        baseline_sha = "9" * 40
        baseline_slug = "gha-987-1-" + baseline_sha[:12]
        baseline = _gate_envelope(
            source_sha=baseline_sha, release_slug=baseline_slug, archive_sha256="6" * 64,
            outer_id="654", outer_digest="sha256:" + "5" * 64, origin_run_id="987", origin_attempt="1",
            qa_run_id="3000", qa_attempt="1", classifier_run_id="789", classifier_attempt="1",
            security_digest="d" * 64, baseline_proof_digest="none",
        )
        value, digest = _baseline_compatibility_receipt(baseline["archive_origin"], target["archive_origin"])
        raw = _bytes(value)
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True, mode=0o755)
            os.chmod(shared, 0o755)
            self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o755)
            self.assertFalse((shared / "baseline-compatibility").exists())

            def invoke_real_cli(arguments: list[str], **kwargs) -> SimpleNamespace:
                self.assertIn("verify-baseline-compatibility-stdin", arguments)
                self.assertIn(str(dispatcher.CANDIDATE_ACCEPTANCE_RECEIPT_HELPER), arguments)
                self.assertEqual(kwargs["input"], raw)
                self.assertEqual(kwargs["cwd"], "/")
                self.assertEqual(kwargs["timeout"], 30)
                self.assertEqual(
                    kwargs["env"],
                    {
                        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                        "LANG": "C",
                        "LC_ALL": "C",
                    },
                )
                cli_arguments = arguments[arguments.index(str(dispatcher.CANDIDATE_ACCEPTANCE_RECEIPT_HELPER)) + 1:]
                self.assertEqual(cli_arguments[0], "verify-baseline-compatibility-stdin")
                self.assertEqual(cli_arguments[cli_arguments.index("--app-dir") + 1], str(app))
                self.assertEqual(
                    cli_arguments[cli_arguments.index("--expected-receipt-sha256") + 1],
                    digest,
                )
                output = io.StringIO()
                stdin = SimpleNamespace(buffer=io.BytesIO(raw))
                with (
                    mock.patch.object(receipt, "APP_DIR", app),
                    mock.patch.object(receipt.sys, "stdin", stdin),
                    redirect_stdout(output),
                ):
                    returncode = receipt.main(cli_arguments)
                return SimpleNamespace(returncode=returncode, stdout=output.getvalue().encode("ascii"))

            with (
                mock.patch.object(dispatcher, "RUNTIME_ROOT", app),
                mock.patch.object(dispatcher, "_trusted_helper", return_value=True),
                mock.patch.object(dispatcher.subprocess, "run", side_effect=invoke_real_cli) as run,
            ):
                stored = dispatcher._store_baseline_compatibility_receipt({
                    "candidate_gate": target,
                    "baseline_candidate_gate": baseline,
                    "baseline_compatibility_receipt": value,
                    "baseline_compatibility_receipt_sha256": digest,
                })

            expected_path = shared / "baseline-compatibility" / baseline_slug / f"{digest}.json"
            self.assertEqual(stored, {"path": str(expected_path), "sha256": digest})
            self.assertEqual(run.call_count, 1)
            self.assertTrue(expected_path.is_file())
            self.assertEqual(expected_path.read_bytes(), raw)
            self.assertEqual(stat.S_IMODE(expected_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(expected_path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(expected_path.parent.parent.stat().st_mode), 0o700)

    def test_supervisor_gated_argv_is_closed_and_returns_before_legacy_mutations(self) -> None:
        source = (Path(dispatcher.__file__).with_name("platform_production_deploy_supervisor.sh")).read_text()
        self.assertIn("$# != 19", source)
        self.assertIn('elif (( $# == 19 )) && [[ "$deploy_mode" == "deploy" ]]; then', source)
        expected_positions = {
            'candidate_gate_receipt_path="${10}"',
            'candidate_gate_receipt_sha256="${11}"',
            'candidate_archive_sha256="${12}"',
            'baseline_gate_receipt_path="${13}"',
            'baseline_gate_receipt_sha256="${14}"',
            'baseline_archive_sha256="${15}"',
            'baseline_source_sha="${16}"',
            'baseline_release_slug="${17}"',
            'baseline_compatibility_receipt_path="${18}"',
            'baseline_compatibility_receipt_sha256="${19}"',
        }
        self.assertTrue(expected_positions <= {line.strip() for line in source.splitlines()})
        self.assertIn("--expected-baseline-compatibility-receipt-sha256", source)
        self.assertIn("class=candidate-gated-deployment", source)
        verifier = source.index("candidate controller did not leave a valid opened public-gate proof")
        legacy_mutations = source.index('case "$runtime_profile" in', verifier)
        early_exit = source.index("exit 0", verifier)
        self.assertLess(early_exit, legacy_mutations)
        self.assertIn("PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH", source)
        self.assertIn("PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256", source)


if __name__ == "__main__":
    unittest.main()
