from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "platform_release_transaction.py"
SPEC = importlib.util.spec_from_file_location("candidate_gate_transaction", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
GATE = runpy.run_path(str(SCRIPT.with_name("platform_nginx_public_gate.py")))


def write_json(path: Path, value: dict) -> bytes:
    raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    path.write_bytes(raw)
    path.chmod(0o600)
    return raw


def preopen_receipt(operation_id: str, release: str, source: str, artifact: str, ci: str) -> dict:
    value = {
        "schema_version": 1,
        "kind": "platform-candidate-preopen-deploy-smoke",
        "status": "passed",
        "operation_id": operation_id,
        "candidate_release": release,
        "candidate_source_sha": source,
        "candidate_artifact_sha256": artifact,
        "candidate_ci_receipt_sha256": ci,
        "expected_csp_mode": "enforce",
        "check_set_version": GATE["PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION"],
        "check_ids": list(GATE["PREOPEN_DEPLOY_SMOKE_CHECKS"]),
        "checks": {name: True for name in GATE["PREOPEN_DEPLOY_SMOKE_CHECKS"]},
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
    return value


def candidate_proof(
    operation_id: str, release: str, source: str, artifact: str, ci: str,
    gate_digest: str, stage_raw: bytes, stage: dict, compatibility: str, baseline_ci: str,
) -> dict:
    preopen = preopen_receipt(operation_id, release, source, artifact, ci)
    proof = {
        "schema_version": 3,
        "kind": "platform-candidate-host-gate",
        "status": "passed",
        "operation_id": operation_id,
        "gate_receipt_sha256": gate_digest,
        "candidate_release": release,
        "candidate_source_sha": source,
        "candidate_artifact_sha256": artifact,
        "candidate_ci_receipt_sha256": ci,
        "current_before": None,
        "previous_before": None,
        "checks": {name: True for name in GATE["REQUIRED_HOST_CHECKS"]},
        "public_gate_stage_receipt_sha256": hashlib.sha256(stage_raw).hexdigest(),
        **{key: stage[key] for key in (
            "candidate_vhost_sha256", "candidate_source_vhost_sha256", "candidate_renderer_sha256",
            "candidate_nginx_dependencies_sha256", "candidate_static_sha256",
            "public_listener_inventory_sha256",
        )},
        "candidate_unit_config_sha256": stage["candidate_unit_config_sha256"],
        "candidate_unit_config_policy": stage["candidate_unit_config_policy"],
        "baseline_compatibility_receipt_sha256": compatibility,
        "baseline_ci_receipt_sha256": baseline_ci,
        "preopen_deploy_smoke": preopen,
        "preopen_deploy_smoke_sha256": hashlib.sha256(
            (json.dumps(preopen, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        ).hexdigest(),
    }
    return proof


class CandidateReleaseGateTransactionTests(unittest.TestCase):
    def test_opened_install_rollback_provenance_is_complete_and_exact(self) -> None:
        baseline = Path("/srv/platform/releases/baseline")
        candidate = Path("/srv/platform/releases/candidate")
        record = {
            "operation": "rollback",
            "public_gate_prior_open_receipt_sha256": "a" * 64,
            "candidate_source_sha": "b" * 40,
            "candidate_artifact_sha256": "c" * 64,
            "candidate_ci_receipt_sha256": "d" * 64,
            "baseline_ci_receipt_sha256": "e" * 64,
            "baseline_compatibility_receipt_sha256": "f" * 64,
            "public_gate_target_source_sha": "1" * 40,
            "public_gate_target_artifact_sha256": "2" * 64,
            "public_gate_target_ci_receipt_sha256": "3" * 64,
            "public_gate_target_ci_receipt_path": "/srv/platform/shared/receipt.json",
        }
        self.assertTrue(
            MODULE._has_opened_install_rollback_provenance(
                record, previous_before=baseline, gate_target=baseline
            )
        )

        # A failed-install rollback must still supply its forward journal, and
        # neither a missing open receipt digest nor a different target can
        # claim this provenance.
        for changed, target in (
            ({**record, "public_gate_prior_open_receipt_sha256": None}, baseline),
            (record, candidate),
            ({**record, "public_gate_target_ci_receipt_path": None}, baseline),
        ):
            with self.subTest(changed=changed, target=target):
                self.assertFalse(
                    MODULE._has_opened_install_rollback_provenance(
                        changed, previous_before=baseline, gate_target=target
                    )
                )

    def test_migration_applied_recovery_accepts_only_previous_pointer_syscall_gap(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            releases = app / "releases"
            current_before = releases / "current-before"
            previous_before = releases / "previous-before"
            candidate = releases / "candidate"
            for release in (current_before, previous_before, candidate):
                release.mkdir(parents=True, exist_ok=True)
            (app / "current").symlink_to(current_before)
            # Simulate the previous-link rename completing before the durable
            # phase update. Current has not yet moved, so both links name the
            # recorded current_before release.
            (app / "previous").symlink_to(current_before)
            record = {
                "app": app,
                "operation": "install",
                "phase": "migration-pending",
                "current_before_path": current_before,
                "previous_before_path": previous_before,
                "candidate_path": candidate,
            }
            with self.assertRaisesRegex(
                MODULE.TransactionError, "release pointers do not match this transaction"
            ):
                MODULE._verify_recovery_pointers(record)
            record["phase"] = "migration-applied"
            MODULE._verify_recovery_pointers(record)

            (app / "previous").unlink()
            (app / "previous").symlink_to(candidate)
            with self.assertRaisesRegex(
                MODULE.TransactionError, "release pointers do not match this transaction"
            ):
                MODULE._verify_recovery_pointers(record)

    def test_migration_and_pointer_promotion_phases_reject_generic_recovery(self) -> None:
        state = Path("/tmp/transaction-recovery-must-not-run")
        for phase in (
            "migration-applied",
            "previous-switched",
            "current-switched",
            "pointers-switched",
        ):
            with self.subTest(phase=phase):
                record = {"operation": "install", "phase": phase}
                with (
                    mock.patch.object(MODULE, "_load_record", return_value=record),
                    mock.patch.object(MODULE, "_restore_pointers") as restore_pointers,
                    mock.patch.object(MODULE, "_restore_venv") as restore_venv,
                ):
                    with self.assertRaisesRegex(
                        MODULE.TransactionError,
                        "migration outcome is not safely reversible",
                    ):
                        MODULE.recover(state)
                restore_pointers.assert_not_called()
                restore_venv.assert_not_called()

    def test_authorized_recovery_inherits_exact_migration_phase_topologies(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            releases = app / "releases"
            current_before = releases / "current-before"
            previous_before = releases / "previous-before"
            candidate = releases / "candidate"
            for release in (current_before, previous_before, candidate):
                release.mkdir(parents=True, exist_ok=True)
            (app / "current").symlink_to(current_before)
            (app / "previous").symlink_to(current_before)

            record = {
                "app": app,
                "operation": "install",
                "phase": "recovery-authorized",
                "current_before_path": current_before,
                "previous_before_path": previous_before,
                "candidate_path": candidate,
                "recovery_authorized_from_phase": "migration-applied",
            }
            # Explicit authorization for the first pointer syscall gap keeps
            # the old-current/old-current topology and the ordinary candidate
            # topology valid.
            MODULE._verify_recovery_pointers(record)
            (app / "current").unlink()
            (app / "current").symlink_to(candidate)
            (app / "previous").unlink()
            (app / "previous").symlink_to(current_before)
            MODULE._verify_recovery_pointers(record)

            record["recovery_authorized_from_phase"] = "previous-switched"
            MODULE._verify_recovery_pointers(record)

            record["recovery_authorized_from_phase"] = "current-switched"
            # This origin permits the ordinary candidate topology, but never
            # the old-current/old-current pair.
            MODULE._verify_recovery_pointers(record)
            (app / "current").unlink()
            (app / "current").symlink_to(current_before)
            (app / "previous").unlink()
            (app / "previous").symlink_to(current_before)
            with self.assertRaisesRegex(
                MODULE.TransactionError, "release pointers do not match this transaction"
            ):
                MODULE._verify_recovery_pointers(record)

    def test_first_install_authorized_recovery_keeps_candidate_topology_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            candidate = app / "releases" / "candidate"
            candidate.mkdir(parents=True)
            (app / "current").symlink_to(candidate)
            record = {
                "app": app,
                "operation": "install",
                "phase": "recovery-authorized",
                "current_before_path": None,
                "previous_before_path": None,
                "candidate_path": candidate,
                "recovery_authorized_from_phase": "migration-applied",
            }
            MODULE._verify_recovery_pointers(record)
            record["recovery_authorized_from_phase"] = "previous-switched"
            MODULE._verify_recovery_pointers(record)
            record["recovery_authorized_from_phase"] = "current-switched"
            MODULE._verify_recovery_pointers(record)

            (app / "previous").symlink_to(candidate)
            with self.assertRaisesRegex(
                MODULE.TransactionError, "release pointers do not match this transaction"
            ):
                MODULE._verify_recovery_pointers(record)

    def test_candidate_deploy_protocol_accepts_exact_receipt_argv_and_emits_final_marker(self) -> None:
        deploy = SCRIPT.with_name("platform_release_deploy.sh").read_text(encoding="utf-8")
        supervisor = SCRIPT.with_name("platform_production_deploy_supervisor.sh").read_text(encoding="utf-8")
        self.assertIn('if [[ "$deploy_mode" == "deploy" && $# -ne 19 ]]; then', supervisor)
        marker = (
            "printf 'RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment "
            "release_slug=%s source_sha=%s\\n'"
        )
        self.assertIn(marker, deploy)
        tail = deploy.rsplit("platform_release_lock_close", 1)[1]
        self.assertLess(tail.index("TIMING_TOOL"), tail.index("class=candidate-gated-deployment"))
        self.assertNotIn("public_status passed deployment", tail)

    def test_candidate_acceptance_binding_checks_baseline_receipt_digest(self) -> None:
        deploy = SCRIPT.with_name("platform_release_deploy.sh").read_text(encoding="utf-8")
        supervisor = SCRIPT.with_name("platform_production_deploy_supervisor.sh").read_text(encoding="utf-8")
        self.assertIn('BASELINE_CI_RECEIPT_SHA256="${PLATFORM_BASELINE_CI_RECEIPT_SHA256:-}"', deploy)
        self.assertIn('"$BASELINE_CI_RECEIPT_PATH" == "$SHARED_DIR/candidate-acceptance/$baseline_slug/$BASELINE_CI_RECEIPT_SHA256.json"', deploy)
        self.assertIn('"$actual_digest" == "$BASELINE_CI_RECEIPT_SHA256"', deploy)
        self.assertIn('export PLATFORM_BASELINE_CI_RECEIPT_SHA256="$baseline_gate_receipt_sha256"', supervisor)

    def test_deploy_never_reloads_or_opens_candidate_before_bound_host_pass(self) -> None:
        deploy = SCRIPT.with_name("platform_release_deploy.sh").read_text(encoding="utf-8")
        quiesce = deploy.split("quiesce_runtime_writers() {", 1)[1].split("\noriginal_current_from_transaction()", 1)[0]
        self.assertLess(quiesce.index("ensure_public_gate_closed"), quiesce.index('run_systemctl stop deadlock-api'))
        start = deploy.index('if [[ "$phase" == "nginx-pending" ]]; then\n  timing_record nginx start')
        end = deploy.index('if [[ "$phase" == "nginx-applied" ]]; then', start)
        activation = deploy[start:end]
        for marker in (
            "--apply --json", "stage-candidate-public", "record-candidate-public-stage",
            "platform_candidate_host_smoke.py", "record-candidate-host-pass", "\"$PUBLIC_GATE_TOOL\" open ",
            "--candidate-pass-receipt", "--phase nginx-applied",
        ):
            self.assertIn(marker, activation)
        self.assertLess(activation.index("stage-candidate-public"), activation.index("platform_candidate_host_smoke.py"))
        self.assertLess(activation.index("record-candidate-host-pass"), activation.index("\"$PUBLIC_GATE_TOOL\" open "))
        self.assertNotIn("--reload", activation)

    def _files(self, shared: Path):
        shared.mkdir(parents=True)
        op, source, artifact = "a" * 32, "b" * 40, "c" * 64
        candidate_ci_sha = "7" * 64
        release = str(shared.parent / "releases" / "candidate")
        gate_path = shared / ".release-public-gate.json"
        stage_path = shared / ".release-public-gate-stage.json"
        proof_path = shared / ".candidate-host-gate.json"
        compatibility_sha = "8" * 64
        baseline_ci_sha = "9" * 64
        gate_raw = write_json(gate_path, {
            "state": "closed", "operation_id": op,
            "candidate_ci_receipt_sha256": candidate_ci_sha,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
            "baseline_ci_receipt_sha256": baseline_ci_sha,
        })
        stage = {
            "schema_version": 2, "kind": "platform-public-gate-stage", "operation_id": op,
            "closed_receipt_sha256": hashlib.sha256(gate_raw).hexdigest(), "candidate_release": release,
            "candidate_source_sha": source, "candidate_artifact_sha256": artifact,
            "candidate_ci_receipt_sha256": candidate_ci_sha,
            "candidate_vhost_sha256": "d" * 64, "candidate_source_vhost_sha256": "2" * 64,
            "candidate_renderer_sha256": "3" * 64, "candidate_nginx_dependencies_sha256": "e" * 64,
            "candidate_static_sha256": "f" * 64, "public_listener_inventory_sha256": "0" * 64,
            "candidate_unit_config_sha256": "1" * 64,
            "candidate_unit_config_policy": "stable-config-v1",
        }
        stage_raw = write_json(stage_path, stage)
        proof = candidate_proof(
            op, release, source, artifact, candidate_ci_sha,
            hashlib.sha256(gate_raw).hexdigest(), stage_raw, stage, compatibility_sha, baseline_ci_sha,
        )
        proof_raw = write_json(proof_path, proof)
        tx = {key: None for key in MODULE.RECORD_KEYS}
        tx.update({
            "app_dir": str(shared.parent), "phase": "nginx-pending", "operation": "install",
            "operation_id": op, "candidate_release": release, "candidate_source_sha": source,
            "candidate_artifact_sha256": artifact, "public_gate_operation_id": op,
            "candidate_ci_receipt_sha256": candidate_ci_sha,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
            "baseline_ci_receipt_sha256": baseline_ci_sha,
            "public_gate_receipt_sha256": hashlib.sha256(gate_raw).hexdigest(),
            "public_gate_stage_receipt_sha256": None, "candidate_host_receipt_sha256": None,
        })
        return tx, gate_path, stage_path, proof_path, proof_raw

    def test_stage_and_all_host_checks_bind_before_open_phase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "platform" / "shared"
            tx, gate, stage, proof, proof_raw = self._files(shared)
            writes: list[dict] = []
            state = shared / ".release-operation.json"
            with mock.patch.object(MODULE, "_load_record", side_effect=lambda _p: dict(tx)), \
                    mock.patch.object(MODULE, "_write_record", side_effect=lambda _p, value, creating: writes.append(dict(value))):
                MODULE.record_candidate_public_stage(state, stage_path=stage, gate_path=gate)
                tx.update(writes[-1])
                MODULE.record_candidate_host_pass(state, proof_path=proof, stage_path=stage, gate_path=gate)
            self.assertEqual(writes[-1]["phase"], "host-smoke-passed")
            self.assertEqual(writes[-1]["candidate_host_receipt_sha256"], hashlib.sha256(proof_raw).hexdigest())

    def test_public_gate_close_binds_pre_quiesce_bytes_and_replays_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True)
            state = shared / ".release-operation.json"
            state_raw = b"pre-quiesce-state\n"
            state.write_bytes(state_raw)
            source, artifact, baseline_ci, compatibility = "b" * 40, "c" * 64, "9" * 64, "8" * 64
            gate_path = shared / ".release-public-gate.json"
            gate_raw = write_json(gate_path, {
                "state": "closed", "operation": "install", "operation_id": "a" * 32,
                "candidate_release": str(app / "releases" / "target"),
                "candidate_source_sha": source, "candidate_artifact_sha256": artifact,
                "baseline_ci_receipt_sha256": baseline_ci,
                "baseline_compatibility_receipt_sha256": compatibility,
                "current_before": str(app / "releases" / "old"), "previous_before": None,
                "quiesce_state_sha256": hashlib.sha256(state_raw).hexdigest(),
            })
            record = {key: None for key in MODULE.QUIESCE_RECORD_KEYS}
            record.update({
                "version": MODULE.QUIESCE_STATE_VERSION,
                "operation": "install", "phase": "quiesce-pending", "operation_id": None,
                "candidate_release": str(app / "releases" / "target"),
                "candidate_source_sha": source, "candidate_artifact_sha256": artifact,
                "baseline_ci_receipt_sha256": baseline_ci,
                "baseline_compatibility_receipt_sha256": compatibility,
                "current_before": str(app / "releases" / "old"), "previous_before": None,
                "public_gate_operation_id": None, "public_gate_receipt_sha256": None,
                "public_gate_quiesce_sha256": None,
            })
            writes: list[dict] = []
            with mock.patch.object(MODULE, "_load_quiesce_record", side_effect=lambda _p: dict(record)), \
                    mock.patch.object(MODULE, "_write_record", side_effect=lambda _p, value, creating: writes.append(dict(value))):
                MODULE.bind_public_gate_close(state, gate_path=gate_path)
                bound = writes[-1]
                self.assertEqual(bound["public_gate_operation_id"], "a" * 32)
                self.assertEqual(bound["public_gate_receipt_sha256"], hashlib.sha256(gate_raw).hexdigest())
                record.update(bound)
                MODULE.bind_public_gate_close(state, gate_path=gate_path)
            self.assertEqual(len(writes), 1)

    def test_cloudflare_root_service_template_uses_fixed_c_tools_not_current(self) -> None:
        systemd_script = SCRIPT.with_name("platform_release_systemd_state.py")
        spec = importlib.util.spec_from_file_location("candidate_gate_systemd_state", systemd_script)
        assert spec is not None and spec.loader is not None
        state_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(state_module)
        rendered = state_module.render_trusted_cloudflare_service(Path("/opt/oldsparky/platform")).decode("ascii")
        tools = str(systemd_script.parent)
        self.assertIn(f"{tools}/platform_release_lock_exec.sh", rendered)
        self.assertIn(f"{tools}/platform_update_cloudflare_ips.py", rendered)
        self.assertNotIn("/current/tools/", rendered)

    def test_trusted_candidate_renderer_binds_public_gate_and_private_origin(self) -> None:
        installer = SCRIPT.with_name("platform_install_nginx.py")
        gate_path = SCRIPT.with_name("platform_nginx_public_gate.py")
        import importlib.util

        installer_spec = importlib.util.spec_from_file_location("candidate_renderer", installer)
        gate_spec = importlib.util.spec_from_file_location("candidate_gate_inventory", gate_path)
        assert installer_spec is not None and installer_spec.loader is not None
        assert gate_spec is not None and gate_spec.loader is not None
        installer_module = importlib.util.module_from_spec(installer_spec)
        gate_module = importlib.util.module_from_spec(gate_spec)
        sys.modules[installer_spec.name] = installer_module
        sys.modules[gate_spec.name] = gate_module
        installer_spec.loader.exec_module(installer_module)
        gate_spec.loader.exec_module(gate_module)
        with tempfile.TemporaryDirectory() as tmp:
            # The canonical release identity is only a renderer input; no host path is touched.
            release = Path(tmp) / "releases" / "gha-123-1-abcdef123456"
            release.mkdir(parents=True)
            source = SCRIPT.parents[1] / "deploy" / "nginx" / "deadlock-platform.conf"
            rendered = installer_module.render_candidate_vhost(source.read_bytes(), release)
            inventory = gate_module._validate_public_config_dump(
                rendered.decode("utf-8"), maintenance=False, candidate=True
            )
            self.assertEqual(sum(row["private_candidate"] for row in inventory), 1)
            self.assertEqual(sum(row["gate_include_count"] for row in inventory if row["public"]), 3)
            self.assertIn(f"alias {release}/apps/platform_web/.next/static/;".encode(), rendered)

    def test_candidate_gate_include_nested_in_location_is_rejected(self) -> None:
        import importlib.util

        gate_path = SCRIPT.with_name("platform_nginx_public_gate.py")
        spec = importlib.util.spec_from_file_location("candidate_gate_scope", gate_path)
        assert spec is not None and spec.loader is not None
        gate_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gate_module)
        source = (SCRIPT.parents[1] / "deploy" / "nginx" / "deadlock-platform.conf").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / "releases" / "gha-123-1-abcdef123456"
            release.mkdir(parents=True)
            installer_path = SCRIPT.with_name("platform_install_nginx.py")
            installer_spec = importlib.util.spec_from_file_location("candidate_renderer_nested", installer_path)
            assert installer_spec is not None and installer_spec.loader is not None
            installer = importlib.util.module_from_spec(installer_spec)
            sys.modules[installer_spec.name] = installer
            installer_spec.loader.exec_module(installer)
            rendered = installer.render_candidate_vhost(source.encode(), release).decode()
            exact = "    include /etc/nginx/snippets/oldsparky-public-gate.conf;"
            rendered = rendered.replace(
                exact,
                "    location = /mis-scoped {\n        include /etc/nginx/snippets/oldsparky-public-gate.conf;\n    }",
                1,
            )
            with self.assertRaises(gate_module.GateError):
                gate_module._validate_public_config_dump(rendered, maintenance=False, candidate=True)

    def test_candidate_error_page_internal_redirect_cannot_bypass_closed_gate(self) -> None:
        import importlib.util

        gate_path = SCRIPT.with_name("platform_nginx_public_gate.py")
        spec = importlib.util.spec_from_file_location("candidate_gate_error_page", gate_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        with self.assertRaisesRegex(module.GateError, "internal redirect"):
            module._validate_public_config_dump(
                "http {\n error_page 503 = @candidate;\n server { listen 443; }\n}\n",
                maintenance=False,
                candidate=True,
            )

    def test_missing_host_check_cannot_persist_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "platform" / "shared"
            tx, gate, stage, proof, _ = self._files(shared)
            tx["public_gate_stage_receipt_sha256"] = hashlib.sha256(stage.read_bytes()).hexdigest()
            state = shared / ".release-operation.json"

            def reject(value: dict, expected: str = "candidate host proof") -> None:
                write_json(proof, value)
                with mock.patch.object(MODULE, "_load_record", return_value=tx), \
                        mock.patch.object(MODULE, "_write_record") as persist:
                    with self.assertRaises(MODULE.TransactionError):
                        MODULE.record_candidate_host_pass(
                            state, proof_path=proof, stage_path=stage, gate_path=gate
                        )
                    persist.assert_not_called()

            valid = json.loads(proof.read_text())
            missing_outer = json.loads(proof.read_text())
            missing_outer["checks"].pop("candidate_preopen_deploy_smoke")
            reject(missing_outer)

            missing_nested = json.loads(proof.read_text())
            nested = missing_nested["preopen_deploy_smoke"]
            nested["checks"].pop("database_select_1")
            missing_nested["preopen_deploy_smoke_sha256"] = hashlib.sha256(
                (json.dumps(nested, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
            ).hexdigest()
            reject(missing_nested)

            wrong_source = json.loads(proof.read_text())
            wrong_source["preopen_deploy_smoke"]["candidate_source_sha"] = "f" * 40
            wrong_source["preopen_deploy_smoke_sha256"] = hashlib.sha256(
                (json.dumps(wrong_source["preopen_deploy_smoke"], sort_keys=True,
                            separators=(",", ":")) + "\n").encode("ascii")
            ).hexdigest()
            reject(wrong_source)

            non_boolean = json.loads(proof.read_text())
            non_boolean["checks"]["candidate_preopen_deploy_smoke"] = 1
            reject(non_boolean)

            downgraded = {key: value for key, value in valid.items() if not key.startswith("preopen_deploy_smoke")}
            downgraded["schema_version"] = 1
            downgraded["checks"] = {
                key: value for key, value in valid["checks"].items()
                if key in GATE["LEGACY_REQUIRED_HOST_CHECKS"]
            }
            reject(downgraded)


if __name__ == "__main__":
    unittest.main()
