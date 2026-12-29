from __future__ import annotations

import base64
import ast
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import signal
import shutil
import shlex
import subprocess
import sys
import tarfile
import tempfile
import stat
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from tests import platform_chromium_sandbox_fixture as chromium_sandbox_fixture
from tests.test_platform_validate_release_artifact import (
    ArchiveBuilder as ReleaseArtifactFixtureBuilder,
    RELEASE_SLUG,
    VALIDATOR_SCRIPT,
    release_payload,
)
from tests import test_platform_validate_release_artifact as release_artifact_fixture
from tools import platform_workflow_remote_dispatch
from tools import platform_runtime_profile_workflow
from tools import platform_workflow_input_guard
from tools import platform_live_qa_runtime_install
from tools import platform_fetch_artifact_metadata
from tools import platform_baseline_artifact_expiry_fallback as expired_E
from tools import platform_configure_shared_env
from tools import platform_build_node_cache
from tools import platform_storage_maintenance
from tools import platform_live_qa_guard
from tools import platform_build_live_qa_runtime
from tools import platform_test_catalog
from tools import platform_release_reuse
from tools import platform_security_release_reuse
from tools import platform_release_venv_capacity as venv_capacity
from tools.platform_host_tools_pin import CANDIDATE_RELEASE_HOST_TOOL_NAMES
from tools import platform_validate_release_artifact as artifact_validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from platform_render_service_envs import render_service_env  # noqa: E402
sys.path.pop(0)
from tools.platform_ci_classifier import (
    CANDIDATE_PACKAGING_FILES,
    CANDIDATE_PACKAGING_REASON,
    RECOVERY_BOOTSTRAP_FILES,
    RECOVERY_BOOTSTRAP_REASON,
    classify,
    manifest_digest,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
BUILD_SCRIPT = REPO_ROOT / "platform/tools/platform_build_release.sh"
TOOLS_DIR = REPO_ROOT / "platform/tools"
DEPLOY_SCRIPT = TOOLS_DIR / "platform_release_deploy.sh"
DEPLOY_SUPERVISOR = TOOLS_DIR / "platform_production_deploy_supervisor.sh"


def workflow_job(source: str, name: str) -> str:
    match = re.search(
        rf"^  {re.escape(name)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        source,
        re.MULTILINE | re.DOTALL,
    )
    if match is None:
        raise AssertionError(f"workflow job is missing: {name}")
    return match.group("body")


class PlatformReleaseBuildContractTests(unittest.TestCase):
    def test_flat_host_tools_alembic_controller_preflight_binds_candidate_before_quiesce(self) -> None:
        source_runner = TOOLS_DIR / "platform_run_alembic.sh"
        deploy = (TOOLS_DIR / "platform_release_deploy.sh").read_text(encoding="utf-8")
        runtime_common = (TOOLS_DIR / "platform_runtime_common.sh").read_text(encoding="utf-8")
        self.assertIn("run_candidate_controller_preflight", deploy)
        self.assertIn('export PLATFORM_CANDIDATE_ROOT_DIR="$candidate_root"', deploy)
        self.assertIn("PLATFORM_CANDIDATE_ROOT_DIR=", runtime_common)
        artifact_preflight = deploy.index("if ! run_candidate_artifact_preflight; then")
        preflight_call = deploy.index("if ! run_candidate_controller_preflight; then")
        self.assertLess(artifact_preflight, preflight_call)
        self.assertLess(
            preflight_call,
            deploy.index("quiesce_runtime_writers", preflight_call),
        )
        self.assertLess(artifact_preflight, deploy.index("quiesce_runtime_writers", preflight_call))
        self.assertIn('--expected-source-commit "$CANDIDATE_SOURCE_SHA"', deploy)
        self.assertIn(
            'transaction_tool="$TOOLS_DIR/platform_release_transaction.py"',
            source_runner.read_text(encoding="utf-8"),
        )
        runner_source = source_runner.read_text(encoding="utf-8")
        candidate_root_capture = runner_source.split("# shellcheck", 1)[0]
        candidate_root_capture += 'printf "%s" "$REQUESTED_PLATFORM_ROOT_DIR"\n'
        for controller, expected_root in (
            (None, "/ordinary-platform-root"),
            ("1", "/release-candidate-root"),
        ):
            capture_environment = {
                **os.environ,
                "PLATFORM_ROOT_DIR": "/ordinary-platform-root",
                "PLATFORM_CANDIDATE_ROOT_DIR": "/release-candidate-root",
            }
            if controller is None:
                capture_environment.pop("PLATFORM_RELEASE_CONTROLLER", None)
            else:
                capture_environment["PLATFORM_RELEASE_CONTROLLER"] = controller
            captured = subprocess.run(
                ["/bin/bash", "-c", candidate_root_capture],
                env=capture_environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(captured.returncode, 0, captured.stderr)
            self.assertEqual(captured.stdout, expected_root)
        candidate_transaction_binding = runner_source.index(
            'candidate_root="$(readlink -f -- "$PLATFORM_ROOT_DIR"'
        )
        candidate_helper_check = runner_source.index(
            'recovery_tool="$PLATFORM_ROOT_DIR/tools/platform_tournament_list_read_model_recovery.py"'
        )
        staged_preflight = runner_source.index('"$TOOLS_DIR/platform_release_preflight.sh"')
        service_stop = runner_source.index("run_systemctl stop deadlock-api deadlock-worker deadlock-web")
        self.assertLess(candidate_transaction_binding, candidate_helper_check)
        self.assertLess(candidate_helper_check, staged_preflight)
        self.assertLess(candidate_helper_check, service_stop)
        self.assertIn(
            'recovery_tool="$PLATFORM_ROOT_DIR/tools/platform_tournament_list_read_model_recovery.py"',
            runner_source,
        )

        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "app"
            shared = app / "shared"
            host_tools = shared / "host-tools"
            bundle_names = CANDIDATE_RELEASE_HOST_TOOL_NAMES
            self.assertEqual(len(bundle_names), 43)
            self.assertNotIn("platform_tournament_list_read_model_recovery.py", bundle_names)
            generation_inputs = []
            for name in bundle_names:
                source = TOOLS_DIR / name
                generation_inputs.append((
                    name,
                    hashlib.sha256(source.read_bytes()).hexdigest(),
                    stat.S_IMODE(source.stat().st_mode),
                ))
            generation_sha = hashlib.sha1(
                "\n".join(
                    f"{name}:{digest}:{mode:o}" for name, digest, mode in generation_inputs
                ).encode("ascii")
            ).hexdigest()
            generation = host_tools / generation_sha
            # Keep the release hint canonical without creating a candidate tree.
            candidate = app / "releases" / "gha-123-1-aaaaaaaaaaaa"
            generation.mkdir(parents=True)
            (shared / "venv/bin").mkdir(parents=True)
            (shared / "env").mkdir(parents=True)
            candidate.parent.mkdir(parents=True)
            for name in bundle_names:
                shutil.copy2(TOOLS_DIR / name, generation / name)
            (shared / ".env.platform").write_text(
                "PLATFORM_ENVIRONMENT=production\n", encoding="ascii"
            )
            (shared / ".env.platform").chmod(0o600)
            python = shared / "venv/bin/python"
            runtime_marker = Path(temporary) / "shared-python-invoked"
            python.write_text(
                f"#!/bin/sh\nprintf invoked > {shlex.quote(str(runtime_marker))}\n",
                encoding="ascii",
            )
            python.chmod(0o755)
            environment = {
                **os.environ,
                "PLATFORM_APP_DIR": str(app),
                "PLATFORM_SHARED_DIR": str(shared),
                "PLATFORM_ENV_FILE": str(shared / ".env.platform"),
                "PLATFORM_PYTHON_BIN": str(python),
                "PLATFORM_ROOT_DIR": str(candidate),
                "PLATFORM_CANDIDATE_ROOT_DIR": str(candidate),
                "PLATFORM_RELEASE_CONTROLLER": "1",
                "PYTHONPATH": str(candidate),
            }
            result = subprocess.run(
                [
                    str(generation / "platform_run_alembic.sh"),
                    "--controller-preflight",
                    "--candidate-dir",
                    str(candidate),
                ],
                env=environment, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout,
                "RELEASE_ALEMBIC_PREFLIGHT schema=1 status=passed\n",
            )
            self.assertFalse(runtime_marker.exists())

            wrong_candidate = app / "releases" / "gha-124-1-bbbbbbbbbbbb"
            result = subprocess.run(
                [
                    str(generation / "platform_run_alembic.sh"),
                    "--controller-preflight",
                    "--candidate-dir",
                    str(candidate),
                ],
                env={**environment, "PLATFORM_CANDIDATE_ROOT_DIR": str(wrong_candidate)},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("reason=candidate_binding", result.stderr)
            self.assertFalse(runtime_marker.exists())

            trusted_transaction = generation / "platform_release_transaction.py"
            trusted_transaction.unlink()
            result = subprocess.run(
                [
                    str(generation / "platform_run_alembic.sh"),
                    "--controller-preflight",
                    "--candidate-dir",
                    str(candidate),
                ],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("reason=trusted_helper_missing", result.stderr)
            self.assertFalse(runtime_marker.exists())
            shutil.copy2(TOOLS_DIR / "platform_release_transaction.py", trusted_transaction)

            (shared / ".env.platform").write_text(
                "PLATFORM_ENVIRONMENT=development\n", encoding="ascii"
            )
            result = subprocess.run(
                [
                    str(generation / "platform_run_alembic.sh"),
                    "--controller-preflight",
                    "--candidate-dir",
                    str(candidate),
                ],
                env=environment,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("reason=production_context", result.stderr)
            (shared / ".env.platform").write_text(
                "PLATFORM_ENVIRONMENT=production\n", encoding="ascii"
            )

            wrong_layout = host_tools / ("b" * 40) / "tools"
            wrong_layout.mkdir(parents=True)
            shutil.copy2(generation / "platform_run_alembic.sh", wrong_layout)
            shutil.copy2(generation / "platform_runtime_common.sh", wrong_layout)
            shutil.copy2(generation / "platform_safe_env_exec.py", wrong_layout)
            result = subprocess.run(
                [
                    str(wrong_layout / "platform_run_alembic.sh"),
                    "--controller-preflight",
                    "--candidate-dir",
                    str(candidate),
                ],
                env={**environment, "PLATFORM_ROOT_DIR": str(candidate)},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("trusted_tools_layout", result.stderr)

    def test_candidate_systemd_logging_sources_are_archive_validated_and_candidate_bound(self) -> None:
        deploy = (TOOLS_DIR / "platform_release_deploy.sh").read_text(encoding="utf-8")
        validator = (TOOLS_DIR / "platform_validate_release_artifact.py").read_text(encoding="utf-8")
        self.assertEqual(deploy.count('"$TOOLS_DIR/platform_install_systemd_units.sh"'), 3)
        self.assertEqual(deploy.count('PLATFORM_DEPLOY_SOURCE_DIR="$CANDIDATE/deploy"'), 3)
        self.assertIn("report_systemd_candidate_install_failure", deploy)
        self.assertIn(
            "RELEASE_INSTALL_DIAG schema=1 status=failed class=layout "
            "stage=runtime_prepare exit_status=1 release_slug=%s",
            deploy,
        )
        self.assertIn("REQUIRED_DEPLOY_INSTALL_FILES", validator)
        self.assertIn("release deploy source mode", validator)
        archive_preflight = deploy.index("if ! run_candidate_artifact_preflight; then")
        first_quiesce = deploy.index("quiesce_runtime_writers", archive_preflight)
        self.assertLess(archive_preflight, first_quiesce)
        installer = deploy.index('"$TOOLS_DIR/platform_install_systemd_units.sh"')
        restart = deploy.index("timing_record restart start", installer)
        stage_gate = deploy.index('"$PUBLIC_GATE_TOOL" stage-candidate-public', restart)
        open_gate = deploy.index('"$PUBLIC_GATE_TOOL" open', stage_gate)
        self.assertLess(installer, restart)
        self.assertLess(restart, stage_gate)
        self.assertLess(stage_gate, open_gate)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            host_tools = app / "shared" / "host-tools"
            host_tools.mkdir(parents=True)
            candidate = app / "releases" / "gha-123456-1-aaaaaaaaaaaa"
            candidate.mkdir(parents=True)
            candidate_deploy = candidate / "deploy"
            shutil.copytree(REPO_ROOT / "platform/deploy", candidate_deploy)
            source_paths = tuple(
                candidate_deploy / relative.removeprefix("deploy/")
                for relative in artifact_validator.REQUIRED_DEPLOY_INSTALL_FILES
            )
            self.assertEqual(len(source_paths), 6)
            self.assertTrue(all(path.is_file() and not path.is_symlink() for path in source_paths))
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o644 for path in source_paths))

            generation_inputs = []
            for name in CANDIDATE_RELEASE_HOST_TOOL_NAMES:
                source = TOOLS_DIR / name
                generation_inputs.append((
                    name,
                    hashlib.sha256(source.read_bytes()).hexdigest(),
                    stat.S_IMODE(source.stat().st_mode),
                ))
            generation_sha = hashlib.sha1(
                "\n".join(
                    f"{name}:{digest}:{mode:o}" for name, digest, mode in generation_inputs
                ).encode("ascii")
            ).hexdigest()
            generation = host_tools / generation_sha
            generation.mkdir(mode=0o755)
            for name in CANDIDATE_RELEASE_HOST_TOOL_NAMES:
                shutil.copy2(TOOLS_DIR / name, generation / name)
            generation.chmod(0o555)
            logging_tool = generation / "platform_install_logging.sh"
            destinations = {
                "PLATFORM_JOURNALD_DIR": root / "etc/systemd/journald.conf.d",
                "PLATFORM_RSYSLOG_DIR": root / "etc/rsyslog.d",
                "PLATFORM_LOGROTATE_DIR": root / "etc/logrotate.d",
            }
            fake_systemctl = root / "systemctl"
            fake_systemctl.write_text(
                "#!/usr/bin/env bash\n"
                "case \"${1:-}\" in\n"
                "  is-active) printf 'inactive\\n'; exit 3 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
                encoding="ascii",
            )
            fake_systemctl.chmod(0o755)
            base_env = {
                **os.environ,
                "PLATFORM_SYSTEMCTL_BIN": str(fake_systemctl),
                **{key: str(value) for key, value in destinations.items()},
            }
            base_env.pop("PLATFORM_DEPLOY_SOURCE_DIR", None)
            old_fallback = subprocess.run(
                [str(logging_tool)], env=base_env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertNotEqual(old_fallback.returncode, 0)
            self.assertFalse((host_tools / "deploy").exists())
            candidate_bound = subprocess.run(
                [str(logging_tool)],
                env={**base_env, "PLATFORM_DEPLOY_SOURCE_DIR": str(candidate_deploy)},
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            self.assertEqual(candidate_bound.returncode, 0, candidate_bound.stderr)
            installed = (
                destinations["PLATFORM_JOURNALD_DIR"] / "60-deadlock-platform-retention.conf",
                destinations["PLATFORM_RSYSLOG_DIR"] / "05-deadlock-platform.conf",
                *(destinations["PLATFORM_LOGROTATE_DIR"] / name for name in ("nginx", "rsyslog", "btmp", "ufw")),
            )
            for source, output in zip(source_paths, installed, strict=True):
                self.assertEqual(output.read_bytes(), source.read_bytes())

    def test_candidate_systemd_install_failure_uses_existing_bounded_marker(self) -> None:
        supervisor = (TOOLS_DIR / "platform_production_deploy_supervisor.sh").read_text(
            encoding="utf-8"
        )
        runner = self._candidate_diagnostic_runner_source(supervisor)
        source_sha = "a" * 40
        run_id = "123456"
        attempt = "1"
        slug = f"gha-{run_id}-{attempt}-{source_sha[:12]}"
        marker = (
            "RELEASE_INSTALL_DIAG schema=1 status=failed class=layout "
            f"stage=runtime_prepare exit_status=1 release_slug={slug}\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = root / "candidate.sh"
            candidate.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s' {shlex.quote(marker)} >&2\n"
                "exit 1\n",
                encoding="ascii",
            )
            candidate.chmod(0o700)
            result = self._run_candidate_diagnostic_runner(
                runner,
                candidate=candidate,
                diagnostic_parent=root / "diagnostics",
                release_slug=slug,
                source_sha=source_sha,
                run_id=run_id,
                attempt=attempt,
                host_tools_sha="b" * 40,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                result.stdout,
                "candidate_status=1 capture_state=complete "
                "install_diag_state=classified install_diag_reason=matched "
                "install_class=layout install_stage=runtime_prepare install_exit=1\n",
            )
            harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=result.stdout.rstrip("\n"),
                release_slug=slug,
                source_sha=source_sha,
            )
            public = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", harness],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin"}, check=False,
            )
            self.assertEqual(public.returncode, 1, public.stderr)
            self.assertIn("candidate_class=layout candidate_stage=runtime_prepare", public.stdout)
            self.assertNotIn("RELEASE_INSTALL_DIAG", public.stdout)

    def test_expired_E_fallback_requires_explicit_pinned_GH_metadata_and_archive(self) -> None:
        expected = {
            "source_sha": expired_E.E_SHA, "release_slug": expired_E.E_SLUG,
            "release_json_sha256": expired_E.E_RELEASE_JSON, "artifact_id": expired_E.E_ARTIFACT,
            "artifact_digest": expired_E.E_OUTER, "run_id": expired_E.E_RUN,
            "run_attempt": expired_E.E_ATTEMPT,
        }
        import io
        import tarfile
        manifest = (json.dumps({"source_git_commit": expired_E.E_SHA, "release_slug": expired_E.E_SLUG},
                               sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        expected["release_json_sha256"] = hashlib.sha256(manifest).hexdigest()
        tar_bytes = io.BytesIO()
        with tarfile.open(fileobj=tar_bytes, mode="w:gz") as archive:
            member = tarfile.TarInfo(f"{expired_E.E_SLUG}/RELEASE.json")
            member.size = len(manifest)
            archive.addfile(member, io.BytesIO(manifest))
        archive_bytes = tar_bytes.getvalue()
        origins = {"schema_version": 1, "baseline": expected}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "private"
            root.mkdir(mode=0o700)
            with patch.object(expired_E, "E_INNER", hashlib.sha256(archive_bytes).hexdigest()), \
                 patch.object(expired_E, "E_RELEASE_JSON", hashlib.sha256(manifest).hexdigest()), \
                 patch.object(expired_E, "_api_status", return_value=(404, None)), \
                 patch.object(expired_E, "_after_pinned_expiry", return_value=True), \
                 patch.object(expired_E, "_validate_original_E_producer"), \
                 patch.object(expired_E, "_download_prior", return_value=({f"{expired_E.E_SLUG}.tar.gz": archive_bytes}, {}, {})), \
                 patch.object(expired_E, "_verify_receipts", return_value=(origins, expected)):
                result = expired_E.verify_expired_fallback(root=root, expected=expected)
                self.assertEqual(Path(result["archive_path"]).read_bytes(), archive_bytes)
                existing = root / "handoff.tar.gz"
                existing.write_bytes(archive_bytes)
                verified = expired_E.verify_expired_fallback(root=root, expected=expected, archive_path=existing)
                self.assertEqual(verified["archive_sha256"], hashlib.sha256(archive_bytes).hexdigest())
                with self.assertRaises(expired_E.FallbackError):
                    expired_E.verify_expired_fallback(root=root, expected={**expected, "source_sha": "0" * 40})
                self.assertTrue(existing.exists())
                existing.write_bytes(b"substituted")
                with self.assertRaises(expired_E.FallbackError):
                    expired_E.verify_expired_fallback(root=root, expected=expected, archive_path=existing)

    def test_expired_E_fallback_fails_closed_for_live_or_missing_GH_metadata(self) -> None:
        expected = {
            "source_sha": expired_E.E_SHA, "release_slug": expired_E.E_SLUG,
            "release_json_sha256": expired_E.E_RELEASE_JSON, "artifact_id": expired_E.E_ARTIFACT,
            "artifact_digest": expired_E.E_OUTER, "run_id": expired_E.E_RUN,
            "run_attempt": expired_E.E_ATTEMPT,
        }
        metadata = {"id": int(expired_E.E_ARTIFACT),
                    "name": f"platform-release-artifact-{expired_E.E_RUN}-{expired_E.E_ATTEMPT}",
                    "digest": expired_E.E_OUTER, "size_in_bytes": 74032583, "expired": False,
                    "workflow_run": {"id": int(expired_E.E_RUN), "head_sha": expired_E.E_SHA,
                                     "head_branch": "dev", "run_attempt": int(expired_E.E_ATTEMPT)}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "private"
            root.mkdir(mode=0o700)
            with patch.object(expired_E, "_api_status", return_value=(200, metadata)), \
                 patch.object(expired_E, "_after_pinned_expiry", return_value=True), \
                 patch.object(expired_E, "_download_prior") as download:
                with self.assertRaises(expired_E.FallbackError):
                    expired_E.verify_expired_fallback(root=root, expected=expected)
                download.assert_not_called()
            with patch.object(expired_E, "_api_status", side_effect=expired_E.FallbackError("github_api_request_failed")), \
                 patch.object(expired_E, "_download_prior") as download:
                with self.assertRaises(expired_E.FallbackError):
                    expired_E.verify_expired_fallback(root=root, expected=expected)
                download.assert_not_called()
            with patch.object(expired_E, "_api_status", return_value=(404, None)), \
                 patch.object(expired_E, "_after_pinned_expiry", return_value=True), \
                 patch.object(expired_E, "_validate_original_E_producer"), \
                 patch.object(expired_E, "_download_prior", side_effect=expired_E.FallbackError("pinned_prior_artifact_identity_invalid")) as download:
                with self.assertRaises(expired_E.FallbackError):
                    expired_E.verify_expired_fallback(root=root, expected=expected)
                download.assert_called_once()
        prior_metadata = {
            "id": expired_E.INPUT_ID,
            "name": f"platform-candidate-acceptance-inputs-{expired_E.PRIOR_RUN}-{expired_E.PRIOR_ATTEMPT}",
            "digest": expired_E.INPUT_DIGEST, "size_in_bytes": expired_E.INPUT_SIZE, "expired": True,
            "created_at": "2026-12-14T00:12:13Z",
            "workflow_run": {"id": int(expired_E.PRIOR_RUN), "head_sha": expired_E.PRIOR_SHA,
                             "head_branch": "dev", "run_attempt": int(expired_E.PRIOR_ATTEMPT),
                             "repository_id": expired_E.REPO_ID, "head_repository_id": expired_E.REPO_ID},
        }
        with patch.object(expired_E, "_json_api", return_value=prior_metadata):
            with self.assertRaises(expired_E.FallbackError):
                expired_E._artifact_meta(expired_E.INPUT_ID, prior_metadata["name"], expired_E.INPUT_DIGEST, expired_E.INPUT_SIZE)

    def test_expired_E_fallback_is_shared_by_both_acceptance_consumers(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-production-deploy.yml").read_text(encoding="utf-8")
        materializer = (
            TOOLS_DIR / "platform_candidate_baseline_materializer.sh"
        ).read_text(encoding="utf-8")
        fallback = (
            TOOLS_DIR / "platform_baseline_artifact_expiry_fallback.py"
        ).read_text(encoding="utf-8")
        sealer = workflow_job(workflow, "seal-candidate-acceptance-inputs")
        target = workflow_job(workflow, "target-candidate-acceptance")
        baseline = workflow_job(workflow, "baseline-candidate-acceptance")
        baseline_identity = baseline.split(
            "      - name: Revalidate original GitHub release artifact identities\n", 1
        )[1].split("      - name:", 1)[0]

        self.assertIn(
            '"$GITHUB_WORKSPACE/target-source/platform/tools/platform_baseline_artifact_expiry_fallback.py"',
            materializer,
        )
        self.assertIn('--active-json "$ACTIVE_BASELINE_JSON"', materializer)
        self.assertIn('if [[ "$expected_size" == expired ]]; then', materializer)
        self.assertIn('value.get("expired") is True', materializer)
        self.assertIn('value.get("expired") is not False', materializer)
        self.assertIn(
            'if [[ "$baseline_p9" == true || "$baseline_deploy_incident" == true '
            '|| "$baseline_f39" == true || "$baseline_e61" == true || "$baseline_r4ed" == true '
            '|| "$baseline_rc7" == true || "$baseline_ra8b" == true ]]; then\n'
            '    echo "Exact attested predecessor baseline artifact metadata became unavailable." >&2\n'
            '    exit 1',
            materializer,
        )
        for branch, selector, label, artifact_id in (
            ("if", "ra8b", "a8b", 18100544651),
            ("elif", "rc7", "c7", 17948730257),
            ("elif", "r4ed", "4ed", 17479589395),
        ):
            with self.subTest(predecessor=label):
                recovered = materializer.split(f'\n{branch} [[ "$baseline_{selector}" == true ]]; then', 1)[1].split(
                    "\nelif ", 1
                )[0]
                self.assertIn(f'"${selector}_release_artifact_id" == {artifact_id}', recovered)
                self.assertIn(f'artifact_id="${selector}_release_artifact_id"', recovered)
                self.assertNotIn("platform_baseline_artifact_expiry_fallback.py", recovered)
                guard = f'if {selector}_text == "true":'
                self.assertLess(materializer.index(guard), materializer.index('if value.get("expired") is True:'))
                metadata = materializer.split(guard, 1)[1].split("\nif ", 1)[0]
                self.assertIn(f"pin = {selector.upper()}_PROFILE.release_artifact", metadata)
                self.assertIn('value.get("expired") is not False', metadata)
                self.assertIn(f'raise SystemExit("{label} predecessor baseline artifact differs', metadata)
                if selector == "ra8b":
                    archive = materializer.split("archive_sha = hashlib.sha256(archive_path.read_bytes())", 1)[1]
                    self.assertIn(guard, archive)
                    self.assertIn(
                        '    if (archive_sha != ra8b_archive_sha or archive_sha != RA8B_HOST_DIGESTS["archive_sha256"]\n'
                        '            or release_json_sha != RA8B_HOST_DIGESTS["release_json_sha256"]):\n'
                        '        raise SystemExit("a8b predecessor baseline archive differs',
                        archive.split(guard, 1)[1].split("\nif ", 1)[0],
                    )
                else:
                    self.assertIn(
                        f'if {selector}_text == "true" and archive_sha != {selector}_archive_sha:\n'
                        f'    raise SystemExit("{label} predecessor baseline archive differs',
                        materializer,
                    )
        self.assertIn('if role == "baseline" and artifact_id == int("15339066072"):', baseline_identity)
        self.assertIn('if role == "baseline" and value.get("expired") is True:', baseline_identity)
        self.assertIn('fail(role_code, "artifact_expired_or_unknown")', baseline_identity)
        self.assertIn("--archive", baseline_identity)
        self.assertIn("--origins-json", baseline_identity)
        self.assertIn(
            "original_E_expiry_metadata_invalid",
            fallback,
        )

        self.assertIn(
            "BASELINE_ARCHIVE: ${{ steps.baseline_artifact.outputs.baseline_archive_path }}",
            sealer,
        )
        self.assertIn(
            "handoff_artifact_id: ${{ steps.publish_acceptance_inputs.outputs.artifact-id }}",
            sealer,
        )
        self.assertIn(
            "handoff_artifact_digest: ${{ steps.publish_acceptance_inputs.outputs.artifact-digest }}",
            sealer,
        )
        self.assertIn(
            "archive_origins_json: ${{ steps.seal_acceptance_inputs.outputs.archive_origins_json }}",
            sealer,
        )
        for consumer in (target, baseline):
            for binding in (
                'platform_candidate_acceptance_handoff.py" wait',
                'platform_candidate_acceptance_handoff.py" verify',
                "INPUT_ARTIFACT_ID: ${{ steps.authority.outputs.handoff_artifact_id }}",
                "INPUT_ARTIFACT_DIGEST: ${{ steps.authority.outputs.handoff_artifact_digest }}",
                "CANDIDATE_ARTIFACT_ID: ${{ steps.authority.outputs.candidate_artifact_id }}",
                "CANDIDATE_ARTIFACT_DIGEST: ${{ steps.authority.outputs.candidate_artifact_digest }}",
                "EXPECTED_ARCHIVE_ORIGINS_SHA256: ${{ steps.authority.outputs.origins_sha256 }}",
            ):
                self.assertIn(binding, consumer)
        aggregate = workflow_job(workflow, "candidate-acceptance")
        for field in ("handoff_artifact_id", "handoff_artifact_digest", "archive_origins_json",
                      "candidate_artifact_id", "candidate_artifact_digest"):
            self.assertIn(f"needs.seal-candidate-acceptance-inputs.outputs.{field}", aggregate)

    def test_expired_E_fallback_second_consumer_cli_requires_exact_handoff(self) -> None:
        candidate_sha = "ef0fdce0decc0bbcda14525dc77384a5ae177b32"
        candidate_run = "49199936833"
        candidate = {
            "source_sha": candidate_sha,
            "release_slug": f"gha-{candidate_run}-1-{candidate_sha[:12]}",
            "artifact_sha256": "db98698c18c506ba1446c3e42fe50665c9b7230ee9ac97617b58662d153ae5ff",
            "release_json_sha256": "909f44c5efc2d5c758309906fd266616814bac452a66584021fac59e89aa572e",
            "outer_artifact_id": "16711623194",
            "outer_artifact_digest": "sha256:5e174a1cf9a351485e647fbf4032d5a69d91c8cf5fda4239d916836bad5a179e",
            "run_id": candidate_run, "run_attempt": "1",
        }
        pinned_candidate = {
            "source_sha": expired_E.PRIOR_SHA,
            "release_slug": f"gha-{expired_E.PRIOR_RUN}-{expired_E.PRIOR_ATTEMPT}-{expired_E.PRIOR_SHA[:12]}",
            "artifact_sha256": "daf730efc16ca1cad21e30713d4bb83be0fdfb68ed1bdd3412e725f37d90c359",
            "release_json_sha256": "0b3a980691d781b6601516611244afe2891bb5090332fea613f4ff6f5c4d5637",
            "outer_artifact_id": expired_E.TARGET_ARTIFACT_ID,
            "outer_artifact_digest": expired_E.TARGET_ARTIFACT_DIGEST,
            "run_id": expired_E.PRIOR_RUN, "run_attempt": expired_E.PRIOR_ATTEMPT,
        }
        origins = {"schema_version": 1, "baseline": {
            "source_sha": expired_E.E_SHA, "release_slug": expired_E.E_SLUG,
            "artifact_sha256": expired_E.E_INNER, "release_json_sha256": expired_E.E_RELEASE_JSON,
            "outer_artifact_id": expired_E.E_ARTIFACT, "outer_artifact_digest": expired_E.E_OUTER,
            "run_id": expired_E.E_RUN, "run_attempt": expired_E.E_ATTEMPT,
        }, "candidate": candidate}
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "baseline.tar.gz"
            archive.write_bytes(b"fixture")
            argv = ["fallback.py", "--root", temporary, "--archive", str(archive),
                    "--origins-json", json.dumps(origins, sort_keys=True, separators=(",", ":"))]
            result = {"archive_path": str(archive), "origins": {
                "schema_version": 1, "baseline": origins["baseline"], "candidate": pinned_candidate,
            }}
            with patch.object(sys, "argv", argv), patch.object(expired_E, "verify_expired_fallback", return_value=result):
                with redirect_stdout(io.StringIO()):
                    # The pinned prior target P legitimately differs from the current
                    # target P; only the unchanged E row is shared across runs.
                    self.assertEqual(expired_E._main(), 0)
            bad_candidate = {**origins, "candidate": {**candidate, "source_sha": "0" * 40}}
            argv[-1] = json.dumps(bad_candidate, sort_keys=True, separators=(",", ":"))
            with patch.object(sys, "argv", argv), patch.object(expired_E, "verify_expired_fallback") as verify:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(expired_E._main(), 1)
                verify.assert_not_called()
            bad = {**origins, "baseline": {**origins["baseline"], "source_sha": "0" * 40}}
            argv[-1] = json.dumps(bad, sort_keys=True, separators=(",", ":"))
            with patch.object(sys, "argv", argv), patch.object(expired_E, "verify_expired_fallback") as verify:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(expired_E._main(), 1)
                verify.assert_not_called()

    def test_operator_storage_retention_units_are_installed_safely(self) -> None:
        installer = (TOOLS_DIR / "platform_install_systemd_units.sh").read_text(
            encoding="utf-8"
        )
        service = (
            REPO_ROOT
            / "platform/deploy/systemd/deadlock-operator-storage-retention.service"
        ).read_text(encoding="utf-8")
        timer = (
            REPO_ROOT
            / "platform/deploy/systemd/deadlock-operator-storage-retention.timer"
        ).read_text(encoding="utf-8")

        self.assertIn("deadlock-operator-storage-retention.service", installer)
        self.assertIn("deadlock-operator-storage-retention.timer", installer)
        reload_before_enable = installer.index(
            'run_systemctl daemon-reload\n\nif [[ "$ENABLE_SYSTEMD_UNITS"'
        )
        self.assertLess(
            installer.index('install -o root -g root -m 0644 "$SYSTEMD_SRC_DIR/$unit_name"'),
            reload_before_enable,
        )
        enable_start = installer.index("run_systemctl enable --now \\")
        enable_end = installer.index("\nfi", enable_start)
        enable_block = installer[enable_start:enable_end]
        self.assertLess(reload_before_enable, enable_start)
        self.assertIn("deadlock-operator-storage-retention.timer", enable_block)
        self.assertIn(
            "ConditionPathExists=/opt/oldsparky/platform/current/tools/"
            "platform_operator_storage_retention.py",
            service,
        )
        self.assertIn(
            "ExecStart=/usr/bin/python3 -I -B "
            "/opt/oldsparky/platform/current/tools/"
            "platform_operator_storage_retention.py --apply",
            service,
        )
        self.assertIn(
            "After=deadlock-maintenance.service deadlock-offsite-backup.service",
            service,
        )
        self.assertIn("User=root", service)
        self.assertIn("CPUQuota=25%", service)
        self.assertIn("MemoryMax=512M", service)
        self.assertIn("TimeoutStartSec=30min", service)
        self.assertNotIn("PrivateTmp=", service)
        self.assertNotIn("ProtectProc=", service)
        self.assertIn("OnCalendar=*-*-* 07:00:00", timer)
        self.assertIn("RandomizedDelaySec=30m", timer)
        self.assertIn("Persistent=true", timer)

    def test_build_output_uses_common_checkout_and_existing_retention_owner(self) -> None:
        builder_source = BUILD_SCRIPT.read_text(encoding="utf-8")
        function_start = builder_source.index("resolve_release_output_dir() {")
        function_end = builder_source.index("\n}\n", function_start) + 3
        resolver_source = builder_source[function_start:function_end]

        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            workspace = Path(temporary)
            primary = workspace / "primary checkout with spaces"
            (primary / "platform" / "tools").mkdir(parents=True)
            (primary / "platform" / "tools" / "platform_build_release.sh").write_text(
                "#!/usr/bin/env bash\n", encoding="ascii"
            )
            subprocess.run(
                ["git", "init", "--quiet", "--initial-branch=dev", str(primary)],
                check=True,
                capture_output=True,
                text=True,
            )
            for key, value in (
                ("user.name", "Release Cache Fixture"),
                ("user.email", "release-cache-fixture@example.invalid"),
            ):
                subprocess.run(
                    ["git", "-C", str(primary), "config", key, value],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            subprocess.run(
                ["git", "-C", str(primary), "add", "platform"],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "-C", str(primary), "commit", "--quiet", "-m", "fixture"],
                check=True,
                capture_output=True,
                text=True,
            )
            linked = workspace / "linked worktree with spaces"
            subprocess.run(
                [
                    "git", "-C", str(primary), "worktree", "add", "--quiet",
                    "--detach", str(linked),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            def resolve(root: Path, *, override: str | None = None) -> Path:
                environment = os.environ.copy()
                environment["ROOT_DIR"] = str(root)
                environment.pop("PLATFORM_RELEASE_OUTPUT_DIR", None)
                if override is not None:
                    environment["PLATFORM_RELEASE_OUTPUT_DIR"] = override
                result = subprocess.run(
                    ["bash", "-c", resolver_source + "\nresolve_release_output_dir"],
                    check=True,
                    capture_output=True,
                    text=True,
                    env=environment,
                )
                return Path(result.stdout.rstrip("\n"))

            canonical_output = primary / "platform" / "dist" / "releases"
            self.assertEqual(resolve(primary / "platform"), canonical_output)
            self.assertEqual(resolve(linked / "platform"), canonical_output)
            override = str(workspace / "explicit output with spaces")
            self.assertEqual(
                resolve(linked / "platform", override=override), Path(override)
            )

            bundle_root = workspace / "source bundle" / "platform"
            bundle_root.mkdir(parents=True)
            self.assertEqual(
                resolve(bundle_root), bundle_root / "dist" / "releases"
            )
            bare_root = workspace / "source.git"
            subprocess.run(
                ["git", "init", "--bare", "--quiet", str(bare_root)],
                check=True,
                capture_output=True,
                text=True,
            )
            bare_platform = bare_root / "platform"
            bare_platform.mkdir()
            self.assertEqual(
                resolve(bare_platform), bare_platform / "dist" / "releases"
            )
            self.assertEqual(
                resolve(primary / "platform", override=""), canonical_output
            )

            canonical_output.mkdir(parents=True)
            lock_fd = os.open(canonical_output, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked = subprocess.run(
                    [
                        "bash", "-c",
                        'exec {fd}<"$1"; /usr/bin/flock -n "$fd"',
                        "release-cache-lock-test", str(resolve(linked / "platform")),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(blocked.returncode, 0)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

            slug = "gha-40101456085-1-971753818d69"
            self.assertIn(
                'ARTIFACT_PATH="$OUTPUT_DIR/$RELEASE_SLUG.tar.gz"',
                builder_source,
            )
            cached_archive = canonical_output / f"{slug}.tar.gz"
            cached_checksum = canonical_output / f"{slug}.tar.gz.sha256"
            cached_archive.write_bytes(b"validated release archive fixture\n")
            cached_checksum.write_text(
                "0" * 64 + f"  {cached_archive.name}\n", encoding="ascii"
            )
            self.assertEqual(
                platform_storage_maintenance.artifact_slug(cached_archive),
                slug,
            )
            self.assertEqual(
                platform_storage_maintenance.artifact_slug(cached_checksum),
                slug,
            )
            self.assertIn('exec {BUILD_LOCK_FD}<"$OUTPUT_DIR"', builder_source)
            self.assertIn('/usr/bin/flock -n "$BUILD_LOCK_FD"', builder_source)

    def test_fresh_venv_capacity_binds_exact_inputs_and_expanded_wheels(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory) / "release"
            wheelhouse = release / "wheelhouse"
            wheelhouse.mkdir(parents=True)
            venv = Path(directory) / "venv"
            venv.mkdir()
            (venv / "runtime").write_bytes(b"measured allocation\n")
            wheel = wheelhouse / "pip-26.1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("pip/__init__.py", b"runtime\n")
            wheel.chmod(0o444)
            for relative in venv_capacity.INPUTS:
                path = release / relative
                raw = (
                    hashlib.sha256(wheel.read_bytes()).hexdigest().encode()
                    + b"  " + wheel.name.encode() + b"\n"
                    if relative.endswith("WHEELHOUSE.sha256") else b"pip==26.1.2\n"
                )
                path.write_bytes(raw)
                path.chmod(0o444)
            evidence = venv_capacity.measure(release, venv)
            self.assertEqual(evidence["wheelhouse_expanded_bytes"], len(b"runtime\n"))
            self.assertEqual(
                evidence["builder_allocated_bytes"],
                (venv.stat().st_blocks + (venv / "runtime").stat().st_blocks) * 512,
            )
            metadata = release / "RELEASE.json"
            # Execute the builder's actual metadata writer with measured
            # evidence, so its argument wiring and JSON schema are covered.
            writer = BUILD_SCRIPT.read_text().split(
                '  "$VENV_INSTALL_EVIDENCE" <<\'PY\'\n', 1
            )[1].split("\nPY\n", 1)[0]
            payload = release_payload()
            subprocess.run(
                [sys.executable, "-I", "-c", writer, str(metadata),
                 *[str(payload[key]) for key in (
                     "release_slug", "built_at_utc", "release_ref", "source_git_commit",
                     "web_build_id", "node_version", "npm_version",
                 )], json.dumps(evidence)],
                check=True, capture_output=True, text=True,
            )
            metadata.chmod(0o444)
            parsed = artifact_validator._parse_release_json(
                metadata.read_bytes(), release_slug=RELEASE_SLUG
            )
            self.assertEqual(parsed["python_venv_install_evidence"], evidence)
            self.assertEqual(venv_capacity.verify_evidence(release), evidence)
            for malformed in (
                None, [], {}, {**evidence, "extra": 1},
                {**evidence, "schema": True},
                {**evidence, "builder_allocated_bytes": True},
                {**evidence, "builder_allocated_bytes": -1},
                {**evidence, "wheelhouse_expanded_bytes": 4 * 1024**3 + 1},
                {**evidence, "host_overhead_bytes": 1},
                {**evidence, "inputs_sha256": "A" * 64},
            ):
                with self.subTest(malformed=malformed):
                    metadata.write_text(json.dumps({"python_venv_install_evidence": malformed}))
                    with self.assertRaisesRegex(venv_capacity.CapacityError, "evidence_schema"):
                        venv_capacity.verify_evidence(release)
            metadata.write_text('{"python_venv_install_evidence":{},"python_venv_install_evidence":{}}')
            with self.assertRaisesRegex(venv_capacity.CapacityError, "release_metadata"):
                venv_capacity.verify_evidence(release)
            metadata.write_text(json.dumps({"python_venv_install_evidence": evidence}))
            for relative in venv_capacity.INPUTS:
                with self.subTest(input=relative):
                    path = release / relative
                    original = path.read_bytes()
                    path.write_bytes(original + b"changed\n")
                    with self.assertRaisesRegex(venv_capacity.CapacityError, "evidence_binding"):
                        venv_capacity.verify_evidence(release)
                    path.write_bytes(original)
            bad_expansion = {**evidence, "wheelhouse_expanded_bytes": 1}
            metadata.write_text(json.dumps({"python_venv_install_evidence": bad_expansion}))
            with self.assertRaisesRegex(venv_capacity.CapacityError, "evidence_binding"):
                venv_capacity.verify_evidence(release)
            metadata.write_text(json.dumps({"python_venv_install_evidence": evidence}))
            # Changing wheel bytes alone preserves the input digest but must
            # fail the independently verified manifest before expansion.
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("pip/__init__.py", b"changed\n")
            with self.assertRaisesRegex(venv_capacity.CapacityError, "wheelhouse_binding"):
                venv_capacity.verify_evidence(release)

    def test_fresh_venv_capacity_rejects_unsafe_paths_and_bounded_zip_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            release = Path(directory)
            wheelhouse = release / "wheelhouse"
            wheelhouse.mkdir()
            wheel = wheelhouse / "pip-26.1.2-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("pip/a", b"one")
                archive.writestr("pip/b", b"two")
            wheel.chmod(0o444)
            manifest = wheelhouse / "WHEELHOUSE.sha256"
            manifest.write_text(hashlib.sha256(wheel.read_bytes()).hexdigest() + "  " + wheel.name + "\n")
            manifest.chmod(0o444)
            with patch.object(venv_capacity, "MAX_ENTRIES", 1):
                with self.assertRaisesRegex(venv_capacity.CapacityError, "wheelhouse_entries"):
                    venv_capacity.wheelhouse_expanded_bytes(release)
            with patch.object(venv_capacity, "MAX_EXPANDED_BYTES", 5):
                with self.assertRaisesRegex(venv_capacity.CapacityError, "wheelhouse_size"):
                    venv_capacity.wheelhouse_expanded_bytes(release)
            original = release / "original.whl"
            wheel.rename(original)
            wheel.symlink_to(original)
            with self.assertRaisesRegex(venv_capacity.CapacityError, "wheelhouse_metadata"):
                venv_capacity.wheelhouse_expanded_bytes(release)
            wheel.unlink()
            os.link(original, wheel)
            with self.assertRaisesRegex(venv_capacity.CapacityError, "wheelhouse_metadata"):
                venv_capacity.wheelhouse_expanded_bytes(release)
            wheel.unlink()
            original.rename(wheel)
            moved = release / "moved-wheelhouse"
            wheelhouse.rename(moved)
            wheelhouse.symlink_to(moved, target_is_directory=True)
            with self.assertRaisesRegex(venv_capacity.CapacityError, "wheelhouse_metadata"):
                venv_capacity.wheelhouse_expanded_bytes(release)
            wheelhouse.unlink()
            moved.rename(wheelhouse)
            venv = release / "venv"
            venv.mkdir()
            (venv / "safe").write_bytes(b"allocated")
            (venv / "external-link").symlink_to("/nonexistent-unfollowed-target")
            self.assertGreater(venv_capacity.allocated_bytes(venv), 0)
            allocated = venv_capacity.allocated_bytes(venv)
            self.assertEqual(venv_capacity.allocated_bytes(venv, maximum=allocated), allocated)
            with self.assertRaisesRegex(venv_capacity.CapacityError, "venv_size"):
                venv_capacity.allocated_bytes(venv, maximum=allocated - 1)
            venv_link = release / "venv-link"
            venv_link.symlink_to(venv, target_is_directory=True)
            with self.assertRaisesRegex(venv_capacity.CapacityError, "venv_metadata"):
                venv_capacity.allocated_bytes(venv_link)
            os.link(venv / "safe", venv / "hardlink")
            with self.assertRaisesRegex(venv_capacity.CapacityError, "venv_metadata"):
                venv_capacity.allocated_bytes(venv)

    @staticmethod
    def _autodeploy_dispatch_payload(mode: str = "deploy") -> dict[str, object]:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-autodeploy.yml"
        ).read_text(encoding="utf-8")
        marker = '--data "$(/usr/bin/python3 - "$SOURCE_RUN_ID"'
        start = workflow.index(marker)
        heredoc_start = workflow.index("<<'PY'\n", start) + len("<<'PY'\n")
        heredoc_end = workflow.index("\n          PY", heredoc_start)
        generator = textwrap.dedent(workflow[heredoc_start:heredoc_end])
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                generator,
                "12345678901",
                "2",
                mode,
                "12345678902",
                "3",
                "false",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError("auto-deploy dispatch payload generator failed")
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise AssertionError("auto-deploy dispatch payload is not an object")
        return payload

    @staticmethod
    def _candidate_diagnostic_runner_source(supervisor: str) -> str:
        """Return the production runner heredoc for isolated subprocess tests."""

        invocation = supervisor.index('candidate_result="$(')
        heredoc_start = supervisor.index("<<'PY'\n", invocation) + len("<<'PY'\n")
        heredoc_end = supervisor.index("\nPY\n  2>/dev/null\n)", heredoc_start)
        runner = supervisor[heredoc_start:heredoc_end]
        if runner.count('"/var/tmp"') != 1:
            raise AssertionError("runner must have one diagnostic-root test seam")
        return runner

    @staticmethod
    def _deploy_shell_function_source(source: str, name: str) -> str:
        match = re.search(
            rf"^{re.escape(name)}\(\) \{{\n(?P<body>.*?)^\}}",
            source,
            re.MULTILINE | re.DOTALL,
        )
        if match is None:
            raise AssertionError(f"deploy helper is missing: {name}")
        return f"{name}() {{\n{match.group('body')}\n}}"

    @staticmethod
    def _run_candidate_diagnostic_runner(
        runner: str,
        *,
        candidate: Path,
        diagnostic_parent: Path,
        release_slug: str,
        source_sha: str,
        run_id: str,
        attempt: str,
        host_tools_sha: str,
    ) -> subprocess.CompletedProcess[str]:
        """Execute the exact embedded runner with only its root redirected."""

        diagnostic_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chown(diagnostic_parent, 0, 0)
        os.chmod(diagnostic_parent, 0o1777)
        isolated = runner.replace(
            '"/var/tmp"', json.dumps(str(diagnostic_parent)), 1
        )
        inherited_sigterm = signal.getsignal(signal.SIGTERM)
        reset_then_exec = (
            "import os, signal, sys; "
            "signal.signal(signal.SIGTERM, signal.SIG_DFL); "
            "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM}); "
            "os.execv(sys.executable, [sys.executable, '-I', '-B', '-', *sys.argv[1:]])"
        )
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                reset_then_exec,
                str(candidate),
                "/fixture/release.tar.gz",
                "/fixture/runtime",
                release_slug,
                source_sha,
                run_id,
                attempt,
                host_tools_sha,
                "/fixture/extracted-bootstrap-release",
            ],
            input=isolated,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
            timeout=15,
            check=False,
        )
        if signal.getsignal(signal.SIGTERM) != inherited_sigterm:
            raise AssertionError("candidate runner changed the parent SIGTERM disposition")
        return completed

    @staticmethod
    def _candidate_diagnostic_marker_harness(
        supervisor: str, *, result: str, release_slug: str, source_sha: str
    ) -> str:
        """Compose the production result parser with the production marker code."""

        functions_start = supervisor.index("set_failure_context() {")
        functions_end = supervisor.index("\nvalidate_systemctl_binary() {", functions_start)
        functions = supervisor[functions_start:functions_end]
        parser_start = supervisor.index(
            'if [[ "$candidate_result" =~ ^candidate_status=',
            supervisor.index('candidate_result="$('),
        )
        outer_else = supervisor.index(
            '\nelse\n  set_failure_context preflight preflight internal\n'
            '  fail "candidate diagnostic capture could not be started"\nfi',
            parser_start,
        )
        parser_end = outer_else + len(
            '\nelse\n  set_failure_context preflight preflight internal\n'
            '  fail "candidate diagnostic capture could not be started"\nfi'
        )
        # Keep the inner result parser and the state/exit handling below the
        # command-substitution shell branch. The real runner always returns
        # one line here, so its command-substitution outer failure arm cannot
        # be reached by this fixture.
        parser = supervisor[parser_start:outer_else]
        suffix_start = parser_end
        parser += supervisor[suffix_start : supervisor.index(
            "\n# The candidate deploy process has returned", suffix_start
        )]
        return "\n".join(
            (
                "set -Eeuo pipefail",
                f"release_slug={shlex.quote(release_slug)}",
                f"target_sha={shlex.quote(source_sha)}",
                f"artifact_run_id={shlex.quote(release_slug.split('-')[1])}",
                f"artifact_attempt={shlex.quote(release_slug.split('-')[2])}",
                'TIMING_MARKER_PATH=""',
                f"candidate_result={shlex.quote(result)}",
                'candidate_diag_state=""',
                'candidate_diag_reason=""',
                'candidate_install_class=""',
                'candidate_install_stage=""',
                'candidate_install_exit_status=""',
                functions,
                parser,
            )
        )

    def _install_supervisor_fixture(
        self, root: Path, *, deploy_lock_wait_seconds: int = 120
    ) -> tuple[Path, Path, Path, Path]:
        """Install an exact supervisor copy under the production path shape.

        The real supervisor derives its trusted generation from ``BASH_SOURCE``
        and uses absolute production lock paths.  Keep this subprocess fixture
        isolated to one unique host-tools generation and two unique lock files;
        no production helper or shared lock is replaced.
        """

        caller_id = self.id()
        if caller_id not in platform_test_catalog.TEST_ENVIRONMENT_REQUIREMENTS:
            raise RuntimeError(
                "LOCAL GATE BLOCKED: supervisor ownership fixture caller is not "
                "registered for the hosted root test environment"
            )
        requirement_issues = platform_test_catalog.test_environment_requirement_issues(
            (caller_id,), os.environ
        )
        if requirement_issues:
            raise RuntimeError(
                "LOCAL GATE BLOCKED: supervisor ownership fixture requires "
                "the canonical hosted root test environment"
            )
        if os.geteuid() != 0:
            raise RuntimeError(
                "LOCAL GATE BLOCKED: supervisor ownership fixture requires root"
            )
        host_tools_root = Path("/opt/oldsparky/platform/shared/host-tools")
        host_tools_root.mkdir(parents=True, exist_ok=True)
        generation = hashlib.sha1(str(root).encode("utf-8")).hexdigest()
        generation_dir = host_tools_root / generation
        if generation_dir.exists() or generation_dir.is_symlink():
            raise AssertionError("supervisor fixture generation unexpectedly exists")
        generation_dir.mkdir(mode=0o555)
        os.chown(generation_dir, 0, 0)
        os.chmod(generation_dir, 0o555)

        release_lock = Path(f"/run/lock/oldsparky-pr115-release-{generation[:16]}.lock")
        retained_lock = Path(f"/run/lock/oldsparky-pr115-retained-{generation[:16]}.lock")
        if (
            release_lock.exists()
            or release_lock.is_symlink()
            or retained_lock.exists()
            or retained_lock.is_symlink()
        ):
            raise AssertionError("supervisor fixture lock unexpectedly exists")

        lock_source = (TOOLS_DIR / "platform_release_lock.sh").read_text(encoding="utf-8")
        lock_source = lock_source.replace(
            'PLATFORM_RELEASE_LOCK_CANONICAL_PATH="/run/lock/oldsparky-platform-release.lock"',
            f'PLATFORM_RELEASE_LOCK_CANONICAL_PATH="{release_lock}"',
            1,
        )
        lock_source = lock_source.replace(
            (
                'PLATFORM_RETAINED_LOAD_LOCK_CANONICAL_PATH='
                '"/run/lock/oldsparky-retained-load-matrix.lock"'
            ),
            f'PLATFORM_RETAINED_LOAD_LOCK_CANONICAL_PATH="{retained_lock}"',
            1,
        )
        lock_source = lock_source.replace(
            "platform_release_lock_open() {",
            "platform_release_lock_open_original() {",
            1,
        )
        lock_source = lock_source.replace(
            "platform_retained_load_lock_open() {",
            "platform_retained_load_lock_open_original() {",
            1,
        )
        lock_source += textwrap.dedent(
            """

            platform_release_lock_open() {
              runtime="${PLATFORM_TEST_RUNTIME:-$runtime}"
              platform_release_lock_open_original
            }

            platform_retained_load_lock_open() {
              runtime="${PLATFORM_TEST_RUNTIME:-$runtime}"
              platform_retained_load_lock_open_original
            }
            """
        )

        from tools import platform_host_tools_bundle

        # The deployed C supervisor requires the complete immutable generation.
        # The fixture used to model only the v4 subset, which now fails before
        # the intended injected preflight/cleanup boundary.
        host_tool_files = platform_host_tools_bundle.HOST_TOOL_FILES
        for name in host_tool_files:
            destination = generation_dir / name
            if name == "platform_release_lock.sh":
                destination.write_text(lock_source, encoding="utf-8")
            elif name == "platform_production_deploy_supervisor.sh":
                supervisor_source = (TOOLS_DIR / name).read_text(encoding="utf-8")
                destination.write_text(
                    supervisor_source.replace(
                        "flock -w 120 -E",
                        f"flock -w {deploy_lock_wait_seconds} -E",
                        1,
                    ),
                    encoding="utf-8",
                )
            else:
                shutil.copyfile(TOOLS_DIR / name, destination)
            os.chown(destination, 0, 0)
            os.chmod(destination, 0o555)

        supervisor = generation_dir / "platform_production_deploy_supervisor.sh"
        return supervisor, release_lock, retained_lock, generation_dir

    @staticmethod
    def _copy_staged_live_qa_builder(root: Path) -> tuple[Path, Path]:
        tools = root / "candidate" / "tools"
        tools.mkdir(parents=True, mode=0o755)
        for name in (
            "platform_build_live_qa_runtime.py",
            "platform_live_qa_guard.py",
            "platform_live_qa_machine_lock.py",
        ):
            destination = tools / name
            shutil.copyfile(TOOLS_DIR / name, destination)
            os.chmod(destination, 0o644)
        return (
            tools / "platform_build_live_qa_runtime.py",
            tools / "platform_live_qa_guard.py",
        )

    @staticmethod
    def _run_staged_live_qa_help(builder: Path, root: Path) -> subprocess.CompletedProcess[str]:
        decoy = root / "decoy"
        decoy.mkdir(mode=0o755)
        (decoy / "platform_live_qa_guard.py").write_text(
            "raise RuntimeError('ambient guard loaded')\n",
            encoding="utf-8",
        )
        environment = {
            "HOME": str(root / "home"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(decoy),
        }
        return subprocess.run(
            ["/usr/bin/python3", "-I", str(builder), "--help"],
            cwd=decoy,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_staged_live_qa_builder_import_is_hermetic(self) -> None:
        build_script = BUILD_SCRIPT.read_text()
        runtime_source = (TOOLS_DIR / "platform_build_live_qa_runtime.py").read_text()
        self.assertIn(
            '"$ROOT_DIR/.venv_platform/bin/python" -I -B \\\n'
            '  "$STAGING_DIR/tools/platform_build_live_qa_runtime.py"',
            build_script,
        )
        self.assertIn("--source-only", build_script)
        self.assertIn("importlib.util.spec_from_file_location", runtime_source)
        self.assertNotIn("sys.path.insert", runtime_source)
        self.assertNotIn("PYTHONPATH", runtime_source)

        with tempfile.TemporaryDirectory() as temporary:
            builder, _guard = self._copy_staged_live_qa_builder(Path(temporary))
            completed = self._run_staged_live_qa_help(builder, Path(temporary))

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--platform-root", completed.stdout)
        self.assertNotIn("ambient guard loaded", completed.stderr)

    def test_staged_live_qa_builder_rejects_unsafe_guard_metadata(self) -> None:
        for mutation in ("symlink", "writable"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                builder, guard = self._copy_staged_live_qa_builder(Path(temporary))
                if mutation == "symlink":
                    decoy = Path(temporary) / "guard-decoy.py"
                    decoy.write_text("# decoy\n", encoding="utf-8")
                    guard.unlink()
                    guard.symlink_to(decoy)
                else:
                    os.chmod(guard, 0o666)

                completed = self._run_staged_live_qa_help(
                    builder, Path(temporary)
                )

            self.assertNotEqual(completed.returncode, 0)
            diagnostic = json.loads(completed.stderr)
            self.assertEqual(diagnostic["phase"], "validate-input")
            self.assertEqual(diagnostic["reason"], "invalid-input")
            self.assertEqual(diagnostic["cleanup"], "not-needed")
            self.assertNotIn("Traceback", completed.stderr)

    @staticmethod
    def _write_fixture_file(path: Path, payload: bytes, *, mode: int = 0o644) -> None:
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        path.write_bytes(payload)
        os.chown(path, 0, 0)
        os.chmod(path, mode)

    @staticmethod
    def _write_fixture_zip(
        path: Path,
        entries: list[tuple[str, bytes, str]],
    ) -> None:
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
            for name, payload, kind in entries:
                if kind == "directory":
                    info = zipfile.ZipInfo(name.rstrip("/") + "/")
                    info.create_system = 3
                    info.external_attr = (stat.S_IFDIR | 0o755) << 16
                    archive.writestr(info, b"")
                elif kind == "symlink":
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    archive.writestr(info, payload)
                elif kind == "special":
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFIFO | 0o644) << 16
                    archive.writestr(info, payload)
                else:
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFREG | 0o644) << 16
                    archive.writestr(info, payload)
        os.chown(path, 0, 0)
        os.chmod(path, 0o644)

    @classmethod
    def _prepare_local_runtime_fixture(
        cls,
        root: Path,
        *,
        webkit_entries: list[tuple[str, bytes, str]] | None = None,
        sandbox: bytes | None = None,
    ) -> tuple[Path, Path, Path, Path, bytes]:
        builder, guard = cls._copy_staged_live_qa_builder(root)
        platform_root = root / "platform"
        web = platform_root / "apps/platform_web"
        web.mkdir(mode=0o755, parents=True)
        node_home = root / "node"
        (node_home / "bin").mkdir(mode=0o755, parents=True)
        cls._write_fixture_file(node_home / "bin/node", b"#!/bin/sh\n", mode=0o755)
        for relative in (
            "playwright.live.config.ts",
            "tests/smoke/live-launch.spec.ts",
            "tests/smoke/live-user-journey.spec.ts",
            "tests/support/live-qa-origin.ts",
            "tests/support/live-qa-sandbox.ts",
            "tests/support/live-user-browser-gate.ts",
            "tests/support/live-image-inventory.ts",
            "tests/support/live-count-reporter.cjs",
            "tests/support/patch-acceptance.ts",
            "tests/support/objective-screenshot-diagnostic.ts",
            "tests/support/live-engine-preflight.cjs",
            "package-lock.json",
        ):
            source = REPO_ROOT / "platform/apps/platform_web" / relative
            if (
                relative == "tests/smoke/live-launch.spec.ts"
                or relative.startswith("tests/support/")
            ):
                payload = source.read_bytes()
            elif relative == "tests/smoke/live-user-journey.spec.ts":
                payload = (
                    b'import { createLiveUserBrowserGateCapture } from '
                    b'"../support/live-user-browser-gate";\n'
                    b"void createLiveUserBrowserGateCapture;\n"
                    b"test('live', () => {});\n"
                )
            else:
                payload = relative.encode("ascii")
            cls._write_fixture_file(web / relative, payload)
        for package in ("@playwright/test", "playwright", "playwright-core"):
            cls._write_fixture_file(
                web / "node_modules" / package / "package.json",
                ("{\"name\":%r}\n" % package).encode("ascii"),
            )

        sandbox = sandbox if sandbox is not None else b"small pinned sandbox fixture\n"
        archive_entries = {
            "chromium-1228": [
                ("chrome-linux64/chrome_sandbox", sandbox, "file"),
                ("chrome-linux64/chrome", b"chromium\n", "file"),
                ("chrome-linux64/resources", b"", "directory"),
                ("chrome-linux64/resources/accessibility", b"", "directory"),
                ("chrome-linux64/resources.pak", b"pak\n", "file"),
                (
                    "chrome-linux64/resources/accessibility/ax",
                    b"ax\n",
                    "file",
                ),
            ],
            "chromium_headless_shell-1228": [("chrome-headless-shell", b"headless\n", "file")],
            "webkit-2311": webkit_entries
            or [
                ("lib/real", b"webkit\n", "file"),
                ("lib/alias", b"real", "symlink"),
                ("lib/chain", b"alias", "symlink"),
            ],
            "ffmpeg-1011": [("ffmpeg", b"ffmpeg\n", "file")],
        }
        archives: list[tuple[str, str, str, int]] = []
        for name, entries in archive_entries.items():
            archive = root / f"{name}.zip"
            cls._write_fixture_zip(archive, entries)
            archives.append(
                (
                    name,
                    archive.as_uri(),
                    hashlib.sha256(archive.read_bytes()).hexdigest(),
                    archive.stat().st_size,
                )
            )

        guard_source = guard.read_text(encoding="utf-8")
        archives_start = guard_source.index("PLAYWRIGHT_ARCHIVES = (")
        archives_end = guard_source.index(
            "\n)\nPINNED_ARCHIVE_IDS", archives_start
        ) + 2
        archive_literal = "PLAYWRIGHT_ARCHIVES = (\n" + "".join(
            f"    {row!r},\n" for row in archives
        ) + ")"
        guard_source = (
            guard_source[:archives_start]
            + archive_literal
            + guard_source[archives_end:]
        )
        sandbox_start = guard_source.index("CHROMIUM_SANDBOX_RELATIVE =")
        sandbox_end = guard_source.index("\nSTATE_NAME_PATTERN", sandbox_start)
        sandbox_literal = (
            "CHROMIUM_SANDBOX_RELATIVE = Path("
            "'browsers/chromium-1228/chrome-linux64/chrome_sandbox')\n"
            f"CHROMIUM_SANDBOX_SIZE = {len(sandbox)}\n"
            f"CHROMIUM_SANDBOX_SHA256 = {hashlib.sha256(sandbox).hexdigest()!r}\n"
        )
        guard_source = guard_source[:sandbox_start] + sandbox_literal + guard_source[sandbox_end:]
        guard.write_text(guard_source, encoding="utf-8")
        os.chown(guard, 0, 0)
        os.chmod(guard, 0o644)
        # The installer validates the source member name as well as its tree;
        # use the canonical staged directory name so this is a real
        # downstream-contract check rather than a fixture-only tree walk.
        output = root / "liveqa-runtime"
        return builder, platform_root, node_home, output, sandbox

    @staticmethod
    def _run_staged_live_qa_build(
        builder: Path,
        platform_root: Path,
        node_home: Path,
        output: Path,
        root: Path,
        *,
        source_only: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        decoy = root / "build-decoy"
        decoy.mkdir(mode=0o755)
        (decoy / "platform_live_qa_guard.py").write_text(
            "raise RuntimeError('ambient guard loaded')\n",
            encoding="utf-8",
        )
        environment = {
            "HOME": str(root / "home"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(decoy),
        }
        command = [
                "/usr/bin/python3",
                "-I",
                str(builder),
                "--platform-root",
                str(platform_root),
                "--node-home",
                str(node_home),
                "--output",
                str(output),
            ]
        if source_only:
            command.append("--source-only")
        return subprocess.run(
            command,
            cwd=decoy,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_staged_live_qa_source_only_keeps_suite_and_references_all_engines(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, platform_root, node_home, output, _sandbox = (
                self._prepare_local_runtime_fixture(
                    root,
                    sandbox=chromium_sandbox_fixture.read_bytes(),
                )
            )
            completed = self._run_staged_live_qa_build(
                builder, platform_root, node_home, output, root, source_only=True
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            manifest = json.loads((output / "runtime-manifest.json").read_text())
            self.assertEqual(manifest["version"], 3)
            self.assertFalse((output / "node").exists())
            self.assertFalse((output / "browsers").exists())
            self.assertFalse((output / "web/node_modules").exists())
            self.assertIn("web/tests/smoke/live-launch.spec.ts", manifest["suite_files"])
            self.assertIn(
                "web/tests/support/patch-acceptance.ts", manifest["suite_files"]
            )
            self.assertIn(
                "web/tests/support/live-image-inventory.ts", manifest["suite_files"]
            )
            self.assertIn(
                "web/tests/support/objective-screenshot-diagnostic.ts",
                manifest["suite_files"],
            )
            self.assertIn(
                "web/tests/support/live-engine-preflight.cjs", manifest["suite_files"]
            )
            self.assertIn(
                "web/tests/support/patch-acceptance.ts", manifest["suite_files"]
            )
            for missing_helper in (
                "tests/support/patch-acceptance.ts",
                "tests/support/live-image-inventory.ts",
                "tests/support/objective-screenshot-diagnostic.ts",
            ):
                with self.subTest(missing_helper=missing_helper), self.assertRaises(
                    platform_build_live_qa_runtime.RuntimeBuildError
                ):
                    platform_build_live_qa_runtime.validate_runtime_source_imports(
                        web_root=platform_root / "apps/platform_web",
                        source_files=tuple(
                            relative
                            for relative in platform_build_live_qa_runtime.RUNTIME_SOURCE_FILES
                            if relative != missing_helper
                        ),
                    )
            self.assertEqual(
                platform_live_qa_runtime_install._validate_runtime_source(output)["version"],
                3,
            )
            self.assertIn("node/bin/node", manifest["engine_files"])
            self.assertIn(
                "web/node_modules/playwright-core/package.json", manifest["engine_files"]
            )
            for browser in ("chromium-1228", "chromium_headless_shell-1228", "webkit-2311", "ffmpeg-1011"):
                self.assertTrue(
                    any(
                        path.startswith(f"browsers/{browser}/")
                        for path in manifest["engine_files"] | manifest["engine_links"]
                    )
                )
            self.assertEqual(
                manifest["engine_links"],
                {
                    "browsers/webkit-2311/lib/alias": "real",
                    "browsers/webkit-2311/lib/chain": "alias",
                },
            )
            self.assertNotIn("browsers/webkit-2311/lib/alias", manifest["engine_files"])
            self.assertNotIn("browsers/webkit-2311/lib/chain", manifest["engine_files"])

            # Exercise the matching installer projection against the actual
            # pinned-ZIP builder output. The source-only archive preserves the
            # validated alias map; the full build supplies the legacy
            # flattened bytes from which the immutable typed provider is
            # reconstructed.
            full_build_root = root / "full-build"
            full_build_root.mkdir(mode=0o700)
            flattened_output = root / "flattened-liveqa-runtime"
            completed = self._run_staged_live_qa_build(
                builder,
                platform_root,
                node_home,
                flattened_output,
                full_build_root,
                source_only=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            provider_root = root / "provider-runtime"
            provider_files = platform_live_qa_runtime_install._copy_typed_engine_provider(
                flattened_output,
                output,
                provider_root,
                engine_files=manifest["engine_files"],
                engine_links=manifest["engine_links"],
                package_lock_sha256=manifest["package_lock_sha256"],
            )
            self.assertIn(
                "provider-runtime/web/package-lock.json",
                provider_files,
            )
            platform_live_qa_runtime_install._validate_engine_root(
                provider_root,
                expected_files=manifest["engine_files"],
                expected_links=manifest["engine_links"],
                engine_sha256=manifest["engine_tree_sha256"],
                node_version=manifest["node_version"],
                package_lock_sha256=manifest["package_lock_sha256"],
            )
            self.assertTrue(
                (provider_root / "browsers/webkit-2311/lib/chain").is_symlink()
            )

    @staticmethod
    def _manifest_padding_entries(count: int) -> list[tuple[str, bytes, str]]:
        return [
            (
                f"lib/manifest-padding-{index:04d}-{'x' * 210}",
                b"x",
                "file",
            )
            for index in range(count)
        ]

    def test_staged_live_qa_build_materializes_validated_browser_links(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, platform_root, node_home, output, sandbox = (
                self._prepare_local_runtime_fixture(root)
            )
            completed = self._run_staged_live_qa_build(
                builder, platform_root, node_home, output, root
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            diagnostic = json.loads(completed.stdout)
            self.assertEqual(
                set(diagnostic),
                {"schema", "phase", "status", "reason", "cleanup", "tree_sha256"},
            )
            self.assertEqual(diagnostic["phase"], "complete")
            self.assertEqual(diagnostic["status"], "passed")
            self.assertEqual(diagnostic["reason"], "ok")
            self.assertEqual(diagnostic["cleanup"], "not-needed")
            manifest = json.loads((output / "runtime-manifest.json").read_text())
            reporter_relative = "web/tests/support/live-count-reporter.cjs"
            reporter_source = REPO_ROOT / "platform/apps/platform_web/tests/support/live-count-reporter.cjs"
            self.assertEqual(
                manifest["files"][reporter_relative],
                hashlib.sha256(reporter_source.read_bytes()).hexdigest(),
            )
            patch_helper_relative = "web/tests/support/patch-acceptance.ts"
            patch_helper_source = (
                REPO_ROOT / "platform/apps/platform_web/tests/support/patch-acceptance.ts"
            )
            self.assertEqual(
                manifest["files"][patch_helper_relative],
                hashlib.sha256(patch_helper_source.read_bytes()).hexdigest(),
            )
            self.assertEqual(manifest["tree_sha256"], diagnostic["tree_sha256"])
            self.assertEqual(
                (output / "browsers/webkit-2311/lib/alias").read_bytes(),
                b"webkit\n",
            )
            self.assertEqual(
                (output / "browsers/webkit-2311/lib/chain").read_bytes(),
                b"webkit\n",
            )
            self.assertFalse(any(path.is_symlink() for path in output.rglob("*")))
            self.assertEqual(
                stat.S_IMODE((output / "browsers/chromium-1228/chrome-linux64/chrome_sandbox").stat().st_mode),
                0o4755,
            )
            self.assertEqual(
                hashlib.sha256(
                    (output / "browsers/chromium-1228/chrome-linux64/chrome_sandbox").read_bytes()
                ).digest(),
                hashlib.sha256(sandbox).digest(),
            )
            for path in output.rglob("*"):
                metadata = path.lstat()
                if stat.S_ISREG(metadata.st_mode):
                    self.assertEqual(metadata.st_nlink, 1, path)
                    if path.name != "chrome_sandbox":
                        self.assertIn(stat.S_IMODE(metadata.st_mode), {0o444, 0o555})
                else:
                    self.assertTrue(stat.S_ISDIR(metadata.st_mode), path)

            installer_path = TOOLS_DIR / "platform_live_qa_runtime_install.py"
            spec = importlib.util.spec_from_file_location("fixture_runtime_install", installer_path)
            self.assertIsNotNone(spec)
            assert spec is not None and spec.loader is not None
            installer = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(installer)
            installer.CHROMIUM_SANDBOX_SIZE = len(sandbox)
            installer.CHROMIUM_SANDBOX_SHA256 = hashlib.sha256(sandbox).hexdigest()
            installer._validate_runtime_source(output)

            for mutation in (
                "missing",
                "tampered",
                "unlisted",
                "missing-patch-acceptance",
                "missing-live-image-inventory",
            ):
                with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as case_dir:
                    candidate = Path(case_dir) / "runtime"
                    shutil.copytree(output, candidate)
                    reporter = candidate / reporter_relative
                    if mutation == "missing-patch-acceptance":
                        (candidate / patch_helper_relative).unlink()
                    elif mutation == "missing-live-image-inventory":
                        (candidate / "web/tests/support/live-image-inventory.ts").unlink()
                    elif mutation == "missing":
                        reporter.unlink()
                    elif mutation == "tampered":
                        reporter.chmod(0o644)
                        reporter.write_bytes(b"module.exports = function changed() {};\n")
                    else:
                        extra = candidate / "web/tests/support/unreviewed.cjs"
                        extra.write_bytes(b"module.exports = {};\n")
                    with self.assertRaises(installer.InstallerError):
                        installer._validate_runtime_source(candidate)

    def test_staged_live_qa_builder_output_passes_standalone_artifact_validator(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, platform_root, node_home, output, _sandbox = (
                self._prepare_local_runtime_fixture(
                    root,
                    sandbox=chromium_sandbox_fixture.read_bytes(),
                )
            )
            completed = self._run_staged_live_qa_build(
                builder, platform_root, node_home, output, root
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            manifest = json.loads((output / "runtime-manifest.json").read_text())
            packaged_patch_acceptance = output / "web/tests/support/patch-acceptance.ts"
            self.assertIn(
                "export async function expectRenderedPatchChangeList",
                packaged_patch_acceptance.read_text(encoding="utf-8"),
            )
            self.assertIn("web/tests/support/patch-acceptance.ts", manifest["files"])
            self.assertIn(
                "browsers/chromium-1228/chrome-linux64/resources.pak",
                manifest["files"],
            )
            self.assertIn(
                "browsers/chromium-1228/chrome-linux64/resources/accessibility/ax",
                manifest["files"],
            )

            artifact = root / f"{RELEASE_SLUG}.tar.gz"
            artifact_builder = ReleaseArtifactFixtureBuilder(artifact)
            artifact_builder.replace_liveqa_runtime(output)
            artifact_builder.write(regenerate_runtime_manifest=False)
            checksum = Path(f"{artifact}.sha256")
            checksum.write_text(
                f"{hashlib.sha256(artifact.read_bytes()).hexdigest()}  {artifact.name}\n",
                encoding="ascii",
            )
            validated = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(VALIDATOR_SCRIPT),
                    "--artifact",
                    str(artifact),
                    "--checksum",
                    str(checksum),
                    "--release-slug",
                    RELEASE_SLUG,
                ],
                cwd=REPO_ROOT,
                text=True,
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(validated.returncode, 0, validated.stderr)

    def test_staged_live_qa_manifest_between_legacy_and_runtime_bounds_is_valid(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, platform_root, node_home, output, _sandbox = (
                self._prepare_local_runtime_fixture(
                    root,
                    webkit_entries=self._manifest_padding_entries(500),
                )
            )
            completed = self._run_staged_live_qa_build(
                builder, platform_root, node_home, output, root
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            manifest_size = (output / "runtime-manifest.json").stat().st_size
            self.assertGreater(manifest_size, 64 * 1024)
            self.assertLessEqual(manifest_size, 256 * 1024)

    def test_staged_live_qa_manifest_over_bound_reports_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, platform_root, node_home, output, _sandbox = (
                self._prepare_local_runtime_fixture(
                    root,
                    webkit_entries=self._manifest_padding_entries(900),
                )
            )
            completed = self._run_staged_live_qa_build(
                builder, platform_root, node_home, output, root
            )

            self.assertNotEqual(completed.returncode, 0, completed.stdout)
            diagnostic = json.loads(completed.stderr)
            self.assertEqual(diagnostic["phase"], "manifest")
            self.assertEqual(diagnostic["reason"], "size-limit")
            self.assertEqual(diagnostic["cleanup"], "passed")
            self.assertNotIn(str(root), completed.stderr)
            self.assertNotIn("file://", completed.stderr)
            self.assertNotIn("Traceback", completed.stderr)
            self.assertFalse(output.exists())

    def test_staged_live_qa_build_fails_closed_for_browser_link_inputs(self) -> None:
        negative_cases = {
            "absolute": [("alias", b"/real", "symlink")],
            "nul": [("alias", b"real\x00tail", "symlink")],
            "backslash": [("alias", b"..\\real", "symlink")],
            "escape": [("alias", b"../outside", "symlink")],
            "dangling": [("alias", b"missing", "symlink")],
            "cycle": [
                ("a", b"b", "symlink"),
                ("b", b"a", "symlink"),
            ],
            "chain-nonregular": [
                ("target", b"", "directory"),
                ("alias", b"target", "symlink"),
            ],
            "special": [
                ("fifo", b"", "special"),
            ],
        }
        for case, entries in negative_cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                builder, platform_root, node_home, output, _sandbox = (
                    self._prepare_local_runtime_fixture(root, webkit_entries=entries)
                )
                completed = self._run_staged_live_qa_build(
                    builder, platform_root, node_home, output, root
                )
                self.assertNotEqual(completed.returncode, 0, completed.stdout)
                diagnostic = json.loads(completed.stderr)
                self.assertTrue(
                    {"schema", "phase", "status", "reason", "cleanup"}
                    <= set(diagnostic)
                )
                self.assertLessEqual(
                    set(diagnostic),
                    {
                        "schema",
                        "phase",
                        "status",
                        "reason",
                        "cleanup",
                        "archive_id",
                        "failure_class",
                    },
                )
                self.assertEqual(diagnostic["status"], "failed")
                self.assertEqual(diagnostic["cleanup"], "passed")
                self.assertNotIn(str(root), completed.stderr)
                self.assertNotIn("file://", completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
                self.assertFalse(output.exists())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, platform_root, node_home, output, _sandbox = (
                self._prepare_local_runtime_fixture(root)
            )
            archive = root / "ffmpeg-1011.zip"
            guard_path = builder.parent / "platform_live_qa_guard.py"
            guard_source = guard_path.read_text(encoding="utf-8")
            actual_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertIn(actual_digest, guard_source)
            guard_path.write_text(
                guard_source.replace(actual_digest, "0" * 64, 1),
                encoding="utf-8",
            )
            completed = self._run_staged_live_qa_build(
                builder, platform_root, node_home, output, root
            )
            self.assertNotEqual(completed.returncode, 0, completed.stdout)
            diagnostic = json.loads(completed.stderr)
            self.assertEqual(diagnostic["phase"], "download-browser")
            self.assertEqual(diagnostic["reason"], "archive-download")
            self.assertEqual(diagnostic["archive_id"], "ffmpeg-1011")
            self.assertEqual(diagnostic["failure_class"], "checksum")
            self.assertEqual(diagnostic["cleanup"], "passed")
            self.assertNotIn(str(root), completed.stderr)
            self.assertNotIn("file://", completed.stderr)
            self.assertFalse(output.exists())

    def test_browser_materializer_rejects_filesystem_metadata_and_specials(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            builder, _platform_root, _node_home, _output, _sandbox = (
                self._prepare_local_runtime_fixture(root)
            )
            spec = importlib.util.spec_from_file_location("fixture_runtime_builder", builder)
            self.assertIsNotNone(spec)
            assert spec is not None and spec.loader is not None
            runtime_builder = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(runtime_builder)

            def reset() -> Path:
                browser = root / "manual-browser"
                if browser.exists():
                    shutil.rmtree(browser)
                browser.mkdir(mode=0o755)
                return browser

            cases = {
                "hardlink": lambda browser: (
                    (browser / "target").write_bytes(b"x"),
                    os.link(browser / "target", browser / "hard-target"),
                    (browser / "alias").symlink_to("hard-target"),
                ),
                "setid": lambda browser: (
                    (browser / "target").write_bytes(b"x"),
                    os.chmod(browser / "target", 0o4644),
                    (browser / "alias").symlink_to("target"),
                ),
                "mode": lambda browser: (
                    (browser / "target").write_bytes(b"x"),
                    os.chmod(browser / "target", 0o664),
                    (browser / "alias").symlink_to("target"),
                ),
                "ownership": lambda browser: (
                    (browser / "target").write_bytes(b"x"),
                    os.chown(browser / "target", 65534, 65534),
                    (browser / "alias").symlink_to("target"),
                ),
                "symlink-hardlink": lambda browser: (
                    (browser / "target").write_bytes(b"x"),
                    (browser / "alias").symlink_to("target"),
                    os.link(browser / "alias", browser / "alias-hardlink", follow_symlinks=False),
                ),
                "symlink-ownership": lambda browser: (
                    (browser / "target").write_bytes(b"x"),
                    (browser / "alias").symlink_to("target"),
                    os.chown(browser / "alias", 65534, 65534, follow_symlinks=False),
                ),
            }

            for reason, setup in cases.items():
                with self.subTest(reason=reason):
                    browser = reset()
                    setup(browser)
                    with self.assertRaises(RuntimeError) as raised:
                        runtime_builder._materialize_browser_tree(browser, total_before=0)
                    self.assertEqual(raised.exception.reason, {
                        "hardlink": "link-hardlink",
                        "setid": "link-mode",
                        "mode": "link-mode",
                        "ownership": "link-ownership",
                        "symlink-hardlink": "link-hardlink",
                        "symlink-ownership": "link-ownership",
                    }[reason])

    def test_systemd_install_prepares_current_release_runtime_before_restart(
        self,
    ) -> None:
        systemd_installer = (
            REPO_ROOT / "platform/tools/platform_install_systemd_units.sh"
        ).read_text()
        release_installer = (
            REPO_ROOT / "platform/tools/platform_release_install.sh"
        ).read_text()

        prepare = '"$TRUSTED_C_TOOLS_DIR/platform_prepare_service_user.sh"'
        self.assertIn(prepare, systemd_installer)
        prepare_index = systemd_installer.index(prepare)
        daemon_reload_index = systemd_installer.index(
            "\nrun_systemctl daemon-reload\n", prepare_index
        )
        self.assertLess(
            prepare_index,
            daemon_reload_index,
        )
        self.assertIn(
            "Install units and prepare release-specific writable paths",
            release_installer,
        )
        deploy = (REPO_ROOT / "platform/tools/platform_release_deploy.sh").read_text()
        self.assertIn("--stage-only", release_installer)
        self.assertIn("--artifact", deploy)
        self.assertIn("migration-pending", deploy)
        self.assertIn("nginx-pending", deploy)
        self.assertIn("--resume", deploy)
        self.assertIn("--abort-retained", deploy)
        self.assertIn("MIGRATION_NOT_REVERSED", deploy)
        self.assertIn('"$TOOLS_DIR/platform_release_preflight.sh"', deploy)
        self.assertIn("acquire_release_lock", deploy)
        self.assertIn("platform_install_systemd_units.sh", deploy)
        self.assertIn("platform_deploy_smoke.py", deploy)
        self.assertIn("platform_release_restore_runtime.sh", deploy)
        rollback = (REPO_ROOT / "platform/tools/platform_release_rollback.sh").read_text()
        self.assertIn("rollback-runtime-pending", rollback)
        self.assertIn("platform_release_restore_runtime.sh", rollback)
        self.assertIn("platform_release_lock.sh", release_installer)
        self.assertIn("platform_release_lock.sh", deploy)
        self.assertIn("platform_release_lock.sh", rollback)
        self.assertIn(".release-recovery", rollback)
        self.assertIn("install_recovery_shim", rollback)
        recovery_shim = (
            REPO_ROOT / "platform/tools/platform_release_recovery_shim.sh"
        ).read_text()
        self.assertIn('RECOVERY_DIR="$SHARED_DIR/.release-recovery"', recovery_shim)
        self.assertIn('RECOVERY_TOOL="$RECOVERY_DIR/platform_release_rollback.sh"', recovery_shim)
        self.assertIn("platform_release_lock.sh", recovery_shim)

        systemd_units = (
            REPO_ROOT / "platform/tools/platform_install_systemd_units.sh"
        ).read_text()
        preflight = (REPO_ROOT / "platform/tools/platform_release_preflight.sh").read_text()
        self.assertIn('RENDER_SERVICE_ENVS_TOOL="$SCRIPT_DIR/platform_render_service_envs.py"', preflight)
        self.assertIn('EDGE_POLICY_TOOL="$SCRIPT_DIR/platform_validate_edge_policy.py"', preflight)
        self.assertIn("deadlock-offsite-backup.service", systemd_units)
        self.assertIn("deadlock-offsite-backup.timer", systemd_units)
        self.assertIn("deadlock-logrotate.service", systemd_units)
        self.assertIn("deadlock-logrotate.timer", systemd_units)

    def test_production_deploy_requires_green_security_status(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text()

        security_provenance = workflow_job(workflow, "validate-security-provenance")
        production = workflow_job(workflow, "production")

        # Deploy and app-bearing baseline-reconcile consume the same exact
        # source Security snapshot. Keep skipped mode-specific ancestors from
        # triggering the implicit success() guard while requiring each active
        # route's builder and authenticated baseline result.
        self.assertIn("!cancelled()", security_provenance)
        self.assertIn("needs.validate-dispatch.result == 'success'", security_provenance)
        self.assertIn("needs.build-deploy-release.result == 'success'", security_provenance)
        self.assertIn("needs.build-release.result == 'success'", security_provenance)
        self.assertIn("needs.validate-active-baseline.result == 'success'", security_provenance)
        self.assertIn("needs.validate-active-baseline.outputs.cumulative_no_op == 'false'", security_provenance)
        self.assertIn("inputs.mode == 'deploy'", security_provenance)
        self.assertIn("inputs.mode == 'baseline-reconcile'", security_provenance)
        self.assertIn("!cancelled()", production)
        self.assertIn("needs.validate-security-provenance.result == 'success'", production)
        self.assertIn("needs.build-deploy-release.result == 'success'", production)
        self.assertIn("needs.build-release.result == 'success'", production)
        self.assertIn("needs.validate-active-baseline.outputs.cumulative_no_op == 'false'", production)

        self.assertIn("Require successful platform security build", workflow)
        self.assertIn("classifier_run_id is required for production deploy", workflow)
        self.assertIn("classifier_run_attempt is required for production deploy", workflow)
        self.assertIn(
            "actions/workflows/platform-security.yml",
            workflow,
        )
        self.assertIn('run.get("workflow_id") != workflow.get("id")', workflow)
        for field in (
            '"event": "push"',
            '"head_branch": "dev"',
            '"head_sha": os.environ["TARGET_SHA"]',
            '"status": "completed"',
            '"conclusion": "success"',
        ):
            self.assertIn(field, workflow)
        self.assertIn('run.get("run_attempt") != int(expected_attempt)', workflow)
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/commits/${TARGET_SHA}/statuses?per_page=100&page=${page}"',
            workflow,
        )
        self.assertIn("fetch_statuses", workflow)
        self.assertIn("paginated status response is malformed", workflow)
        self.assertIn("status pagination exceeded its bound", workflow)
        self.assertIn('local pages_dir="$output_path.pages"', workflow)
        self.assertIn('fetch_snapshot "$provenance_dir/$snapshot"', workflow)
        self.assertIn('rm -rf -- "$pages_dir"', workflow)
        self.assertNotIn(
            'local pages_dir="$provenance_dir/pages-$(basename "$output_path")"',
            workflow,
        )
        self.assertNotIn('item.get("context") == "platform-security-build"', workflow)
        self.assertNotIn('latest.get("state") != "success"', workflow)
        self.assertNotIn('latest.get("target_url") != attempt_url', workflow)
        self.assertLess(
            workflow.index("Require successful platform security build"),
            workflow.index("Mark production deployment pending"),
        )

        self.assertIn("snapshot_deadline_ns=", workflow)
        self.assertIn("--write-out '%{http_code}'", workflow)
        self.assertIn("http_status=", workflow)
        self.assertIn('[[ "$curl_exit" -eq 22 && "$http_status" =~ ^(502|503|504)$ && "$attempt" -lt 3 ]]', security_provenance)
        self.assertNotIn("--retry-all-errors", security_provenance)

        fetch_start = workflow.index("          snapshot_deadline_ns=")
        fetch_end = workflow.index("          fetch_statuses() {", fetch_start)
        fetch_helpers = textwrap.dedent(workflow[fetch_start:fetch_end])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    output = Path(args[args.index("--output") + 1])
                    counter = Path(os.environ["CURL_COUNTER"])
                    index = int(counter.read_text()) if counter.exists() else 0
                    counter.write_text(str(index + 1), encoding="ascii")
                    statuses = os.environ["CURL_STATUSES"].split(",")
                    bodies = os.environ["CURL_BODIES"].split("|")
                    status = int(statuses[min(index, len(statuses) - 1)])
                    body = bodies[min(index, len(bodies) - 1)]
                    output.write_text(body, encoding="utf-8")
                    sys.stdout.write(f"{status:03d}")
                    raise SystemExit(22 if status >= 400 else 0)
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)

            def run_fetch(
                scenario: str,
                statuses: str,
                bodies: str,
                *,
                deadline_seconds: int = 180,
                label: str = "first.workflow",
            ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
                scenario_root = root / scenario
                private_dir = scenario_root / "private"
                private_dir.mkdir(parents=True, mode=0o700)
                counter = scenario_root / "curl-count"
                output = private_dir / "workflow.json"
                harness = textwrap.dedent(
                    """\
                    set -euo pipefail
                    provenance_dir="$TEST_PRIVATE_DIR"
                    api_headers=(--header "Authorization: Bearer fixture-token")
                    """
                )
                harness += fetch_helpers
                harness += textwrap.dedent(
                    """\
                    snapshot_deadline_ns="$(/usr/bin/python3 -I -B - "$TEST_DEADLINE_SECONDS" <<'PY'
                    import sys
                    import time
                    print(time.monotonic_ns() + int(sys.argv[1]) * 1_000_000_000)
                    PY
                    )"
                    """
                )
                harness += '\nfetch_snapshot_get "$TEST_LABEL" https://api.example.invalid/path "$TEST_PRIVATE_DIR/workflow.json"\n'
                result = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", harness],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env={
                        "PATH": f"{fake_bin}:/usr/bin:/bin",
                        "LC_ALL": "C.UTF-8",
                        "TEST_PRIVATE_DIR": str(private_dir),
                        "TEST_DEADLINE_SECONDS": str(deadline_seconds),
                        "TEST_LABEL": label,
                        "CURL_COUNTER": str(counter),
                        "CURL_STATUSES": statuses,
                        "CURL_BODIES": bodies,
                    },
                    timeout=15,
                    check=False,
                )
                return result, output, counter

            transient, transient_output, transient_count = run_fetch(
                "transient", "502,200", "partial-502|{\"ok\":true}"
            )
            self.assertEqual(transient.returncode, 0, transient.stderr)
            self.assertEqual(transient_output.read_text(encoding="utf-8"), '{"ok":true}')
            self.assertEqual(transient_count.read_text(encoding="ascii"), "2")
            self.assertIn("request=first.workflow attempt=1 http_status=502", transient.stderr)
            self.assertNotIn("fixture-token", transient.stderr)
            self.assertNotIn("api.example.invalid", transient.stderr)
            self.assertEqual(sorted(path.name for path in transient_output.parent.iterdir()), ["workflow.json"])

            exhausted, exhausted_output, exhausted_count = run_fetch(
                "exhausted", "502,502,502", "failed-body|failed-body|failed-body"
            )
            self.assertNotEqual(exhausted.returncode, 0)
            self.assertEqual(exhausted_count.read_text(encoding="ascii"), "3")
            self.assertFalse(exhausted_output.exists())
            self.assertEqual(list(exhausted_output.parent.iterdir()), [])
            self.assertIn("request=first.workflow attempt=3 http_status=502", exhausted.stderr)

            for rejected_status in (400, 401, 403, 429, 500):
                with self.subTest(http_status=rejected_status):
                    denied, denied_output, denied_count = run_fetch(
                        f"denied-{rejected_status}",
                        str(rejected_status),
                        "denied-body",
                        label="second.statuses-page-10" if rejected_status == 400 else "first.run",
                    )
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertEqual(denied_count.read_text(encoding="ascii"), "1")
                    self.assertFalse(denied_output.exists())
                    expected_label = "second.statuses-page-10" if rejected_status == 400 else "first.run"
                    self.assertIn(f"request={expected_label} attempt=1 http_status={rejected_status}", denied.stderr)

            expired, expired_output, expired_count = run_fetch(
                "expired", "200", "must-not-be-requested", deadline_seconds=-1
            )
            self.assertNotEqual(expired.returncode, 0)
            self.assertFalse(expired_count.exists())
            self.assertFalse(expired_output.exists())
            self.assertIn("outcome=deadline", expired.stderr)

            mismatch, mismatch_output, mismatch_count = run_fetch(
                "mismatch-200", "200", "{}"
            )
            self.assertEqual(mismatch.returncode, 0, mismatch.stderr)
            self.assertEqual(mismatch_count.read_text(encoding="ascii"), "1")
            from tools.platform_workflow_provenance import (
                ProvenanceError,
                validate_security_marker,
            )

            with self.assertRaises(ProvenanceError):
                validate_security_marker(
                    json.loads(mismatch_output.read_text(encoding="utf-8")),
                    {},
                    [],
                    expected_run_id=1,
                    expected_attempt=1,
                    expected_target_sha="a" * 40,
                    max_age=None,
                )
            self.assertIn('raise SystemExit("security provenance did not authorize deployment")', workflow)

    def test_production_classifier_artifact_reader_is_data_only_and_bounded(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text()
        tool = TOOLS_DIR / "platform_production_classifier_artifact.py"
        self.assertTrue(tool.is_file())
        self.assertIn("platform_production_classifier_artifact.py", workflow)
        self.assertIn("trusted_classifier_default.outputs.sha", workflow)
        self.assertIn("validate-classifier", workflow)
        prerequisite = workflow_job(workflow, "validate-classifier")
        build = workflow_job(workflow, "build-release")
        deploy_build = workflow_job(workflow, "build-deploy-release")
        production = workflow_job(workflow, "production")
        self.assertIn("platform_production_classifier_artifact.py", prerequisite)
        self.assertIn("platform_production_classifier_artifact.py", production)
        self.assertIn("- validate-classifier", build)
        self.assertIn("- validate-dispatch", deploy_build)
        self.assertIn("- validate-classifier", deploy_build)
        self.assertIn("inputs.mode == 'deploy'", deploy_build)
        self.assertNotIn("host-capability-preflight", deploy_build)
        self.assertIn("validate-active-baseline", build)
        self.assertIn("validate-baseline-runtime-proof", build)
        self.assertIn("validate-recovery-baseline", build)
        self.assertIn("- validate-classifier", production)
        self.assertIn("needs.validate-classifier.result == 'success'", build)
        self.assertIn("needs.validate-classifier.result == 'success'", production)
        self.assertNotIn("env.TARGET_SHA", prerequisite)
        self.assertNotIn("env.TARGET_SHA", production)
        self.assertNotIn("self-contained bounded extractor", production)
        self.assertNotIn('/usr/bin/python3 "$artifacts_metadata"', workflow)
        self.assertIn("/usr/bin/python3 \"$trusted_tool\" metadata", workflow)
        self.assertIn("/usr/bin/python3 \"$trusted_tool\" manifest", workflow)
        host_build = workflow_job(workflow, "build-host-tools")
        host_capability = workflow_job(workflow, "host-capability-preflight")
        host_preflight = self._workflow_step_run(
            workflow, "Validate host-tools artifact envelope and bundle"
        )
        outer_verification = self._workflow_step_run(
            workflow,
            "Rebind outer artifact and verify source-bound inner bundle before extraction",
        )
        final_handoff = self._workflow_step_run(
            workflow, "Create closed host-tools handoff after final verification"
        )
        self.assertNotIn("Verify exact host-tools artifact metadata", host_build)
        self.assertNotIn(
            "/actions/artifacts/${HOST_TOOLS_ARTIFACT_ID}/zip", host_build
        )
        self.assertEqual(
            1,
            host_capability.count(
                "/actions/artifacts/${HOST_TOOLS_ARTIFACT_ID}/zip"
            ),
        )
        self.assertNotIn("gh attestation verify", host_capability)
        self.assertIn("HOST_TOOLS_ARTIFACT_DIGEST", outer_verification)
        self.assertIn("sha256sum -c", outer_verification)
        self.assertIn('payload.get("digest") != digest', outer_verification)
        self.assertIn('workflow_run.get("id") != int(run_id)', outer_verification)
        self.assertIn('workflow_run.get("head_sha") != source_sha', outer_verification)
        self.assertIn("--producer-workflow-path", final_handoff)
        self.assertIn("--producer-run-attempt", final_handoff)
        self.assertIn("--producer-job-id", final_handoff)
        self.assertIn(
            "actions/runs/${GITHUB_RUN_ID}/attempts/${GITHUB_RUN_ATTEMPT}/jobs",
            final_handoff,
        )
        self.assertIn('row.get("run_attempt") == attempt', final_handoff)
        self.assertIn('row.get("conclusion") == "success"', final_handoff)
        self.assertIn("platform_host_tools_bundle.py", host_preflight)
        self.assertIn('--expected-source-sha "$HOST_TOOLS_SHA"', host_preflight)
        self.assertIn('--source-root "$GITHUB_WORKSPACE/host-tools-source"', host_preflight)
        self.assertIn('rev-parse HEAD)', host_preflight)
        self.assertIn("HOST_TOOLS_TOOLSET_VERSION", host_preflight)
        self.assertIn('test "$toolset_version" = "$HOST_TOOLS_TOOLSET_VERSION"', host_preflight)
        self.assertIn("production-host-tools-v3|production-host-tools-v4", host_preflight)
        self.assertIn('expected_toolset_version', workflow_job(workflow, "production"))
        self.assertIn('expected_toolset_version == "production-host-tools-v3"', workflow)
        self.assertIn('expected_toolset_version == "production-host-tools-v4"', workflow)
        self.assertIn('"platform_cpu_diagnostic_plan.py"', workflow)

        # Execute the actual embedded pre-SSH bundle validator against all
        # trusted source layouts and closed negative variants. This keeps the
        # pre-build capability-gate envelope check aligned with the builder.
        validator_command = '/usr/bin/python3 - "$inner_root/manifest.json"'
        validator_start = host_preflight.index(validator_command)
        script_start = host_preflight.index("<<'PY'\n", validator_start) + len("<<'PY'\n")
        script_end = host_preflight.index("\nPY", script_start)
        embedded_validator = textwrap.dedent(host_preflight[script_start:script_end])
        from tools import platform_host_tools_bundle as host_tools_bundle

        source_sha = "a" * 40

        def prepare_contract(root: Path, layout: dict[str, object]) -> tuple[Path, ...]:
            root.mkdir(parents=True, exist_ok=True)
            manifest_path = root / "manifest.json"
            capabilities_path = root / "capabilities.txt"
            files_path = root / "files.sha256"
            modes_path = root / "files.modes"
            version_path = root / "toolset_version"
            source_path = root / "source_sha"
            output_path = root / "expected-members"
            names = layout["files"]
            assert isinstance(names, tuple)
            records: list[dict[str, object]] = []
            file_rows: list[tuple[str, str]] = []
            mode_rows: list[tuple[str, str]] = []
            for name in names:
                payload = (TOOLS_DIR / name).read_bytes()
                digest = hashlib.sha256(payload).hexdigest()
                records.append({"path": name, "sha256": digest, "mode": 0o555})
                file_rows.append((digest, name))
                mode_rows.append(("555", name))
            capabilities = host_tools_bundle._capabilities_text(source_sha, layout)
            capabilities_digest = hashlib.sha256(capabilities).hexdigest()
            records.append({"path": "capabilities.txt", "sha256": capabilities_digest, "mode": 0o444})
            records.sort(key=lambda record: str(record["path"]))
            file_rows.append((capabilities_digest, "capabilities.txt"))
            mode_rows.append(("444", "capabilities.txt"))
            manifest = host_tools_bundle._manifest(source_sha, records, layout)
            manifest_path.write_bytes(host_tools_bundle._canonical_json(manifest))
            capabilities_path.write_bytes(capabilities)
            files_path.write_text(
                "".join(f"{digest}  {name}\n" for digest, name in sorted(file_rows, key=lambda row: row[1])),
                encoding="ascii",
            )
            modes_path.write_text(
                "".join(f"{mode} {name}\n" for mode, name in sorted(mode_rows, key=lambda row: row[1])),
                encoding="ascii",
            )
            version_path.write_text(str(layout["toolset_version"]) + "\n", encoding="ascii")
            source_path.write_text(source_sha + "\n", encoding="ascii")
            return (manifest_path, capabilities_path, files_path, modes_path, version_path, source_path, output_path)

        def run_embedded_validator(
            paths: tuple[Path, ...], *, trusted_sha: str = source_sha, trusted_version: str | None = None
        ) -> subprocess.CompletedProcess[str]:
            version = trusted_version or paths[4].read_text(encoding="ascii").strip()
            return subprocess.run(
                [sys.executable, "-c", embedded_validator, *(str(path) for path in paths), trusted_sha, version],
                check=False,
                capture_output=True,
                text=True,
            )

        with tempfile.TemporaryDirectory(prefix="host-tools-deploy-layout-") as temporary:
            fixture_root = Path(temporary)
            layouts = host_tools_bundle.SUPPORTED_LAYOUTS
            layouts_by_version = {
                str(layout["toolset_version"]): layout for layout in layouts
            }
            v3_layout = layouts_by_version["production-host-tools-v3"]
            v4_layout = layouts_by_version["production-host-tools-v4"]
            v5_layout = layouts_by_version["production-host-tools-v5"]
            v3_paths = prepare_contract(fixture_root / "v3", v3_layout)
            v4_paths = prepare_contract(fixture_root / "v4", v4_layout)
            v5_paths = prepare_contract(fixture_root / "v5", v5_layout)
            v3_valid = run_embedded_validator(v3_paths)
            v4_valid = run_embedded_validator(v4_paths)
            self.assertEqual(v3_valid.returncode, 0, v3_valid.stderr)
            self.assertEqual(v4_valid.returncode, 0, v4_valid.stderr)
            v5_valid = run_embedded_validator(v5_paths)
            self.assertEqual(v5_valid.returncode, 0, v5_valid.stderr)
            self.assertIn(
                "platform-host-tools/platform_candidate_acceptance_receipt.py",
                v5_paths[-1].read_text(encoding="ascii"),
            )
            self.assertIn("capability=candidate_public_gate\n", v5_paths[1].read_text(encoding="ascii"))
            self.assertNotIn("platform_cpu_diagnostic_plan.py", v3_paths[-1].read_text(encoding="ascii"))
            self.assertIn("platform_cpu_diagnostic_plan.py", v4_paths[-1].read_text(encoding="ascii"))

            wrong_source = run_embedded_validator(v4_paths, trusted_sha="b" * 40)
            wrong_version = run_embedded_validator(v4_paths, trusted_version="production-host-tools-v3")
            self.assertNotEqual(wrong_source.returncode, 0)
            self.assertNotEqual(wrong_version.returncode, 0)

            wrong_capabilities_paths = prepare_contract(fixture_root / "v4-capability", v4_layout)
            capabilities = wrong_capabilities_paths[1].read_text(encoding="ascii")
            wrong_capabilities_paths[1].write_text(
                capabilities.replace(
                    "capability=cpu_diagnostic_plan_control\n",
                    "capability=cpu_diagnostic_plan_control_disabled\n",
                ),
                encoding="ascii",
            )
            wrong_capabilities = run_embedded_validator(wrong_capabilities_paths)
            self.assertNotEqual(wrong_capabilities.returncode, 0)

            manifest = json.loads(v4_paths[0].read_text(encoding="utf-8"))
            manifest["files"].append(
                {"path": "platform_unexpected.py", "sha256": "0" * 64, "mode": 0o555}
            )
            v4_paths[0].write_bytes(host_tools_bundle._canonical_json(manifest))
            with v4_paths[2].open("a", encoding="ascii") as contract:
                contract.write(f"{'0' * 64}  platform_unexpected.py\n")
            with v4_paths[3].open("a", encoding="ascii") as contract:
                contract.write("555 platform_unexpected.py\n")
            wrong_closure = run_embedded_validator(v4_paths)
            self.assertNotEqual(wrong_closure.returncode, 0)

            v4_paths = prepare_contract(fixture_root / "v4-hash", v4_layout)
            lines = v4_paths[2].read_text(encoding="ascii").splitlines()
            digest, name = lines[0].split("  ", 1)
            lines[0] = f"{'0' * 64 if digest != '0' * 64 else '1' * 64}  {name}"
            v4_paths[2].write_text("\n".join(lines) + "\n", encoding="ascii")
            wrong_hash = run_embedded_validator(v4_paths)
            self.assertNotEqual(wrong_hash.returncode, 0)

        host_tool_source = (TOOLS_DIR / "platform_host_tools_bundle.py").read_text()
        self.assertIn("size_in_bytes", host_tool_source)
        self.assertIn("workflow_run.get(\"head_branch\")", host_tool_source)
        self.assertIn('payload.get("head_branch") != expected_branch', host_tool_source)
        self.assertIn("payload.get(\"digest\")", host_tool_source)
        self.assertIn("object_pairs_hook=_strict_object", host_tool_source)
        self.assertIn("host-tools workflow attempt provenance is invalid", host_tool_source)
        self.assertNotIn('payload.get("ref") != "refs/heads/dev"', host_tool_source)

        class FakeResponse:
            def __init__(self, body: bytes, *, status: int = 200, url: str) -> None:
                self.body = body
                self.status = status
                self.url = url

            def __enter__(self) -> FakeResponse:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def geturl(self) -> str:
                return self.url

            def getcode(self) -> int:
                return self.status

            def read(self, limit: int) -> bytes:
                return self.body[:limit]

        metadata_url = (
            "https://api.github.com/repos/StrayForest/old_sparky/actions/artifacts/42"
        )

        def metadata_http_error(status: int) -> Exception:
            from urllib.error import HTTPError

            return HTTPError(metadata_url, status, "failure", None, None)

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "metadata.json"
            results: list[object] = [metadata_http_error(404), FakeResponse(b'{"id":42}', url=metadata_url)]
            calls: list[float] = []

            def open_after_visibility(request: object, *, timeout: float) -> object:
                calls.append(timeout)
                result = results.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result

            delays: list[float] = []
            attempts, size = platform_fetch_artifact_metadata.fetch_metadata(
                api_url="https://api.github.com",
                repository="StrayForest/old_sparky",
                artifact_id="42",
                token="test-token",
                output_path=output,
                opener=open_after_visibility,
                monotonic=lambda: 0.0,
                sleep=delays.append,
            )
            self.assertEqual((attempts, size), (2, 9))
            self.assertEqual(len(calls), 2)
            self.assertEqual(delays, [1.0])
            self.assertEqual(output.read_bytes(), b'{"id":42}')
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "metadata.json"
            calls = 0

            def forbidden_response(request: object, *, timeout: float) -> object:
                nonlocal calls
                calls += 1
                raise metadata_http_error(403)

            with self.assertRaises(platform_fetch_artifact_metadata.MetadataFetchError) as rejected:
                platform_fetch_artifact_metadata.fetch_metadata(
                    api_url="https://api.github.com",
                    repository="StrayForest/old_sparky",
                    artifact_id="42",
                    token="test-token",
                    output_path=output,
                    opener=forbidden_response,
                    monotonic=lambda: 0.0,
                    sleep=lambda _: self.fail("authorization failure must not retry"),
                )
            self.assertEqual(
                (rejected.exception.failure_class, rejected.exception.status, rejected.exception.attempts),
                ("http_rejected", 403, 1),
            )
            self.assertEqual(calls, 1)
            self.assertFalse(output.exists())

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "metadata.json"
            calls = 0

            def never_visible(request: object, *, timeout: float) -> object:
                nonlocal calls
                calls += 1
                raise metadata_http_error(404)

            with self.assertRaises(platform_fetch_artifact_metadata.MetadataFetchError) as exhausted:
                platform_fetch_artifact_metadata.fetch_metadata(
                    api_url="https://api.github.com",
                    repository="StrayForest/old_sparky",
                    artifact_id="42",
                    token="test-token",
                    output_path=output,
                    opener=never_visible,
                    monotonic=lambda: 0.0,
                    sleep=lambda _: None,
                )
            self.assertEqual(
                (exhausted.exception.failure_class, exhausted.exception.status, exhausted.exception.attempts),
                ("transient_http_exhausted", 404, 4),
            )
            self.assertEqual(calls, 4)
            self.assertFalse(output.exists())

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "metadata.json"
            clock_values = iter((0.0, 0.0, 49.5))
            calls = 0

            def transient_until_deadline(
                request: object, *, timeout: float
            ) -> object:
                nonlocal calls
                calls += 1
                raise metadata_http_error(404)

            with self.assertRaises(
                platform_fetch_artifact_metadata.MetadataFetchError
            ) as deadline:
                platform_fetch_artifact_metadata.fetch_metadata(
                    api_url="https://api.github.com",
                    repository="StrayForest/old_sparky",
                    artifact_id="42",
                    token="test-token",
                    output_path=output,
                    opener=transient_until_deadline,
                    monotonic=lambda: next(clock_values),
                    sleep=lambda _: self.fail(
                        "deadline must stop before waiting past the remaining budget"
                    ),
                )
            self.assertEqual(
                (
                    deadline.exception.failure_class,
                    deadline.exception.status,
                    deadline.exception.attempts,
                ),
                ("deadline_exhausted", 404, 1),
            )
            self.assertEqual(calls, 1)
            self.assertFalse(output.exists())

        with self.assertRaises(platform_fetch_artifact_metadata.MetadataFetchError) as invalid_port:
            platform_fetch_artifact_metadata._validate_inputs(
                "https://api.github.com:invalid",
                "StrayForest/old_sparky",
                "42",
                "test-token",
            )
        self.assertEqual(
            (
                invalid_port.exception.failure_class,
                invalid_port.exception.status,
                invalid_port.exception.attempts,
            ),
            ("invalid_input", 0, 0),
        )

        target_sha = "a" * 40
        expected_name = "platform-ci-route-123-1"
        selected = {
            "id": 42,
            "name": expected_name,
            "expired": False,
            "workflow_run": {
                "id": 123,
                "head_branch": "dev",
                "head_sha": target_sha,
            },
        }
        expired = {
            "id": 43,
            "name": "platform-backend-aggregate-123-1",
            "expired": True,
            "workflow_run": {
                "id": 123,
                "head_branch": "dev",
                "head_sha": target_sha,
            },
        }

        def run_tool(
            *arguments: str,
            environment: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            child_environment = os.environ.copy()
            if environment is not None:
                child_environment.update(environment)
            return subprocess.run(
                ["/usr/bin/python3", str(tool), *arguments],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
                env=child_environment,
            )

        def write_page(directory: Path, payload: object, *, raw: bytes | None = None) -> None:
            directory.mkdir(mode=0o700, exist_ok=True)
            path = directory / "page-1.json"
            path.write_bytes(
                json.dumps(payload, separators=(",", ":")).encode("utf-8")
                if raw is None
                else raw
            )
            os.chmod(path, 0o600)

        def metadata_tree(
            *,
            first_payload: object,
            second_payload: object | None = None,
            first_raw: bytes | None = None,
            second_raw: bytes | None = None,
        ) -> tuple[Path, Path, tempfile.TemporaryDirectory[str]]:
            temporary = tempfile.TemporaryDirectory()
            root = Path(temporary.name)
            write_page(root / "first", first_payload, raw=first_raw)
            write_page(
                root / "second",
                first_payload if second_payload is None else second_payload,
                raw=second_raw,
            )
            return root / "first", root / "second", temporary

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            valid_payload = {"total_count": 2, "artifacts": [selected, expired]}
            first_pages, second_pages, owned = metadata_tree(
                first_payload=valid_payload
            )
            try:
                valid = run_tool(
                    "metadata",
                    str(first_pages),
                    str(second_pages),
                    "--expected-name",
                    expected_name,
                    "--run-id",
                    "123",
                    "--run-attempt",
                    "1",
                    "--target-sha",
                    target_sha,
                )
                self.assertEqual(valid.returncode, 0, valid.stderr)
                self.assertEqual(valid.stdout.strip(), "42")
            finally:
                owned.cleanup()

            for invalid_attempt in (False, "1", 1.0, 2):
                invalid_selected = json.loads(json.dumps(selected))
                invalid_selected["workflow_run"]["run_attempt"] = invalid_attempt
                invalid_payload = {"total_count": 2, "artifacts": [invalid_selected, expired]}
                invalid_first, invalid_second, owned = metadata_tree(
                    first_payload=invalid_payload
                )
                try:
                    invalid = run_tool(
                        "metadata",
                        str(invalid_first),
                        str(invalid_second),
                        "--expected-name",
                        expected_name,
                        "--run-id",
                        "123",
                        "--run-attempt",
                        "1",
                        "--target-sha",
                        target_sha,
                    )
                    with self.subTest(invalid_attempt=invalid_attempt):
                        self.assertNotEqual(invalid.returncode, 0)
                        self.assertIn("provenance", invalid.stderr)
                finally:
                    owned.cleanup()

            malformed_first, malformed_second, owned = metadata_tree(
                first_payload=valid_payload,
                first_raw=b"not-json",
            )
            try:
                malformed = run_tool(
                    "metadata",
                    str(malformed_first),
                    str(malformed_second),
                    "--expected-name",
                    expected_name,
                    "--run-id",
                    "123",
                    "--run-attempt",
                    "1",
                    "--target-sha",
                    target_sha,
                )
                self.assertNotEqual(malformed.returncode, 0)
                self.assertIn("json", malformed.stderr)
                self.assertNotIn("Traceback", malformed.stderr)
            finally:
                owned.cleanup()

            duplicate_first, duplicate_second, owned = metadata_tree(
                first_payload=valid_payload,
                first_raw=b'{"total_count":2,"total_count":2,"artifacts":[]}',
            )
            try:
                duplicate = run_tool(
                    "metadata",
                    str(duplicate_first),
                    str(duplicate_second),
                    "--expected-name",
                    expected_name,
                    "--run-id",
                    "123",
                    "--run-attempt",
                    "1",
                    "--target-sha",
                    target_sha,
                )
                self.assertNotEqual(duplicate.returncode, 0)
                self.assertIn("duplicate_keys", duplicate.stderr)
            finally:
                owned.cleanup()

            oversized_first, oversized_second, owned = metadata_tree(
                first_payload=valid_payload,
                first_raw=b"{" + b"x" * (4 * 1024 * 1024),
            )
            try:
                oversized = run_tool(
                    "metadata",
                    str(oversized_first),
                    str(oversized_second),
                    "--expected-name",
                    expected_name,
                    "--run-id",
                    "123",
                    "--run-attempt",
                    "1",
                    "--target-sha",
                    target_sha,
                )
                self.assertNotEqual(oversized.returncode, 0)
                self.assertIn("oversized", oversized.stderr)
            finally:
                owned.cleanup()

            sentinel = root / "metadata-executed"
            malicious = (
                f"__import__('pathlib').Path({str(sentinel)!r})"
                ".write_text('executed')\n"
            ).encode("utf-8")
            malicious_first, malicious_second, owned = metadata_tree(
                first_payload=valid_payload,
                first_raw=malicious,
            )
            try:
                malicious_result = run_tool(
                    "metadata",
                    str(malicious_first),
                    str(malicious_second),
                    "--expected-name",
                    expected_name,
                    "--run-id",
                    "123",
                    "--run-attempt",
                    "1",
                    "--target-sha",
                    target_sha,
                )
                self.assertNotEqual(malicious_result.returncode, 0)
                self.assertFalse(sentinel.exists())
                self.assertNotIn("Traceback", malicious_result.stderr)
            finally:
                owned.cleanup()

            wrong_type_first, wrong_type_second, owned = metadata_tree(
                first_payload={"total_count": True, "artifacts": []}
            )
            try:
                wrong_type = run_tool(
                    "metadata",
                    str(wrong_type_first),
                    str(wrong_type_second),
                    "--expected-name",
                    expected_name,
                    "--run-id",
                    "123",
                    "--run-attempt",
                    "1",
                    "--target-sha",
                    target_sha,
                )
                self.assertNotEqual(wrong_type.returncode, 0)
                self.assertIn("schema", wrong_type.stderr)
            finally:
                owned.cleanup()

            expected_gates = [
                "backend",
                "python-quality",
                "security",
                "migration",
                "docs",
                "web-quality",
                "web-hermetic",
                "verification-contract",
            ]

            def manifest_payload(runtime_sensitive: bool) -> dict[str, object]:
                payload: dict[str, object] = {
                    "schema": 1,
                    "version": 1,
                    "target_sha": target_sha,
                    "event": "push",
                    "class": "full",
                    "expected_gates": expected_gates,
                    "runtime_sensitive": runtime_sensitive,
                    "deployable": True,
                    "fallback": False,
                    "reason": "platform change requires full verification",
                    "files": ["platform/tools/example.py"],
                }
                payload["digest"] = hashlib.sha256(
                    json.dumps(
                        {field: payload[field] for field in (
                            "schema",
                            "version",
                            "target_sha",
                            "event",
                            "class",
                            "expected_gates",
                            "runtime_sensitive",
                            "deployable",
                            "fallback",
                            "reason",
                            "files",
                        )},
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                return payload

            def write_archive(raw: bytes) -> Path:
                archive = root / f"manifest-{len(list(root.glob('manifest-*.zip')))}.zip"
                with zipfile.ZipFile(archive, "w") as bundle:
                    bundle.writestr("classifier-manifest.json", raw)
                os.chmod(archive, 0o600)
                return archive

            def write_corrupted_deflate_archive() -> Path:
                archive = root / "corrupted-deflate.zip"
                payload = b"".join(
                    hashlib.sha256(f"corrupt-member-{index}".encode()).digest()
                    for index in range(512)
                )
                with zipfile.ZipFile(
                    archive, "w", compression=zipfile.ZIP_DEFLATED
                ) as bundle:
                    bundle.writestr("classifier-manifest.json", payload)
                    info = bundle.infolist()[0]
                encoded_name = info.filename.encode("utf-8")
                compressed_offset = (
                    info.header_offset + 30 + len(encoded_name) + len(info.extra)
                )
                archive_bytes = bytearray(archive.read_bytes())
                archive_bytes[compressed_offset] ^= 0xFF
                archive.write_bytes(archive_bytes)
                os.chmod(archive, 0o600)
                return archive

            for runtime_sensitive in (False, True):
                with self.subTest(runtime_sensitive=runtime_sensitive):
                    payload = manifest_payload(runtime_sensitive)
                    archive = write_archive(
                        json.dumps(payload, separators=(",", ":")).encode()
                    )
                    result = run_tool(
                        "manifest",
                        str(archive),
                        "--target-sha",
                        target_sha,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("classifier manifest accepted", result.stdout)
                    exported = run_tool(
                        "manifest",
                        str(archive),
                        "--target-sha",
                        target_sha,
                        "--emit-manifest-base64",
                    )
                    self.assertEqual(exported.returncode, 0, exported.stderr)
                    self.assertEqual(
                        json.loads(base64.b64decode(exported.stdout.strip())),
                        payload,
                    )

            classifier_tmp = root / "classifier-tmp"
            classifier_tmp.mkdir(mode=0o700)
            corrupted_result = run_tool(
                "manifest",
                str(write_corrupted_deflate_archive()),
                "--target-sha",
                target_sha,
                environment={"TMPDIR": str(classifier_tmp)},
            )
            self.assertEqual(corrupted_result.returncode, 1)
            self.assertEqual(corrupted_result.stdout, "")
            self.assertEqual(
                corrupted_result.stderr,
                "classifier validation rejected: archive\n",
            )
            self.assertNotIn("Traceback", corrupted_result.stderr)
            self.assertNotIn(str(root), corrupted_result.stderr)
            self.assertEqual(list(classifier_tmp.iterdir()), [])

            wrong_manifest = manifest_payload(False)
            wrong_manifest["target_sha"] = "b" * 40
            wrong_result = run_tool(
                "manifest",
                str(write_archive(json.dumps(wrong_manifest, separators=(",", ":")).encode())),
                "--target-sha",
                target_sha,
            )
            self.assertNotEqual(wrong_result.returncode, 0)
            self.assertIn("provenance", wrong_result.stderr)

            duplicate_manifest = write_archive(
                b'{"schema":1,"schema":1,"version":1}'
            )
            duplicate_manifest_result = run_tool(
                "manifest",
                str(duplicate_manifest),
                "--target-sha",
                target_sha,
            )
            self.assertNotEqual(duplicate_manifest_result.returncode, 0)
            self.assertIn("duplicate_keys", duplicate_manifest_result.stderr)

            manifest_sentinel = root / "manifest-executed"
            malicious_manifest = (
                f"__import__('pathlib').Path({str(manifest_sentinel)!r})"
                ".write_text('executed')\n"
            ).encode("utf-8")
            malicious_manifest_result = run_tool(
                "manifest",
                str(write_archive(malicious_manifest)),
                "--target-sha",
                target_sha,
            )
            self.assertNotEqual(malicious_manifest_result.returncode, 0)
            self.assertFalse(manifest_sentinel.exists())
            self.assertNotIn("Traceback", malicious_manifest_result.stderr)

    def test_reconcile_classifier_manifest_is_explicit_and_family_bound(self) -> None:
        target_sha = "a" * 40
        candidate_path = ".github/workflows/platform-host-tools-candidate.yml"
        shared_path = ".github/workflows/platform-production-autodeploy.yml"
        recovery_only_path = "platform/tools/platform_recovery_bootstrap.py"
        recovery_evidence_path = "platform/tools/platform_maintenance_failure_evidence.py"
        app_path = "platform/tools/platform_build_release.sh"
        self.assertIn(candidate_path, CANDIDATE_PACKAGING_FILES)
        self.assertIn(shared_path, CANDIDATE_PACKAGING_FILES)
        self.assertIn(shared_path, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(recovery_only_path, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(recovery_evidence_path, RECOVERY_BOOTSTRAP_FILES)

        def write_archive(root: Path, manifest: dict[str, object]) -> Path:
            archive = root / f"manifest-{len(list(root.glob('manifest-*.zip')))}.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr(
                    "classifier-manifest.json",
                    json.dumps(manifest, separators=(",", ":")),
                )
            os.chmod(archive, 0o600)
            return archive

        def validate(archive: Path, *flags: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [
                    "/usr/bin/python3",
                    str(TOOLS_DIR / "platform_production_classifier_artifact.py"),
                    "manifest",
                    str(archive),
                    "--target-sha",
                    target_sha,
                    *flags,
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = classify(
                [candidate_path, shared_path, "platform/docs/candidate-route.md"],
                event="push",
                branch="dev",
                target_sha=target_sha,
            )
            self.assertEqual(candidate["reason"], CANDIDATE_PACKAGING_REASON)
            self.assertFalse(candidate["deployable"])
            self.assertFalse(candidate["runtime_sensitive"])
            candidate_archive = write_archive(root, candidate)
            self.assertNotEqual(validate(candidate_archive).returncode, 0)
            self.assertNotEqual(
                validate(candidate_archive, "--require-recovery-bootstrap").returncode,
                0,
            )
            accepted_candidate = validate(
                candidate_archive, "--require-reconcile-source"
            )
            self.assertEqual(accepted_candidate.returncode, 0, accepted_candidate.stderr)
            conflicting_flags = validate(
                candidate_archive,
                "--require-reconcile-source",
                "--require-recovery-bootstrap",
            )
            self.assertNotEqual(conflicting_flags.returncode, 0)

            recovery = classify(
                [shared_path, recovery_only_path],
                event="push",
                branch="dev",
                target_sha=target_sha,
            )
            self.assertEqual(recovery["reason"], RECOVERY_BOOTSTRAP_REASON)
            recovery_archive = write_archive(root, recovery)
            self.assertEqual(validate(recovery_archive).returncode, 0)
            self.assertEqual(
                validate(recovery_archive, "--require-recovery-bootstrap").returncode,
                0,
            )
            self.assertEqual(
                validate(recovery_archive, "--require-reconcile-source").returncode,
                0,
            )

            for label, field_value in (
                ("runtime-sensitive candidate", True),
                ("non-boolean candidate runtime flag", "false"),
            ):
                malformed = dict(candidate)
                malformed["runtime_sensitive"] = field_value
                malformed["digest"] = manifest_digest(malformed)
                rejected = validate(
                    write_archive(root, malformed), "--require-reconcile-source"
                )
                with self.subTest(label=label):
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertIn("manifest", rejected.stderr)

            wrong_reason = dict(candidate)
            wrong_reason["reason"] = RECOVERY_BOOTSTRAP_REASON
            wrong_reason["digest"] = manifest_digest(wrong_reason)
            self.assertNotEqual(
                validate(
                    write_archive(root, wrong_reason),
                    "--require-reconcile-source",
                ).returncode,
                0,
            )

            mixed = classify(
                [candidate_path, recovery_only_path],
                event="push",
                branch="dev",
                target_sha=target_sha,
            )
            self.assertTrue(mixed["deployable"])
            self.assertNotEqual(
                validate(
                    write_archive(root, mixed), "--require-reconcile-source"
                ).returncode,
                0,
            )
            application_range = classify(
                [candidate_path, app_path],
                event="push",
                branch="dev",
                target_sha=target_sha,
            )
            self.assertTrue(application_range["deployable"])
            self.assertTrue(application_range["runtime_sensitive"])
            self.assertNotEqual(
                validate(
                    write_archive(root, application_range),
                    "--require-reconcile-source",
                ).returncode,
                0,
            )

        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        reconcile_validation = workflow_job(workflow, "validate-classifier")
        production = workflow_job(workflow, "production")
        self.assertIn("DEPLOY_MODE: deploy", reconcile_validation)
        self.assertIn(
            "RECONCILE_MODE: ${{ inputs.mode == 'baseline-reconcile' && 'true' || 'false' }}",
            reconcile_validation,
        )
        self.assertIn('if [[ "$RECONCILE_MODE" == "true" ]]', reconcile_validation)
        self.assertNotIn('if [[ "$DEPLOY_MODE" == "baseline-reconcile" ]]', reconcile_validation)
        self.assertIn('if [[ "$RECONCILE_MODE" == "true" ]]', production)
        self.assertIn(
            "manifest_args+=(--require-reconcile-source --allow-docs-only)",
            workflow,
        )
        self.assertIn(
            'if [[ "$BASELINE_RECONCILE_MODE" == "true" ]]',
            workflow,
        )
        self.assertIn(
            'manifest_args+=(--require-reconcile-source)',
            workflow,
        )
        self.assertIn(
            'manifest_args+=(--allow-docs-only)',
            workflow,
        )
        # The recovery-deploy branch must remain strict: docs-only manifests
        # are accepted only for baseline reconciliation.
        self.assertLess(
            workflow.index('if [[ "$BASELINE_RECONCILE_MODE" == "true" ]]'),
            workflow.index('manifest_args+=(--allow-docs-only)',
                           workflow.index('if [[ "$BASELINE_RECONCILE_MODE" == "true" ]]')),
        )

        auto = (
            REPO_ROOT / ".github/workflows/platform-production-autodeploy.yml"
        ).read_text(encoding="utf-8")
        import yaml

        auto_document = yaml.safe_load(auto)
        dispatch_production = auto_document["jobs"]["dispatch-production"]
        dispatch_production_env = dispatch_production.get("env", {})
        final_security_step_object = next(
            step
            for step in dispatch_production["steps"]
            if step.get("name") == "Revalidate current dev and exact successful Security run"
        )
        final_security_step_env = final_security_step_object.get("env", {})
        self.assertEqual(
            final_security_step_env.get("SECURITY_WORKFLOW_FILE"),
            "platform-security.yml",
        )
        self.assertEqual(
            final_security_step_env.get("GH_TOKEN"), "${{ github.token }}"
        )
        final_backup_step_object = next(
            step
            for step in dispatch_production["steps"]
            if step.get("name") == "Revalidate exact successful source-bound backup"
        )
        final_dispatch_step_object = next(
            step
            for step in dispatch_production["steps"]
            if step.get("name")
            == "Dispatch production deployment or baseline reconciliation"
        )
        github_runtime_env = {
            "GITHUB_API_URL",
            "GITHUB_REPOSITORY",
            "GITHUB_WORKSPACE",
            "RUNNER_TEMP",
        }
        for step_object, required_env in (
            (
                final_security_step_object,
                {
                    "GH_TOKEN",
                    "SECURITY_WORKFLOW_FILE",
                    "TARGET_SHA",
                    "SOURCE_RUN_ID",
                    "SOURCE_RUN_ATTEMPT",
                    "SOURCE_RUN_URL",
                    "PROVENANCE_TOOL",
                    *github_runtime_env,
                },
            ),
            (
                final_backup_step_object,
                {
                    "GH_TOKEN",
                    "GITHUB_REPOSITORY",
                    "GITHUB_API_URL",
                    "SOURCE_SECURITY_RUN_ID",
                    "SOURCE_SECURITY_RUN_ATTEMPT",
                    "TARGET_SHA",
                    "BACKUP_GUARD_TOOL",
                },
            ),
            (
                final_dispatch_step_object,
                {
                    "GH_TOKEN",
                    "DISPATCH_MODE",
                    "ROUTE_CLASS",
                    "ROUTE_DEPLOYABLE",
                    "ROUTE_RECOVERY_BOOTSTRAP_ONLY",
                    "ROUTE_CANDIDATE_PACKAGING_ONLY",
                    "AUTODEPLOY_RUN_ID",
                    "AUTODEPLOY_RUN_ATTEMPT",
                    "HOST_TOOLS_SHA",
                    "SOURCE_RUN_ID",
                    "SOURCE_RUN_ATTEMPT",
                    *github_runtime_env,
                },
            ),
        ):
            declared_env = set(dispatch_production_env) | set(
                step_object.get("env", {})
            )
            self.assertLessEqual(required_env, declared_env | github_runtime_env)
        exact_source_checkout_start = auto.index(
            "      - name: Checkout exact source for shared provenance validation"
        )
        exact_source_checkout_end = auto.index(
            "      - name:", exact_source_checkout_start + 1
        )
        exact_source_checkout = auto[exact_source_checkout_start:exact_source_checkout_end]
        pin_resolution = auto.index(
            "      - name: Resolve host-tools pin for exact tested source"
        )
        self.assertIn("fetch-depth: 0", exact_source_checkout)
        self.assertIn("persist-credentials: false", exact_source_checkout)
        self.assertLess(exact_source_checkout_start, pin_resolution)
        final_source_checkout_start = auto.index(
            "      - name: Checkout exact source for final provenance revalidation"
        )
        final_source_checkout_end = auto.index(
            "      - name:", final_source_checkout_start + 1
        )
        final_source_checkout = auto[final_source_checkout_start:final_source_checkout_end]
        final_pin_resolution = auto.index(
            "      - name: Revalidate requested host-tools pin before child dispatch"
        )
        self.assertIn("fetch-depth: 0", final_source_checkout)
        self.assertIn("persist-credentials: false", final_source_checkout)
        self.assertLess(final_source_checkout_start, final_pin_resolution)

        initial_pin_start = auto.index(
            "      - name: Resolve host-tools pin for exact tested source"
        )
        initial_pin_end = auto.index("      - name:", initial_pin_start + 1)
        initial_pin_step = auto[initial_pin_start:initial_pin_end]
        initial_pin_script = initial_pin_step.split("        run: |\n", 1)[1]
        self.assertIn("          set -euo pipefail\n          umask 077\n", initial_pin_script)
        self.assertIn('pin_output="$RUNNER_TEMP/platform-host-tools-pin"', initial_pin_script)
        self.assertIn(
            "--private-output \"$pin_output\"",
            initial_pin_script,
        )
        self.assertNotIn('> "$pin_output"', initial_pin_script)
        initial_private_output_call = initial_pin_script.index(
            '--private-output "$pin_output"'
        )
        initial_cleanup_trap = initial_pin_script.index("trap cleanup_pin_output EXIT")
        self.assertLess(initial_private_output_call, initial_cleanup_trap)
        self.assertIn('[[ -z "$pin_output_identity" || -L "$pin_output" ]]', initial_pin_script)
        self.assertIn(
            '[[ "$current_identity" == "$pin_output_identity" ]]', initial_pin_script
        )
        self.assertIn('rm -f -- "$pin_output" || true', initial_pin_script)
        self.assertIn(
            'test "$(stat -c \'%F:%h:%a\' -- "$pin_output")" = "regular file:1:600"',
            initial_pin_script,
        )
        self.assertIn("[[ \"$host_tools_sha\" =~ ^[0-9a-f]{40}$ ]]", initial_pin_script)
        self.assertIn("printf 'host_tools_sha=%s\\n' \"$host_tools_sha\" >> \"$GITHUB_OUTPUT\"", initial_pin_script)
        host_cleanup_start = auto.index(
            "      - name: Remove host-readiness verifier material"
        )
        host_cleanup_end = auto.index("      - name:", host_cleanup_start + 1)
        host_cleanup_step = auto[host_cleanup_start:host_cleanup_end]
        self.assertIn('"$RUNNER_TEMP/host-tools-bootstrap"', host_cleanup_step)
        self.assertNotIn('"$RUNNER_TEMP/platform-host-tools-pin"', host_cleanup_step)

        final_pin_step_end = auto.index("      - name:", final_pin_resolution + 1)
        final_pin_step = auto[final_pin_resolution:final_pin_step_end]
        self.assertIn(
            "TARGET_SHA: ${{ github.event.workflow_run.head_sha }}",
            auto[auto.index("  dispatch-production:"):final_source_checkout_start],
        )
        self.assertIn(
            "HOST_TOOLS_SHA: ${{ needs.dispatch.outputs.host_tools_sha }}",
            final_pin_step,
        )
        final_pin_script = final_pin_step.split("        run: |\n", 1)[1]
        self.assertIn("          set -euo pipefail\n          umask 077\n", final_pin_script)
        self.assertIn(
            'pin_output="$RUNNER_TEMP/platform-final-host-tools-pin"', final_pin_script
        )
        self.assertIn(
            '/usr/bin/python3 "$GITHUB_WORKSPACE/platform/tools/platform_host_tools_pin.py" resolve',
            final_pin_script,
        )
        self.assertIn('--source-root "$GITHUB_WORKSPACE"', final_pin_script)
        self.assertIn('--target-sha "$TARGET_SHA"', final_pin_script)
        self.assertIn('--expected-repository "$GITHUB_REPOSITORY"', final_pin_script)
        self.assertIn('--private-output "$pin_output"', final_pin_script)
        self.assertNotIn('> "$pin_output"', final_pin_script)
        final_private_output_call = final_pin_script.index('--private-output "$pin_output"')
        final_cleanup_trap = final_pin_script.index("trap cleanup_pin_output EXIT")
        self.assertLess(final_private_output_call, final_cleanup_trap)
        self.assertIn('[[ -z "$pin_output_identity" || -L "$pin_output" ]]', final_pin_script)
        self.assertIn(
            '[[ "$current_identity" == "$pin_output_identity" ]]', final_pin_script
        )
        self.assertIn('rm -f -- "$pin_output" || true', final_pin_script)
        self.assertIn(
            'test "$(stat -c \'%F:%h:%a\' -- "$pin_output")" = "regular file:1:600"',
            final_pin_script,
        )
        self.assertIn("[[ \"$requested_host_tools_sha\" =~ ^[0-9a-f]{40}$ ]]", final_pin_script)
        self.assertIn(
            'test "$requested_host_tools_sha" = "$HOST_TOOLS_SHA"', final_pin_script
        )
        final_security_start = auto.index(
            "      - name: Revalidate current dev and exact successful Security run",
            final_pin_step_end,
        )
        final_backup_start = auto.index(
            "      - name: Revalidate exact successful source-bound backup",
            final_security_start,
        )
        final_security_step = auto[final_security_start:final_backup_start]
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/workflows/${SECURITY_WORKFLOW_FILE}"',
            final_security_step,
        )
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/runs/${SOURCE_RUN_ID}"',
            final_security_step,
        )
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/commits/${TARGET_SHA}/statuses?per_page=100&page=1"',
            final_security_step,
        )
        self.assertNotIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/workflows/',
            final_security_step,
        )
        for metadata_name in ("workflows", "runs", "commits"):
            self.assertIn(f'--output "$metadata_dir/{metadata_name}.json"', final_security_step)
        run_marker = "        run: |\n"
        self.assertIn(run_marker, final_security_step)
        final_security_script = textwrap.dedent(
            final_security_step.split(run_marker, 1)[1]
        )
        target_sha = "a" * 40
        source_run_id = "12345678901"
        source_attempt = "2"
        workflow_id = 777
        api_root = "https://api.github.invalid/repos/StrayForest/old_sparky"
        source_run_url = (
            f"https://github.com/StrayForest/old_sparky/actions/runs/{source_run_id}"
        )
        workflow_metadata = {
            "id": workflow_id,
            "path": ".github/workflows/platform-security.yml",
            "name": "Platform security and build",
        }
        security_run = {
            "id": int(source_run_id),
            "run_attempt": int(source_attempt),
            "workflow_id": workflow_id,
            "path": ".github/workflows/platform-security.yml",
            "name": "Platform security and build",
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
            "html_url": source_run_url,
            "event": "push",
            "head_branch": "dev",
            "head_sha": target_sha,
            "status": "completed",
            "conclusion": "success",
        }
        status_timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        security_statuses = [
            {
                "id": 123,
                "context": "platform-security-build",
                "state": "success",
                "description": "Platform security and build passed",
                "target_url": f"{source_run_url}/attempts/{source_attempt}",
                "created_at": status_timestamp,
                "updated_at": status_timestamp,
                "creator": {
                    "login": "github-actions[bot]",
                    "type": "Bot",
                    "id": 41898282,
                },
            }
        ]
        expected_api = {
            f"{api_root}/branches/dev": {"commit": {"sha": target_sha}},
            f"{api_root}/actions/workflows/platform-security.yml": workflow_metadata,
            f"{api_root}/actions/runs/{source_run_id}": security_run,
            f"{api_root}/commits/{target_sha}/statuses?per_page=100&page=1": security_statuses,
        }
        expected_requests = [
            (url, "-") if url.endswith("/branches/dev") else (url, filename)
            for url, filename in (
                (f"{api_root}/branches/dev", ""),
                (f"{api_root}/actions/workflows/platform-security.yml", "workflows.json"),
                (f"{api_root}/actions/runs/{source_run_id}", "runs.json"),
                (
                    f"{api_root}/commits/{target_sha}/statuses?per_page=100&page=1",
                    "commits.json",
                ),
            )
        ]
        with tempfile.TemporaryDirectory(prefix="autodeploy-final-security-contract-") as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            runner_temp = root / "runner"
            workspace = root / "workspace"
            workspace_tools = workspace / "platform" / "tools"
            fake_bin.mkdir()
            runner_temp.mkdir()
            workspace_tools.mkdir(parents=True)
            for tool_name in (
                "platform_autodeploy_freshness_guard.py",
                "platform_workflow_provenance.py",
            ):
                source_tool = TOOLS_DIR / tool_name
                copied_tool = workspace_tools / tool_name
                shutil.copyfile(source_tool, copied_tool)
                self.assertEqual(copied_tool.read_bytes(), source_tool.read_bytes())
            fixture_path = root / "api-fixtures.json"
            fixture_path.write_text(json.dumps(expected_api), encoding="utf-8")
            request_log = root / "curl-requests.jsonl"
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import json
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    url = next((value for value in args if value.startswith("https://")), None)
                    if "--request" in args or "--data" in args:
                        raise SystemExit("unexpected write request")
                    headers = [args[index + 1] for index, value in enumerate(args[:-1]) if value == "--header"]
                    required_headers = {
                        "Authorization: Bearer synthetic-contract-token",
                        "Accept: application/vnd.github+json",
                        "X-GitHub-Api-Version: 2022-11-28",
                    }
                    if url is None or not required_headers.issubset(headers):
                        raise SystemExit("unexpected request shape")
                    fixtures = json.loads(Path(os.environ["API_FIXTURES"]).read_text(encoding="utf-8"))
                    output = Path(args[args.index("--output") + 1]) if "--output" in args else None
                    with Path(os.environ["REQUEST_LOG"]).open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps({"method": "GET", "url": url, "output": output.name if output else "-"}) + "\\n")
                    if url not in fixtures:
                        raise SystemExit(22)
                    payload = json.dumps(fixtures[url], separators=(",", ":")) + "\\n"
                    if output is None:
                        sys.stdout.write(payload)
                    else:
                        output.write_text(payload, encoding="utf-8")
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            environment = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_WORKSPACE": str(workspace),
                "GITHUB_API_URL": "https://api.github.invalid",
                "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                "API_FIXTURES": str(fixture_path),
                "REQUEST_LOG": str(request_log),
            }
            resolved_job_env = {
                "TARGET_SHA": target_sha,
                "SOURCE_RUN_ID": source_run_id,
                "SOURCE_RUN_ATTEMPT": source_attempt,
                "SOURCE_RUN_URL": source_run_url,
                "PROVENANCE_TOOL": str(workspace_tools / "platform_workflow_provenance.py"),
            }
            expected_job_env = {
                "TARGET_SHA": "${{ github.event.workflow_run.head_sha }}",
                "SOURCE_RUN_ID": "${{ github.event.workflow_run.id }}",
                "SOURCE_RUN_ATTEMPT": "${{ github.event.workflow_run.run_attempt }}",
                "SOURCE_RUN_URL": "${{ github.event.workflow_run.html_url }}",
                "PROVENANCE_TOOL": "${{ github.workspace }}/platform/tools/platform_workflow_provenance.py",
            }
            for name, expected in expected_job_env.items():
                self.assertEqual(dispatch_production_env.get(name), expected)
            environment.update(resolved_job_env)
            environment.update(
                {
                    "GH_TOKEN": "synthetic-contract-token",
                    "SECURITY_WORKFLOW_FILE": final_security_step_env[
                        "SECURITY_WORKFLOW_FILE"
                    ],
                }
            )
            passed = subprocess.run(
                ["/bin/bash", "-c", final_security_script],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(passed.returncode, 0, passed.stderr)
            observed_requests = [
                (row["method"], row["url"], row["output"])
                for row in map(json.loads, request_log.read_text(encoding="utf-8").splitlines())
            ]
            self.assertEqual(
                observed_requests,
                [("GET", url, output) for url, output in expected_requests],
            )
            self.assertNotIn("synthetic-contract-token", passed.stdout + passed.stderr)
            self.assertNotIn("synthetic-contract-token", request_log.read_text(encoding="utf-8"))

            request_log.unlink()
            missing_workflow_file_env = dict(environment)
            del missing_workflow_file_env["SECURITY_WORKFLOW_FILE"]
            missing_workflow_file = subprocess.run(
                ["/bin/bash", "-c", final_security_script],
                env=missing_workflow_file_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertNotEqual(missing_workflow_file.returncode, 0)
            self.assertIn(
                "SECURITY_WORKFLOW_FILE: unbound variable",
                missing_workflow_file.stderr,
            )
            missing_env_requests = [
                (row["method"], row["url"], row["output"])
                for row in map(
                    json.loads, request_log.read_text(encoding="utf-8").splitlines()
                )
            ]
            self.assertEqual(
                missing_env_requests,
                [("GET", f"{api_root}/branches/dev", "-")],
            )

            legacy_script = final_security_script.replace(
                "actions/workflows/${SECURITY_WORKFLOW_FILE}",
                "workflows/platform-security.yml",
            )
            self.assertNotEqual(legacy_script, final_security_script)
            request_log.unlink()
            legacy = subprocess.run(
                ["/bin/bash", "-c", legacy_script],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertNotEqual(legacy.returncode, 0)
            legacy_requests = [
                (row["method"], row["url"], row["output"])
                for row in map(json.loads, request_log.read_text(encoding="utf-8").splitlines())
            ]
            self.assertEqual(
                legacy_requests[-1],
                (
                    "GET",
                    f"{api_root}/workflows/platform-security.yml",
                    "workflows.json",
                ),
            )
        final_dispatch_start = auto.index(
            "      - name: Dispatch production deployment or baseline reconciliation",
            final_backup_start,
        )
        self.assertLess(final_pin_resolution, final_security_start)
        self.assertLess(final_security_start, final_backup_start)
        self.assertLess(final_backup_start, final_dispatch_start)
        dispatch_step_end = auto.index("      - name:", final_dispatch_start + 1)
        final_dispatch_step = auto[final_dispatch_start:dispatch_step_end]
        final_backup_step = auto[final_backup_start:final_dispatch_start]
        self.assertIn('BACKUP_GUARD_TOOL: ${{ github.workspace }}/platform/tools/platform_backup_success_guard.py', final_backup_step)
        self.assertIn('/usr/bin/python3 -I "$BACKUP_GUARD_TOOL"', final_backup_step)
        self.assertNotIn("curl ", final_backup_step)
        self.assertIn('[[ "$HOST_TOOLS_SHA" =~ ^[0-9a-f]{40}$ ]]', final_dispatch_step)
        self.assertIn('"$ROUTE_DEPLOYABLE" == "true"', final_dispatch_step)
        self.assertIn('"$ROUTE_RECOVERY_BOOTSTRAP_ONLY" == "false"', final_dispatch_step)
        self.assertIn('"$ROUTE_CANDIDATE_PACKAGING_ONLY" == "false"', final_dispatch_step)
        self.assertEqual(final_dispatch_step.count("--request POST"), 1)
        self.assertIn('"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml/dispatches"', final_dispatch_step)
        self.assertIn('"mode": sys.argv[3]', final_dispatch_step)
        self.assertIn('"classifier_run_id": sys.argv[1]', final_dispatch_step)
        self.assertIn('"autodeploy_run_id": sys.argv[4]', final_dispatch_step)
        dispatch = workflow_job(auto, "dispatch")
        self.assertIn("platform_production_classifier_artifact.py manifest", dispatch)
        self.assertIn("--allow-docs-only", dispatch)
        self.assertIn("--allow-candidate-packaging", dispatch)
        self.assertIn("--emit-manifest-base64", dispatch)
        self.assertIn("--max-filesize 4194304", dispatch)
        self.assertIn("env -u GH_TOKEN -u GITHUB_TOKEN /usr/bin/python3 -I -B", dispatch)
        shared_validator = (
            REPO_ROOT / "platform/tools/platform_production_classifier_artifact.py"
        ).read_text(encoding="utf-8")
        self.assertIn("extract_single_manifest", shared_validator)
        self.assertIn("platform_safe_zip", shared_validator)
        self.assertIn('dispatch_mode=baseline-reconcile', dispatch)
        self.assertIn('ROUTE_CANDIDATE_PACKAGING_ONLY" == "true"', dispatch)
        self.assertIn('ROUTE_RECOVERY_BOOTSTRAP_ONLY" == "false"', dispatch)
        self.assertIn('ROUTE_CANDIDATE_PACKAGING_ONLY" == "false"', dispatch)

    def test_production_web_compression_is_explicit_and_enabled_by_default(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text()
        build_script = BUILD_SCRIPT.read_text()
        self.assertIn("web_compression:", workflow)
        self.assertIn("default: enabled", workflow)
        self.assertIn("- disabled", workflow)
        self.assertIn(
            "PLATFORM_WEB_NEXT_COMPRESSION: ${{ inputs.web_compression == 'disabled' && 'false' || 'true' }}",
            workflow,
        )
        self.assertIn(
            "platform-web-next-compression: ${{ env.PLATFORM_WEB_NEXT_COMPRESSION }}",
            workflow,
        )
        action_source = (
            REPO_ROOT / ".github/actions/platform-release-build/action.yml"
        ).read_text()
        self.assertIn(
            "PLATFORM_WEB_NEXT_COMPRESSION: ${{ inputs.platform-web-next-compression }}",
            action_source,
        )
        self.assertIn(
            'WEB_NEXT_COMPRESSION="${PLATFORM_WEB_NEXT_COMPRESSION:-true}"',
            build_script,
        )
        self.assertIn(
            'PLATFORM_WEB_NEXT_COMPRESSION="$WEB_NEXT_COMPRESSION"',
            build_script,
        )

    def test_auto_deploy_keeps_compression_enabled(self) -> None:
        payload = self._autodeploy_dispatch_payload()
        self.assertEqual(payload.get("ref"), "dev")
        inputs = payload.get("inputs")
        self.assertIsInstance(inputs, dict)
        self.assertEqual(inputs.get("web_compression"), "enabled")
        self.assertEqual(inputs.get("mode"), "deploy")

    def test_backup_helper_bundle_is_source_bound_without_sigstore_and_staged_without_current_fallback(self) -> None:
        security = (
            REPO_ROOT / ".github/workflows/platform-security.yml"
        ).read_text(encoding="utf-8")
        backup = (
            REPO_ROOT / ".github/workflows/platform-production-backup.yml"
        ).read_text(encoding="utf-8")
        autodeploy = (
            REPO_ROOT / ".github/workflows/platform-production-autodeploy.yml"
        ).read_text(encoding="utf-8")

        members = {
            "platform_backup_restore_drill.py": "0o755",
            "platform_disk_policy.py": "0o644",
            "platform_live_qa_guard.py": "0o755",
            "platform_release_retention.py": "0o755",
            "platform_build_node_cache.py": "0o644",
            "platform_storage_maintenance.py": "0o755",
            "platform_storage_evidence_summary.py": "0o644",
        }
        for name, mode in members.items():
            with self.subTest(member=name):
                self.assertIn(f'"{name}"', security)
                self.assertIn(f'"{name}": {mode}', security)
                self.assertIn(f'"{name}"', backup)
                self.assertIn(f'"{name}": {mode}', backup)

        build_start = security.index("      - name: Build exact-source backup verifier helper bundle")
        publish_start = security.index("      - name: Publish exact-source backup verifier helper bundle", build_start)
        build_step = security[build_start:publish_start]
        publish_end = security.find("\n      - name:", publish_start + 1)
        publish_step = security[publish_start:publish_end if publish_end >= 0 else None]
        self.assertNotIn("attest-build-provenance", security)
        self.assertIn('"platform/tools/{name}"', build_step)
        self.assertIn('"sha256": hashlib.sha256(data).hexdigest()', build_step)
        self.assertIn('"schema": 1', build_step)
        self.assertIn('"repository": repository', build_step)
        self.assertIn('"source_sha": source_sha', build_step)
        self.assertIn('"files": entries', build_step)
        self.assertIn('name: platform-backup-verifier-${{ github.run_id }}-${{ github.run_attempt }}', publish_step)
        self.assertIn("if-no-files-found: error", publish_step)

        verify_start = backup.index("      - name: Download and verify exact-source backup helper bundle")
        stage_start = backup.index("      - name: Stage the verified helper bundle on the production host", verify_start)
        verify_step = backup[verify_start:stage_start]
        stage_start_body = backup[stage_start:]
        for binding in (
            '"digest"',
            '"size_in_bytes"',
            'row["workflow_run"].get("id") == int(run_id)',
            'row["workflow_run"].get("head_sha") == source_sha',
            'expected_paths.add("platform-backup-verifier/manifest.json")',
            'hashlib.sha256(data).hexdigest() != row["sha256"]',
            'source_root = Path(sys.argv[3])',
        ):
            self.assertIn(binding, verify_step)
        self.assertNotIn("gh attestation verify", verify_step)
        self.assertNotIn("signer_workflow", verify_step)
        self.assertIn("len(infos) != len(expected_paths)", verify_step)
        self.assertIn('"files"}', verify_step)
        self.assertIn('hashlib.sha256(data).hexdigest() != row["sha256"]', verify_step)
        self.assertIn('"bundle_sha256={digest}\\n"', verify_step)
        self.assertIn('stage="/tmp/oldsparky-backup-verifier-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"', stage_start_body)

        self.assertNotIn("gh attestation verify", backup)
        self.assertNotIn("attestation.json", backup)

        extract_start = backup.index('            helper_dir="$helper_stage/tools"', stage_start)
        extract_end = backup.index('          else\n            failure_stage=preflight', extract_start)
        extraction = backup[extract_start:extract_end]
        self.assertIn('maintenance_tool="$helper_dir/platform_storage_maintenance.py"', extraction)
        self.assertIn('summary_tool="$helper_dir/platform_storage_evidence_summary.py"', extraction)
        self.assertIn('backup_drill_tool="$helper_stage/tools/platform_backup_restore_drill.py"', backup)
        self.assertIn('"$python_bin" "$maintenance_tool"', backup)
        self.assertNotIn('maintenance_tool="$current/tools/platform_storage_maintenance.py"', extraction)

        proof_step = autodeploy.index("      - name: Verify exact source-bound restore-verified backup")
        dispatch_step = autodeploy.index("      - name: Dispatch production deployment or baseline reconciliation", proof_step)
        self.assertLess(proof_step, dispatch_step)
        proof_end = autodeploy.index("\n      - name:", proof_step + 1)
        proof_region = autodeploy[proof_step:proof_end]
        dispatch_region = autodeploy[dispatch_step:]
        guarded_region = autodeploy[proof_step:dispatch_step]
        backup_job_start = autodeploy.index("  backup-proof:\n")
        backup_job_end = autodeploy.index("\n  host-readiness:", backup_job_start)
        backup_job_region = autodeploy[backup_job_start:backup_job_end]
        self.assertIn("needs.dispatch.result == 'success'", backup_job_region)
        self.assertIn("needs.dispatch.outputs.deploy == 'true'", backup_job_region)
        self.assertIn("needs.dispatch.outputs.backup_required != 'false'", proof_region)
        self.assertIn(
            'backup_required=false',
            autodeploy[autodeploy.index('      - name: Verify tested SHA is current dev head'):proof_step],
        )
        self.assertIn("github.event.workflow_run.id", guarded_region)
        self.assertIn("github.event.workflow_run.run_attempt", guarded_region)
        self.assertNotIn("github.event.workflow_run.completed_at", guarded_region)
        self.assertNotIn("SOURCE_RUN_COMPLETED_AT", autodeploy)
        self.assertIn("github.event.workflow_run.head_sha", guarded_region)
        self.assertIn("platform_backup_success_guard.py", guarded_region)
        self.assertNotIn("curl ", proof_region)
        freshness_start = autodeploy.index(
            "      - name: Revalidate current dev and exact successful Security run"
        )
        freshness_end = autodeploy.index("\n      - name:", freshness_start + 1)
        freshness_step = autodeploy[freshness_start:freshness_end]
        self.assertIn('--header "Authorization: Bearer $GH_TOKEN"', freshness_step)
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/branches/dev"',
            freshness_step,
        )
        self.assertIn('--response "$metadata_dir/dev.json"', freshness_step)
        self.assertIn('--expected-sha "$TARGET_SHA"', freshness_step)
        self.assertNotIn('/git/ref/heads/dev', freshness_step)
        self.assertNotIn('--response-kind git-ref', freshness_step)
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/workflows/${SECURITY_WORKFLOW_FILE}"',
            freshness_step,
        )
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/runs/${SOURCE_RUN_ID}"',
            freshness_step,
        )
        self.assertIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/commits/${TARGET_SHA}/statuses?per_page=100&page=1"',
            freshness_step,
        )
        self.assertNotIn(
            '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/workflows/',
            freshness_step,
        )
        self.assertNotIn("curl https://", freshness_step)
        self.assertNotIn("--location", freshness_step)
        self.assertIn('"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml/dispatches"', dispatch_region)
        self.assertIn('--header "Authorization: Bearer $GH_TOKEN"', dispatch_region)
        self.assertNotIn("curl https://", guarded_region)

    def test_failed_release_recovery_uses_exact_builder_and_api_artifact_proof(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        recovery = workflow_job(workflow, "validate-recovery-baseline")
        self.assertNotIn("attestations: read", recovery)
        self.assertNotIn("gh attestation verify", recovery)
        self.assertIn('"Build immutable release artifact in CI"', recovery)
        self.assertIn('"Build deploy-only immutable release artifact in CI"', recovery)
        self.assertIn('type(job.get("id")) is not int', recovery)
        self.assertIn('job["run_id"] != int(run_id)', recovery)
        self.assertIn('job.get("head_sha") != source', recovery)
        self.assertIn('job.get("status") != "completed"', recovery)
        self.assertIn('len(builder_steps) != 1', recovery)
        self.assertIn('builder_steps[0].get("conclusion") != "success"', recovery)
        self.assertIn('FAILED_ARTIFACT_DIGEST', recovery)
        self.assertIn('outer_digest.hexdigest() != expected.removeprefix("sha256:")', recovery)
        self.assertIn('provenance.get("source_git_commit") != source', recovery)
        self.assertIn('inputs.mode == \'recovery-deploy\'', recovery)

        marker = "          build_names = {"
        start = workflow.index(marker)
        end = workflow.index('          with Path(os.environ["GITHUB_OUTPUT"])', start)
        validator = textwrap.dedent(workflow[start:end])
        source = "a" * 40
        base_job = {
            "id": 73003,
            "run_id": 72002,
            "run_attempt": 3,
            "head_sha": source,
            "status": "completed",
            "conclusion": "success",
            "name": "Build deploy-only immutable release artifact in CI",
            "steps": [{
                "name": "Build immutable release artifact",
                "status": "completed",
                "conclusion": "success",
            }],
        }
        skipped_job = {
            "id": 73004,
            "run_id": 72002,
            "run_attempt": 3,
            "head_sha": source,
            "status": "completed",
            "conclusion": "skipped",
            "name": "Build immutable release artifact in CI",
            "steps": [],
        }

        def verify(rows: list[dict[str, object]]) -> dict[str, object]:
            namespace: dict[str, object] = {
                "jobs": rows,
                "run_id": "72002",
                "attempt": "3",
                "source": source,
            }
            exec(validator, namespace)
            return namespace

        self.assertEqual(verify([base_job, skipped_job])["build_job"]["id"], 73003)
        for invalid in (
            {key: value for key, value in base_job.items() if key != "id"},
            {**base_job, "id": True},
            {**base_job, "run_id": 72004},
            {**base_job, "run_attempt": 2},
            {**base_job, "head_sha": "b" * 40},
            {**base_job, "conclusion": "failure"},
            {**base_job, "steps": [*base_job["steps"], {
                "name": "Build immutable release artifact",
                "status": "completed",
                "conclusion": "failure",
            }]},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(SystemExit):
                    verify([invalid, skipped_job])
        with self.assertRaises(SystemExit):
            verify([base_job, {**skipped_job, "conclusion": "success"}])

    def test_baseline_runtime_profile_restores_ready_vote_admission_limits(self) -> None:
        workflow = DEPLOY_SUPERVISOR.read_text()
        baseline_start = workflow.index("  baseline)")
        static_start = workflow.index(
            "  ready-vote-static-4|", baseline_start
        )
        baseline_branch = workflow[baseline_start:static_start]
        for key in (
            "PLATFORM_LOG_LEVEL",
            "PLATFORM_PERF_LOG_ENABLED",
            "PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED",
            "PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY",
            "PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY",
            "PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY",
        ):
            self.assertIn(f"--only {key}", baseline_branch)
        adaptive_start = workflow.index(
            "  ready-vote-adaptive-v2)", static_start
        )
        static_branch = workflow[static_start:adaptive_start]
        for key in (
            "PLATFORM_LOG_LEVEL",
            "PLATFORM_PERF_LOG_ENABLED",
            "PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED",
        ):
            self.assertIn(f"--only {key}", static_branch)

    def test_ssr_runtime_profiles_restart_the_web_process(self) -> None:
        workflow = DEPLOY_SUPERVISOR.read_text()
        deploy_workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text()
        self.assertIn("          - authenticated-read-admission-24x8-native\n", deploy_workflow)
        validator_start = deploy_workflow.index('case "$RUNTIME_PROFILE" in')
        validator_end = deploy_workflow.index("\n          esac", validator_start)
        runtime_profile_validator = deploy_workflow[validator_start:validator_end]
        self.assertIn(
            "|authenticated-read-admission-24x8-native|",
            runtime_profile_validator,
        )
        self.assertIn("restart_web_and_wait()", workflow)
        self.assertIn(
            'baseline|ready-vote-static-*|ready-vote-cprofile|ready-vote-adaptive-v2',
            workflow,
        )
        self.assertIn(
            "authenticated-read-admission-24x8-native",
            workflow[workflow.index('case "$runtime_profile" in', workflow.index("# SSR diagnostics are read")):],
        )
        self.assertIn(
            'if [[ "$runtime_profile" == authenticated-read-admission-24x8',
            workflow,
        )
        self.assertIn(
            '|| "$runtime_profile" == authenticated-read-admission-24x8-native ]]; then',
            workflow,
        )
        self.assertIn(
            "candidate_profile_args+=(--only PLATFORM_WEB_SERVER_AUTH_TRANSPORT)",
            workflow,
        )
        self.assertIn("deadlock-web did not recover after runtime profile", workflow)
        lock_helper = workflow.index(
            'lock_helper="$host_tools_dir/platform_release_lock.sh"'
        )
        release_supervisor = workflow.index(
            "platform_release_lock_supervise", lock_helper
        )
        retained_load_lock = workflow.index(
            "platform_retained_load_lock_open", release_supervisor
        )
        candidate = workflow.index(
            'candidate_deploy="$host_tools_dir/platform_release_deploy.sh"'
        )
        profile = workflow.index('case "$runtime_profile" in', candidate)
        final_lock_check = workflow.index(
            "platform_release_lock_supervisor_holds", candidate
        )
        self.assertLess(lock_helper, release_supervisor)
        self.assertLess(release_supervisor, retained_load_lock)
        self.assertLess(retained_load_lock, candidate)
        self.assertLess(candidate, final_lock_check)
        self.assertLess(final_lock_check, profile)
        self.assertNotIn("exec 8>/run/lock/oldsparky-retained-load-matrix.lock", workflow)
        self.assertNotIn("flock -n 9", workflow)
        self.assertNotIn("PLATFORM_RELEASE_LOCK_FD=9", workflow)

    def test_runtime_profile_switch_payload_is_closed_to_the_a_b_pair(self) -> None:
        payload = {
            "schema": 1,
            "confirmation": "SWITCH-PRODUCTION-READ-ADMISSION",
            "target_sha": "a" * 40,
            "expected_profile": "authenticated-read-admission-24x8",
            "target_profile": "authenticated-read-admission-24x8-native",
            "host_tools_sha": "b" * 40,
            "security_run_id": "1234",
            "security_run_attempt": "2",
            "run_id": "5678",
            "run_attempt": "1",
        }
        validated = platform_workflow_input_guard.validate_runtime_profile_switch_payload(payload)
        self.assertEqual(validated, payload)

        reverse = {
            **payload,
            "expected_profile": payload["target_profile"],
            "target_profile": payload["expected_profile"],
        }
        self.assertEqual(
            platform_workflow_input_guard.validate_runtime_profile_switch_payload(reverse),
            reverse,
        )
        invalid_payloads = (
            {**payload, "expected_profile": "baseline"},
            {**payload, "target_profile": payload["expected_profile"]},
            {**payload, "confirmation": ""},
            {**payload, "host_tools_sha": "b" * 39},
            {**payload, "security_run_attempt": True},
            {**payload, "unexpected": "deploy"},
        )
        for invalid in invalid_payloads:
            with self.subTest(invalid=invalid):
                with self.assertRaises(platform_workflow_input_guard.WorkflowInputError):
                    platform_workflow_input_guard.validate_runtime_profile_switch_payload(invalid)

    def test_runtime_profile_switch_requires_exact_successful_security_attempt(self) -> None:
        target = "a" * 40
        workflow = {
            "id": 71,
            "path": ".github/workflows/platform-security.yml",
            "name": "Platform security and build",
            "state": "active",
        }
        row = {
            "id": 1234,
            "run_attempt": 2,
            "workflow_id": 71,
            "path": ".github/workflows/platform-security.yml",
            "name": "Platform security and build",
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
            "event": "push",
            "head_branch": "dev",
            "head_sha": target,
            "status": "completed",
            "conclusion": "success",
            "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234",
        }
        branch = {"name": "dev", "commit": {"sha": target}}
        listings = {"workflow_runs": [row], "total_count": 1}
        endpoints: dict[str, object] = {
            "/repos/StrayForest/old_sparky/branches/dev": branch,
            "/repos/StrayForest/old_sparky/actions/workflows/platform-security.yml": workflow,
            "/repos/StrayForest/old_sparky/actions/workflows/71/runs?branch=dev&event=push&head_sha="
            + target
            + "&per_page=100": listings,
            "/repos/StrayForest/old_sparky/actions/runs/1234/attempts/2": row,
            f"/repos/StrayForest/old_sparky/commits/{target}/statuses?per_page=100": [{
                "id": 456,
                "context": "platform-security-build",
                "state": "success",
                "description": "Platform security and build passed",
                "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
                "created_at": "2020-01-01T00:00:00Z",
                "updated_at": "2020-01-01T00:00:00Z",
                "creator": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
            }],
        }

        def api_json(_api_base: str, _token: str, endpoint: str) -> object:
            return endpoints[endpoint]

        with patch.object(platform_runtime_profile_workflow, "_api_json", side_effect=api_json):
            self.assertEqual(
                platform_runtime_profile_workflow.exact_successful_security_run(
                    api_base="https://api.github.com",
                    token="test-token",
                    repository="StrayForest/old_sparky",
                    target_sha=target,
                ),
                ("1234", "2"),
            )

        invalid_cases = (
            ("branch", {"name": "dev", "commit": {"sha": "c" * 40}}),
            ("listing", {"workflow_runs": [row, row], "total_count": 2}),
            ("run", {**row, "conclusion": "failure"}),
            ("attempt", {**row, "head_sha": "c" * 40}),
            ("status", [{"state": "failure"}]),
        )
        for key, invalid in invalid_cases:
            with self.subTest(key=key):
                local_endpoints = dict(endpoints)
                if key == "branch":
                    local_endpoints["/repos/StrayForest/old_sparky/branches/dev"] = invalid
                elif key == "listing":
                    local_endpoints[next(endpoint for endpoint in endpoints if "/runs?" in endpoint)] = invalid
                elif key == "run":
                    local_endpoints[next(endpoint for endpoint in endpoints if "/runs?" in endpoint)] = {
                        "workflow_runs": [invalid], "total_count": 1,
                    }
                elif key == "status":
                    local_endpoints[next(endpoint for endpoint in endpoints if "/statuses?" in endpoint)] = invalid
                else:
                    local_endpoints["/repos/StrayForest/old_sparky/actions/runs/1234/attempts/2"] = invalid

                def invalid_api(_api_base: str, _token: str, endpoint: str) -> object:
                    return local_endpoints[endpoint]

                with patch.object(platform_runtime_profile_workflow, "_api_json", side_effect=invalid_api):
                    with self.assertRaises(platform_runtime_profile_workflow.ProfileWorkflowError):
                        platform_runtime_profile_workflow.exact_successful_security_run(
                            api_base="https://api.github.com",
                            token="test-token",
                            repository="StrayForest/old_sparky",
                            target_sha=target,
                        )

    def test_profile_only_supervisor_branch_precedes_release_preflight_and_install(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-runtime-profile.yml"
        ).read_text(encoding="utf-8")
        branch = supervisor.index('if [[ "$deploy_mode" == "profile-switch" ]]; then', supervisor.index('platform_retained_load_lock_open'))
        branch_end = supervisor.index("set_failure_context preflight preflight preflight_failed", branch)
        profile_branch = supervisor[branch:branch_end]
        self.assertIn("run_profile_switch", profile_branch)
        self.assertNotIn("platform_release_preflight.sh", profile_branch)
        self.assertLess(branch, supervisor.index('candidate_deploy="$host_tools_dir/platform_release_deploy.sh"'))

        profile_function = supervisor[
            supervisor.index("run_profile_switch() {"):supervisor.index("restart_api_and_wait() {")
        ]
        self.assertIn("platform_release_lock_supervisor_holds", profile_function)
        self.assertIn("platform_retained_load_lock_supervisor_holds", profile_function)
        self.assertIn("--only PLATFORM_WEB_SERVER_AUTH_TRANSPORT", profile_function)
        self.assertIn("--profile \"$old_profile\"", profile_function)
        self.assertNotIn("restart deadlock-api", profile_function)
        self.assertNotIn("restart deadlock-worker", profile_function)
        self.assertNotIn("platform_release_deploy.sh", profile_function)
        self.assertIn("profile_switch_recoverable=1", supervisor)
        self.assertIn('failure_reason="runtime_profile_restored"', profile_function)
        self.assertIn("runtime_profile_restored", platform_workflow_remote_dispatch.RELEASE_FAILURE_REASONS[("deployment", "readiness")])
        self.assertIn("activation_failed", platform_workflow_remote_dispatch.RELEASE_FAILURE_REASONS[("deployment", "readiness")])
        self.assertIn('set_failure_context deployment readiness runtime_profile_identity', profile_function)
        self.assertIn("runtime_profile_identity", platform_workflow_remote_dispatch.RELEASE_FAILURE_REASONS[("deployment", "readiness")])
        self.assertIn("runtime_profile_identity", workflow)

        self.assertIn("group: platform-production-deploy", workflow)
        self.assertIn("environment: production", workflow)
        self.assertIn("statuses: read", workflow)
        self.assertIn("platform_runtime_profile_workflow.py", workflow)
        self.assertIn("Prior profile restoration after failure", workflow)
        self.assertIn("runtime_profile_restored", workflow)
        self.assertIn("runtime-profile-switch", workflow)
        self.assertIn("expected_sha", workflow)
        self.assertNotIn("platform-production-deploy.yml/dispatches", workflow)
        self.assertNotIn("platform_build_release.sh", workflow)

        # Exercise the exact inline identity predicate with the real profile
        # configurator. Its only tolerated dry-run delta is the omitted worker
        # pool setting whose application default remains 2.
        validator_match = re.search(
            r'check_runtime_profile_identity\(\) \{[\s\S]*?<<\'PY\'\n([\s\S]*?)\nPY\n\}',
            supervisor,
        )
        self.assertIsNotNone(validator_match)
        assert validator_match is not None
        validator = validator_match.group(1)
        from python_packages.platform_infra.config import PlatformSettings
        self.assertEqual(PlatformSettings.model_fields["platform_worker_db_pool_size"].default, 2)
        selected = [
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_ENABLED",
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_CONCURRENCY",
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_MAX_WAITERS",
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_WAIT_TIMEOUT_MS",
            "PLATFORM_API_WORKERS", "PLATFORM_DB_POOL_SIZE",
            "PLATFORM_DB_MAX_OVERFLOW", "PLATFORM_DB_CONNECTION_BUDGET",
            "PLATFORM_WEB_WORKERS", "PLATFORM_WEB_SERVER_AUTH_TRANSPORT",
            "PLATFORM_WORKER_CONCURRENCY", "PLATFORM_WORKER_DB_POOL_SIZE",
            "PLATFORM_COOKIE_SECURE",
        ]
        profile_values = dict(platform_configure_shared_env.PUBLIC_BASELINE)
        profile_values.update(platform_configure_shared_env.RUNTIME_PROFILES[
            "authenticated-read-admission-24x8"
        ])
        profile_values.pop("PLATFORM_WORKER_DB_POOL_SIZE")
        fixture_secrets = {
            "PLATFORM_DATABASE_URL": "fixture-database-url",
            "PLATFORM_SECRET_KEY": "fixture-secret-key",
            "PLATFORM_R2_ACCESS_KEY_ID": "fixture-access-key",
            "PLATFORM_R2_SECRET_ACCESS_KEY": "fixture-storage-secret",
        }
        with tempfile.TemporaryDirectory(prefix="runtime-profile-identity-") as temporary:
            root = Path(temporary)
            canonical = root / ".env.platform"
            worker_env = root / "worker.env"
            lines = [f"{key}={value}" for key, value in sorted(profile_values.items())]
            lines.extend(f"{key}={value}" for key, value in fixture_secrets.items())
            canonical.write_text("\n".join(lines) + "\n", encoding="utf-8")
            canonical.chmod(0o600)
            worker_env.write_text("PLATFORM_WORKER_CONCURRENCY=2\n", encoding="utf-8")
            worker_env.chmod(0o600)
            original_canonical = canonical.read_bytes()
            original_worker = worker_env.read_bytes()

            def helper_report(profile: str, env_path: Path = canonical) -> dict[str, object]:
                completed = subprocess.run(
                    [
                        sys.executable,
                        str(TOOLS_DIR / "platform_configure_shared_env.py"),
                        "--env-file", str(env_path), "--profile", profile,
                        *[item for key in selected for item in ("--only", key)],
                        "--json",
                    ],
                    check=True, capture_output=True, text=True,
                )
                return json.loads(completed.stdout)

            def run_identity(
                report: dict[str, object], profile: str, env_path: Path = canonical,
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-I", "-B", "-", profile,
                     json.dumps(report, sort_keys=True), str(env_path), str(worker_env)],
                    input=validator, check=False, capture_output=True, text=True,
                )

            a_report = helper_report("authenticated-read-admission-24x8")
            self.assertEqual(a_report["changed_keys"], ["PLATFORM_WORKER_DB_POOL_SIZE"])
            self.assertEqual(run_identity(a_report, "authenticated-read-admission-24x8").returncode, 0)
            self.assertEqual(canonical.read_bytes(), original_canonical)
            self.assertEqual(worker_env.read_bytes(), original_worker)

            b_values = dict(profile_values)
            b_values["PLATFORM_WEB_SERVER_AUTH_TRANSPORT"] = "node"
            canonical.write_text(
                "\n".join([f"{key}={value}" for key, value in sorted(b_values.items())]
                          + [f"{key}={value}" for key, value in fixture_secrets.items()]) + "\n",
                encoding="utf-8",
            )
            b_report = helper_report("authenticated-read-admission-24x8-native")
            self.assertEqual(b_report["changed_keys"], ["PLATFORM_WORKER_DB_POOL_SIZE"])
            self.assertEqual(run_identity(b_report, "authenticated-read-admission-24x8-native").returncode, 0)
            for invalid_value in ("3", ""):
                invalid_env = root / f"invalid-{len(invalid_value)}.env"
                invalid_env.write_text(
                    canonical.read_text(encoding="utf-8").replace(
                        "PLATFORM_WORKER_CONCURRENCY=2",
                        f"PLATFORM_WORKER_DB_POOL_SIZE={invalid_value}\nPLATFORM_WORKER_CONCURRENCY=2",
                    ),
                    encoding="utf-8",
                )
                invalid_env.chmod(0o600)
                self.assertNotEqual(
                    run_identity(
                        b_report, "authenticated-read-admission-24x8-native", invalid_env,
                    ).returncode,
                    0,
                )
            duplicate_env = root / "invalid-duplicate.env"
            duplicate_env.write_text(
                canonical.read_text(encoding="utf-8").replace(
                    "PLATFORM_WORKER_CONCURRENCY=2",
                    "PLATFORM_WORKER_DB_POOL_SIZE=2\nPLATFORM_WORKER_DB_POOL_SIZE=2\n"
                    "PLATFORM_WORKER_CONCURRENCY=2",
                ),
                encoding="utf-8",
            )
            duplicate_env.chmod(0o600)
            self.assertNotEqual(
                run_identity(
                    b_report, "authenticated-read-admission-24x8-native", duplicate_env,
                ).returncode,
                0,
            )

    def _run_profile_switch_fixture(self, scenario: str) -> tuple[subprocess.CompletedProcess[str], Path]:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        restart_match = re.search(
            r"(?ms)^restart_web_and_wait\(\) \{.*?^\}", supervisor
        )
        switch_match = re.search(
            r"(?ms)^run_profile_switch\(\) \{.*?^\}", supervisor
        )
        self.assertIsNotNone(restart_match)
        self.assertIsNotNone(switch_match)
        assert restart_match is not None and switch_match is not None

        temporary = tempfile.TemporaryDirectory(prefix="profile-switch-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        runtime = root / "platform"
        env_dir = runtime / "shared/env"
        python = runtime / "shared/venv/bin/python"
        env_dir.mkdir(parents=True)
        python.parent.mkdir(parents=True)
        web_env = env_dir / "web.env"
        api_env = env_dir / "api.env"
        worker_env = env_dir / "worker.env"
        web_env.write_text("PLATFORM_WEB_SERVER_AUTH_TRANSPORT=fetch\n", encoding="ascii")
        api_env.write_text("API_TEST=preserved\n", encoding="ascii")
        worker_env.write_text("WORKER_TEST=preserved\n", encoding="ascii")
        applied_profiles = root / "applied-profiles.txt"
        restarts = root / "restarts.txt"

        python.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "profile=''\napply=0\n"
            "while (( $# )); do\n"
            "  case \"$1\" in\n"
            "    --profile) profile=\"$2\"; shift 2 ;;\n"
            "    --apply) apply=1; shift ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            "if (( apply )); then\n"
            f"  printf '%s\\n' \"$profile\" >> {shlex.quote(str(applied_profiles))}\n"
            "  transport=fetch\n"
            "  [[ \"$profile\" == authenticated-read-admission-24x8-native ]] && transport=node\n"
            f"  awk -F= -v value=\"$transport\" '$1 == \"PLATFORM_WEB_SERVER_AUTH_TRANSPORT\" {{ print $1 \"=\" value; seen=1; next }} {{ print }} END {{ if (!seen) print \"PLATFORM_WEB_SERVER_AUTH_TRANSPORT=\" value }}' {shlex.quote(str(web_env))} > {shlex.quote(str(root / 'web.env.next'))}\n"
            f"  mv -- {shlex.quote(str(root / 'web.env.next'))} {shlex.quote(str(web_env))}\n"
            "else\n"
            "  printf '{\"ok\":true,\"mode\":\"dry-run\",\"profile\":\"%s\",\"changed_count\":0,\"changed_keys\":[]}\\n' \"$profile\"\n"
            "fi\n",
            encoding="utf-8",
        )
        python.chmod(0o700)

        releases = runtime / "releases"
        releases.mkdir(parents=True)
        current_release = releases / "current-release"
        previous_release = releases / "previous-release"
        current_release.mkdir()
        previous_release.mkdir()
        current_link = runtime / "current"
        previous_link = runtime / "previous"
        current_link.symlink_to(current_release)
        previous_link.symlink_to(previous_release)

        shell = f"""
set -euo pipefail
runtime={shlex.quote(str(runtime))}
host_tools_dir={shlex.quote(str(runtime / 'shared/host-tools' / ('b' * 40)))}
target_sha={'a' * 40}
host_tools_sha={'b' * 40}
release_slug=gha-123-1-aaaaaaaaaaaa
expected_runtime_profile=authenticated-read-admission-24x8
runtime_profile=authenticated-read-admission-24x8-native
scenario={shlex.quote(scenario)}
failure_class=preflight failure_phase=preflight failure_reason=internal failure_lock_stage=''
emit_failure_marker() {{ :; }}
set_failure_context() {{ :; }}
fail() {{ printf 'FAIL:%s\\n' "$1"; exit 1; }}
verify_active_profile_switch_identity() {{ [[ "$scenario" != identity ]]; }}
platform_release_lock_supervisor_holds() {{ return 0; }}
platform_retained_load_lock_supervisor_holds() {{ [[ "$scenario" != lock ]]; }}
check_runtime_profile_identity() {{ [[ "$scenario" != profile ]]; }}
restart_count=0
restart_web_and_wait() {{
  run_systemctl restart deadlock-web || return 1
  restart_count=$((restart_count + 1))
  for _ in $(seq 1 30); do
    if service_is_active deadlock-web && curl --fail --silent --show-error --max-time 2 http://127.0.0.1:3000/ >/dev/null; then return 0; fi
    sleep 1
  done
  if [[ "${{profile_switch_recoverable:-0}}" == 1 ]]; then return 1; fi
  fail "deadlock-web did not recover after runtime profile"
}}
run_systemctl() {{
  if [[ "$1" == show ]]; then
    case "$*" in
      *deadlock-api.service*) printf '101\\n' ;;
      *deadlock-worker.service*) printf '202\\n' ;;
      *) return 1 ;;
    esac
  elif [[ "$1" == restart ]]; then
    printf '%s\\n' "$2" >> {shlex.quote(str(restarts))}
  else return 1
  fi
}}
service_is_active() {{ return 0; }}
curl_count=0
curl() {{
  curl_count=$((curl_count + 1))
  if [[ "$scenario" == readiness && $curl_count -le 30 ]]; then return 1; fi
  return 0
}}
sleep() {{ :; }}
"""
        result = subprocess.run(
            ["/bin/bash", "-c", shell + restart_match.group(0) + "\n" + switch_match.group(0) + "\nrun_profile_switch\n"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(current_link.resolve(), current_release)
        self.assertEqual(previous_link.resolve(), previous_release)
        return result, root

    def test_profile_switch_changes_only_web_and_preserves_release_and_other_services(self) -> None:
        result, root = self._run_profile_switch_fixture("success")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug=gha-123-1-aaaaaaaaaaaa source_sha=" + "a" * 40 + "\n")
        self.assertEqual((root / "applied-profiles.txt").read_text().splitlines(), ["authenticated-read-admission-24x8-native"])
        self.assertEqual((root / "restarts.txt").read_text().splitlines(), ["deadlock-web"])
        self.assertEqual((root / "platform/shared/env/web.env").read_text(), "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=node\n")
        self.assertEqual((root / "platform/shared/env/api.env").read_text(), "API_TEST=preserved\n")
        self.assertEqual((root / "platform/shared/env/worker.env").read_text(), "WORKER_TEST=preserved\n")

    def test_profile_switch_rolls_back_after_web_readiness_failure(self) -> None:
        result, root = self._run_profile_switch_fixture("readiness")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "FAIL:runtime profile switch failed; prior profile restored\n")
        self.assertEqual(
            (root / "applied-profiles.txt").read_text().splitlines(),
            ["authenticated-read-admission-24x8-native", "authenticated-read-admission-24x8"],
        )
        self.assertEqual((root / "restarts.txt").read_text().splitlines(), ["deadlock-web", "deadlock-web"])
        self.assertEqual((root / "platform/shared/env/web.env").read_text(), "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=fetch\n")
        self.assertEqual((root / "platform/shared/env/api.env").read_text(), "API_TEST=preserved\n")
        self.assertEqual((root / "platform/shared/env/worker.env").read_text(), "WORKER_TEST=preserved\n")

    def test_profile_switch_refuses_identity_profile_or_lock_drift_before_write(self) -> None:
        for scenario in ("identity", "profile", "lock"):
            with self.subTest(scenario=scenario):
                result, root = self._run_profile_switch_fixture(scenario)
                self.assertEqual(result.returncode, 1)
                self.assertTrue(result.stdout.startswith("FAIL:"), result.stdout)
                self.assertFalse((root / "applied-profiles.txt").exists())
                self.assertFalse((root / "restarts.txt").exists())
                self.assertEqual((root / "platform/shared/env/web.env").read_text(), "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=fetch\n")

    def test_profile_switch_identity_uses_installed_release_root_host_pin(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        match = re.search(
            r"(?ms)^verify_active_profile_switch_identity\(\) \{.*?^\}",
            supervisor,
        )
        self.assertIsNotNone(match)
        assert match is not None
        function = match.group(0)

        source_sha = "a" * 40
        host_tools_sha = "b" * 40
        release_slug = f"gha-123-1-{source_sha[:12]}"
        with tempfile.TemporaryDirectory(prefix="profile-switch-release-identity-") as temporary:
            root = Path(temporary)
            runtime = root / "platform"
            releases = runtime / "releases"
            release = releases / release_slug
            release.mkdir(parents=True)
            tools = runtime / "shared/host-tools" / host_tools_sha
            tools.mkdir(parents=True)
            (release / "RELEASE.json").write_text(
                json.dumps({"source_git_commit": source_sha, "release_slug": release_slug}),
                encoding="utf-8",
            )
            contract_dir = release / "contracts"
            contract_dir.mkdir()
            pin = contract_dir / "host_tools_pin.json"
            pin.write_text(
                json.dumps({
                    "schema": 1,
                    "repository": "StrayForest/old_sparky",
                    "host_tools_sha": host_tools_sha,
                }),
                encoding="utf-8",
            )
            (release / "RELEASE.json").chmod(0o444)
            pin.chmod(0o444)
            current = runtime / "current"
            current.symlink_to(release)
            shell = f"""
set -euo pipefail
runtime={shlex.quote(str(runtime))}
current={shlex.quote(str(current))}
target_sha={shlex.quote(source_sha)}
host_tools_sha={shlex.quote(host_tools_sha)}
host_tools_dir={shlex.quote(str(tools))}
fail() {{ exit 1; }}
{function}
verify_active_profile_switch_identity
"""
            result = subprocess.run(
                ["/bin/bash", "-c", shell],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((release / "platform/contracts/host_tools_pin.json").exists())

            pin.chmod(0o644)
            pin.write_text(
                json.dumps({
                    "schema": 1,
                    "repository": "StrayForest/old_sparky",
                    "host_tools_sha": "c" * 40,
                }),
                encoding="utf-8",
            )
            pin.chmod(0o444)
            rejected = subprocess.run(
                ["/bin/bash", "-c", shell],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertNotEqual(rejected.returncode, 0)

    def test_ssr_diagnostics_restarts_api_after_applying_api_log_gate(self) -> None:
        workflow = DEPLOY_SUPERVISOR.read_text()
        self.assertIn("restart_api_and_wait()", workflow)
        self.assertIn("http://127.0.0.1:8010/api/v1/health/ready", workflow)
        diagnostics_start = workflow.index("  web-ssr-diagnostics)")
        diagnostics_end = workflow.index(
            "  web-ssr-workers-2)", diagnostics_start
        )
        diagnostics_branch = workflow[diagnostics_start:diagnostics_end]
        self.assertGreaterEqual(
            diagnostics_branch.count("restart_api_and_wait"),
            2,
        )
        self.assertIn(
            "--only PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED",
            diagnostics_branch,
        )
        self.assertIn(
            "--only PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC",
            diagnostics_branch,
        )
        self.assertIn("--only PLATFORM_LOG_LEVEL", diagnostics_branch)
        self.assertIn("--only PLATFORM_PERF_LOG_ENABLED", diagnostics_branch)
        self.assertIn(
            "grep -qx 'PLATFORM_LOG_LEVEL=INFO' \"$api_env\"",
            diagnostics_branch,
        )
        self.assertIn(
            "grep -qx 'PLATFORM_PERF_LOG_ENABLED=true' \"$api_env\"",
            diagnostics_branch,
        )
        self.assertIn(
            "grep -qx 'PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED=true' \"$api_env\"",
            diagnostics_branch,
        )
        self.assertIn(
            "grep -qx 'PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC=true' \"$web_env\"",
            diagnostics_branch,
        )

        diagnostics_args_start = diagnostics_branch.index(
            "web_ssr_profile_args=("
        )
        diagnostics_args_end = diagnostics_branch.index(")", diagnostics_args_start)
        diagnostics_keys = re.findall(
            r"--only ([A-Z0-9_]+)",
            diagnostics_branch[diagnostics_args_start:diagnostics_args_end],
        )
        candidate_args_start = workflow.index(
            "    candidate_profile_args=(",
            workflow.index(
                "  read-mix-cprofile|authenticated-read-admission-32|authenticated-read-admission-24x8|"
            ),
        )
        candidate_args_end = workflow.index(")", candidate_args_start)
        restore_keys = re.findall(
            r"--only ([A-Z0-9_]+)",
            workflow[candidate_args_start:candidate_args_end],
        )
        self.assertIn("PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC", restore_keys)

        preserved_settings = {
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_ENABLED": "true",
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_CONCURRENCY": "24",
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_MAX_WAITERS": "8",
            "PLATFORM_AUTHENTICATED_READ_ADMISSION_WAIT_TIMEOUT_MS": "250",
            "PLATFORM_API_WORKERS": "2",
            "PLATFORM_DB_POOL_SIZE": "24",
            "PLATFORM_DB_MAX_OVERFLOW": "0",
            "PLATFORM_DB_POOL_TIMEOUT_SECONDS": "10",
            "PLATFORM_HOME_CONTENT_CACHE_SECONDS": "2100",
        }
        current_lines = [f"{key}={value}" for key, value in preserved_settings.items()]
        current_lines.extend(
            (
                "PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC=false",
                "PLATFORM_SSR_PERF_LOG_ENABLED=false",
                "PLATFORM_PERF_AUTH_BOOTSTRAP_LOG_ENABLED=false",
                "PLATFORM_SSR_HEAP_METRICS_ENABLED=false",
                "PLATFORM_WEB_WORKERS=1",
                "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=fetch",
            )
        )
        original_merge = platform_configure_shared_env.merge_baseline

        def apply_profile(profile: str, selected_keys: list[str]) -> dict[str, str]:
            selected_content: dict[str, str] = {}

            def capture_merge(
                lines: list[str], *, baseline: dict[str, str] | None = None
            ) -> tuple[str, list[str]]:
                content, changed = original_merge(lines, baseline=baseline)
                selected_content["content"] = content
                return content, changed

            args = SimpleNamespace(
                profile=profile,
                only=[*selected_keys, "PLATFORM_SSR_HEAP_METRICS_ENABLED"],
                env_file=Path("/unused/test-shared-env"),
                apply=False,
                confirm="",
                as_json=False,
            )
            with (
                patch.object(platform_configure_shared_env, "parse_args", return_value=args),
                patch.object(
                    platform_configure_shared_env,
                    "read_env",
                    side_effect=lambda _path: (current_lines, {}, None),
                ),
                patch.object(
                    platform_configure_shared_env,
                    "merge_baseline",
                    side_effect=capture_merge,
                ),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(platform_configure_shared_env.main(), 0)
            return dict(
                line.split("=", 1)
                for line in selected_content["content"].splitlines()
                if "=" in line
            )

        diagnostic_values = apply_profile("web-ssr-diagnostics", diagnostics_keys)
        self.assertEqual(
            diagnostic_values["PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC"], "true"
        )
        for key, expected in preserved_settings.items():
            self.assertEqual(diagnostic_values[key], expected, key)

        current_lines = [
            f"{key}={value}" for key, value in diagnostic_values.items()
        ]
        restored_values = apply_profile(
            "authenticated-read-admission-24x8", restore_keys
        )
        self.assertEqual(
            restored_values["PLATFORM_SSR_WORKSPACE_ERROR_DIAGNOSTIC"], "false"
        )
        for key, expected in preserved_settings.items():
            self.assertEqual(restored_values[key], expected, key)

    def test_auto_deploy_preserves_static_eight_runtime_profile(self) -> None:
        payload = self._autodeploy_dispatch_payload()
        inputs = payload.get("inputs")
        self.assertIsInstance(inputs, dict)
        self.assertEqual(
            inputs.get("runtime_profile"), "authenticated-read-admission-24x8"
        )
        self.assertEqual(
            platform_configure_shared_env.RUNTIME_PROFILES[
                "ready-vote-static-8"
            ].get("PLATFORM_SSR_HEAP_METRICS_ENABLED", "false"),
            "false",
        )

    def test_production_preflight_requires_edge_parity_before_preflight_exit(self) -> None:
        workflow = DEPLOY_SUPERVISOR.read_text()
        preflight_start = workflow.index('"$host_tools_dir/platform_release_preflight.sh"')
        preflight_exit = workflow.index(
            'if [[ "$deploy_mode" == "preflight" ]]',
            preflight_start,
        )
        initial_preflight = workflow[preflight_start:preflight_exit]
        self.assertIn("--require-edge-parity", initial_preflight)

    def test_production_deploy_consumes_ci_artifact_without_host_build(self) -> None:
        deploy_workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text()
        action_dir = REPO_ROOT / ".github/actions/platform-release-build"
        action = (action_dir / "action.yml").read_text()
        build_script = (action_dir / "build.sh").read_text()
        handoff_script = (action_dir / "validate-handoff.sh").read_text()

        self.assertLess(
            deploy_workflow.index("validate-classifier:"),
            deploy_workflow.index("build-deploy-release:"),
        )
        deploy_build = workflow_job(deploy_workflow, "build-deploy-release")
        baseline_build = workflow_job(deploy_workflow, "build-release")
        self.assertIn("- validate-dispatch", deploy_build)
        self.assertIn("- validate-classifier", deploy_build)
        self.assertIn("needs.validate-classifier.result == 'success'", deploy_build)
        self.assertIn("inputs.mode == 'deploy'", deploy_build)
        for host_or_baseline in (
            "host-capability-preflight",
            "validate-active-baseline",
            "validate-baseline-runtime-proof",
            "validate-recovery-baseline",
        ):
            self.assertNotIn(host_or_baseline, deploy_build)
        for baseline_gate in (
            "validate-active-baseline",
            "validate-baseline-runtime-proof",
            "validate-recovery-baseline",
        ):
            self.assertIn(baseline_gate, baseline_build)
        self.assertIn("needs.validate-active-baseline.outputs.cumulative_no_op == 'false'", baseline_build)
        self.assertIn("inputs.no_backup_noop_only != true", baseline_build)
        for producer in (deploy_build, baseline_build):
            self.assertIn("ref: ${{ github.workflow_sha }}", producer)
            self.assertIn("uses: ./trusted-release-builder/.github/actions/platform-release-build", producer)
            self.assertIn("Keep the trusted local-action checkout through runner post hooks", producer)
            self.assertNotIn('rm -rf -- "$trusted_builder"', producer)
            self.assertNotIn("id-token: write", producer)
            self.assertNotIn("attestations: write", producer)
            self.assertNotIn("environment: production", producer)
            self.assertNotRegex(producer, r"PROD_SSH_(?:HOST|USER|KEY)|secrets\.")

        def action_definition_survives_post_hook(job: str) -> bool:
            with tempfile.TemporaryDirectory(prefix="trusted-action-post-hook-") as tmp:
                action_file = (
                    Path(tmp)
                    / "trusted-release-builder/.github/actions/platform-release-build/action.yml"
                )
                action_file.parent.mkdir(parents=True)
                action_file.write_text("name: fixture composite action\n")
                if 'rm -rf -- "$trusted_builder"' in job:
                    action_file.unlink()
                try:
                    return action_file.read_text() == "name: fixture composite action\n"
                except FileNotFoundError:
                    return False

        for producer in (deploy_build, baseline_build):
            self.assertTrue(action_definition_survives_post_hook(producer))
        early_cleanup_mutation = (
            deploy_build
            + '\n      - name: Remove trusted release workflow source\n'
            + '        run: rm -rf -- "$trusted_builder"\n'
        )
        self.assertFalse(action_definition_survives_post_hook(early_cleanup_mutation))

        production_job = workflow_job(deploy_workflow, "production")
        self.assertIn("- build-release", production_job)
        self.assertIn("- build-deploy-release", production_job)
        self.assertIn("- host-capability-preflight", production_job)
        self.assertIn("needs.host-capability-preflight.result == 'success'", production_job)
        self.assertIn("needs.build-deploy-release.result == 'success'", production_job)
        self.assertIn("needs.build-release.result == 'success'", production_job)
        self.assertIn(
            "PUBLISHED_ARTIFACT_ID: ${{ inputs.mode == 'deploy' && needs.build-deploy-release.outputs.artifact_id || needs.build-release.outputs.artifact_id }}",
            production_job,
        )
        self.assertIn(
            "PUBLISHED_ARTIFACT_DIGEST: ${{ inputs.mode == 'deploy' && needs.build-deploy-release.outputs.artifact_digest || needs.build-release.outputs.artifact_digest }}",
            production_job,
        )
        noop_receipt_job = workflow_job(deploy_workflow, "publish-noop-source-receipt")
        self.assertIn("- host-capability-preflight", noop_receipt_job)
        self.assertIn("needs.host-capability-preflight.result == 'success'", noop_receipt_job)
        self.assertIn("needs.host-capability-preflight.outputs.baseline_identity", noop_receipt_job)

        action_markers = (
            "using: composite",
            "actions/download-artifact@",
            "actions/checkout@",
            "ref: ${{ inputs.target-sha }}",
            "path: target-source",
            "actions/setup-python@",
            'python-version: "3.12"',
            "actions/upload-artifact@",
            "if-no-files-found: error",
            "platform-release-artifact-${{ github.run_id }}-${{ github.run_attempt }}",
            "if: ${{ always() }}",
            "Remove candidate build tree",
        )
        for marker in action_markers:
            self.assertIn(marker, action)
        self.assertNotIn("actions/attest-build-provenance@", action)
        self.assertIn('git -C "$GITHUB_WORKSPACE/target-source" rev-parse HEAD', action)
        self.assertIn('sudo cp -a "$GITHUB_WORKSPACE/target-source/."', build_script)
        self.assertIn('"$ci_build_root/platform/tools/platform_build_release.sh"', build_script)
        self.assertIn("HANDOFF_MODE: preflight", action)
        self.assertNotIn("DEPLOY_MODE", action)
        self.assertIn('mode != "preflight" or payload.get("mode") != mode', handoff_script)
        self.assertIn('payload.get("schema") not in (1, "1")', handoff_script)
        self.assertIn("if set(payload) != expected:", handoff_script)
        self.assertIn('payload.get("target_sha") != target_sha', handoff_script)
        self.assertIn('payload.get("classifier_run_attempt") != attempt', handoff_script)
        self.assertIn('payload.get("runtime_profile") != runtime_profile', handoff_script)
        self.assertIn('payload.get("web_compression") != web_compression', handoff_script)
        self.assertIn('payload.get("artifact_remote_dir")', handoff_script)
        self.assertIn('release_slug.endswith(f"-{target_sha[:12]}")', handoff_script)
        self.assertIn("platform-release-artifact-${{ github.run_id }}-${{ github.run_attempt }}", action)
        self.assertIn("value: ${{ steps.publish.outputs.artifact-id }}", action)
        self.assertIn("value: ${{ steps.publish.outputs.artifact-digest }}", action)

        target_sha = "a" * 40
        classifier_run_id = "37120000000"
        runtime_profile = "authenticated-read-admission-24x8"
        bootstrap = {
            "schema": "1",
            "mode": "preflight",
            "runtime_profile": runtime_profile,
            "release_slug": f"gha-{classifier_run_id}-1-{target_sha[:12]}",
            "target_sha": target_sha,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-37120000000-1",
            "classifier_run_id": classifier_run_id,
            "classifier_run_attempt": "1",
            "web_compression": "enabled",
        }
        with tempfile.TemporaryDirectory(prefix="release-builder-preflight-handoff-") as temporary:
            temp_root = Path(temporary)
            input_dir = temp_root / "deploy-input"
            input_dir.mkdir()
            input_path = input_dir / "platform-production-deploy-input.json"
            env = {
                "PATH": "/usr/bin:/bin",
                "RUNNER_TEMP": str(temp_root),
                "TARGET_SHA": target_sha,
                "HANDOFF_MODE": "preflight",
                "RUNTIME_PROFILE": runtime_profile,
                "WEB_COMPRESSION": "enabled",
                "CLASSIFIER_RUN_ID": classifier_run_id,
                "CLASSIFIER_RUN_ATTEMPT": "1",
            }

            def validate_builder_input(
                payload: dict[str, object], **overrides: str
            ) -> subprocess.CompletedProcess[str]:
                input_path.write_text(json.dumps(payload), encoding="utf-8")
                input_path.chmod(0o600)
                return subprocess.run(
                    ["bash", str(action_dir / "validate-handoff.sh")],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    env={**env, **overrides},
                )

            accepted_bootstrap = validate_builder_input(bootstrap)
            self.assertEqual(accepted_bootstrap.returncode, 0, accepted_bootstrap.stderr)
            rejected_deploy_mode = validate_builder_input({**bootstrap, "mode": "deploy"})
            self.assertNotEqual(rejected_deploy_mode.returncode, 0)
            self.assertIn("builder handoff mode is not preflight", rejected_deploy_mode.stderr)
            rejected_extra_field = validate_builder_input({**bootstrap, "candidate_gate": {}})
            self.assertNotEqual(rejected_extra_field.returncode, 0)
            self.assertIn("deployment handoff schema is not closed", rejected_extra_field.stderr)
            rejected_target = validate_builder_input({**bootstrap, "target_sha": "b" * 40})
            self.assertNotEqual(rejected_target.returncode, 0)
            self.assertIn("deployment handoff exact target SHA mismatch", rejected_target.stderr)
            rejected_builder_mode = validate_builder_input(bootstrap, HANDOFF_MODE="deploy")
            self.assertNotEqual(rejected_builder_mode.returncode, 0)
            self.assertIn("builder handoff mode is not preflight", rejected_builder_mode.stderr)

        stage_timing = production_job.index("      - name: Stage exact-source release timing helper")
        cleanup_classifier = production_job.index("      - name: Remove trusted classifier validator")
        self.assertLess(stage_timing, cleanup_classifier)
        staging_step = production_job[stage_timing:cleanup_classifier]
        self.assertNotIn("if: ${{ inputs.mode == 'deploy' }}", staging_step)
        self.assertIn('git -C "$trusted_root" show "$TRUSTED_SOURCE_SHA:$helper_rel"', staging_step)
        self.assertIn('git -C "$trusted_root" rev-parse HEAD', staging_step)
        self.assertIn("mkdir -m 0700", staging_step)
        self.assertIn("install -m 0600", staging_step)
        probe_step = production_job.split(
            "      - name: Run production preflight or deployment", 1
        )[1].split("      - name: Assemble source-bound release timing evidence", 1)[0]
        timing_step = production_job.split(
            "      - name: Assemble source-bound release timing evidence", 1
        )[1].split("      - name: Upload private release timing evidence", 1)[0]
        upload_step = production_job.split(
            "      - name: Upload private release timing evidence", 1
        )[1].split("      - name: Remove private release timing files", 1)[0]
        self.assertNotIn('if [[ "$WORKFLOW_MODE" == "deploy" ]]', probe_step)
        self.assertIn("if: ${{ always() }}", timing_step)
        self.assertIn("if: ${{ always() }}", upload_step)
        self.assertNotIn("inputs.mode == 'deploy'", timing_step)
        self.assertNotIn("inputs.mode == 'deploy'", upload_step)
        production_job_header = deploy_workflow.split("  production:\n", 1)[1].split(
            "\n  postdeploy-handoff:", 1
        )[0]
        self.assertIn("needs.host-capability-preflight.result == 'success'", production_job_header)
        self.assertIn("inputs.mode == 'deploy'", production_job_header)
        self.assertIn("inputs.mode == 'recovery-deploy'", production_job_header)
        self.assertIn("inputs.mode == 'baseline-reconcile'", production_job_header)
        self.assertNotIn("inputs.mode == 'preflight'", production_job_header)
        self.assertIn("needs.validate-recovery-baseline.result == 'success'", production_job_header)
        self.assertIn(
            "needs.validate-recovery-baseline.outputs.cumulative_no_op == 'true'",
            production_job_header,
        )
        self.assertIn(
            "needs.validate-recovery-baseline.outputs.runtime_required == 'true'",
            production_job_header,
        )
        self.assertIn("needs.validate-active-baseline.result == 'success'", production_job_header)
        self.assertIn(
            "needs.validate-active-baseline.outputs.cumulative_no_op == 'false'",
            production_job_header,
        )
        self.assertIn("runtime_required == 'false'", production_job_header)
        self.assertIn("needs.validate-baseline-runtime-proof.result == 'success'", production_job_header)
        for step in (probe_step, timing_step):
            self.assertIn("AVAILABILITY_HELPER_PATH", step)
            self.assertIn("AVAILABILITY_HELPER_SHA256", step)
            self.assertIn('sha256sum "$trusted_probe"', step)
            self.assertNotIn("$GITHUB_WORKSPACE/platform/tools/platform_release_availability_probe.py", step)
        self.assertIn('"external_availability": {"status": "unavailable"', timing_step)
        timing_cleanup = production_job.split(
            "      - name: Remove private release timing files", 1
        )[1].split("      - name: Remove production SSH material", 1)[0]
        self.assertIn("if: ${{ always() }}", timing_cleanup)
        self.assertIn('"$RUNNER_TEMP/platform-release-observability-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"', timing_cleanup)
        self.assertIn("platform_production_classifier_artifact.py", deploy_workflow)
        self.assertIn("PUBLISHED_ARTIFACT_DIGEST", deploy_workflow)
        self.assertIn("RELEASE.provenance.json", deploy_workflow)
        self.assertIn("artifact_sha256", deploy_workflow)
        for runtime_contract in (
            'source_python_real="$(readlink -f -- "$source_python")"',
            '"$runtime_tool_cache"/Python/3.12.*/*/bin/python3.12',
            'root_python_prefix="$ci_build_root/python-runtime"',
            'sudo chown -R root:root "$root_python_prefix"',
            'sudo chmod 0700 "$root_python_prefix"',
            'sudo find "$root_python_prefix" ! -type l -perm /022 -exec chmod go-w',
            'runtime_symlink_targets="$(sudo find "$root_python_prefix" -type l -print0',
            '"$root_python_prefix"/*)',
            'libpython3.12.so.1.0 => $root_python_prefix/lib/libpython3.12.so.1.0',
            'root_python_contract=',
            'import platform,sys; print',
            'root_python_layout=',
            'import sys,sysconfig;',
            "import ctypes,sqlite3,ssl",
            'LD_LIBRARY_PATH="$root_python_prefix/lib"',
            '"$root_runtime_python" -m venv "$ci_build_root/platform/.venv_platform"',
            'PLATFORM_RELEASE_PYTHON="$root_runtime_python"',
        ):
            self.assertIn(runtime_contract, build_script)
        self.assertIn('if grep -Fq "not found" <<<"$root_python_ldd"; then', build_script)
        self.assertIn("Release builder Python runtime has an unresolved shared-library dependency.", build_script)
        self.assertNotIn('! grep -Fq "not found"', build_script)
        self.assertIn('LD_LIBRARY_PATH="$root_python_prefix/lib"', build_script)
        self.assertIn('PLATFORM_RELEASE_PYTHON="$root_runtime_python"', build_script)
        builder_script = BUILD_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"$venv_base_python" != "$expected_python"', builder_script)
        self.assertNotIn("sudo -E", build_script)
        for ssh_secret_name in ("PROD_SSH_HOST", "PROD_SSH_USER", "PROD_SSH_KEY"):
            self.assertNotIn(ssh_secret_name, build_script)

    def test_failed_deploy_recovery_binding_uses_stable_workflow_identity(self) -> None:
        import yaml

        recovery_path = REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        recovery_source = recovery_path.read_text(encoding="utf-8")
        workflow = yaml.safe_load(recovery_source)
        job = workflow["jobs"]["recover"]
        step = next(
            item for item in job["steps"]
            if item.get("name") == "Validate exact security and recovery provenance before SSH"
        )
        match = re.search(
            r'''/usr/bin/python3 -I -B - "\$metadata" "\$GITHUB_OUTPUT" <<'PY'\n(?P<script>.*?)\n[ \t]*PY(?:\n|$)''',
            step["run"],
            re.DOTALL,
        )
        self.assertIsNotNone(match, "provenance step must keep its bounded Python validator")
        validator = textwrap.dedent(match.group("script"))
        tree = ast.parse(validator)
        failed_branch = next(
            node for node in tree.body
            if isinstance(node, ast.If)
            and "recovery_action" in ast.get_source_segment(validator, node.test)
            and "quarantine_populated_quiesce" in ast.get_source_segment(validator, node.test)
        )
        initial_binding = next(
            node for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "failed_deploy_values"
                    for target in node.targets)
        )
        action_binding = next(
            node for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "recovery_action"
                    for target in node.targets)
        )
        executable = compile(
            ast.Module(body=[initial_binding, action_binding, failed_branch], type_ignores=[]),
            "<recovery failed-deploy binding>",
            "exec",
        )
        workflow_metadata = {
            "id": 410,
            "name": "Platform production deploy",
            "path": ".github/workflows/platform-production-deploy.yml",
            "state": "active",
        }
        failed_run = {
            "id": 5001,
            "run_attempt": 2,
            "workflow_id": 410,
            "name": (
                "Platform production deploy mode=baseline-reconcile target="
                + "a" * 40 + " source=5000.1 auto=4999.1"
            ),
            "path": ".github/workflows/platform-production-deploy.yml",
            "head_branch": "dev",
            "head_sha": "a" * 40,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "failure",
            "repository": {"full_name": "StrayForest/old_sparky"},
        }
        jobs_payload = {
            "total_count": 1,
            "jobs": [{
                "id": 6001,
                "name": "Deploy production",
                "run_id": 5001,
                "run_attempt": 2,
                "head_sha": "a" * 40,
                "status": "completed",
                "conclusion": "failure",
            }],
        }

        def run_guard(*, workflow_row=None, run_row=None, jobs_row=None):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "failed-deploy-workflow.json").write_text(
                    json.dumps(workflow_row or workflow_metadata), encoding="utf-8"
                )
                (root / "failed-deploy-run.json").write_text(
                    json.dumps(run_row or failed_run), encoding="utf-8"
                )
                (root / "failed-deploy-jobs.json").write_text(
                    json.dumps(jobs_row or jobs_payload), encoding="utf-8"
                )
                namespace = {
                    "json": json,
                    "os": os,
                    "re": re,
                    "root": root,
                    "repo": "StrayForest/old_sparky",
                }
                with patch.dict(os.environ, {
                    "RECOVERY_ACTION": "quarantine_populated_quiesce",
                    "FAILED_DEPLOY_RUN_ID": "5001",
                    "FAILED_DEPLOY_RUN_ATTEMPT": "2",
                }, clear=False):
                    exec(executable, namespace)
                return namespace["failed_deploy_values"]

        self.assertEqual(run_guard(), (5001, 2, "a" * 40))
        mutations = (
            ("workflow metadata id", "workflow", {"id": 411}),
            ("workflow metadata path", "workflow", {"path": ".github/workflows/other.yml"}),
            ("run workflow id", "run", {"workflow_id": 411}),
            ("run workflow path", "run", {"path": ".github/workflows/other.yml"}),
            ("repository", "run", {"repository": {"full_name": "attacker/fork"}}),
            ("branch", "run", {"head_branch": "topic"}),
            ("run source versus job source", "run", {"head_sha": "b" * 40}),
            ("attempt", "run", {"run_attempt": 3}),
            ("job identity", "jobs", {"jobs": [{**jobs_payload["jobs"][0], "name": "Other job"}]}),
        )
        for label, target, changes in mutations:
            with self.subTest(label=label):
                workflow_row = dict(workflow_metadata)
                run_row = dict(failed_run)
                jobs_row = {"total_count": 1, "jobs": [dict(jobs_payload["jobs"][0])]}
                if target == "workflow":
                    workflow_row.update(changes)
                elif target == "run":
                    run_row.update(changes)
                else:
                    jobs_row.update(changes)
                with self.assertRaises(SystemExit):
                    run_guard(
                        workflow_row=workflow_row,
                        run_row=run_row,
                        jobs_row=jobs_row,
                    )

        self.assertIn(
            '"$api/actions/workflows/platform-production-deploy.yml"',
            step["run"],
        )
        self.assertIn(
            'failed.get("workflow_id") != deploy_workflow_id',
            validator,
        )
        self.assertNotIn('failed.get("name") != "Platform production deploy"', validator)

    def test_supervisor_provenance_consumer_matches_canonical_ci_schema(self) -> None:
        """Execute the supervisor consumer against the CI-produced provenance.

        The supervisor is a root-side host helper, so this test extracts and
        executes its actual isolated Python consumer rather than reproducing
        the contract in a second test-only implementation.  The provenance
        producer is likewise extracted from the canonical CI builder step.
        """

        build_step = (
            REPO_ROOT / ".github/actions/platform-release-build/build.sh"
        ).read_text(encoding="utf-8")
        producer_match = re.search(
            r"""/usr/bin/python3 - "\$release_output/\$\(basename "\$release_archive"\)" "\$TARGET_SHA" <<'PY'\n"""
            r"(?P<script>.*?)\nPY(?:\n|$)",
            build_step,
            re.DOTALL,
        )
        self.assertIsNotNone(producer_match)
        producer = textwrap.dedent(producer_match.group("script"))

        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        consumer_match = re.search(
            r"""if ! /usr/bin/python3 -I -B - "\$artifact_path" "\$artifact_slug" "\$target_sha" "\$provenance_path" <<'PY'\n"""
            r"(?P<script>.*?)\nPY(?:\n|$)",
            supervisor,
            re.DOTALL,
        )
        if consumer_match is None:
            consumer_match = re.search(
                r"<<'PY'\n(?P<script>.*?)\nPY(?:\n|$)",
                supervisor,
                re.DOTALL,
            )
        self.assertIsNotNone(consumer_match)
        consumer = textwrap.dedent(consumer_match.group("script"))

        target_sha = "a" * 40
        release_slug = "gha-10917370996-1-aaaaaaaaaaaa"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifact = root / f"{release_slug}.tar.gz"
            release_payload = json.dumps(
                {
                    "release_slug": release_slug,
                    "source_git_commit": target_sha,
                },
                sort_keys=True,
            ).encode("utf-8")
            with tarfile.open(artifact, mode="w:gz") as archive:
                member = tarfile.TarInfo(f"{release_slug}/RELEASE.json")
                member.size = len(release_payload)
                archive.addfile(member, io.BytesIO(release_payload))

            provenance = root / "RELEASE.provenance.json"
            produced = subprocess.run(
                ["/usr/bin/python3", "-I", "-", str(artifact), target_sha],
                input=producer,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(produced.returncode, 0, produced.stderr)
            # The canonical builder writes next to the archive.  Keep the
            # expected path explicit so this test cannot accidentally consume
            # a hand-written fixture.
            self.assertTrue(provenance.is_file())
            canonical = json.loads(provenance.read_text(encoding="utf-8"))
            self.assertEqual(
                set(canonical),
                {"schema", "artifact_file", "artifact_sha256", "source_git_commit"},
            )

            def consume(
                *,
                slug: str = release_slug,
                source_sha: str = target_sha,
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [
                        "/usr/bin/python3",
                        "-I",
                        "-B",
                        "-",
                        str(artifact),
                        slug,
                        source_sha,
                        str(provenance),
                    ],
                    input=consumer,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )

            accepted = consume()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)

            for mutation in (
                "old-artifact-digest",
                "missing-artifact-sha256",
                "artifact-sha256-type",
                "artifact-sha256-non-hex",
                "wrong-artifact-sha256",
                "artifact-file-mismatch",
                "artifact-file-type",
                "source-type",
                "source-non-hex",
                "source-mismatch",
                "additional-field",
                "schema-type",
                "slug-invalid",
                "slug-mismatch",
                "target-sha-invalid",
            ):
                candidate = dict(canonical)
                if mutation == "old-artifact-digest":
                    candidate["artifact_digest"] = candidate.pop("artifact_sha256")
                elif mutation == "missing-artifact-sha256":
                    candidate.pop("artifact_sha256")
                elif mutation == "artifact-sha256-type":
                    candidate["artifact_sha256"] = 123
                elif mutation == "artifact-sha256-non-hex":
                    candidate["artifact_sha256"] = "g" * 64
                elif mutation == "wrong-artifact-sha256":
                    candidate["artifact_sha256"] = "0" * 64
                elif mutation == "artifact-file-mismatch":
                    candidate["artifact_file"] = "other.tar.gz"
                elif mutation == "artifact-file-type":
                    candidate["artifact_file"] = 123
                elif mutation == "source-type":
                    candidate["source_git_commit"] = 123
                elif mutation == "source-non-hex":
                    candidate["source_git_commit"] = "g" * 40
                elif mutation == "source-mismatch":
                    candidate["source_git_commit"] = "b" * 40
                else:
                    if mutation == "additional-field":
                        candidate["unexpected"] = "rejected"
                    elif mutation == "schema-type":
                        candidate["schema"] = "1"
                provenance.write_text(
                    json.dumps(candidate, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                with self.subTest(mutation=mutation):
                    if mutation == "slug-invalid":
                        rejected = consume(slug="bad/slug")
                    elif mutation == "slug-mismatch":
                        rejected = consume(
                            slug="gha-10917370996-1-bbbbbbbbbbbb"
                        )
                    elif mutation == "target-sha-invalid":
                        rejected = consume(source_sha="a" * 39)
                    else:
                        rejected = consume()
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertNotIn("Traceback", rejected.stderr)

    def test_supervisor_failure_marker_is_stable_and_sanitized(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        marker_start = supervisor.index("failure_class=")
        marker_end = supervisor.index("\ncleanup() {", marker_start)
        marker_functions = supervisor[marker_start:marker_end]
        fixture = f"""set -u
target_sha={'a' * 40}
release_slug=gha-10917370996-1-aaaaaaaaaaaa
{marker_functions}
set +e
set_failure_context artifact provenance provenance_invalid
fail 'private stderr must not cross the public channel'
"""
        completed = subprocess.run(
            ["/bin/bash"],
            input=fixture,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertEqual(
            completed.stdout,
            "RELEASE_DEPLOY schema=1 status=failed class=artifact "
            "phase=provenance reason=provenance_invalid "
            f"release_slug=gha-10917370996-1-aaaaaaaaaaaa source_sha={'a' * 40}\n",
        )
        self.assertEqual(completed.stderr, "ERROR: deployment failed\n")
        self.assertNotIn("private stderr", completed.stdout + completed.stderr)

        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("phase=(artifact|provenance|preflight|candidate|readiness)", workflow)
        self.assertIn("reason=(internal|host_tools_invalid|lock|environment", workflow)
        self.assertIn(
            "lock_stage=(helper_metadata|release_supervise|release_open|retained_supervise|retained_open)",
            workflow,
        )

    def _assert_supervisor_opened_gate_proof_accepts_bound_unit_config_contract(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        proof_start = supervisor.index('OPENED_GATE_PROOF="$opened_gate_proof"')
        python_start = supervisor.index(
            "/usr/bin/python3.12 -I -B - <<'PY' || {", proof_start
        )
        body_start = supervisor.index("\n", python_start) + 1
        body_end = supervisor.index(
            "\nPY\n  set_failure_context deployment readiness activation_failed",
            body_start,
        )
        validator = supervisor[body_start:body_end]

        sha = "a" * 40
        slug = f"gha-123456789-1-{sha[:12]}"
        proof = {
            "state": "opened",
            "source_sha": sha,
            "release_slug": slug,
            "artifact_sha256": "b" * 64,
            "candidate_receipt_sha256": "c" * 64,
            "baseline_ci_receipt_sha256": "d" * 64,
            "baseline_compatibility_receipt_sha256": "e" * 64,
            "operation_id": "f" * 32,
            "closed_receipt_sha256": "1" * 64,
            "candidate_unit_config_sha256": "2" * 64,
            "candidate_unit_config_policy": None,
        }
        expected_environment = {
            "EXPECTED_TARGET_SHA": sha,
            "EXPECTED_RELEASE_SLUG": slug,
            "EXPECTED_ARCHIVE_SHA256": proof["artifact_sha256"],
            "EXPECTED_CANDIDATE_RECEIPT_SHA256": proof["candidate_receipt_sha256"],
            "EXPECTED_BASELINE_CI_RECEIPT_SHA256": proof["baseline_ci_receipt_sha256"],
            "EXPECTED_BASELINE_COMPATIBILITY_RECEIPT_SHA256": proof[
                "baseline_compatibility_receipt_sha256"
            ],
        }

        def verify(value: dict[str, object]) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c", validator],
                env={
                    **os.environ,
                    **expected_environment,
                    "OPENED_GATE_PROOF": json.dumps(value, separators=(",", ":")),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )

        for policy in (None, "stable-config-v1", "stable-config-v2"):
            with self.subTest(policy=policy):
                result = verify({**proof, "candidate_unit_config_policy": policy})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "")

        rejected = (
            {**proof, "candidate_unit_config_sha256": "2" * 63},
            {**proof, "candidate_unit_config_sha256": "G" * 64},
            {**proof, "candidate_unit_config_sha256": 2},
            {**proof, "candidate_unit_config_policy": "stable-config-v3"},
            {**proof, "candidate_unit_config_policy": True},
            {key: value for key, value in proof.items() if key != "candidate_unit_config_policy"},
            {**proof, "unexpected": "rejected"},
            {**proof, "source_sha": "b" * 40},
        )
        for value in rejected:
            with self.subTest(rejected=value):
                result = verify(value)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(result.stderr, "")

    def _assert_candidate_gated_success_forwards_validated_timing_marker(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        success_start = supervisor.index('OPENED_GATE_PROOF="$opened_gate_proof"')
        success_end = supervisor.index(
            "\nset_failure_context deployment readiness runtime_profile_failed",
            success_start,
        )
        success_branch = supervisor[success_start:success_end].replace(
            "/usr/bin/python3.12 -I -B - <<'PY'",
            f"{shlex.quote(sys.executable)} -I -B - <<'PY'",
            1,
        )

        sha = "a" * 40
        slug = f"gha-123456789-1-{sha[:12]}"
        proof = {
            "state": "opened",
            "source_sha": sha,
            "release_slug": slug,
            "artifact_sha256": "b" * 64,
            "candidate_receipt_sha256": "c" * 64,
            "baseline_ci_receipt_sha256": "d" * 64,
            "baseline_compatibility_receipt_sha256": "e" * 64,
            "operation_id": "f" * 32,
            "closed_receipt_sha256": "1" * 64,
            "candidate_unit_config_sha256": "2" * 64,
            "candidate_unit_config_policy": "stable-config-v2",
        }
        timing_payload = {
            "schema": 1,
            "run_id": "123456789",
            "run_attempt": "1",
            "source_sha": sha,
            "release_slug": slug,
            "operation_id": "f" * 32,
            "outcome": "passed",
            "phase_status": "complete",
            "phases": {
                "commit": {
                    "start_at": "2026-12-16T00:00:00+00:00",
                    "end_at": "2026-12-16T00:00:01+00:00",
                    "elapsed_ms": 1000,
                }
            },
        }
        timing_marker = (
            "RELEASE_PHASE_TIMING schema=1 payload_b64="
            + base64.b64encode(
                json.dumps(timing_payload, sort_keys=True, separators=(",", ":")).encode("ascii")
            ).decode("ascii")
        )
        expected_environment = {
            "EXPECTED_TARGET_SHA": sha,
            "EXPECTED_RELEASE_SLUG": slug,
            "EXPECTED_ARCHIVE_SHA256": proof["artifact_sha256"],
            "EXPECTED_CANDIDATE_RECEIPT_SHA256": proof["candidate_receipt_sha256"],
            "EXPECTED_BASELINE_CI_RECEIPT_SHA256": proof["baseline_ci_receipt_sha256"],
            "EXPECTED_BASELINE_COMPATIBILITY_RECEIPT_SHA256": proof[
                "baseline_compatibility_receipt_sha256"
            ],
        }

        with tempfile.TemporaryDirectory(prefix="candidate-success-timing-") as temporary:
            timing_directory = Path(temporary) / "timing"
            timing_directory.mkdir(mode=0o700)
            timing_file = timing_directory / "timing.marker"
            timing_file.write_text("private test fixture\n", encoding="ascii")
            fixture = f"""set -euo pipefail
target_sha={shlex.quote(sha)}
release_slug={shlex.quote(slug)}
opened_gate_proof="$TEST_OPENED_GATE_PROOF"
candidate_archive_sha256={shlex.quote(proof["artifact_sha256"])}
candidate_gate_receipt_sha256={shlex.quote(proof["candidate_receipt_sha256"])}
baseline_gate_receipt_sha256={shlex.quote(proof["baseline_ci_receipt_sha256"])}
baseline_compatibility_receipt_sha256={shlex.quote(proof["baseline_compatibility_receipt_sha256"])}
TIMING_MARKER_PATH={shlex.quote(str(timing_file))}
emit_timing_marker() {{ printf '%s\\n' "$TEST_TIMING_MARKER"; }}
set_failure_context() {{ :; }}
fail() {{ printf '%s\\n' 'ERROR: deployment failed' >&2; exit 1; }}
{success_branch}
"""
            run_environment = {
                **os.environ,
                **expected_environment,
                "TEST_OPENED_GATE_PROOF": json.dumps(proof, separators=(",", ":")),
                "TEST_TIMING_MARKER": timing_marker,
            }
            forwarded = io.StringIO()
            with patch.dict(os.environ, run_environment), redirect_stdout(forwarded):
                status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "-c", fixture],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", slug, sha),
                )
            self.assertEqual(status, 0)
            self.assertEqual(
                forwarded.getvalue(),
                f"RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug={slug} source_sha={sha}\n"
                f"{timing_marker}\n",
            )
            self.assertFalse(timing_file.exists())
            self.assertFalse(timing_directory.exists())

    def test_supervisor_lock_marker_reports_only_closed_boundary_and_clears_stage(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        marker_start = supervisor.index('failure_class="preflight"')
        marker_end = supervisor.index("\nvalidate_systemctl_binary()", marker_start)
        marker_functions = supervisor[marker_start:marker_end]
        fixture = f"""set -u
target_sha={'a' * 40}
release_slug=gha-10917370996-1-aaaaaaaaaaaa
{marker_functions}
set +e
set_lock_failure_context release_open
fail 'private lock detail must not cross the public channel'
"""
        failed_lock = subprocess.run(
            ["/bin/bash"],
            input=fixture,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(failed_lock.returncode, 1)
        self.assertEqual(
            failed_lock.stdout,
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            "phase=preflight reason=lock lock_stage=release_open "
            f"release_slug=gha-10917370996-1-aaaaaaaaaaaa source_sha={'a' * 40}\n",
        )
        self.assertEqual(failed_lock.stderr, "ERROR: deployment failed\n")
        self.assertNotIn("private lock detail", failed_lock.stdout + failed_lock.stderr)

        cleared_fixture = fixture.replace(
            "fail 'private lock detail must not cross the public channel'",
            "set_failure_context preflight preflight environment\n"
            "fail 'private environment detail must not cross the public channel'",
        )
        failed_environment = subprocess.run(
            ["/bin/bash"],
            input=cleared_fixture,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        self.assertEqual(failed_environment.returncode, 1)
        self.assertEqual(
            failed_environment.stdout,
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            "phase=preflight reason=environment "
            f"release_slug=gha-10917370996-1-aaaaaaaaaaaa source_sha={'a' * 40}\n",
        )
        self.assertNotIn("lock_stage=", failed_environment.stdout)
        self.assertEqual(failed_environment.stderr, "ERROR: deployment failed\n")

        stages = {
            "helper_metadata": 'if [[ ! -f "$lock_helper"',
            "release_supervise": 'platform_release_lock_supervise_deploy "${ORIGINAL_ARGS[@]}" || {',
            "release_open": "platform_release_lock_open ||",
            "retained_supervise": "platform_retained_load_lock_supervise",
            "retained_open": "platform_retained_load_lock_open \\",
        }
        for stage, operation in stages.items():
            with self.subTest(lock_stage=stage):
                self.assertLess(
                    supervisor.index(f"set_lock_failure_context {stage}"),
                    supervisor.index(operation),
                )

    def test_only_production_deploy_uses_bounded_release_lock_wait(self) -> None:
        lock_source = (TOOLS_DIR / "platform_release_lock.sh").read_text(
            encoding="utf-8"
        )
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        deploy_supervisor = re.search(
            r"(?ms)^platform_release_lock_supervise_deploy\(\) \{.*?^\}",
            supervisor,
        )
        self.assertIsNotNone(deploy_supervisor)
        deploy_source = deploy_supervisor.group(0)
        self.assertIn('/usr/bin/flock -w 120 -E "$PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE"', deploy_source)
        for required_check in (
            "platform_release_lock_select_path",
            "platform_release_lock_prepare",
            "platform_release_lock_supervisor_holds",
            '"${PLATFORM_RELEASE_LOCK_FD:-}"',
            'env -u PLATFORM_RELEASE_LOCK_FD',
            "--close \"$PLATFORM_RELEASE_LOCK_PATH\"",
        ):
            self.assertIn(required_check, deploy_source)

        default_supervisor = re.search(
            r"(?ms)^platform_release_lock_supervise\(\) \{.*?^\}",
            lock_source,
        )
        retained_supervisor = re.search(
            r"(?ms)^platform_retained_load_lock_supervise\(\) \{.*?^\}",
            lock_source,
        )
        self.assertIsNotNone(default_supervisor)
        self.assertIsNotNone(retained_supervisor)
        self.assertIn("flock -n", default_supervisor.group(0))
        self.assertNotIn("flock -w", default_supervisor.group(0))
        self.assertIn("flock -n", retained_supervisor.group(0))
        self.assertNotIn("flock -w", retained_supervisor.group(0))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock_path = root / "release.lock"
            lock_path.touch(mode=0o600)
            helper_path = root / "platform_release_lock.sh"
            fixture_source = lock_source.replace(
                'PLATFORM_RELEASE_LOCK_CANONICAL_PATH="/run/lock/oldsparky-platform-release.lock"',
                f'PLATFORM_RELEASE_LOCK_CANONICAL_PATH="{lock_path}"',
                1,
            )
            helper_path.write_text(fixture_source, encoding="utf-8")
            fixture = textwrap.dedent(
                f"""\
                source {shlex.quote(str(helper_path))}
                platform_release_lock_prepare() {{ return 0; }}
                platform_release_lock_select_path() {{
                  PLATFORM_RELEASE_LOCK_PATH={shlex.quote(str(lock_path))}
                }}
                platform_release_lock_supervisor_holds() {{ return 0; }}
                {deploy_source.replace("flock -w 120 -E", "flock -w 1 -E")}
                platform_release_lock_supervise_deploy "$@"
                """
            )
            environment = os.environ.copy()
            environment.pop("PLATFORM_RELEASE_LOCK_FD", None)
            environment.pop("PLATFORM_RELEASE_LOCK_SUPERVISED", None)

            lock_fd = os.open(lock_path, os.O_RDWR)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            waiter = subprocess.Popen(
                ["/bin/bash", "-c", fixture, "/bin/sh", "-c", "printf callback"],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.15)
            self.assertIsNone(waiter.poll(), "deployment callback ran before lock release")
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            stdout, stderr = waiter.communicate(timeout=5)
            self.assertEqual(waiter.returncode, 0, stderr)
            self.assertEqual(stdout, "callback")

            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            timeout_waiter = subprocess.Popen(
                ["/bin/bash", "-c", fixture, "/bin/sh", "-c", "printf must-not-run"],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            timeout_stdout, _ = timeout_waiter.communicate(timeout=5)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            self.assertEqual(timeout_waiter.returncode, 73)
            self.assertEqual(timeout_stdout, "")

            callback_failure = subprocess.run(
                ["/bin/bash", "-c", fixture, "/bin/sh", "-c", "exit 73"],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            self.assertEqual(callback_failure.returncode, 73)

    def test_runtime_config_summary_cannot_pollute_deployment_success_marker(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        match = re.search(
            r"(?ms)^apply_shared_env_profile\(\) \{.*?^\}",
            supervisor,
        )
        self.assertIsNotNone(match, "runtime profile helper wrapper is missing")
        self.assertEqual(
            supervisor.count("apply_shared_env_profile " + chr(92)),
            16,
        )
        self.assertNotIn(
            '"$runtime/shared/venv/bin/python" -B '
            '"$host_tools_dir/platform_configure_shared_env.py" ' + chr(92),
            supervisor,
        )
        self.assertIn(
            "--only PLATFORM_SSR_HEAP_METRICS_ENABLED",
            match.group(0),
            "every managed profile must select the heap flag so baseline restores it",
        )

        current_lines = ["PLATFORM_SSR_HEAP_METRICS_ENABLED=false"]
        selected_content: dict[str, str] = {}
        original_merge = platform_configure_shared_env.merge_baseline

        def capture_selected_baseline(
            lines: list[str], *, baseline: dict[str, str] | None = None
        ) -> tuple[str, list[str]]:
            content, changed = original_merge(lines, baseline=baseline)
            selected_content["content"] = content
            return content, changed

        def apply_profile_selection(profile: str) -> str:
            args = SimpleNamespace(
                profile=profile,
                only=["PLATFORM_SSR_HEAP_METRICS_ENABLED"],
                env_file=Path("/unused/test-shared-env"),
                apply=False,
                confirm="",
                as_json=False,
            )
            with (
                patch.object(platform_configure_shared_env, "parse_args", return_value=args),
                patch.object(
                    platform_configure_shared_env,
                    "read_env",
                    side_effect=lambda _path: (current_lines, {}, None),
                ),
                patch.object(
                    platform_configure_shared_env,
                    "merge_baseline",
                    side_effect=capture_selected_baseline,
                ),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(platform_configure_shared_env.main(), 0)
            return selected_content["content"]

        static_content = apply_profile_selection("ready-vote-static-8")
        self.assertIn("PLATFORM_SSR_HEAP_METRICS_ENABLED=false\n", static_content)
        current_lines = static_content.splitlines()
        static_values = {
            key: f"{key}={value}"
            for key, value in (
                line.split("=", 1) for line in static_content.splitlines() if "=" in line
            )
        }
        static_web_env = render_service_env("web", static_values)
        static_api_env = render_service_env("api", static_values)
        self.assertIn("PLATFORM_SSR_HEAP_METRICS_ENABLED=false", static_web_env)
        self.assertNotIn("PLATFORM_SSR_HEAP_METRICS_ENABLED", static_api_env)

        admission_content = apply_profile_selection("authenticated-read-admission-24x8")
        self.assertIn("PLATFORM_SSR_HEAP_METRICS_ENABLED=false\n", admission_content)
        admission_values = {
            key: f"{key}={value}"
            for key, value in (
                line.split("=", 1)
                for line in admission_content.splitlines()
                if "=" in line
            )
        }
        admission_web_env = render_service_env("web", admission_values)
        admission_api_env = render_service_env("api", admission_values)
        self.assertIn("PLATFORM_SSR_HEAP_METRICS_ENABLED=false", admission_web_env)
        self.assertNotIn("PLATFORM_SSR_HEAP_METRICS_ENABLED", admission_api_env)
        current_lines = admission_content.splitlines()

        baseline_content = apply_profile_selection("baseline")
        self.assertIn("PLATFORM_SSR_HEAP_METRICS_ENABLED=false\n", baseline_content)
        baseline_values = {
            key: f"{key}={value}"
            for key, value in (
                line.split("=", 1) for line in baseline_content.splitlines() if "=" in line
            )
        }
        baseline_web_env = render_service_env("web", baseline_values)
        baseline_api_env = render_service_env("api", baseline_values)
        self.assertIn("PLATFORM_SSR_HEAP_METRICS_ENABLED=false", baseline_web_env)
        self.assertNotIn("PLATFORM_SSR_HEAP_METRICS_ENABLED", baseline_api_env)

        marker = (
            "RELEASE_DEPLOY schema=1 status=passed class=deployment "
            "release_slug=gha-37266469137-1-cf29087ba231 "
            "source_sha=cf29087ba2313ace344db7f2dd52aa55a0a28fad\n"
        )
        marker_timing = (
            "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
            "run_id=37266469137 run_attempt=1 "
            "source_sha=cf29087ba2313ace344db7f2dd52aa55a0a28fad "
            "release_slug=gha-37266469137-1-cf29087ba231\n"
        )
        helper_summary = (
            "Shared env baseline: mode=apply; changed=1; "
            "credentials_preserved=true.\n"
        )
        self.assertEqual(len(helper_summary.encode()) + len(marker.encode()), 223)
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            fake_python = runtime / "shared/venv/bin/python"
            fake_python.parent.mkdir(parents=True)
            fake_python.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' 'Shared env baseline: mode=apply; changed=1; "
                "credentials_preserved=true.'\n"
                "if [ \"${PLATFORM_TEST_HELPER_FAIL:-0}\" = 1 ]; then\n"
                "  printf '%s\\n' 'safe helper failure' >&2\n"
                "  exit 23\n"
                "fi\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)

            fixture = (
                "set -eu\n"
                f"runtime={str(runtime)!r}\n"
                "host_tools_dir=/fixed/host-tools\n"
                f"{match.group(0)}\n"
                "apply_shared_env_profile --apply --profile ready-vote-static-8\n"
                f"printf '%s\\n' {marker.rstrip()!r}\n"
            )
            success = subprocess.run(
                ["/bin/bash"],
                input=fixture,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(success.stdout, marker)
            self.assertEqual(success.stderr, "")

            forwarded = io.StringIO()
            with redirect_stdout(forwarded):
                dispatched = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "-c", fixture],
                    timeout_seconds=5,
                    expected_release_marker=(
                        "deploy",
                        "gha-37266469137-1-cf29087ba231",
                        "cf29087ba2313ace344db7f2dd52aa55a0a28fad",
                    ),
                )
            self.assertEqual(dispatched, 0)
            self.assertEqual(forwarded.getvalue(), marker + marker_timing)

            failed = subprocess.run(
                ["/bin/bash"],
                input=fixture,
                env={**os.environ, "PLATFORM_TEST_HELPER_FAIL": "1"},
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(failed.returncode, 23)
            self.assertEqual(failed.stdout, "")
            self.assertEqual(failed.stderr, "safe helper failure\n")

    def test_supervisor_cleanup_covers_upload_failures_and_closes_locks(self) -> None:
        self._assert_supervisor_fixture_guard_blocks_unsupported_contexts()

        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        cleanup_start = supervisor.index("cleanup() {")
        cleanup_end = supervisor.index("\ntrap cleanup EXIT", cleanup_start)
        cleanup_body = supervisor[cleanup_start:cleanup_end]
        self.assertLess(
            supervisor.index("platform_release_lock_supervise"),
            supervisor.index("trap cleanup EXIT"),
        )
        self.assertLess(
            supervisor.index("\nplatform_retained_load_lock_open"),
            supervisor.index("trap cleanup EXIT"),
        )
        self.assertIn('rm -rf -- "$artifact_dir"', cleanup_body)
        self.assertIn("artifact_cleanup_owned", cleanup_body)
        self.assertIn("artifact_identity_snapshot", cleanup_body)
        self.assertIn(".old-sparky-platform-artifact-owner", supervisor)
        self.assertIn("platform_retained_load_lock_close", cleanup_body)
        self.assertIn("platform_release_lock_close", cleanup_body)
        self.assertIn("trap - EXIT", cleanup_body)
        self.assertNotIn(
            "trap 'platform_retained_load_lock_close; platform_release_lock_close' EXIT",
            supervisor,
        )

        # Exercise the actual supervisor in a root-owned immutable-generation
        # fixture.  Invalid input must return before ownership/trap setup and
        # preserve the pre-existing matching directory byte-for-byte.
        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            fixture, release_lock, retained_lock, generation_dir = self._install_supervisor_fixture(
                fixture_root,
                deploy_lock_wait_seconds=1,
            )

            def cleanup_fixture() -> None:
                for path in (release_lock, retained_lock):
                    if path.exists() or path.is_symlink():
                        path.unlink()
                if generation_dir.exists() or generation_dir.is_symlink():
                    shutil.rmtree(generation_dir)

            self.addCleanup(cleanup_fixture)
            target_sha = "a" * 40
            run_id = str(time.time_ns())
            artifact = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            while artifact.exists() or artifact.is_symlink():
                run_id = str(int(run_id) + 1)
                artifact = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            release_slug = f"gha-{run_id}-1-{target_sha[:12]}"
            artifact.mkdir(mode=0o700)
            os.chown(artifact, 0, 0)
            os.chmod(artifact, 0o700)
            marker = artifact / ".old-sparky-platform-artifact-owner"
            marker.write_text(
                f"platform_prepare_artifact_dir schema=1 "
                f"dev={artifact.stat().st_dev} ino={artifact.stat().st_ino}\n",
                encoding="ascii",
            )
            os.chown(marker, 0, 0)
            os.chmod(marker, 0o600)
            sentinel = artifact / "preexisting-sentinel"
            sentinel.write_bytes(b"must-survive-early-failure\n")
            os.chown(sentinel, 0, 0)
            os.chmod(sentinel, 0o600)

            def cleanup_artifact() -> None:
                if artifact.is_dir() and not artifact.is_symlink():
                    shutil.rmtree(artifact)

            self.addCleanup(cleanup_artifact)

            def deploy_args(profile: str) -> list[str]:
                candidate_receipt_sha = "d" * 64
                candidate_archive_sha = "e" * 64
                baseline_receipt_sha = "f" * 64
                baseline_archive_sha = "a" * 64
                compatibility_sha = "b" * 64
                baseline_sha = "c" * 40
                baseline_slug = f"gha-987-1-{baseline_sha[:12]}"
                runtime = fixture_root / "runtime"
                host_tools_sha = generation_dir.name
                manifest_sha = "9" * 64
                capabilities_sha = "8" * 64
                return [
                    target_sha,
                    release_slug,
                    "deploy",
                    str(artifact),
                    profile,
                    host_tools_sha,
                    manifest_sha,
                    capabilities_sha,
                    "e30=",  # canonical base64 for the deliberately incomplete identity
                    str(
                        runtime
                        / "shared/candidate-acceptance"
                        / release_slug
                        / f"{candidate_receipt_sha}.json"
                    ),
                    candidate_receipt_sha,
                    candidate_archive_sha,
                    str(
                        runtime
                        / "shared/candidate-acceptance"
                        / baseline_slug
                        / f"{baseline_receipt_sha}.json"
                    ),
                    baseline_receipt_sha,
                    baseline_archive_sha,
                    baseline_sha,
                    baseline_slug,
                    str(
                        runtime
                        / "shared/baseline-compatibility"
                        / baseline_slug
                        / f"{compatibility_sha}.json"
                    ),
                    compatibility_sha,
                ]

            def run(*arguments: str) -> subprocess.CompletedProcess[str]:
                if arguments == (release_slug, "deploy"):
                    supervisor_args = deploy_args("baseline")
                else:
                    supervisor_args = [target_sha, *arguments, str(artifact), "baseline"]
                return subprocess.run(
                    [str(fixture), *supervisor_args],
                    env={
                        **os.environ,
                        "PLATFORM_TEST_RUNTIME": str(fixture_root / "runtime"),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=20,
                )

            for invalid in (
                ("bad-release-slug", "deploy"),
                (release_slug, "invalid-mode"),
            ):
                rejected = run(invalid[0], invalid[1])
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertTrue(artifact.is_dir())
                self.assertEqual(sentinel.read_bytes(), b"must-survive-early-failure\n")

            rejected_profile = subprocess.run(
                [str(fixture), *deploy_args("invalid-profile")],
                env={
                    **os.environ,
                    "PLATFORM_TEST_RUNTIME": str(fixture_root / "runtime"),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            self.assertEqual(rejected_profile.returncode, 2, rejected_profile.stderr)
            self.assertTrue(artifact.is_dir())
            self.assertEqual(sentinel.read_bytes(), b"must-survive-early-failure\n")

            release_lock.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(release_lock, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.fchown(lock_fd, 0, 0)
                os.fchmod(lock_fd, 0o600)
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                contended = run(release_slug, "deploy")
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            self.assertNotEqual(contended.returncode, 0)
            self.assertTrue(artifact.is_dir())
            self.assertEqual(sentinel.read_bytes(), b"must-survive-early-failure\n")

            retained_lock_fd = os.open(retained_lock, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                os.fchown(retained_lock_fd, 0, 0)
                os.fchmod(retained_lock_fd, 0o600)
                fcntl.flock(retained_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                retained_contended = run(release_slug, "deploy")
            finally:
                fcntl.flock(retained_lock_fd, fcntl.LOCK_UN)
                os.close(retained_lock_fd)
            self.assertNotEqual(retained_contended.returncode, 0)
            self.assertTrue(artifact.is_dir())
            self.assertEqual(sentinel.read_bytes(), b"must-survive-early-failure\n")

            cleaned = run(release_slug, "deploy")
            self.assertNotEqual(cleaned.returncode, 0)
            self.assertFalse(artifact.exists(), cleaned.stdout + cleaned.stderr)
            self.assertFalse(artifact.is_symlink())

    def _assert_supervisor_fixture_guard_blocks_unsupported_contexts(self) -> None:
        expected_environment = {
            "GITHUB_ACTIONS": "true",
            "RUNNER_OS": "Linux",
            "RUNNER_ENVIRONMENT": "github-hosted",
        }
        fixture_test_ids = (
            "tests.test_platform_release_build_contract.PlatformReleaseBuildContractTests.test_supervisor_cleanup_covers_upload_failures_and_closes_locks",
            "tests.test_platform_release_build_contract.PlatformReleaseBuildContractTests.test_host_tools_contract_failure_emits_marker_before_locks",
            "tests.test_platform_release_build_contract.PlatformReleaseBuildContractTests.test_deploy_only_artifact_preparation_errors_emit_markers_without_app_writes",
            "tests.test_platform_release_build_contract.PlatformReleaseBuildContractTests.test_retained_lock_supervisor_preserves_callback_failure_marker",
        )
        for test_id in fixture_test_ids:
            self.assertEqual(
                platform_test_catalog.TEST_ENVIRONMENT_REQUIREMENTS.get(test_id),
                expected_environment,
            )

        # The helper itself must fail closed before reaching any host-owned
        # path if it is invoked directly outside the canonical runner, or by
        # a future caller that is not registered in the catalog.
        unregistered_id = f"{self.id()}_unregistered"
        guard_cases = (
            ("unregistered-caller", unregistered_id, expected_environment, False),
            (
                "wrong-runner-environment",
                self.id(),
                {**expected_environment, "RUNNER_ENVIRONMENT": "self-hosted"},
                False,
            ),
            ("non-root", self.id(), expected_environment, True),
        )
        for case, caller_id, environment, nonroot in guard_cases:
            with self.subTest(guard_case=case):
                with (
                    patch.object(self, "id", return_value=caller_id),
                    patch.dict(os.environ, environment, clear=False),
                    patch.object(os, "geteuid", return_value=1000 if nonroot else os.geteuid()),
                    patch.object(Path, "mkdir") as mkdir,
                ):
                    with self.assertRaisesRegex(RuntimeError, "LOCAL GATE BLOCKED"):
                        self._install_supervisor_fixture(Path("/tmp/fixture-must-not-be-created"))
                    mkdir.assert_not_called()

    def test_host_tools_contract_failure_emits_marker_before_locks(self) -> None:
        """A silent closure-validator failure reaches the closed marker path."""
        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            supervisor, release_lock, retained_lock, generation_dir = (
                self._install_supervisor_fixture(fixture_root)
            )

            def cleanup_fixture() -> None:
                for path in (release_lock, retained_lock):
                    if path.exists() or path.is_symlink():
                        path.unlink()
                if generation_dir.exists() or generation_dir.is_symlink():
                    shutil.rmtree(generation_dir)

            self.addCleanup(cleanup_fixture)
            target_sha = "a" * 40
            run_id = str(os.getpid())
            artifact = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            while artifact.exists() or artifact.is_symlink():
                run_id = str(int(run_id) + 1)
                artifact = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            release_slug = f"gha-{run_id}-1-{target_sha[:12]}"
            runtime = fixture_root / "runtime"
            runtime.mkdir()
            sentinel = runtime / "unchanged"
            sentinel.write_bytes(b"no release lifecycle work\n")
            environment = {"PLATFORM_TEST_RUNTIME": str(runtime)}
            command = [
                str(supervisor),
                target_sha,
                release_slug,
                "preflight",
                str(artifact),
                "baseline",
                generation_dir.name,
                "b" * 64,
                "c" * 64,
            ]
            output = io.StringIO()
            with patch.dict(os.environ, environment, clear=True):
                with redirect_stdout(output):
                    status = platform_workflow_remote_dispatch._run_bounded_child(
                        command,
                        timeout_seconds=20,
                        expected_release_marker=(
                            "preflight",
                            release_slug,
                            target_sha,
                        ),
                    )

            self.assertEqual(status, 1)
            self.assertEqual(
                output.getvalue(),
                "RELEASE_DEPLOY schema=1 status=failed class=preflight "
                "phase=preflight reason=host_tools_invalid "
                f"release_slug={release_slug} source_sha={target_sha}\n",
            )
            self.assertFalse(release_lock.exists())
            self.assertFalse(retained_lock.exists())
            self.assertFalse(artifact.exists())
            self.assertEqual(sentinel.read_bytes(), b"no release lifecycle work\n")

            # A malformed but correctly digest-bound manifest takes the JSON
            # parser's unexpected-exception path. Its traceback must remain
            # private while the supervisor emits only its fixed failure line.
            malformed_manifest = b"{"
            capabilities = b"python_bytecode_disabled\n"
            manifest_path = generation_dir / "manifest.json"
            manifest_path.write_bytes(malformed_manifest)
            os.chown(manifest_path, 0, 0)
            os.chmod(manifest_path, 0o444)
            capabilities_path = generation_dir / "capabilities.txt"
            capabilities_path.write_bytes(capabilities)
            os.chown(capabilities_path, 0, 0)
            os.chmod(capabilities_path, 0o444)
            command[-2] = hashlib.sha256(malformed_manifest).hexdigest()
            command[-1] = hashlib.sha256(capabilities).hexdigest()
            result = subprocess.run(
                command,
                check=False,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(
                result.stdout,
                "RELEASE_DEPLOY schema=1 status=failed class=preflight "
                "phase=preflight reason=host_tools_invalid "
                f"release_slug={release_slug} source_sha={target_sha}\n",
            )
            self.assertEqual(result.stderr, "ERROR: deployment failed\n")
            self.assertFalse(release_lock.exists())
            self.assertFalse(retained_lock.exists())
            self.assertFalse(artifact.exists())
            self.assertEqual(sentinel.read_bytes(), b"no release lifecycle work\n")

    def test_bounded_child_forwards_only_valid_marker_or_closed_diagnostic(self) -> None:
        slug = "gha-123456789-1-aaaaaaaaaaaa"
        sha = "a" * 40
        expected = ("deploy", slug, sha)
        timing_unavailable = (
            "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
            f"run_id={slug.split('-')[1]} run_attempt={slug.split('-')[2]} "
            f"source_sha={sha} release_slug={slug}\n"
        )
        valid = (
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            f"phase=preflight reason=host_tools_invalid release_slug={slug} "
            f"source_sha={sha}\n"
        ).encode("ascii")
        child_code = (
            "import os,sys; "
            "os.write(1, bytes.fromhex(sys.argv[1])); "
            "os.write(2, b'PRIVATE_CHILD_STDERR_SENTINEL'); "
            "raise SystemExit(int(sys.argv[2]))"
        )

        def run_child(stdout: bytes, exit_status: int) -> tuple[int, str]:
            command = [
                sys.executable,
                "-I",
                "-B",
                "-c",
                child_code,
                stdout.hex(),
                str(exit_status),
            ]
            captured = io.StringIO()
            with redirect_stdout(captured):
                status = platform_workflow_remote_dispatch._run_bounded_child(
                    command,
                    timeout_seconds=5,
                    expected_release_marker=expected,
                )
            return status, captured.getvalue()

        status, output = run_child(valid, 1)
        self.assertEqual(status, 1)
        self.assertEqual(output, valid.decode("ascii") + timing_unavailable)
        self.assertNotIn("PRIVATE", output)

        opened_gate_failure = (
            "RELEASE_DEPLOY schema=1 status=failed class=deployment "
            "phase=readiness reason=activation_failed "
            f"release_slug={slug} source_sha={sha}\n"
        ).encode("ascii")
        status, output = run_child(opened_gate_failure, 1)
        self.assertEqual(status, 1)
        self.assertEqual(
            output,
            opened_gate_failure.decode("ascii") + timing_unavailable,
        )
        self.assertNotIn("PRIVATE", output)

        wrong_phase_failure = (
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            "phase=readiness reason=activation_failed "
            f"release_slug={slug} source_sha={sha}\n"
        ).encode("ascii")
        rejected = (
            (b"", 7, "missing_marker", 0, 7),
            (
                valid.replace(sha.encode("ascii"), ("b" * 40).encode("ascii")),
                1,
                "invalid_marker",
                len(valid),
                1,
            ),
            (wrong_phase_failure, 1, "invalid_marker", len(wrong_phase_failure), 1),
            (b"malformed PRIVATE child output\n", 3, "invalid_marker", 31, 3),
            (valid + valid, 4, "invalid_marker", len(valid) * 2, 4),
            (
                b"x" * (platform_workflow_remote_dispatch.RELEASE_TRANSPORT_MAX_BYTES + 100),
                5,
                "oversized_marker",
                platform_workflow_remote_dispatch.RELEASE_TRANSPORT_MAX_BYTES + 1,
                5,
            ),
            (
                valid.replace(sha.encode("ascii"), ("b" * 40).encode("ascii")),
                0,
                "invalid_marker",
                len(valid),
                2,
            ),
        )
        for data, child_status, reason, observed_bytes, dispatcher_status in rejected:
            with self.subTest(reason=reason, child_status=child_status):
                status, output = run_child(data, child_status)
                self.assertEqual(status, dispatcher_status)
                self.assertEqual(
                    output,
                    "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                    f"reason={reason} child_exit={child_status} "
                    f"observed_bytes={observed_bytes} "
                    f"dispatcher_exit={dispatcher_status}\n",
                )
                self.assertNotIn("PRIVATE", output)
                self.assertNotIn("malformed", output)

        self._assert_supervisor_opened_gate_proof_accepts_bound_unit_config_contract()
        self._assert_candidate_gated_success_forwards_validated_timing_marker()

    def test_cloudflare_failed_oneshot_is_quiescent_only_with_empty_cgroup_contract(
        self,
    ) -> None:
        deploy = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        helpers = "\n\n".join(
            self._deploy_shell_function_source(deploy, name)
            for name in (
                "cloudflare_failed_oneshot_is_empty",
                "read_cloudflare_quiescence_state",
            )
        )
        harness = (
            "set -uo pipefail\n"
            + helpers
            + "\nrun_systemctl() {\n"
            '  case "$1" in\n'
            '    is-active) [[ "$2" == "deadlock-cloudflare-ips.service" ]] || '
            'return 91; printf \'%s\\n\' "$FAKE_ACTIVE_OUTPUT"; '
            'return "$FAKE_ACTIVE_STATUS" ;;\n'
            '    show) [[ "$2" == "deadlock-cloudflare-ips.service" && '
            '"$3" == "--property=ActiveState,SubState,Type,RemainAfterExit,'
            'KillMode,MainPID,ControlPID,ControlGroup" ]] || return 92; '
            'printf \'%s\' "$FAKE_SHOW_OUTPUT"; '
            'printf \'called\\n\' >>"$FAKE_SHOW_CALLS"; '
            'return "$FAKE_SHOW_STATUS" ;;\n'
            '    *) return 90 ;;\n'
            '  esac\n'
            "}\n"
            "public_status() { printf 'status=%s reason=%s\\n' \"$1\" \"$2\" >&2; }\n"
            'state=""\n'
            'if state="$(read_cloudflare_quiescence_state)"; then status=0; '
            'else status="$?"; fi\n'
            'printf \'status=%s\\nstate=%s\\n\' "$status" "$state"\n'
        )
        keys = (
            "ActiveState",
            "SubState",
            "Type",
            "RemainAfterExit",
            "KillMode",
            "MainPID",
            "ControlPID",
            "ControlGroup",
        )
        valid_properties = {
            "ActiveState": "failed",
            "SubState": "failed",
            "Type": "oneshot",
            "RemainAfterExit": "no",
            "KillMode": "control-group",
            "MainPID": "0",
            "ControlPID": "0",
            "ControlGroup": "",
        }

        def run_reader(
            *,
            active_output: str,
            active_status: int,
            properties: list[tuple[str, str]],
            show_status: int = 0,
        ) -> tuple[subprocess.CompletedProcess[str], bool]:
            with tempfile.TemporaryDirectory(prefix="cloudflare-quiescence-") as tmp:
                root = Path(tmp)
                script = root / "reader.sh"
                script.write_text(harness, encoding="utf-8")
                calls = root / "show-calls"
                env = os.environ.copy()
                env.update(
                    {
                        "FAKE_ACTIVE_OUTPUT": active_output,
                        "FAKE_ACTIVE_STATUS": str(active_status),
                        "FAKE_SHOW_OUTPUT": "".join(
                            f"{key}={value}\n" for key, value in properties
                        ),
                        "FAKE_SHOW_STATUS": str(show_status),
                        "FAKE_SHOW_CALLS": str(calls),
                    }
                )
                env.pop("BASH_ENV", None)
                env.pop("ENV", None)
                result = subprocess.run(
                    ["/usr/bin/bash", "--noprofile", "--norc", str(script)],
                    env=env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=5,
                )
                return result, calls.exists()

        valid_lines = list(valid_properties.items())
        accepted = run_reader(
            active_output="failed",
            active_status=3,
            properties=valid_lines,
        )
        self.assertEqual(accepted[0].returncode, 0, accepted[0].stderr)
        self.assertEqual(accepted[0].stdout, "status=0\nstate=inactive\n")
        self.assertEqual(accepted[0].stderr, "")
        self.assertTrue(accepted[1])

        for output, status, expected in (
            ("active", 0, "active"),
            ("inactive", 3, "inactive"),
        ):
            with self.subTest(state=output):
                result, show_calls = run_reader(
                    active_output=output,
                    active_status=status,
                    properties=[],
                    show_status=1,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"status=0\nstate={expected}\n")
                self.assertFalse(show_calls)

        invalid_cases: list[tuple[str, int, list[tuple[str, str]], int]] = []
        for key, invalid_value in (
            ("ActiveState", "active"),
            ("SubState", "dead"),
            ("Type", "simple"),
            ("RemainAfterExit", "yes"),
            ("KillMode", "process"),
            ("MainPID", "12"),
            ("ControlPID", "8"),
            ("ControlGroup", "/system.slice/deadlock-cloudflare-ips.service"),
        ):
            altered = list(valid_lines)
            altered[keys.index(key)] = (key, invalid_value)
            invalid_cases.append(("failed", 3, altered, 0))
        invalid_cases.extend(
            (
                ("failed", 3, valid_lines + [("MainPID", "0")], 0),
                ("failed", 3, valid_lines + [("Unexpected", "value")], 0),
                ("failed", 3, valid_lines[:-1], 0),
                ("failed", 3, valid_lines, 1),
                ("failed", 4, valid_lines, 0),
                ("failed", 0, valid_lines, 0),
            )
        )
        for active_output, active_status, properties, show_status in invalid_cases:
            with self.subTest(properties=properties, show_status=show_status):
                result, _show_calls = run_reader(
                    active_output=active_output,
                    active_status=active_status,
                    properties=properties,
                    show_status=show_status,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "status=1\nstate=\n")
                self.assertEqual(
                    result.stderr,
                    "status=failed reason=service_state\n",
                )

    def test_liveqa_reconcile_stderr_is_available_only_to_private_candidate_capture(
        self,
    ) -> None:
        """A failed runtime reconcile keeps diagnostics for the candidate runner only."""

        source = DEPLOY_SCRIPT.read_text(encoding="utf-8")
        match = re.search(
            r"(?ms)^run_live_qa_reconcile\(\) \{\n.*?^\}", source
        )
        self.assertIsNotNone(match)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_python = root / "shared" / "venv" / "bin" / "python"
            fake_python.parent.mkdir(parents=True)
            fake_python.write_text(
                "#!/bin/sh\n"
                "printf 'runtime_stdout_sentinel\\n'\n"
                "printf 'runtime_private_stderr_sentinel\\n' >&2\n"
                "exit 23\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            deadline_assignment = (
                'PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS=$(/usr/bin/python3 '
                '-I -B -c "import time; print(time.monotonic_ns() + '
                '1800000000000)")'
            )
            harness = "\n".join(
                (
                    'run_systemd_bounded() { "$@"; }',
                    'SYSTEMCTL_TIMEOUT_BIN=/usr/bin/timeout',
                    'LIVE_QA_RECONCILE_TIMEOUT_SECONDS=600',
                    'LIVE_QA_POST_RECONCILE_RESERVE_SECONDS=600',
                    'LIVE_QA_TIMEOUT_KILL_GRACE_SECONDS=5',
                    deadline_assignment,
                    f"SHARED_VENV={shlex.quote(str(root / 'shared' / 'venv'))}",
                    f"LIVE_QA_RUNTIME_INSTALLER={shlex.quote(str(root / 'installer.py'))}",
                    f"APP_DIR={shlex.quote(str(root / 'app'))}",
                    match.group(0),
                    "run_live_qa_reconcile",
                    "",
                )
            )
            result = subprocess.run(
                [
                    "/usr/bin/env",
                    "-u",
                    "BASH_ENV",
                    "-u",
                    "ENV",
                    "/usr/bin/bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    harness,
                ],
                capture_output=True,
                check=False,
                text=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 23)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr,
            "runtime_private_stderr_sentinel\n"
            "LIVE_QA_RECONCILE status=failed outcome=child_exit "
            "budget_seconds=600 child_exit=23\n",
        )

        missing_deadline_harness = harness.replace(deadline_assignment + "\n", "")
        missing_deadline = subprocess.run(
            [
                "/usr/bin/env",
                "-u",
                "BASH_ENV",
                "-u",
                "ENV",
                "/usr/bin/bash",
                "--noprofile",
                "--norc",
                "-c",
                missing_deadline_harness,
            ],
            capture_output=True,
            check=False,
            text=True,
            timeout=10,
        )
        self.assertEqual(missing_deadline.returncode, 1)
        self.assertEqual(missing_deadline.stdout, "")
        self.assertEqual(
            missing_deadline.stderr,
            "LIVE_QA_RECONCILE status=failed outcome=deadline_unavailable\n",
        )

    def test_candidate_capture_runner_is_private_bounded_and_composes_with_dispatcher(
        self,
    ) -> None:
        """The real candidate runner keeps noisy output private and preserves its marker ABI."""

        if os.geteuid() != 0:
            self.skipTest("candidate diagnostic ownership fixture requires root")
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        runner = self._candidate_diagnostic_runner_source(supervisor)
        target_sha = "a" * 40
        host_tools_sha = "b" * 40
        run_id = str(os.getpid())
        attempt = "41"
        release_slug = f"gha-{run_id}-{attempt}-{target_sha[:12]}"

        with tempfile.TemporaryDirectory(prefix="candidate-diagnostics-") as tmp:
            root = Path(tmp)
            private_parent = root / "var-tmp"
            artifact = root / "candidate.tar.gz"
            artifact.write_bytes(b"isolated fixture\n")

            def cleanup_pid_file(pid_file: Path) -> None:
                if not pid_file.exists():
                    return
                try:
                    child_pid = int(pid_file.read_text(encoding="ascii"))
                    os.kill(child_pid, 9)
                except (OSError, ValueError):
                    pass

            def assert_pid_stopped(pid_file: Path) -> None:
                child_pid = int(pid_file.read_text(encoding="ascii"))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    try:
                        state = Path(f"/proc/{child_pid}/stat").read_text().split()[2]
                    except (FileNotFoundError, ProcessLookupError):
                        return
                    if state == "Z":
                        return
                    time.sleep(0.02)
                self.fail("candidate runner left a descendant process running")

            noisy_candidate = root / "noisy-candidate"
            noisy_candidate.write_text(
                "#!/usr/bin/env bash\n"
                "exec /usr/bin/python3 - <<'PYNOISY'\n"
                "import os\n"
                "os.write(1, ('CANDIDATE_DEADLINE=' + os.environ.get('PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS', '') + '\\n').encode())\n"
                "os.write(1, b'PRIVATE_CANDIDATE_STDOUT_SENTINEL' + b'x' * 70000)\n"
                "os.write(2, b'PRIVATE_CANDIDATE_STDERR_SENTINEL' + b'y' * 70000)\n"
                "raise SystemExit(23)\n"
                "PYNOISY\n",
                encoding="ascii",
            )
            noisy_candidate.chmod(0o700)

            failed = self._run_candidate_diagnostic_runner(
                runner,
                candidate=noisy_candidate,
                diagnostic_parent=private_parent,
                release_slug=release_slug,
                source_sha=target_sha,
                run_id=run_id,
                attempt=attempt,
                host_tools_sha=host_tools_sha,
            )
            self.assertEqual(failed.returncode, 0, failed.stderr)
            self.assertEqual(failed.stderr, "")
            self.assertRegex(
                failed.stdout,
                r"^candidate_status=23 capture_state=truncated "
                r"install_diag_state=unknown install_diag_reason=truncated "
                r"install_class=unknown install_stage=unknown install_exit=none\n$",
            )
            run_dir = private_parent / "oldsparky-release-diagnostics" / f"{run_id}-{attempt}"
            self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o700)
            self.assertEqual(run_dir.stat().st_uid, 0)
            self.assertEqual({path.name for path in run_dir.iterdir()}, {
                "candidate.stdout",
                "candidate.stderr",
                "candidate.json",
            })
            for name in ("candidate.stdout", "candidate.stderr", "candidate.json"):
                info = (run_dir / name).stat()
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
                self.assertEqual(info.st_uid, 0)
                self.assertEqual(info.st_nlink, 1)
            self.assertEqual((run_dir / "candidate.stdout").stat().st_size, 65536)
            self.assertEqual((run_dir / "candidate.stderr").stat().st_size, 65536)
            captured_stdout = (run_dir / "candidate.stdout").read_text(encoding="ascii")
            self.assertRegex(captured_stdout, r"CANDIDATE_DEADLINE=[0-9]{1,20}\n")
            metadata = json.loads((run_dir / "candidate.json").read_text())
            self.assertEqual(metadata["source_sha"], target_sha)
            self.assertEqual(metadata["host_tools_sha"], host_tools_sha)
            self.assertEqual(metadata["release_slug"], release_slug)
            self.assertEqual(metadata["run_id"], run_id)
            self.assertEqual(metadata["attempt"], attempt)
            self.assertEqual(metadata["phase"], "candidate")
            self.assertEqual(metadata["candidate_started"], True)
            self.assertEqual(metadata["candidate_exit_status"], 23)
            self.assertEqual(metadata["capture_state"], "truncated")
            self.assertEqual(metadata["stdout_observed_bytes"], 65537)
            self.assertEqual(metadata["stderr_observed_bytes"], 65537)
            self.assertNotIn("PRIVATE_CANDIDATE", failed.stdout)

            expected_marker = (
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=unknown candidate_diag_reason=truncated "
                "candidate_class=unknown candidate_stage=unknown candidate_exit_status=23 "
                f"release_slug={release_slug} source_sha={target_sha}\n"
            )
            marker_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=failed.stdout.rstrip("\n"),
                release_slug=release_slug,
                source_sha=target_sha,
            )
            direct = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", marker_harness],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    "PATH": "/usr/bin:/bin",
                    "GITHUB_RUN_ID": run_id,
                    "GITHUB_RUN_ATTEMPT": attempt,
                },
                timeout=5,
                check=False,
            )
            self.assertEqual(direct.returncode, 23, direct.stderr)
            self.assertEqual(direct.stdout, expected_marker)
            dispatcher_output = io.StringIO()
            with patch.dict(
                os.environ,
                {"GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": attempt},
            ), redirect_stdout(dispatcher_output):
                status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", marker_harness],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", release_slug, target_sha),
                )
            self.assertEqual(status, 23, dispatcher_output.getvalue())
            self.assertEqual(
                dispatcher_output.getvalue(),
                expected_marker
                + "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={run_id} run_attempt={attempt} source_sha={target_sha} "
                f"release_slug={release_slug}\n",
            )
            self.assertNotIn("PRIVATE_CANDIDATE", dispatcher_output.getvalue())

            # A successful candidate follows the same runner but removes only
            # its exact completed capture after writing the metadata durably.
            success_candidate = root / "success-candidate"
            success_run_id = str(int(run_id) + 1)
            success_slug = f"gha-{success_run_id}-{attempt}-{target_sha[:12]}"
            success_candidate.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' "
                f"'RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment "
                f"release_slug={success_slug} source_sha={target_sha}'\n"
                "exit 0\n",
                encoding="ascii",
            )
            success_candidate.chmod(0o700)
            succeeded = self._run_candidate_diagnostic_runner(
                runner,
                candidate=success_candidate,
                diagnostic_parent=private_parent,
                release_slug=success_slug,
                source_sha=target_sha,
                run_id=success_run_id,
                attempt=attempt,
                host_tools_sha=host_tools_sha,
            )
            self.assertEqual(succeeded.returncode, 0, succeeded.stderr)
            self.assertEqual(
                succeeded.stdout,
                "candidate_status=0 capture_state=complete "
                "install_diag_state=unknown install_diag_reason=missing "
                "install_class=unknown install_stage=unknown install_exit=none\n",
            )
            self.assertFalse(
                (private_parent / "oldsparky-release-diagnostics" / f"{success_run_id}-{attempt}").exists()
            )

            def invoke(
                candidate: Path,
                numeric_run_id: int,
                *,
                runner_source: str = runner,
                run_attempt: str = attempt,
            ) -> tuple[subprocess.CompletedProcess[str], str, Path]:
                bound_run_id = str(numeric_run_id)
                bound_slug = f"gha-{bound_run_id}-{run_attempt}-{target_sha[:12]}"
                completed = self._run_candidate_diagnostic_runner(
                    runner_source,
                    candidate=candidate,
                    diagnostic_parent=private_parent,
                    release_slug=bound_slug,
                    source_sha=target_sha,
                    run_id=bound_run_id,
                    attempt=run_attempt,
                    host_tools_sha=host_tools_sha,
                )
                return (
                    completed,
                    bound_slug,
                    private_parent
                    / "oldsparky-release-diagnostics"
                    / f"{bound_run_id}-{run_attempt}",
                )

            # The real runner parses only a single exact private installer
            # record. Cleanup's later pending-operation line must not replace
            # the first failure classification in the public marker.
            diagnostic_candidate = root / "installer-diagnostic-candidate"
            diagnostic_run_id = int(run_id) + 10
            diagnostic_expected_slug = (
                f"gha-{diagnostic_run_id}-{attempt}-{target_sha[:12]}"
            )
            accepted_diag = (
                "RELEASE_INSTALL_DIAG schema=1 status=failed "
                "class=venv_policy stage=venv_policy_proof exit_status=23 "
                "release_slug={slug}\n"
            )
            cleanup_marker = (
                "RELEASE_INSTALL status=failed class=pending_operation "
                "release_slug={slug}\n"
            )
            diagnostic_candidate.write_text(
                "#!/bin/bash\n"
                "exec /usr/bin/python3 - <<'PYDIAGNOSTIC'\n"
                "import sys\n"
                f"sys.stderr.write({accepted_diag!r}.format(slug={diagnostic_expected_slug!r}))\n"
                f"sys.stderr.write({cleanup_marker!r}.format(slug={diagnostic_expected_slug!r}))\n"
                "raise SystemExit(23)\n"
                "PYDIAGNOSTIC\n",
                encoding="ascii",
            )
            diagnostic_candidate.chmod(0o700)
            diagnostic, diagnostic_slug, diagnostic_dir = invoke(
                diagnostic_candidate, diagnostic_run_id
            )
            self.assertEqual(diagnostic.returncode, 0, diagnostic.stderr)
            self.assertEqual(diagnostic.stderr, "")
            self.assertEqual(
                diagnostic.stdout,
                "candidate_status=23 capture_state=complete "
                "install_diag_state=classified install_diag_reason=matched "
                "install_class=venv_policy install_stage=venv_policy_proof install_exit=23\n",
            )
            private_stderr = (diagnostic_dir / "candidate.stderr").read_text(
                encoding="ascii"
            )
            self.assertIn("RELEASE_INSTALL_DIAG", private_stderr)
            self.assertIn("class=pending_operation", private_stderr)
            self.assertNotIn("RELEASE_INSTALL_DIAG", diagnostic.stdout)
            self.assertNotIn("pending_operation", diagnostic.stdout)
            diagnostic_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=diagnostic.stdout.rstrip("\n"),
                release_slug=diagnostic_slug,
                source_sha=target_sha,
            )
            public = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", diagnostic_harness],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin"},
                timeout=5,
                check=False,
            )
            self.assertEqual(public.returncode, 23, public.stderr)
            self.assertEqual(
                public.stdout,
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=classified candidate_diag_reason=matched "
                "candidate_class=venv_policy candidate_stage=venv_policy_proof "
                f"candidate_exit_status=23 release_slug={diagnostic_slug} "
                f"source_sha={target_sha}\n",
            )
            self.assertNotIn("RELEASE_INSTALL_DIAG", public.stdout)
            self.assertNotIn("pending_operation", public.stdout)
            dispatched = io.StringIO()
            with patch.dict(
                os.environ,
                {
                    "GITHUB_RUN_ID": str(diagnostic_run_id),
                    "GITHUB_RUN_ATTEMPT": attempt,
                },
            ), redirect_stdout(dispatched):
                status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", diagnostic_harness],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", diagnostic_slug, target_sha),
                )
            self.assertEqual(status, 23, dispatched.getvalue())
            self.assertEqual(
                dispatched.getvalue(),
                public.stdout
                + "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={diagnostic_run_id} run_attempt={attempt} source_sha={target_sha} "
                f"release_slug={diagnostic_slug}\n",
            )

            # The deploy preflight uses the existing candidate diagnostic ABI
            # so a pre-quiesce refusal is classified without exposing its
            # exception text or paths.
            preflight_run_id = diagnostic_run_id + 100
            preflight_slug = f"gha-{preflight_run_id}-{attempt}-{target_sha[:12]}"
            preflight_candidate = root / "liveqa-preflight-diagnostic-candidate"
            preflight_record = (
                "RELEASE_INSTALL_DIAG schema=1 status=failed "
                "class=liveqa_runtime stage=runtime_prepare exit_status=1 "
                f"release_slug={preflight_slug}\n"
            )
            preflight_candidate.write_text(
                "#!/bin/bash\n"
                "exec /usr/bin/python3 - <<'PREFLIGHT'\n"
                "import sys\n"
                f"sys.stderr.write({preflight_record!r})\n"
                "raise SystemExit(1)\n"
                "PREFLIGHT\n",
                encoding="ascii",
            )
            preflight_candidate.chmod(0o700)
            preflight_result, _, _ = invoke(preflight_candidate, preflight_run_id)
            self.assertEqual(preflight_result.returncode, 0, preflight_result.stderr)
            self.assertEqual(
                preflight_result.stdout,
                "candidate_status=1 capture_state=complete "
                "install_diag_state=classified install_diag_reason=matched "
                "install_class=liveqa_runtime install_stage=runtime_prepare install_exit=1\n",
            )
            preflight_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=preflight_result.stdout.rstrip("\n"),
                release_slug=preflight_slug,
                source_sha=target_sha,
            )
            preflight_public = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", preflight_harness],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin"},
                timeout=5,
                check=False,
            )
            self.assertEqual(preflight_public.returncode, 1, preflight_public.stderr)
            self.assertEqual(
                preflight_public.stdout,
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=classified candidate_diag_reason=matched "
                "candidate_class=liveqa_runtime candidate_stage=runtime_prepare "
                f"candidate_exit_status=1 release_slug={preflight_slug} "
                f"source_sha={target_sha}\n",
            )
            self.assertNotIn("InstallerError", preflight_public.stdout)
            self.assertNotIn("/tmp/", preflight_public.stdout)

            for index, stage in enumerate(
                sorted(platform_live_qa_runtime_install.PREFLIGHT_DIAGNOSTIC_STAGES),
                start=1,
            ):
                with self.subTest(preflight_stage=stage):
                    stage_run_id = preflight_run_id + index
                    stage_slug = f"gha-{stage_run_id}-{attempt}-{target_sha[:12]}"
                    stage_record = (
                        "RELEASE_INSTALL_DIAG schema=1 status=failed "
                        "class=liveqa_runtime "
                        f"stage={stage} source_sha={target_sha} exit_status=1 "
                        f"release_slug={stage_slug}\n"
                    )
                    stage_candidate = root / f"liveqa-preflight-{stage}"
                    stage_candidate.write_text(
                        "#!/bin/bash\n"
                        "exec /usr/bin/python3 - <<'PREFLIGHT_STAGE'\n"
                        "import sys\n"
                        f"sys.stderr.write({stage_record!r})\n"
                        "raise SystemExit(1)\n"
                        "PREFLIGHT_STAGE\n",
                        encoding="ascii",
                    )
                    stage_candidate.chmod(0o700)
                    stage_result, _, _ = invoke(stage_candidate, stage_run_id)
                    self.assertEqual(stage_result.returncode, 0, stage_result.stderr)
                    self.assertEqual(
                        stage_result.stdout,
                        "candidate_status=1 capture_state=complete "
                        "install_diag_state=classified install_diag_reason=matched "
                        f"install_class=liveqa_runtime install_stage={stage} install_exit=1\n",
                    )
                    stage_harness = self._candidate_diagnostic_marker_harness(
                        supervisor,
                        result=stage_result.stdout.rstrip("\n"),
                        release_slug=stage_slug,
                        source_sha=target_sha,
                    )
                    stage_public = subprocess.run(
                        ["/bin/bash", "--noprofile", "--norc", "-c", stage_harness],
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env={"PATH": "/usr/bin:/bin"},
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(stage_public.returncode, 1, stage_public.stderr)
                    stage_marker = (
                        "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                        "phase=candidate reason=activation_failed "
                        "candidate_diag_state=classified candidate_diag_reason=matched "
                        f"candidate_class=liveqa_runtime candidate_stage={stage} "
                        f"candidate_exit_status=1 release_slug={stage_slug} "
                        f"source_sha={target_sha}\n"
                    )
                    self.assertEqual(stage_public.stdout, stage_marker)
                    dispatched_stage = io.StringIO()
                    with redirect_stdout(dispatched_stage):
                        dispatch_status = platform_workflow_remote_dispatch._run_bounded_child(
                            ["/bin/bash", "--noprofile", "--norc", "-c", stage_harness],
                            timeout_seconds=5,
                            expected_release_marker=("deploy", stage_slug, target_sha),
                        )
                    self.assertEqual(dispatch_status, 1, dispatched_stage.getvalue())
                    self.assertEqual(
                        dispatched_stage.getvalue(),
                        stage_marker
                        + "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                        f"run_id={stage_run_id} run_attempt={attempt} source_sha={target_sha} "
                        f"release_slug={stage_slug}\n",
                    )

            rejected_detailed_records = (
                (
                    "unknown_stage",
                    "RELEASE_INSTALL_DIAG schema=1 status=failed "
                    "class=liveqa_runtime stage=runtime_preflight_unknown "
                    f"source_sha={target_sha} exit_status=1 release_slug={{slug}}\n",
                    "malformed",
                ),
                (
                    "source_spoof",
                    "RELEASE_INSTALL_DIAG schema=1 status=failed "
                    "class=liveqa_runtime stage=runtime_preflight_lock "
                    f"source_sha={'b' * 40} exit_status=1 release_slug={{slug}}\n",
                    "malformed",
                ),
                (
                    "duplicate_stage",
                    "RELEASE_INSTALL_DIAG schema=1 status=failed "
                    "class=liveqa_runtime stage=runtime_preflight_lock "
                    f"source_sha={target_sha} exit_status=1 release_slug={{slug}}\n"
                    "RELEASE_INSTALL_DIAG schema=1 status=failed "
                    "class=liveqa_runtime stage=runtime_preflight_lock "
                    f"source_sha={target_sha} exit_status=1 release_slug={{slug}}\n",
                    "duplicate",
                ),
            )
            for index, (case, record, reason) in enumerate(rejected_detailed_records, start=1):
                with self.subTest(preflight_diagnostic_rejection=case):
                    case_run_id = preflight_run_id + 100 + index
                    case_slug = f"gha-{case_run_id}-{attempt}-{target_sha[:12]}"
                    candidate = root / f"liveqa-preflight-{case}"
                    candidate.write_text(
                        "#!/usr/bin/env bash\n"
                        "exec /usr/bin/python3 - <<'PYREJECTED'\n"
                        "import sys\n"
                        f"sys.stderr.write({record!r}.format(slug={case_slug!r}))\n"
                        "raise SystemExit(1)\n"
                        "PYREJECTED\n",
                        encoding="ascii",
                    )
                    candidate.chmod(0o700)
                    result, _, _ = invoke(candidate, case_run_id)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("install_diag_state=unknown", result.stdout)
                    self.assertIn(f"install_diag_reason={reason}", result.stdout)
                    self.assertIn("install_stage=unknown", result.stdout)

            diagnostic_cases = (
                (
                    "malformed",
                    "RELEASE_INSTALL_DIAG schema=1 status=failed class=invalid "
                    "stage=disk_guard exit_status=23 release_slug={slug}\n",
                    "malformed",
                ),
                (
                    "wrong_slug",
                    "RELEASE_INSTALL_DIAG schema=1 status=failed "
                    "class=production_guard stage=disk_guard exit_status=23 "
                    "release_slug=gha-1-1-bbbbbbbbbbbb\n",
                    "malformed",
                ),
                (
                    "wrong_status",
                    "RELEASE_INSTALL_DIAG schema=1 status=failed "
                    "class=production_guard stage=disk_guard exit_status=24 "
                    "release_slug={slug}\n",
                    "status_mismatch",
                ),
                ("duplicate", accepted_diag + accepted_diag, "duplicate"),
            )
            for index, (case, record, reason) in enumerate(diagnostic_cases, start=1):
                with self.subTest(installer_diagnostic=case):
                    candidate = root / f"installer-diagnostic-{case}"
                    case_run_id = diagnostic_run_id + index
                    expected_slug = f"gha-{case_run_id}-{attempt}-{target_sha[:12]}"
                    candidate.write_text(
                        "#!/usr/bin/env bash\n"
                        "exec /usr/bin/python3 - <<'PYDIAGNOSTIC_CASE'\n"
                        "import sys\n"
                        f"sys.stderr.write({record!r}.format(slug={expected_slug!r}))\n"
                        "raise SystemExit(23)\n"
                        "PYDIAGNOSTIC_CASE\n",
                        encoding="ascii",
                    )
                    candidate.chmod(0o700)
                    result, slug, _run_dir = invoke(candidate, case_run_id)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(
                        f"install_diag_state=unknown install_diag_reason={reason} "
                        "install_class=unknown install_stage=unknown install_exit=none",
                        result.stdout,
                    )
                    self.assertNotIn("RELEASE_INSTALL_DIAG", result.stdout)
                    marker_harness = self._candidate_diagnostic_marker_harness(
                        supervisor,
                        result=result.stdout.rstrip("\n"),
                        release_slug=slug,
                        source_sha=target_sha,
                    )
                    marker = subprocess.run(
                        ["/bin/bash", "--noprofile", "--norc", "-c", marker_harness],
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env={"PATH": "/usr/bin:/bin"},
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(marker.returncode, 23, marker.stderr)
                    self.assertIn("candidate_diag_state=unknown", marker.stdout)
                    self.assertNotIn("RELEASE_INSTALL_DIAG", marker.stdout)
                    self.assertNotIn("class=invalid", marker.stdout)
                    self.assertNotIn("bbbbbbbbbbbb", marker.stdout)

            truncated_candidate = root / "installer-diagnostic-truncated"
            truncated_run_id = diagnostic_run_id + 20
            truncated_expected_slug = (
                f"gha-{truncated_run_id}-{attempt}-{target_sha[:12]}"
            )
            truncated_candidate.write_text(
                "#!/usr/bin/env bash\n"
                "exec /usr/bin/python3 - <<'PYTRUNCATED'\n"
                "import sys\n"
                f"sys.stderr.write({accepted_diag!r}.format(slug={truncated_expected_slug!r}))\n"
                "sys.stderr.write('x' * 70000)\n"
                "raise SystemExit(23)\n"
                "PYTRUNCATED\n",
                encoding="ascii",
            )
            truncated_candidate.chmod(0o700)
            truncated, truncated_slug, _truncated_dir = invoke(
                truncated_candidate, truncated_run_id
            )
            self.assertEqual(truncated.returncode, 0, truncated.stderr)
            self.assertIn("capture_state=truncated", truncated.stdout)
            self.assertIn("install_diag_reason=truncated", truncated.stdout)
            self.assertIn(
                "install_class=unknown install_stage=unknown install_exit=none",
                truncated.stdout,
            )
            self.assertNotIn("RELEASE_INSTALL_DIAG", truncated.stdout)
            truncated_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=truncated.stdout.rstrip("\n"),
                release_slug=truncated_slug,
                source_sha=target_sha,
            )
            truncated_public = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", truncated_harness],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin"},
                timeout=5,
                check=False,
            )
            self.assertEqual(truncated_public.returncode, 23, truncated_public.stderr)
            self.assertIn("candidate_diag_state=unknown", truncated_public.stdout)
            self.assertIn("candidate_diag_reason=truncated", truncated_public.stdout)
            self.assertNotIn("RELEASE_INSTALL_DIAG", truncated_public.stdout)

            signal_candidate = root / "signal-candidate"
            signal_candidate_state = root / "signal-candidate-term-disposition"
            signal_candidate.write_text(
                "#!/usr/bin/env bash\n"
                "exec /usr/bin/python3 - <<'PYSIGNAL'\n"
                "import os, signal\n"
                f"mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
                f"with open({str(signal_candidate_state)!r}, 'w', encoding='ascii') as state_file:\n"
                "    state_file.write(f'{signal.getsignal(signal.SIGTERM)},{int(signal.SIGTERM in mask)}')\n"
                "os.kill(os.getpid(), signal.SIGTERM)\n"
                "PYSIGNAL\n",
                encoding="ascii",
            )
            signal_candidate.chmod(0o700)
            signal_result, signal_slug, signal_dir = invoke(
                signal_candidate, int(run_id) + 7
            )
            self.assertEqual(
                signal_candidate_state.read_text(encoding="ascii"),
                f"{signal.SIG_DFL},0",
                "candidate child must observe default, unblocked SIGTERM under test harness",
            )
            self.assertEqual(
                signal_result.stdout,
                "candidate_status=143 capture_state=complete "
                "install_diag_state=unknown install_diag_reason=missing "
                "install_class=unknown install_stage=unknown install_exit=none\n",
            )
            signal_metadata = json.loads((signal_dir / "candidate.json").read_text())
            self.assertEqual(signal_metadata["candidate_exit_status"], 143)
            inherited_sigterm = signal.getsignal(signal.SIGTERM)
            try:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                default_parent_result, _default_parent_slug, _default_parent_dir = invoke(
                    signal_candidate, int(run_id) + 8
                )
                self.assertEqual(
                    default_parent_result.stdout,
                    signal_result.stdout,
                )
            finally:
                signal.signal(signal.SIGTERM, inherited_sigterm)
            self.assertEqual(signal.getsignal(signal.SIGTERM), inherited_sigterm)
            signal_marker_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=signal_result.stdout.rstrip("\n"),
                release_slug=signal_slug,
                source_sha=target_sha,
            )
            signal_output = io.StringIO()
            with redirect_stdout(signal_output):
                signal_status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", signal_marker_harness],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", signal_slug, target_sha),
                )
            self.assertEqual(signal_status, 143)
            self.assertEqual(
                signal_output.getvalue(),
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=unknown candidate_diag_reason=missing "
                "candidate_class=unknown candidate_stage=unknown candidate_exit_status=143 "
                f"release_slug={signal_slug} source_sha={target_sha}\n"
                "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={signal_slug.split('-')[1]} run_attempt={attempt} "
                f"source_sha={target_sha} release_slug={signal_slug}\n",
            )

            # Binding or exclusive-directory failure is rejected before the
            # fake candidate can leave its start sentinel or overwrite an
            # existing same-run diagnostic directory.
            start_sentinel = root / "candidate-started"
            setup_candidate = root / "setup-candidate"
            setup_candidate.write_text(
                "#!/bin/sh\nprintf started > "
                + shlex.quote(str(start_sentinel))
                + "\n",
                encoding="ascii",
            )
            setup_candidate.chmod(0o700)
            bad_binding = self._run_candidate_diagnostic_runner(
                runner,
                candidate=setup_candidate,
                diagnostic_parent=private_parent,
                release_slug="wrong-release-binding",
                source_sha=target_sha,
                run_id=str(int(run_id) + 2),
                attempt=attempt,
                host_tools_sha=host_tools_sha,
            )
            self.assertEqual(
                bad_binding.stdout,
                "candidate_status=none capture_state=setup_failed\n",
            )
            self.assertFalse(start_sentinel.exists())
            bad_slug = f"gha-{int(run_id) + 2}-{attempt}-{target_sha[:12]}"
            setup_marker_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=bad_binding.stdout.rstrip("\n"),
                release_slug=bad_slug,
                source_sha=target_sha,
            )
            setup_output = io.StringIO()
            with redirect_stdout(setup_output):
                setup_status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", setup_marker_harness],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", bad_slug, target_sha),
                )
            self.assertEqual(setup_status, 1)
            self.assertEqual(
                setup_output.getvalue(),
                "RELEASE_DEPLOY schema=1 status=failed class=preflight "
                f"phase=preflight reason=internal release_slug={bad_slug} "
                f"source_sha={target_sha}\n"
                "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={int(run_id) + 2} run_attempt={attempt} source_sha={target_sha} "
                f"release_slug={bad_slug}\n",
            )

            diagnostics_root = private_parent / "oldsparky-release-diagnostics"
            collision_run_id = str(int(run_id) + 3)
            collision_name = f"{collision_run_id}-{attempt}"
            collision_dir = diagnostics_root / collision_name
            collision_dir.mkdir(mode=0o700)
            os.chown(collision_dir, 0, 0)
            os.chmod(collision_dir, 0o700)
            collision_sentinel = collision_dir / "owner-sentinel"
            collision_sentinel.write_bytes(b"must remain untouched\n")
            os.chown(collision_sentinel, 0, 0)
            os.chmod(collision_sentinel, 0o600)
            collided, _, _ = invoke(setup_candidate, int(collision_run_id))
            self.assertEqual(
                collided.stdout,
                "candidate_status=none capture_state=setup_failed\n",
            )
            self.assertFalse(start_sentinel.exists())
            self.assertEqual(collision_sentinel.read_bytes(), b"must remain untouched\n")

            symlink_parent = root / "symlink-parent"
            symlink_parent.mkdir(mode=0o700)
            os.chown(symlink_parent, 0, 0)
            os.chmod(symlink_parent, 0o1777)
            symlink_target = root / "symlink-target"
            symlink_target.mkdir(mode=0o700)
            symlink_sentinel = symlink_target / "must-survive"
            symlink_sentinel.write_bytes(b"trusted target remains untouched\n")
            os.chown(symlink_target, 0, 0)
            os.chmod(symlink_target, 0o700)
            os.chown(symlink_sentinel, 0, 0)
            os.chmod(symlink_sentinel, 0o600)
            (symlink_parent / "oldsparky-release-diagnostics").symlink_to(
                symlink_target,
                target_is_directory=True,
            )
            symlink_result = self._run_candidate_diagnostic_runner(
                runner,
                candidate=setup_candidate,
                diagnostic_parent=symlink_parent,
                release_slug=f"gha-{int(run_id) + 8}-{attempt}-{target_sha[:12]}",
                source_sha=target_sha,
                run_id=str(int(run_id) + 8),
                attempt=attempt,
                host_tools_sha=host_tools_sha,
            )
            self.assertEqual(
                symlink_result.stdout,
                "candidate_status=none capture_state=setup_failed\n",
            )
            self.assertFalse(start_sentinel.exists())
            self.assertEqual(symlink_sentinel.read_bytes(), b"trusted target remains untouched\n")

            missing_candidate = root / "does-not-exist"
            missing_shell = root / "missing-bash"
            self.assertFalse(missing_shell.exists())
            missing_spawn_runner, substitutions = runner.replace(
                '"/bin/bash", candidate,',
                f"{str(missing_shell)!r}, candidate,",
                1,
            ), runner.count('"/bin/bash", candidate,')
            self.assertEqual(substitutions, 1)
            spawn_failed, spawn_slug, spawn_dir = invoke(
                missing_candidate,
                int(run_id) + 4,
                runner_source=missing_spawn_runner,
            )
            self.assertEqual(
                spawn_failed.stdout,
                "candidate_status=none capture_state=spawn_failed "
                "install_diag_state=unknown install_diag_reason=capture_incomplete "
                "install_class=unknown install_stage=unknown install_exit=none\n",
            )
            self.assertTrue(spawn_dir.is_dir())
            spawn_metadata = json.loads((spawn_dir / "candidate.json").read_text())
            self.assertFalse(spawn_metadata["candidate_started"])
            self.assertIsNone(spawn_metadata["candidate_exit_status"])
            spawn_marker_harness = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=spawn_failed.stdout.rstrip("\n"),
                release_slug=spawn_slug,
                source_sha=target_sha,
            )
            spawn_output = io.StringIO()
            with redirect_stdout(spawn_output):
                spawn_status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", spawn_marker_harness],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", spawn_slug, target_sha),
                )
            self.assertEqual(spawn_status, 1)
            self.assertEqual(
                spawn_output.getvalue(),
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=candidate_missing "
                f"release_slug={spawn_slug} source_sha={target_sha}\n"
                "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={spawn_slug.split('-')[1]} run_attempt={attempt} source_sha={target_sha} "
                f"release_slug={spawn_slug}\n",
            )

            timeout_candidate = root / "timeout-candidate"
            timeout_pid_file = root / "timeout-descendant.pid"
            self.addCleanup(cleanup_pid_file, timeout_pid_file)
            timeout_candidate.write_text(
                "#!/usr/bin/env bash\n"
                "exec /usr/bin/python3 - <<'PYTIMEOUT'\n"
                "import os, time\n"
                "pid = os.fork()\n"
                "if pid == 0:\n"
                "    time.sleep(30)\n"
                "    os._exit(0)\n"
                f"open({str(timeout_pid_file)!r}, 'w').write(str(pid))\n"
                "time.sleep(30)\n"
                "PYTIMEOUT\n",
                encoding="ascii",
            )
            timeout_candidate.chmod(0o700)
            fast_timeout_runner = runner.replace(
                "capture_timeout_seconds = 1800.0",
                "capture_timeout_seconds = 0.3",
                1,
            ).replace(
                "termination_grace_seconds = 2.0",
                "termination_grace_seconds = 0.2",
                1,
            )
            self.assertNotEqual(fast_timeout_runner, runner)
            timed_out, timeout_slug, timeout_dir = invoke(
                timeout_candidate,
                int(run_id) + 5,
                runner_source=fast_timeout_runner,
            )
            self.assertRegex(
                timed_out.stdout,
                r"^candidate_status=(1[2-9][0-9]|[2-9][0-9]{2}) "
                r"capture_state=timeout install_diag_state=unknown "
                r"install_diag_reason=capture_incomplete install_class=unknown "
                r"install_stage=unknown install_exit=none\n$",
            )
            timeout_metadata = json.loads((timeout_dir / "candidate.json").read_text())
            self.assertEqual(timeout_metadata["capture_state"], "timeout")
            self.assertTrue(timeout_metadata["candidate_started"])
            assert_pid_stopped(timeout_pid_file)
            timeout_marker = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=timed_out.stdout.rstrip("\n"),
                release_slug=timeout_slug,
                source_sha=target_sha,
            )
            timeout_output = io.StringIO()
            with redirect_stdout(timeout_output):
                timeout_status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", timeout_marker],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", timeout_slug, target_sha),
                )
            self.assertEqual(timeout_status, 1)
            timeout_candidate_status = timed_out.stdout.split()[0].split("=", 1)[1]
            self.assertEqual(
                timeout_output.getvalue(),
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=unknown candidate_diag_reason=capture_incomplete "
                f"candidate_class=unknown candidate_stage=unknown candidate_exit_status={timeout_candidate_status} "
                f"release_slug={timeout_slug} source_sha={target_sha}\n"
                "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={timeout_slug.split('-')[1]} run_attempt={attempt} "
                f"source_sha={target_sha} release_slug={timeout_slug}\n",
            )

            stuck_candidate = root / "stuck-candidate"
            stuck_candidate_ready = root / "stuck-candidate-ready"
            stuck_candidate.write_text(
                "#!/usr/bin/env bash\n"
                "exec /usr/bin/python3 - <<'PYSTUCK'\n"
                "import signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"open({str(stuck_candidate_ready)!r}, 'x').close()\n"
                "while True: time.sleep(1)\n"
                "PYSTUCK\n",
                encoding="ascii",
            )
            stuck_candidate.chmod(0o700)
            bounded_reap_runner = runner.replace(
                "capture_timeout_seconds = 1800.0",
                "capture_timeout_seconds = 0.3",
                1,
            ).replace(
                "termination_grace_seconds = 2.0",
                "termination_grace_seconds = 0.1",
                1,
            )
            killpg_marker = "def signal_group(signum):\n"
            self.assertIn(killpg_marker, bounded_reap_runner)
            bounded_reap_runner = bounded_reap_runner.replace(
                killpg_marker,
                # Freeze only the test runner's capture clock until the child
                # confirms it installed its SIGTERM handler. This preserves
                # the 0.3s cleanup budget while removing a scheduler race where
                # SIGTERM could arrive before the child starts.
                "real_monotonic = time.monotonic\n"
                "capture_clock_origin = real_monotonic()\n"
                "capture_ready_at = None\n"
                "def synchronized_monotonic():\n"
                "    global capture_ready_at\n"
                f"    if not os.path.exists({str(stuck_candidate_ready)!r}):\n"
                "        return capture_clock_origin\n"
                "    if capture_ready_at is None:\n"
                "        capture_ready_at = real_monotonic()\n"
                "    return capture_clock_origin + real_monotonic() - capture_ready_at\n"
                "time.monotonic = synchronized_monotonic\n"
                "real_killpg = os.killpg\n"
                "kill_seen = False\n"
                "def injected_killpg(pgid, signum):\n"
                "    global kill_seen\n"
                "    if signum == signal.SIGKILL:\n"
                "        kill_seen = True\n"
                "    return real_killpg(pgid, signum)\n"
                "class FaultWaitPopen(subprocess.Popen):\n"
                "    def wait(self, timeout=None):\n"
                "        if kill_seen:\n"
                "            raise subprocess.TimeoutExpired(self.args, timeout)\n"
                "        return super().wait(timeout=timeout)\n"
                "subprocess.Popen = FaultWaitPopen\n"
                "os.killpg = injected_killpg\n"
                + killpg_marker,
                1,
            )
            unreaped, unreaped_slug, unreaped_dir = invoke(
                stuck_candidate,
                int(run_id) + 9,
                runner_source=bounded_reap_runner,
            )
            self.assertEqual(unreaped.returncode, 0, unreaped.stderr)
            self.assertEqual(
                unreaped.stdout,
                "candidate_status=none capture_state=cleanup_unreaped "
                "install_diag_state=unknown install_diag_reason=capture_incomplete "
                "install_class=unknown install_stage=unknown install_exit=none\n",
            )
            unreaped_metadata = json.loads((unreaped_dir / "candidate.json").read_text())
            self.assertTrue(unreaped_metadata["candidate_started"])
            self.assertTrue(stuck_candidate_ready.is_file())
            self.assertIsNone(unreaped_metadata["candidate_exit_status"])
            self.assertFalse(unreaped_metadata["candidate_child_reaped"])
            self.assertTrue(unreaped_metadata["candidate_child_reap_failed"])
            self.assertEqual(unreaped_metadata["capture_state"], "cleanup_unreaped")
            self.assertTrue((unreaped_dir / "candidate.stdout").exists())
            self.assertTrue((unreaped_dir / "candidate.stderr").exists())
            self.assertTrue((unreaped_dir / "candidate.json").exists())
            unreaped_marker = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=unreaped.stdout.rstrip("\n"),
                release_slug=unreaped_slug,
                source_sha=target_sha,
            )
            unreaped_output = io.StringIO()
            with redirect_stdout(unreaped_output):
                unreaped_status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", unreaped_marker],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", unreaped_slug, target_sha),
                )
            self.assertEqual(unreaped_status, 1)
            self.assertNotIn("status=passed", unreaped_output.getvalue())
            self.assertIn("status=failed", unreaped_output.getvalue())

            inherited_candidate = root / "inherited-pipe-candidate"
            inherited_pid_file = root / "inherited-descendant.pid"
            self.addCleanup(cleanup_pid_file, inherited_pid_file)
            inherited_candidate.write_text(
                "#!/usr/bin/env bash\n"
                "exec /usr/bin/python3 - <<'PYINHERITED'\n"
                "import os, time\n"
                "pid = os.fork()\n"
                "if pid == 0:\n"
                "    time.sleep(30)\n"
                "    os._exit(0)\n"
                f"open({str(inherited_pid_file)!r}, 'w').write(str(pid))\n"
                "os._exit(0)\n"
                "PYINHERITED\n",
                encoding="ascii",
            )
            inherited_candidate.chmod(0o700)
            fast_pipe_runner = runner.replace(
                "pipe_eof_grace_seconds = 1.0",
                "pipe_eof_grace_seconds = 0.2",
                1,
            ).replace(
                "capture_timeout_seconds = 1800.0",
                "capture_timeout_seconds = 2.0",
                1,
            ).replace(
                "termination_grace_seconds = 2.0",
                "termination_grace_seconds = 0.2",
                1,
            )
            inherited, inherited_slug, inherited_dir = invoke(
                inherited_candidate,
                int(run_id) + 6,
                runner_source=fast_pipe_runner,
            )
            self.assertEqual(
                inherited.stdout,
                "candidate_status=0 capture_state=inherited_pipe_open "
                "install_diag_state=unknown install_diag_reason=capture_incomplete "
                "install_class=unknown install_stage=unknown install_exit=none\n",
            )
            inherited_metadata = json.loads((inherited_dir / "candidate.json").read_text())
            self.assertEqual(inherited_metadata["capture_state"], "inherited_pipe_open")
            assert_pid_stopped(inherited_pid_file)
            inherited_marker = self._candidate_diagnostic_marker_harness(
                supervisor,
                result=inherited.stdout.rstrip("\n"),
                release_slug=inherited_slug,
                source_sha=target_sha,
            )
            inherited_direct = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-c", inherited_marker],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"PATH": "/usr/bin:/bin"},
                timeout=5,
                check=False,
            )
            self.assertEqual(inherited_direct.returncode, 1, inherited_direct.stderr)
            self.assertIn("RELEASE_DEPLOY", inherited_direct.stdout, repr(inherited_direct.stdout))
            inherited_output = io.StringIO()
            with redirect_stdout(inherited_output):
                inherited_status = platform_workflow_remote_dispatch._run_bounded_child(
                    ["/bin/bash", "--noprofile", "--norc", "-c", inherited_marker],
                    timeout_seconds=5,
                    expected_release_marker=("deploy", inherited_slug, target_sha),
                )
            self.assertEqual(inherited_status, 1)
            self.assertEqual(
                inherited_output.getvalue(),
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                f"release_slug={inherited_slug} source_sha={target_sha}\n"
                "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                f"run_id={inherited_slug.split('-')[1]} run_attempt={attempt} "
                f"source_sha={target_sha} release_slug={inherited_slug}\n",
            )

    def test_deploy_only_artifact_preparation_errors_emit_markers_without_app_writes(
        self,
    ) -> None:
        failure_cases = (
            ("find_count", 17, "artifact_count_invalid"),
            ("find_path", 19, "artifact_missing"),
            ("mktemp", 21, "validation_failed"),
            ("chmod", 23, "validation_failed"),
        )
        with tempfile.TemporaryDirectory(prefix="deploy-artifact-errors-") as tmp:
            fixture_root = Path(tmp)
            supervisor, release_lock, retained_lock, generation_dir = (
                self._install_supervisor_fixture(fixture_root)
            )

            def cleanup_fixture() -> None:
                for path in (release_lock, retained_lock):
                    if path.exists() or path.is_symlink():
                        path.unlink()
                if generation_dir.exists() or generation_dir.is_symlink():
                    shutil.rmtree(generation_dir)

            self.addCleanup(cleanup_fixture)
            source = supervisor.read_text(encoding="utf-8")
            source = source.replace(
                "export PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                'export PATH="$PLATFORM_TEST_PATH:/usr/sbin:/usr/bin:/sbin:/bin"',
                1,
            )
            source = source.replace(
                "runtime=/opt/oldsparky/platform\ncurrent=\"$runtime/current\"",
                'runtime="$PLATFORM_TEST_RUNTIME"\ncurrent="$runtime/current"',
                1,
            )
            self.assertIn('export PATH="$PLATFORM_TEST_PATH:', source)
            self.assertIn('runtime="$PLATFORM_TEST_RUNTIME"', source)
            supervisor.chmod(0o700)
            supervisor.write_text(source, encoding="utf-8")
            os.chown(supervisor, 0, 0)
            supervisor.chmod(0o555)

            runtime = fixture_root / "runtime"
            runtime.mkdir()
            runtime_sentinel = runtime / "unchanged-sentinel"
            runtime_sentinel.write_bytes(b"no application lifecycle write\n")
            preflight = generation_dir / "platform_release_preflight.sh"
            preflight.chmod(0o700)
            preflight.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            os.chown(preflight, 0, 0)
            preflight.chmod(0o555)

            fake_bin = fixture_root / "bin"
            fake_bin.mkdir()
            fake_find = fake_bin / "find"
            fake_find.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' 'PRIVATE_FIND_STDERR_SENTINEL' >&2\n"
                "case \"$PLATFORM_TEST_FAILURE:$*\" in\n"
                "  find_count:*) exit 17 ;;\n"
                "  find_path:*' -printf '*) printf 'x\\n'; exit 0 ;;\n"
                "  find_path:*) exit 19 ;;\n"
                "  *) exec /usr/bin/find \"$@\" ;;\n"
                "esac\n",
                encoding="ascii",
            )
            fake_mktemp = fake_bin / "mktemp"
            fake_mktemp.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' 'PRIVATE_MKTEMP_STDERR_SENTINEL' >&2\n"
                "if [ \"$PLATFORM_TEST_FAILURE\" = mktemp ]; then exit 21; fi\n"
                "result=$(/usr/bin/mktemp \"$@\") || exit $?\n"
                "printf '%s\\n' \"$result\" > \"$PLATFORM_TEST_BOOTSTRAP_RECORD\"\n"
                "printf '%s\\n' \"$result\"\n",
                encoding="ascii",
            )
            fake_chmod = fake_bin / "chmod"
            fake_chmod.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' 'PRIVATE_CHMOD_STDERR_SENTINEL' >&2\n"
                "if [ \"$PLATFORM_TEST_FAILURE\" = chmod ]; then exit 23; fi\n"
                "exec /usr/bin/chmod \"$@\"\n",
                encoding="ascii",
            )
            for command in (fake_find, fake_mktemp, fake_chmod):
                command.chmod(0o755)

            target_sha = "a" * 40
            run_id = str(os.getpid())
            artifact_dir = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            while artifact_dir.exists() or artifact_dir.is_symlink():
                run_id = str(int(run_id) + 1)
                artifact_dir = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            release_slug = f"gha-{run_id}-1-{target_sha[:12]}"
            baseline_sha = "b" * 40
            baseline_run_id = str(int(run_id) + 1)
            baseline_slug = f"gha-{baseline_run_id}-1-{baseline_sha[:12]}"

            from tests.test_platform_candidate_deploy_lifecycle import (
                _acceptance_receipt,
                _json_bytes,
            )

            def store_receipt(relative: str, raw: bytes) -> tuple[Path, str]:
                digest = hashlib.sha256(raw).hexdigest()
                path = runtime / "shared" / relative / f"{digest}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
                os.chown(path, 0, 0)
                os.chmod(path, 0o600)
                return path, digest

            def prepare_artifact() -> tuple[Path, str, Path, Path, str, Path]:
                artifact_dir.mkdir(mode=0o700)
                os.chown(artifact_dir, 0, 0)
                os.chmod(artifact_dir, 0o700)
                marker = artifact_dir / ".old-sparky-platform-artifact-owner"
                marker.write_text(
                    "platform_prepare_artifact_dir schema=1 "
                    f"dev={artifact_dir.stat().st_dev} ino={artifact_dir.stat().st_ino}\n",
                    encoding="ascii",
                )
                os.chown(marker, 0, 0)
                os.chmod(marker, 0o600)
                artifact = artifact_dir / f"{release_slug}.tar.gz"
                artifact.write_bytes(b"not extracted before injected failure\n")
                os.chown(artifact, 0, 0)
                os.chmod(artifact, 0o600)
                digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
                checksum = artifact_dir / f"{release_slug}.tar.gz.sha256"
                checksum.write_text(f"{digest}  {artifact.name}\n", encoding="ascii")
                os.chown(checksum, 0, 0)
                os.chmod(checksum, 0o600)
                provenance = artifact_dir / "RELEASE.provenance.json"
                provenance.write_text("{}\n", encoding="ascii")
                os.chown(provenance, 0, 0)
                os.chmod(provenance, 0o600)
                candidate_archive_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
                candidate_receipt, _candidate_receipt_sha = store_receipt(
                    f"candidate-acceptance/{release_slug}",
                    _acceptance_receipt(
                        target_sha, release_slug, candidate_archive_sha, run_id, "1"
                    ),
                )
                baseline_archive_sha = "9" * 64
                baseline_receipt, _baseline_receipt_sha = store_receipt(
                    f"candidate-acceptance/{baseline_slug}",
                    _acceptance_receipt(
                        baseline_sha,
                        baseline_slug,
                        baseline_archive_sha,
                        baseline_run_id,
                        "1",
                    ),
                )

                def identity(
                    source: str, slug: str, archive_sha: str, origin_run: str
                ) -> dict[str, str]:
                    return {
                        "source_sha": source,
                        "release_slug": slug,
                        "artifact_sha256": archive_sha,
                        "release_json_sha256": "6" * 64,
                        "outer_artifact_id": "9001",
                        "outer_artifact_digest": "sha256:" + "c" * 64,
                        "run_id": origin_run,
                        "run_attempt": "1",
                    }

                compatibility = {
                    "schema_version": 1,
                    "kind": "platform-candidate-baseline-compatibility",
                    "status": "passed",
                    "baseline": identity(
                        baseline_sha, baseline_slug, baseline_archive_sha, baseline_run_id
                    ),
                    "candidate": identity(
                        target_sha, release_slug, candidate_archive_sha, run_id
                    ),
                    "alembic": {
                        "baseline_head": "head_a",
                        "candidate_head": "head_a",
                        "baseline_revisions_sha256": "7" * 64,
                        "candidate_revisions_sha256": "7" * 64,
                        "revision_count": 1,
                    },
                    "checks": dict(
                        platform_workflow_input_guard.BASELINE_COMPATIBILITY_CHECKS
                    ),
                }
                compatibility_raw = _json_bytes(compatibility)
                platform_workflow_input_guard.validate_baseline_compatibility_receipt(
                    compatibility,
                    hashlib.sha256(compatibility_raw).hexdigest(),
                    baseline_archive=compatibility["baseline"],
                    candidate_archive=compatibility["candidate"],
                )
                compatibility_path, _compatibility_sha = store_receipt(
                    f"baseline-compatibility/{baseline_slug}", compatibility_raw
                )
                self.assertEqual(candidate_receipt.parent.name, release_slug)
                self.assertEqual(baseline_receipt.parent.name, baseline_slug)
                return (
                    artifact,
                    candidate_archive_sha,
                    candidate_receipt,
                    baseline_receipt,
                    baseline_archive_sha,
                    compatibility_path,
                )

            def cleanup_artifact() -> None:
                if artifact_dir.is_dir() and not artifact_dir.is_symlink():
                    shutil.rmtree(artifact_dir)

            self.addCleanup(cleanup_artifact)
            bootstrap_record = fixture_root / "bootstrap-path"

            for failure, child_status, reason in failure_cases:
                with self.subTest(failure=failure):
                    (
                        artifact,
                        candidate_archive_sha,
                        candidate_receipt,
                        baseline_receipt,
                        baseline_archive_sha,
                        compatibility_receipt,
                    ) = prepare_artifact()
                    runtime_entries_before = {p.name for p in runtime.iterdir()}
                    bootstrap_record.unlink(missing_ok=True)
                    command = [
                        str(supervisor),
                        target_sha,
                        release_slug,
                        "deploy",
                        str(artifact_dir),
                        "baseline",
                        generation_dir.name,
                        "0" * 64,
                        "1" * 64,
                        "",
                        str(candidate_receipt),
                        hashlib.sha256(candidate_receipt.read_bytes()).hexdigest(),
                        candidate_archive_sha,
                        str(baseline_receipt),
                        hashlib.sha256(baseline_receipt.read_bytes()).hexdigest(),
                        baseline_archive_sha,
                        baseline_sha,
                        baseline_slug,
                        str(compatibility_receipt),
                        hashlib.sha256(compatibility_receipt.read_bytes()).hexdigest(),
                    ]
                    expected_marker = (
                        "RELEASE_DEPLOY schema=1 status=failed class=artifact "
                        f"phase=artifact reason={reason} release_slug={release_slug} "
                        f"source_sha={target_sha}\n"
                        "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
                        f"run_id={run_id} run_attempt=1 source_sha={target_sha} "
                        f"release_slug={release_slug}\n"
                    )
                    captured = io.StringIO()
                    with patch.dict(
                        os.environ,
                        {
                            "PLATFORM_TEST_FAILURE": failure,
                            "PLATFORM_TEST_PATH": str(fake_bin),
                            "PLATFORM_TEST_RUNTIME": str(runtime),
                            "PLATFORM_TEST_BOOTSTRAP_RECORD": str(bootstrap_record),
                        },
                        clear=True,
                    ):
                        with redirect_stdout(captured):
                            status = platform_workflow_remote_dispatch._run_bounded_child(
                                command,
                                timeout_seconds=20,
                                expected_release_marker=(
                                    "deploy",
                                    release_slug,
                                    target_sha,
                                ),
                            )
                    self.assertEqual(status, child_status)
                    self.assertEqual(captured.getvalue(), expected_marker)
                    self.assertNotIn("PRIVATE_", captured.getvalue())
                    self.assertFalse(artifact_dir.exists())
                    self.assertEqual(
                        runtime_sentinel.read_bytes(),
                        b"no application lifecycle write\n",
                    )
                    self.assertEqual(
                        {p.name for p in runtime.iterdir()},
                        runtime_entries_before,
                    )
                    if failure == "chmod":
                        bootstrap = Path(bootstrap_record.read_text().strip())
                        self.assertFalse(bootstrap.exists())
                    else:
                        self.assertFalse(bootstrap_record.exists())

    def test_retained_lock_supervisor_preserves_callback_failure_marker(self) -> None:
        """Nested flock callbacks preserve valid markers and fail closed."""

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            supervisor, release_lock, retained_lock, generation_dir = (
                self._install_supervisor_fixture(
                    fixture_root
                )
            )

            def cleanup_fixture() -> None:
                for path in (release_lock, retained_lock):
                    if path.exists() or path.is_symlink():
                        path.unlink()
                if generation_dir.exists() or generation_dir.is_symlink():
                    shutil.rmtree(generation_dir)

            self.addCleanup(cleanup_fixture)
            target_sha = "a" * 40
            run_id = str(os.getpid())
            artifact = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            while artifact.exists() or artifact.is_symlink():
                run_id = str(int(run_id) + 1)
                artifact = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
            release_slug = f"gha-{run_id}-1-{target_sha[:12]}"
            environment = {
                **os.environ,
                "PLATFORM_TEST_RUNTIME": str(fixture_root / "runtime"),
            }
            for variable in (
                "PLATFORM_RELEASE_LOCK_FD",
                "PLATFORM_RELEASE_LOCK_SUPERVISED",
                "PLATFORM_RETAINED_LOAD_LOCK_FD",
                "PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED",
            ):
                environment.pop(variable, None)

            preflight_tool = generation_dir / "platform_release_preflight.sh"
            preflight_tool.chmod(0o755)
            preflight_tool.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
            preflight_tool.chmod(0o555)

            def dispatch() -> tuple[int, str]:
                output = io.StringIO()
                with redirect_stdout(output):
                    status = platform_workflow_remote_dispatch._run_bounded_child(
                        [
                            str(supervisor),
                            target_sha,
                            release_slug,
                            "preflight",
                            str(artifact),
                            "baseline",
                        ],
                        timeout_seconds=20,
                        expected_release_marker=("preflight", release_slug, target_sha),
                    )
                return status, output.getvalue()

            expected_preflight_failure = (
                "RELEASE_DEPLOY schema=1 status=failed class=preflight "
                "phase=preflight reason=preflight_failed "
                f"release_slug={release_slug} source_sha={target_sha}\n"
            )
            with patch.dict(os.environ, environment, clear=True):
                preflight_status, preflight_output = dispatch()
            self.assertEqual(preflight_status, 1)
            self.assertEqual(preflight_output, expected_preflight_failure)
            self.assertNotIn("lock_stage=", preflight_output)

            supervisor_source = supervisor.read_text(encoding="utf-8")
            self.assertEqual(
                supervisor_source.count(
                    '|| fail "production preflight failed"'
                ),
                2,
            )

            original = supervisor.read_text(encoding="utf-8")

            def inject_after_both_locks(body: str) -> None:
                injected = original.replace(
                    "trap cleanup EXIT\n", f"trap cleanup EXIT\n{body}\n", 1
                )
                self.assertNotEqual(injected, original)
                supervisor.chmod(0o755)
                supervisor.write_text(injected, encoding="utf-8")
                supervisor.chmod(0o555)

            # An unhandled callback exit has no trusted marker. The dispatcher
            # must suppress child output while emitting its fixed diagnostic
            # and preserving the nonzero child status.
            inject_after_both_locks("exit 7")
            with patch.dict(os.environ, environment, clear=True):
                missing_status, missing_output = dispatch()
            self.assertEqual(missing_status, 7)
            self.assertEqual(
                missing_output,
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                "reason=missing_marker child_exit=7 observed_bytes=0 "
                "dispatcher_exit=7\n",
            )

            # flock's reserved 73 can also be a callback status. The accepted
            # lock_stage identifies only the call boundary, not a proven holder.
            inject_after_both_locks("exit 73")
            with patch.dict(os.environ, environment, clear=True):
                ambiguous_status, ambiguous_output = dispatch()
            self.assertEqual(ambiguous_status, 1)
            self.assertIn("reason=lock lock_stage=retained_supervise", ambiguous_output)
            self.assertNotIn("held", ambiguous_output)

    def test_candidate_revision_guard_follows_operational_preflight_and_quiesce(self) -> None:
        preflight = (TOOLS_DIR / "platform_release_preflight.sh").read_text(
            encoding="utf-8"
        )
        defer_block = preflight.index(
            'if [[ "$DEFER_ACTIVE_ALEMBIC_REVISION_CHECK" -eq 0 ]]; then'
        )
        current_lookup = preflight.index('ALEMBIC_CURRENT="$(', defer_block)
        self.assertLess(
            preflight.index('DB_CHECK_OUTPUT="$('),
            defer_block,
            "operational DB readiness remains required before revision handling",
        )
        self.assertLess(defer_block, current_lookup)
        self.assertIn(
            '[[ "$ALEMBIC_CURRENT" == "$ALEMBIC_HEAD" ]] || fail',
            preflight[current_lookup:],
            "ordinary preflight must retain strict active-graph parity",
        )

        deploy = (TOOLS_DIR / "platform_release_deploy.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('    --bootstrap-release)', deploy)
        self.assertIn('bootstrap_release="$BOOTSTRAP_RELEASE"', deploy)
        self.assertNotIn('bootstrap_release="$(cd "$TOOLS_DIR/.."', deploy)
        self.assertIn('preflight --app-dir "$APP_DIR" --release "$bootstrap_release"', deploy)
        first_deferred = deploy.index(
            "run_release_preflight_quiet --diagnostic-fd 3"
        )
        first_deferred_option = deploy.index(
            "--defer-active-alembic-revision-check", first_deferred
        )
        first_quiesce = deploy.index("quiesce_runtime_writers", first_deferred_option)
        self.assertLess(first_deferred, first_deferred_option)
        self.assertLess(first_deferred_option, first_quiesce)
        stage = deploy.index('"$INSTALL_TOOL" --stage-only', first_quiesce)
        self.assertLess(first_deferred, first_quiesce)
        self.assertLess(first_quiesce, stage)
        second_deferred = deploy.index(
            "release_preflight --defer-active-alembic-revision-check", stage
        )
        self.assertLess(stage, second_deferred)
        self.assertEqual(
            deploy.count("run_release_preflight_quiet --diagnostic-fd 3"),
            1,
            "only the initial pre-migration gate emits bounded diagnostics",
        )
        self.assertEqual(
            deploy.count("release_preflight --defer-active-alembic-revision-check"),
            1,
            "only the staged pre-migration gate defers active graph parity",
        )

        supervisor = (TOOLS_DIR / "platform_production_deploy_supervisor.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('"$bootstrap_dir/$artifact_slug"', supervisor)
        self.assertIn('"--bootstrap-release", bootstrap_release', supervisor)
        self.assertIn(
            "--allow-legacy-api-web-transport)",
            preflight,
            "the preflight wrapper exposes the renderer's explicit verification mode",
        )
        self.assertIn(
            '"${legacy_api_transport_flag[@]}"',
            preflight,
            "the preflight wrapper forwards the mode only to renderer --verify",
        )
        mode_preflight_return = supervisor.index('if [[ "$deploy_mode" == "preflight" ]]')
        mode_deploy_check = supervisor.index('[[ "$deploy_mode" == "deploy" ]] || fail')
        first_host_preflight = supervisor.index('"$host_tools_dir/platform_release_preflight.sh"')
        defer_mode_check = supervisor.index('if [[ "$deploy_mode" == "deploy" ]]; then')
        second_host_preflight = supervisor.index(
            '"$host_tools_dir/platform_release_preflight.sh"',
            first_host_preflight + 1,
        )
        self.assertLess(defer_mode_check, first_host_preflight)
        self.assertLess(first_host_preflight, mode_preflight_return)
        self.assertLess(mode_preflight_return, mode_deploy_check)
        self.assertLess(mode_deploy_check, second_host_preflight)
        self.assertIn(
            'active_revision_preflight_flag=(--defer-active-alembic-revision-check)',
            supervisor,
        )
        self.assertIn(
            '"${active_revision_preflight_flag[@]}"',
            supervisor[ first_host_preflight : mode_preflight_return ],
        )
        first_preflight_region = supervisor[first_host_preflight:second_host_preflight]
        second_preflight_region = supervisor[second_host_preflight:]
        self.assertIn(
            'legacy_api_transport_preflight_flag=(--allow-legacy-api-web-transport)',
            supervisor,
        )
        self.assertIn('"${legacy_api_transport_preflight_flag[@]}"', first_preflight_region)
        self.assertIn(
            '"${legacy_api_transport_preflight_flag[@]}"',
            second_preflight_region,
            "both supervisor preflights precede the candidate installer",
        )
        candidate_deploy = (TOOLS_DIR / "platform_release_deploy.sh").read_text()
        candidate_preflight_start = candidate_deploy.index("release_preflight() {")
        candidate_preflight_end = candidate_deploy.index("\n}\n", candidate_preflight_start)
        candidate_preflight_function = candidate_deploy[
            candidate_preflight_start:candidate_preflight_end
        ]
        self.assertIn(
            '"${legacy_api_transport_flag[@]}"',
            candidate_preflight_function,
        )
        pre_normalization_check = candidate_deploy.index(
            "run_release_preflight_quiet --diagnostic-fd 3"
        )
        migration_gate = candidate_deploy.index(
            "release_preflight --defer-active-alembic-revision-check",
            pre_normalization_check + 1,
        )
        self.assertIn(
            "--defer-active-alembic-revision-check",
            candidate_deploy[pre_normalization_check:migration_gate],
        )
        strict_post_smoke = candidate_deploy.rfind("  release_preflight\n")
        self.assertIn(
            "--allow-legacy-api-web-transport",
            candidate_deploy[pre_normalization_check:migration_gate],
        )
        self.assertIn(
            "--allow-legacy-api-web-transport",
            candidate_deploy[migration_gate:strict_post_smoke],
        )
        self.assertNotIn(
            "--allow-legacy-api-web-transport",
            candidate_deploy[strict_post_smoke:],
        )
        service_installer = (TOOLS_DIR / "platform_install_systemd_units.sh").read_text()
        self.assertIn(
            '"$TRUSTED_C_TOOLS_DIR/platform_prepare_service_user.sh"',
            service_installer,
        )
        self.assertIn(
            '"$TRUSTED_C_TOOLS_DIR/platform_install_logging.sh"',
            service_installer,
        )
        self.assertIn("  --apply", service_installer)
        self.assertIn(
            "--defer-active-alembic-revision-check",
            supervisor[second_host_preflight:],
        )

        alembic = (TOOLS_DIR / "platform_run_alembic.sh").read_text(
            encoding="utf-8"
        )
        candidate_transaction_check = alembic.index(
            'candidate_root="$(readlink -f -- "$PLATFORM_ROOT_DIR"'
        )
        deferred_preflight = alembic.index(
            "--defer-active-alembic-revision-check"
        )
        stop = alembic.index(
            "run_systemctl stop deadlock-api deadlock-worker deadlock-web"
        )
        candidate_helper_check = alembic.index(
            'migration_guard="$PLATFORM_ROOT_DIR/tools/platform_release_migration_guard.py"'
        )
        guard_execution = alembic.index(
            '"$PLATFORM_PYTHON_BIN" -I -B "$migration_guard"',
            candidate_helper_check,
        )
        recovery = alembic.index(
            '"$PLATFORM_PYTHON_BIN" "$recovery_tool"', guard_execution
        )
        migration = alembic.index('exec "$PLATFORM_PYTHON_BIN" -m alembic', recovery)
        self.assertLess(deferred_preflight, stop)
        self.assertLess(candidate_transaction_check, candidate_helper_check)
        self.assertLess(candidate_helper_check, stop)
        self.assertLess(stop, guard_execution)
        self.assertLess(guard_execution, recovery)
        self.assertLess(recovery, migration)
        self.assertIn('migration_guard_args+=(--allow-empty-database)', alembic)

    def test_production_env_contract_matches_runtime_policy(self) -> None:
        example = (REPO_ROOT / "platform/.env.platform.example").read_text()
        preflight = (REPO_ROOT / "platform/tools/platform_release_preflight.sh").read_text()
        operations = (REPO_ROOT / "platform/docs/operations-runbook.md").read_text()
        self.assertIn("127.0.0.1:5432/platformdb", example)
        self.assertNotIn("127.0.0.1:6432", example)
        self.assertIn('root:root 0600', preflight)
        self.assertIn("directly to PostgreSQL", operations)

    def test_security_workflow_invokes_all_canonical_required_gates(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-security.yml").read_text()
        privileged = workflow_job(workflow, "backend-privileged")
        integration = workflow_job(workflow, "backend-integration")

        self.assertNotRegex(workflow, r"^\s{4}paths(?:-ignore)?:")
        self.assertIn("merge_group:", workflow)
        self.assertIn("platform_ci_classifier.py", workflow)
        self.assertIn("classifier-manifest.json", workflow)
        self.assertIn("if: ${{ always() }}", workflow)
        self.assertIn("docs:", workflow)
        self.assertIn("platform_verify.py docs", workflow)
        for gate_id in (
            "backend",
            "python-quality",
            "security",
            "migration",
            "docs",
            "web-quality",
            "web-hermetic",
        ):
            self.assertIn(f"platform_verify.py {gate_id}", workflow)
        self.assertIn(
            "platform_early_change_checks.py --contour verification-contract",
            workflow,
        )
        early_checks = (
            REPO_ROOT / "platform/tools/platform_early_change_checks.py"
        ).read_text(encoding="utf-8")
        self.assertIn('str(PLATFORM_ROOT / "tools/platform_verify.py")', early_checks)
        self.assertIn("args.contour,", early_checks)
        self.assertIn('command.extend(["--prioritize", *modules])', early_checks)
        self.assertIn("DOCS_RESULT", workflow)
        self.assertIn('github.event_name == \'workflow_dispatch\'', workflow)
        self.assertIn("runtime_sensitive", workflow)
        self.assertIn("platform_verify.py release-runtime", workflow)
        self.assertIn("runs-on: ubuntu-24.04", privileged)
        self.assertIn("runs-on: ubuntu-latest", integration)
        self.assertIn("Check isolated synthetic PostgreSQL 16 prerequisites", privileged)
        self.assertIn('pg_config_path="$(command -v pg_config)"', privileged)
        self.assertIn('pg_config_version="$("$pg_config_path" --version)"', privileged)
        for postgres_binary in (
            "postgres", "initdb", "pg_ctl", "pg_dump", "pg_restore", "psql",
            "createdb", "dropdb",
        ):
            self.assertIn(postgres_binary, privileged)
        self.assertIn("pg_trgm.control", privileged)
        self.assertIn('GITHUB_SHA="$GITHUB_SHA"', privileged)
        self.assertIn("platform/ci-backend", privileged)
        self.assertIn("release-runtime-real:", workflow)
        self.assertIn("name: Conditional release runtime fixture", workflow)
        self.assertIn("name: Trusted dev immutable release runtime", workflow)
        self.assertIn("platform_build_release.sh", workflow)
        self.assertIn("platform_release_build_diagnostics.py", workflow)
        self.assertIn("RELEASE_RUNTIME_BUILD_DIAGNOSTIC", workflow)
        self.assertIn("canonical_builder_rc", workflow)
        self.assertIn("parser_rc", workflow)
        self.assertIn("consistency", workflow)
        self.assertIn("diagnostic_sanitizer", workflow)
        self.assertIn("platform_release_phase_telemetry.py", workflow)
        self.assertIn('PLATFORM_RELEASE_PHASE_LOG=\"$marker_log\"', workflow)
        real = workflow_job(workflow, "release-runtime-real")
        self.assertIn("name: Trusted dev immutable release runtime", real)
        self.assertIn("github.event_name == 'push'", real)
        self.assertIn("github.event_name == 'workflow_dispatch'", real)
        self.assertIn("github.ref == 'refs/heads/dev'", real)
        self.assertIn("github.event.pull_request.base.ref == 'dev'", real)
        self.assertIn(
            "github.event.pull_request.base.repo.full_name == github.repository",
            real,
        )
        self.assertIn(
            "github.event.pull_request.head.repo.full_name == github.repository",
            real,
        )
        self.assertIn("github.event.pull_request.base.sha", real)
        self.assertIn("github.event.pull_request.head.sha", real)
        self.assertIn("parents != [target, base_sha, head_sha]", real)
        self.assertLess(
            real.index("Bind same-repository PR merge tree before runtime build"),
            real.index("Run canonical immutable release builder on trusted dev"),
        )
        self.assertIn("permissions:\n      contents: read", real)
        self.assertNotIn("environment:", real)
        self.assertNotIn("secrets.", real)
        finalizer = workflow_job(workflow, "status-final")
        self.assertIn("same_repository_dev_pr", finalizer)
        self.assertIn('event_name == "push"', finalizer)
        self.assertIn('event_name == "workflow_dispatch"', finalizer)
        self.assertIn('os.environ.get("WORKFLOW_REF") == "refs/heads/dev"', finalizer)
        self.assertIn('os.environ.get("PR_BASE_REF") == "dev"', finalizer)
        self.assertIn("deployable_full_dev_push = (", finalizer)
        self.assertIn("or deployable_full_dev_push", finalizer)
        runtime_requirement = finalizer.split("requires_release_runtime = (", 1)[1].split(")", 1)[0]
        for condition in (
            "baseline_mode",
            "runtime_sensitive",
            'raw_fallback == "true"',
            "deployable_full_dev_push",
        ):
            self.assertIn(condition, runtime_requirement)
        self.assertIn("or raw_fallback == \"true\"", finalizer)
        self.assertIn(
            "requires_real_release_runtime = baseline_mode or (",
            finalizer,
        )
        self.assertIn(
            '(runtime_sensitive or raw_fallback == "true") and trusted_real_event',
            finalizer,
        )
        self.assertNotIn("outputs.deployable", real)
        self.assertIn('real_runtime_result != "success"', finalizer)
        self.assertIn("builder_started=0", real)
        self.assertIn("local builder_run_ready=0", real)
        self.assertIn(
            'if (( builder_started == 1 )) && [[ -n "$canonical_rc" ]]',
            real,
        )
        self.assertIn('--marker-log "$marker_log"', real)
        self.assertNotIn('diagnostic_parser --marker-log "$build_log"', real)
        self.assertNotIn("--" + "log", real)
        self.assertIn('/usr/bin/install -o root -g root -m 0600 /dev/null "$marker_log"', real)
        self.assertIn(
            "if (( builder_run_ready == 1 && parser_rc != 0 )); then",
            real,
        )
        self.assertIn("reason=builder_not_started", real)
        self.assertNotIn("tee", real)
        self.assertNotIn('cat "$build_log"', real)
        self.assertNotIn("BASH_COMMAND", real)
        self.assertIn("platform_release_artifact_size_projection.py", real)
        self.assertIn('--repository "$GITHUB_REPOSITORY"', real)
        size_projection_helper = (
            REPO_ROOT / "platform/tools/platform_release_artifact_size_projection.py"
        ).read_text()
        self.assertIn("--extract-bootstrap-to", size_projection_helper)
        self.assertIn('public_projection_dir_id="$(stat -c \'%d:%i\' -- "$public_projection_dir" 2>/dev/null)"', real)
        self.assertIn('"$output_dir_id" != "$public_projection_dir_id"', real)
        self.assertIn('"${runner_uid}:${runner_gid}:700:2:directory"', real)
        self.assertIn("Upload evidence-only release size projection", real)
        self.assertIn("path: ${{ steps.real-runtime-build.outputs.projection_path }}", real)
        self.assertIn("if: ${{ success() }}", real)
        self.assertIn("retention-days: 14", real)
        placeholder_setup = real[
            real.index('public_projection_path="$public_projection_dir/measurement.json"') :
            real.index('disk_before_bytes="$(free_bytes)"')
        ]
        self.assertIn(
            '== "$(id -u):$(id -g):600:1:regular empty file"',
            placeholder_setup,
        )
        self.assertIn(
            '&& "$output_metadata" != "${runner_uid}:${runner_gid}:600:1:regular empty file"',
            real,
        )
        upload_start = real.index("- name: Upload evidence-only release size projection")
        upload_end = real.index("- name: Remove exact release size projection temporary directory", upload_start)
        upload_step = real[upload_start:upload_end]
        self.assertNotIn("release_archive", upload_step)
        self.assertNotIn("canonical-builder.log", upload_step)
        self.assertIn("if: ${{ always() }}", real[upload_end:])
        public_cleanup = real[upload_end:]
        self.assertIn('PROJECTION_DIR_ID: ${{ steps.real-runtime-build.outputs.projection_dir_id }}', public_cleanup)
        self.assertIn('"$(stat -c \'%d:%i\' -- "$projection_dir")" == "$PROJECTION_DIR_ID"', public_cleanup)
        self.assertIn('"$(stat -c \'%u:%g:%a:%h:%F\' -- "$projection_dir")" == "$(id -u):$(id -g):700:2:directory"', public_cleanup)
        self.assertIn("local cleanup_stage=none", real)
        self.assertIn("local cleanup_predicate=none", real)
        self.assertIn('if [[ "$cleanup_stage" == "none" ]]; then', real)
        self.assertIn('cleanup_predicate="$predicate"', real)
        for cleanup_predicate in (
            "source_file",
            "source_metadata",
            "destination_file",
            "directory_type",
            "directory_metadata",
            "directory_identity",
            "destination_metadata",
            "install_failed",
            "copied_size",
            "content_mismatch",
        ):
            self.assertIn(f"mark_cleanup_failure projection_copy {cleanup_predicate}", real)
        for cleanup_predicate in (
            "remove_failed",
            "identity_mismatch",
            "unexpected_entry",
            "residual_entry",
        ):
            self.assertIn(f"mark_cleanup_failure release_root_remove {cleanup_predicate}", real)
        for cleanup_predicate in ("free_value_invalid", "minimum_not_met"):
            self.assertIn(f"mark_cleanup_failure disk_floor {cleanup_predicate}", real)
        self.assertIn("mark_cleanup_failure projection_copy", real)
        self.assertIn("mark_cleanup_failure release_root_remove", real)
        self.assertIn("mark_cleanup_failure disk_floor", real)
        self.assertIn("predicate=%s", real)
        self.assertIn('sudo -n /usr/bin/test -f "$size_projection_path"', real)
        self.assertIn('sudo -n /usr/bin/test ! -L "$size_projection_path"', real)
        self.assertIn('!= "0:0:600:1:regular file"', real)
        self.assertIn("reason=cleanup stage=%s", real)
        self.assertIn(
            "reason=cleanup stage=%s predicate=%s disk_after_bytes=%s min_free_bytes=%s",
            real,
        )
        self.assertIn(
            "reason=cleanup stage=%s predicate=%s disk_after_bytes=unknown min_free_bytes=%s",
            real,
        )
        cleanup_step = self._workflow_step_run(
            workflow, "Remove exact release size projection temporary directory"
        )
        self.assertIn('== "$(id -u):$(id -g):600:1:regular empty file"', cleanup_step)
        self.assertIn('== "$(id -u):$(id -g):600:1:regular file"', cleanup_step)
        self.assertLess(public_cleanup.index('"$PROJECTION_DIR_ID"'), public_cleanup.index('rm -- "$projection_file"'))

        # Exercise the exact setup and always-cleanup shell bodies against both
        # zero-byte failure placeholders and completed JSON projections.
        # runuser must traverse the fixture root to prove the child file itself
        # stays private; TMPDIR can be a root-only task scratch directory.
        with tempfile.TemporaryDirectory(
            prefix="release-size-placeholder-", dir="/tmp"
        ) as temporary:
            temp_root = Path(temporary)
            temp_root.chmod(0o755)
            private_source_dir = temp_root / "root-private-source"
            private_source_dir.mkdir(mode=0o700)
            private_source = private_source_dir / "size-projection.json"
            private_source.write_text("{}\n", encoding="ascii")
            private_source.chmod(0o600)
            self.assertIsNotNone(shutil.which("runuser"))
            runner_probe = subprocess.run(
                [
                    "runuser",
                    "-u",
                    "nobody",
                    "--",
                    "/usr/bin/test",
                    "-f",
                    str(private_source),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(runner_probe.returncode, 0)
            projection_dir = temp_root / "setup"
            projection_dir.mkdir(mode=0o700)
            # The extracted body starts after the workflow's shell-local
            # runner_temp assignment; give it explicit synthetic step inputs.
            runner_temp = temp_root / "runner-temp"
            runner_temp.mkdir(mode=0o700)
            github_output = temp_root / "setup-output"
            github_output.touch(mode=0o600)
            setup_result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + placeholder_setup],
                env={
                    **os.environ,
                    "public_projection_dir": str(projection_dir),
                    "runner_temp": str(runner_temp),
                    "GITHUB_RUN_ID": "123",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_OUTPUT": str(github_output),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(setup_result.returncode, 0, setup_result.stderr)
            placeholder = projection_dir / "measurement.json"
            self.assertEqual(placeholder.read_bytes(), b"")
            self.assertEqual(
                subprocess.check_output(
                    ["stat", "-c", "%F", "--", str(placeholder)], text=True
                ).strip(),
                "regular empty file",
            )
            reuse_dir = runner_temp / "platform-release-reuse-123-1"
            self.assertTrue(reuse_dir.is_dir())
            reuse_metadata = subprocess.check_output(
                ["stat", "-c", "%u:%g:%a:%h:%F", "--", str(reuse_dir)],
                text=True,
            ).strip()
            self.assertEqual(
                reuse_metadata,
                f"{os.geteuid()}:{os.getegid()}:700:2:directory",
            )
            reuse_dir_id = subprocess.check_output(
                ["stat", "-c", "%d:%i", "--", str(reuse_dir)], text=True
            ).strip()
            self.assertEqual(
                github_output.read_text(encoding="utf-8").splitlines(),
                [
                    f"reuse_artifact_dir={reuse_dir}",
                    f"reuse_artifact_dir_id={reuse_dir_id}",
                ],
            )

            cleanup_body = self._workflow_step_run(
                real, "Remove exact release size projection temporary directory"
            )
            for projection_bytes in (b"", b'{"evidence_only":true}\n'):
                candidate = temp_root / "platform-release-size-123-1"
                candidate.mkdir(mode=0o700)
                projection_file = candidate / "measurement.json"
                projection_file.write_bytes(projection_bytes)
                projection_file.chmod(0o600)
                candidate_id = subprocess.check_output(
                    ["stat", "-c", "%d:%i", "--", str(candidate)], text=True
                ).strip()
                cleanup_result = subprocess.run(
                    ["bash", "-c", cleanup_body],
                    env={
                        **os.environ,
                        "RUNNER_TEMP": str(temp_root),
                        "PROOF_RUN_ID": "123",
                        "PROOF_RUN_ATTEMPT": "1",
                        "PROJECTION_DIR_ID": candidate_id,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(cleanup_result.returncode, 0, cleanup_result.stderr)
                self.assertFalse(candidate.exists())
        self.assertLess(
            real.index("diagnostic_parser"),
            real.index('/bin/rm -rf -- "$release_root"'),
        )
        self.assertEqual(real.count("canonical_builder_rc=$?"), 1)
        self.assertLess(
            real.index("canonical_builder_rc=$?"),
            real.index("archive_candidates"),
        )
        sanitizer_scripts = re.findall(
            r"<<'PY'\n(?P<script>.*?)\n\s*PY\n",
            real,
            re.DOTALL,
        )
        sanitizer = next(
            (script for script in sanitizer_scripts if "RELEASE_BUILD_DIAGNOSTIC" in script),
            None,
        )
        self.assertIsNotNone(sanitizer)
        sanitizer = textwrap.dedent(sanitizer)
        passed_marker = (
            "RELEASE_BUILD_DIAGNOSTIC schema=1 phase=complete status=passed "
            "reason=ok cleanup=passed "
            f"source_sha={'a' * 40} artifact_sha256={'b' * 64}"
        )
        failed_marker = (
            "RELEASE_BUILD_DIAGNOSTIC schema=1 phase=complete status=failed "
            "reason=build_failed cleanup=passed failed_phase=web-build"
        )
        for marker, canonical_rc, expected_rc in (
            (passed_marker, "0", 0),
            (failed_marker, "3", 0),
            (passed_marker, "3", 1),
            (passed_marker, "", 1),
        ):
            with self.subTest(canonical_rc=canonical_rc, marker=marker):
                sanitized = subprocess.run(
                    ["/usr/bin/python3", "-I", "-", marker, canonical_rc, "0"],
                    input=sanitizer,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(sanitized.returncode, expected_rc, sanitized.stderr)
                self.assertIn(
                    f"canonical_builder_rc={canonical_rc or 'unknown'}", sanitized.stdout
                )
        for name, source_sha, expected_rc in (
            ("source-64", "c" * 64, 0),
            ("source-39", "a" * 39, 1),
            ("source-41", "a" * 41, 1),
            ("source-63", "a" * 63, 1),
            ("source-65", "a" * 65, 1),
            ("source-uppercase", "A" * 40, 1),
        ):
            with self.subTest(source_sha=name):
                marker = passed_marker.replace(
                    "source_sha=" + "a" * 40,
                    "source_sha=" + source_sha,
                )
                sanitized = subprocess.run(
                    ["/usr/bin/python3", "-I", "-", marker, "0", "0"],
                    input=sanitizer,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(sanitized.returncode, expected_rc, sanitized.stderr)
                self.assertIn(
                    "phase=complete" if expected_rc == 0 else "phase=unknown",
                    sanitized.stdout,
                )
        late_validation = subprocess.run(
            ["/usr/bin/python3", "-I", "-", passed_marker, "0", "0"],
            input=sanitizer,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(late_validation.returncode, 0, late_validation.stderr)
        self.assertIn("canonical_builder_rc=0", late_validation.stdout)

        for reject_reason, expected_rc in (("sequence", 1), ("https://example.invalid", 1)):
            with self.subTest(reject_reason=reject_reason):
                parser_rejection = subprocess.run(
                    [
                        "/usr/bin/python3",
                        "-I",
                        "-",
                        "RELEASE_BUILD_DIAGNOSTIC schema=1 phase=unknown status=failed "
                        f"reason=build_failed cleanup=unknown reject_reason={reject_reason}",
                        "2",
                        "1",
                    ],
                    input=sanitizer,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(parser_rejection.returncode, expected_rc)
                self.assertIn("reject_reason=", parser_rejection.stdout)
                self.assertNotIn("https://example.invalid", parser_rejection.stdout)

        run_scripts = []
        for run_match in re.finditer(r"^        run: \|\n", real, re.MULTILINE):
            run_lines = []
            for line in real[run_match.end():].splitlines():
                if line and not line.startswith("          "):
                    break
                run_lines.append(line[10:] if line.startswith("          ") else "")
            run_scripts.append("\n".join(run_lines))
        run_script = next(
            (script for script in run_scripts if "cleanup() {" in script),
            None,
        )
        self.assertIsNotNone(run_script)
        cleanup_start = run_script.index("cleanup() {")
        cleanup_end = run_script.index("\ntrap cleanup EXIT", cleanup_start)
        cleanup_script = run_script[cleanup_start:cleanup_end]
        with tempfile.TemporaryDirectory() as temporary:
            cleanup_fixture = f"""#!/usr/bin/env bash
set -u
runner_temp={temporary!r}
RUNNER_TEMP={temporary!r}
min_free_bytes=1
failure_reason=python_environment_failed
release_root=""
release_root_id=""
artifact_sha256=""
disk_before_bytes=""
disk_after_bytes=""
build_log=""
marker_log=""
canonical_builder_rc=""
builder_started=0
diagnostic_parser=/no/such/parser
size_projection_path=""
public_projection_dir=""
public_projection_path=""
projection_ready=0
{cleanup_script}
free_bytes() {{ printf '9999999999\\n'; }}
set +e
false
cleanup
"""
            prebuilder = subprocess.run(
                ["/bin/bash"],
                input=cleanup_fixture,
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
        self.assertEqual(prebuilder.returncode, 1, prebuilder.stderr)
        self.assertIn(
            "RELEASE_RUNTIME_BUILD_DIAGNOSTIC schema=1 canonical_builder_rc=unknown parser_rc=127 phase=unknown status=failed reason=build_failed",
            prebuilder.stdout,
        )
        self.assertNotIn("diagnostic_parser", prebuilder.stdout)
        self.assertNotIn(temporary, prebuilder.stdout)
        with tempfile.TemporaryDirectory() as builder_temporary:
            builder_log = Path(builder_temporary) / "canonical-builder.log"
            builder_log.write_text("builder output is private\n")
            builder_run = cleanup_fixture.replace(temporary, builder_temporary).replace(
                'build_log=""\nmarker_log=""\ncanonical_builder_rc=""\nbuilder_started=0',
                f'build_log={str(builder_log)!r}\n'
                f'marker_log={str(Path(builder_temporary) / "missing-phase.log")!r}\n'
                'canonical_builder_rc=0\nbuilder_started=1',
            )
            builder_parser_failure = subprocess.run(
                ["/bin/bash"],
                input=builder_run,
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                builder_parser_failure.returncode,
                1,
                builder_parser_failure.stderr,
            )
            self.assertIn(
                "RELEASE_RUNTIME_BUILD schema=1 status=failed reason=diagnostic_parser",
                builder_parser_failure.stdout,
            )
        builder = (REPO_ROOT / "platform/tools/platform_build_release.sh").read_text()
        self.assertIn("RELEASE_BUILD_PHASE", builder)
        for phase in (
            "canonical-preflight",
            "node-runtime",
            "source-stage",
            "web-dependencies",
            "live-qa-runtime",
            "python-wheelhouse",
            "dependency-baseline",
            "web-build",
            "release-metadata",
            "artifact-promote",
            "artifact-validate",
            "cleanup",
            "complete",
        ):
            self.assertIn(phase, builder)
        self.assertNotIn("BASH_COMMAND", builder)
        self.assertIn("needs['release-runtime-real'].result", workflow)

    def test_server_diagnostics_have_github_dispatch_contours(self) -> None:
        for workflow_name in (
            "platform-media-migration-diagnostics.yml",
            "platform-production-content-diagnostics.yml",
            "platform-production-diagnostics.yml",
            "platform-live-launch.yml",
            "platform-live-user-qa.yml",
        ):
            with self.subTest(workflow=workflow_name):
                workflow = (REPO_ROOT / ".github/workflows" / workflow_name).read_text()
                self.assertIn("workflow_dispatch:", workflow)

    def test_external_public_load_keeps_measurement_outside_origin(self) -> None:
        retired_production_workflow = (
            REPO_ROOT
            / ".github/workflows/platform-production-retained-load-matrix.yml"
        )
        self.assertFalse(
            retired_production_workflow.exists()
        )
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-external-load.yml"
        ).read_text()
        external_client = (
            REPO_ROOT / "platform/tools/platform_external_load.py"
        ).read_text()
        fixture = (
            REPO_ROOT / "platform/tools/platform_prepare_external_vote_fixture.py"
        ).read_text()
        supervisor = (
            REPO_ROOT / "platform/tools/platform_production_external_fixture_qa.sh"
        ).read_text()
        observer = (
            REPO_ROOT / "platform/tools/platform_external_load_observer.py"
        ).read_text()
        remote_dispatch = (
            REPO_ROOT / "platform/tools/platform_workflow_remote_dispatch.py"
        ).read_text()

        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("RUN-PRODUCTION-EXTERNAL-LOAD", workflow)
        self.assertIn("external-vote", workflow)
        self.assertIn("platform_load.py", workflow)
        self.assertIn("profile_id", workflow)
        self.assertIn("platform_external_load_observer.py", supervisor)
        self.assertIn("export PYTHONDONTWRITEBYTECODE=1", supervisor)
        self.assertIn(
            '"$QA_PYTHON" -B "$TOOLS_DIR/platform_prepare_external_vote_fixture.py"',
            supervisor,
        )
        self.assertIn('"$QA_PYTHON" -B "${observer_args[@]}"', supervisor)
        self.assertNotIn(
            '"$QA_PYTHON" "$TOOLS_DIR/platform_prepare_external_vote_fixture.py"',
            supervisor,
        )
        self.assertNotIn('"$QA_PYTHON" "${observer_args[@]}"', supervisor)
        self.assertIn(
            'platform_workflow_input_guard.py" \\\n  control-email-json-stdin)',
            supervisor,
        )
        self.assertIn('EXTERNAL_CONFIRMATION="RUN-PRODUCTION-EXTERNAL-LOAD"', supervisor)
        self.assertIn(
            "External-load fixture requires an approved confirmation.", supervisor
        )
        self.assertIn('LIFECYCLE_PROFILE="tournament-lifecycle-10k-v1"', supervisor)
        self.assertIn('LIFECYCLE_KIND="tournament_lifecycle_10k_v1"', supervisor)
        self.assertIn('LIFECYCLE_CONFIRMATION="RUN-PRODUCTION-TOURNAMENT-LIFECYCLE-10K"', supervisor)
        self.assertIn('"$EXTERNAL_CONFIRMATION:external_load"', supervisor)
        self.assertIn('"$LIFECYCLE_CONFIRMATION:$LIFECYCLE_KIND") return 0 ;;', supervisor)

        def shell_commands(source: str) -> str:
            # Ignore line wrapping and indentation, preserve command boundaries.
            unwrapped = re.sub(r"\\\n[ \t]*", "", source)
            return "\n".join(line.strip() for line in unwrapped.splitlines())

        # Any lifecycle field requires the entire typed tuple. Only the
        # legacy external-vote profile may reach the fallback branch.
        self.assertIn(
            'if [[ "$profile" == "$LIFECYCLE_PROFILE" || "$fixture_kind" == "$LIFECYCLE_KIND" '
            '|| "$confirmation" == "$LIFECYCLE_CONFIRMATION" ]]; then\n'
            '[[ "$profile" == "$LIFECYCLE_PROFILE" && "$fixture_kind" == "$LIFECYCLE_KIND" '
            '&& "$confirmation" == "$LIFECYCLE_CONFIRMATION" && "$concurrency" == "20" '
            '&& "$external_vote_tournament_count" == "20" && "$external_vote_users_per_tournament" == "500" '
            '&& "$timeout_diagnostics" == "false" && -z "$fixture_schedule" '
            '&& -n "$run_attempt" && -n "$input_handoff_sha256" ]] || exit 2\n'
            'elif [[ "$profile" != "external-vote" ]]; then\n'
            'echo "External-load fixture profile is unsupported." >&2\nexit 1\nfi',
            shell_commands(supervisor),
        )
        self.assertIn(
            'fixture_source_binding_args+=(--lifecycle "$run_id" "$run_attempt" "$input_handoff_sha256")',
            supervisor,
        )
        self.assertIn(
            'elif [[ "$private_ready" == "1" ]]; then\nfixture_stdin="$control_email"\n'
            'fixture_source_binding_args+=(--private-ready "$run_id" "$run_attempt" "$input_handoff_sha256")\nfi',
            shell_commands(supervisor),
        )
        self.assertIn('[[ "$run_attempt" == "1" && -n "$input_handoff_sha256" ]] || {', supervisor)
        self.assertIn(
            'if [[ "$private_ready" != "1" ]]; then\n'
            'install -d -o root -g root -m 0700 "$external_vote_root"\nfi',
            shell_commands(supervisor),
        )
        self.assertLess(supervisor.index("validate_fixture_confirmation || exit 1"),
                        supervisor.index('fixture_source_binding_args+=(--private-ready'))
        self.assertIn('if [[ "$qa_status" == "0" ]]; then\n: > "$external_vote_ready"', shell_commands(supervisor))
        self.assertIn('printf \'%s\\n\' "$supervisor_status" > "$supervisor_exit_path"', supervisor)
        self.assertNotIn("platform_external_tournament_lifecycle", supervisor)
        self.assertNotIn("--mode external-tournament-lifecycle", supervisor)
        self.assertNotIn('--mode read-mix', supervisor)
        self.assertNotIn('--mode write-burst', supervisor)
        self.assertIn("observer_deadline=$(( $(date +%s) + 10800 ))", supervisor)
        self.assertNotIn("ControlMaster auto", workflow)
        self.assertNotIn("ControlPersist 15m", workflow)
        self.assertIn("'  ControlMaster no'", workflow)
        self.assertIn("'  ControlPersist no'", workflow)
        self.assertIn("'  ControlPath none'", workflow)
        self.assertNotIn(
            'control_path="/tmp/old-sparky-external-load-ssh-setup-$GITHUB_RUN_ID"',
            workflow,
        )
        self.assertNotIn(
            'control_path="/tmp/old-sparky-external-load-ssh-finalize-$GITHUB_RUN_ID"',
            workflow,
        )
        self.assertIn("Remove fixture-setup SSH material", workflow)
        self.assertIn("Remove finalizer SSH material", workflow)
        self.assertIn("platform_workflow_remote_dispatch.py", workflow)
        self.assertIn(
            'EXTERNAL_HELPER = ACTIVE_TOOLS_DIR / "platform_production_external_fixture_qa.sh"',
            remote_dispatch,
        )
        self.assertNotIn(
            'CLEANUP_HELPER = ACTIVE_TOOLS_DIR / "platform_production_retained_load_cleanup_qa.sh"',
            remote_dispatch,
        )
        self.assertIn(
            'RETAINED_LOAD_CLEANUP_HELPER_NAME = "platform_production_retained_load_cleanup_qa.sh"',
            remote_dispatch,
        )
        self.assertIn(
            'DEPLOY_HELPER = ACTIVE_TOOLS_DIR / "platform_production_deploy_supervisor.sh"',
            remote_dispatch,
        )
        self.assertIn('retained-cleanup-exports', remote_dispatch)
        deploy_supervisor = DEPLOY_SUPERVISOR.read_text()
        self.assertIn('case "$deploy_mode" in', deploy_supervisor)
        self.assertIn('case "$runtime_profile" in', deploy_supervisor)
        self.assertIn('[[ "$target_sha" =~ ^[0-9a-f]{40}$ ]]', deploy_supervisor)
        self.assertIn(
            '[[ "$release_slug" =~ ^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}$ ]]',
            deploy_supervisor,
        )
        self.assertNotIn('echo \'{"ok":true,"fixture_absent":true}\'', workflow)
        cleanup_supervisor = (
            REPO_ROOT
            / "platform/tools/platform_production_retained_load_cleanup_qa.sh"
        ).read_text()
        self.assertIn(
            'platform_workflow_input_guard.py" \\\n  control-email-json-stdin)',
            cleanup_supervisor,
        )
        self.assertIn('PLATFORM_ROOT="$RUNTIME_ROOT/current"', supervisor)
        self.assertIn('PLATFORM_ROOT="$RUNTIME_ROOT/current"', cleanup_supervisor)
        self.assertIn('QA_PYTHON="$RUNTIME_ROOT/shared/venv/bin/python"', supervisor)
        self.assertIn('QA_PYTHON="$RUNTIME_ROOT/shared/venv/bin/python"', cleanup_supervisor)
        self.assertNotIn("TRUSTED_REPO_ROOT", supervisor)
        self.assertNotIn("TRUSTED_REPO_ROOT", cleanup_supervisor)
        self.assertIn(
            "for candidate_profile in read-mix write-burst external-vote",
            cleanup_supervisor,
        )
        self.assertIn(
            '[[ "$recovery_profile" == "external-vote" ]] && (( profile_count == 1 ))',
            cleanup_supervisor,
        )
        commands = shell_commands(cleanup_supervisor)
        self.assertIn(
            'if [[ "$private_attempt" == "1" || -f "$run_root/lifecycle-attempt.json" || ! -e "$run_root" '
            '|| -e "$run_root/external-vote" || -L "$run_root/external-vote" ]]; then\n'
            '# A release lock alone cannot exclude a reparented observer or setup child.\n'
            '"$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_abort_retained_load.py" '
            '--verify-no-active-run "$load_run_id" >/dev/null || exit 1\nfi',
            commands,
        )
        self.assertIn(
            'if [[ -d "$run_root/external-vote" && "$profile_count" != "1" ]]; then\nexit 1\nfi',
            commands,
        )
        self.assertIn(
            'if [[ "$private_attempt" == "1" ]]; then\nrun_external_vote_recovery\n'
            'if [[ -f "$private_empty" && ! -L "$private_empty" ]]; then\npartial_root=1\nfi\n'
            'elif (( profile_count == 1 )) && [[ "$recovery_profile" == "external-vote" '
            '&& -f "$run_root/lifecycle-attempt.json" ]]; then\n'
            'rm -f -- "$run_root/lifecycle-empty.json"\nrun_external_vote_recovery\n'
            'if [[ -f "$run_root/lifecycle-empty.json" && ! -L "$run_root/lifecycle-empty.json" ]]; then\n'
            'partial_root=1\nfi\n'
            'elif (( profile_count == 0 )); then\n[[ ! -e "$run_root/lifecycle-attempt.json" '
            '&& ! -e "$run_root/control.json" && ! -e "$run_root/event-triggered.json" '
            '&& ! -e "$run_root/matrix-summary.json" && ! -e "$run_root/diagnostic-abort-binding.json" '
            '&& ${#summaries[@]} == 0 ]] || exit 1\n'
            '"$SYSTEM_PYTHON" -I -B "$TOOLS_DIR/platform_abort_retained_load.py" '
            '--verify-no-active-run "$load_run_id" >/dev/null || exit 1',
            commands,
        )
        self.assertIn(
            'recovery_profile="external-vote"\nrun_external_vote_recovery\n'
            '[[ -f "$partial_empty" && ! -L "$partial_empty" ]] || exit 1\n'
            'partial_root=1\nfi\nif (( partial_root == 1 )); then',
            commands,
        )
        self.assertIn(
            'if (( profile_count == 1 )) && [[ "$private_attempt" == "0" && ! -f "$run_root/lifecycle-attempt.json" ]]; then\n'
            'run_external_vote_recovery\nfi',
            commands,
        )
        recovery = (REPO_ROOT / "platform/tools/platform_recover_retained_report.py").read_text()
        self.assertIn('_require_private((private is not None) == (private_intent is not None))', recovery)
        self.assertIn('PreprodTestRun.report_path.startswith(f"{run_root}/", autoescape=True)', recovery)
        self.assertLess(commands.index("--verify-no-active-run"), commands.index("partial_root=0"))
        self.assertLess(commands.index('[[ -f "$partial_empty" && ! -L "$partial_empty" ]] || exit 1'),
                        commands.index('rm -rf -- "$run_root"'))
        self.assertIn('trap cleanup_exit_report EXIT', cleanup_supervisor)
        self.assertIn('printf \'PRODUCTION_RETAINED_LOAD_CLEANUP_EXIT_CODE=0\\n\'', cleanup_supervisor)
        self.assertIn("recovery_profile/$recovery_profile.json", cleanup_supervisor)
        self.assertNotIn("manifest.json\n", workflow.split("Publish external load evidence", 1)[1])
        self.assertIn("ThreadPoolExecutor", external_client)
        self.assertIn("manual_refresh_count", external_client)
        self.assertIn("If-None-Match", external_client)
        self.assertIn("external_ready_vote", fixture)
        self.assertIn('LOCAL_API_ORIGIN = "http://127.0.0.1:8010"', fixture)
        self.assertIn('--local-origin "http://127.0.0.1:8010"', supervisor)
        self.assertIn("session_cookie_name", fixture)
        self.assertIn("csrf_cookie_name", fixture)
        self.assertIn("SystemSampler", observer)

    @staticmethod
    def _workflow_step_run(workflow: str, step_name: str) -> str:
        """Extract a workflow step's shell body for ordering contracts."""

        step_start = workflow.index(f"      - name: {step_name}\n")
        next_step = workflow.find("\n      - name:", step_start + 1)
        step = workflow[step_start:] if next_step == -1 else workflow[step_start:next_step]
        run_marker = "        run: |\n"
        if run_marker not in step:
            raise AssertionError(f"workflow step has no literal run block: {step_name}")
        body = step.split(run_marker, 1)[1]
        return "\n".join(
            line[10:] if line.startswith("          ") else line
            for line in body.splitlines()
        )

    def test_production_deploy_rechecks_current_dev_head_before_origin_write(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text()

        upload = self._workflow_step_run(workflow, "Upload verified CI artifact")
        activation = self._workflow_step_run(
            workflow,
            "Run production preflight or deployment",
        )
        freshness_stage = self._workflow_step_run(
            workflow, "Stage exact-source dev freshness guard"
        )
        freshness_preflight = self._workflow_step_run(
            workflow, "Require exact freshness guard before production credentials"
        )
        freshness_cleanup = self._workflow_step_run(
            workflow, "Remove private release timing files"
        )
        # A separate YAML step is not a sufficient boundary: the first host
        # write must stay in the same shell body as the authoritative recheck.
        self.assertNotIn(
            "      - name: Require current dev head before production side effects",
            workflow,
        )
        for body in (upload, activation):
            self.assertIn(
                '"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/git/ref/heads/dev"',
                body,
            )
            self.assertIn("curl --fail-with-body --silent --show-error", body)
            self.assertIn("--max-filesize 65536", body)
            self.assertIn('Authorization: Bearer $GH_TOKEN', body)
            self.assertIn("--response-kind git-ref", body)
            self.assertIn("--expected-sha \"$TARGET_SHA\"", body)
            self.assertIn("FRESHNESS_GUARD_SOURCE_SHA", body)
            self.assertIn("HOST_TOOLS_SHA", body)
            self.assertIn("TARGET_SHA", body)
            self.assertIn('"$(sha256sum "$', body)
            self.assertIn("/usr/bin/python3 -I -B \"$", body)
            self.assertNotIn(
                '$GITHUB_WORKSPACE/platform/tools/platform_autodeploy_freshness_guard.py',
                body,
            )
        self.assertIn('"$GUARD_SOURCE_SHA" == "$HOST_TOOLS_SHA"', freshness_stage)
        self.assertIn('guard_rel="platform/tools/platform_autodeploy_freshness_guard.py"', freshness_stage)
        self.assertIn('git -C "$trusted_root" show "$GUARD_SOURCE_SHA:$guard_rel"', freshness_stage)
        self.assertIn('git -C "$trusted_root" rev-parse HEAD', freshness_stage)
        self.assertIn('trusted_root="$GITHUB_WORKSPACE/host-tools-source"', freshness_stage)
        self.assertIn('install -m 0600 -- "$source_guard" "$guard_path"', freshness_stage)
        self.assertIn('guard_owner="$guard_dir/.owner"', freshness_stage)
        self.assertIn('source_sha=%s\\n', freshness_stage)
        self.assertIn("guard_sha256=%s\\n", freshness_stage)
        prod_start = workflow.index("  production:\n")
        production_job_source = workflow[prod_start:]
        production_job = production_job_source
        self.assertLess(
            production_job_source.index("      - name: Stage exact-source dev freshness guard"),
            production_job_source.index("      - name: Remove trusted classifier validator"),
        )
        self.assertLess(
            production_job_source.index("      - name: Require exact freshness guard before production credentials"),
            production_job_source.index("      - name: Validate deployment secrets"),
        )
        self.assertLess(
            production_job_source.index("      - name: Stage exact-source dev freshness guard"),
            production_job_source.index("      - name: Require exact freshness guard before production credentials"),
        )
        self.assertIn("Production credentials withheld: exact-source dev freshness guard is unavailable.", freshness_preflight)
        self.assertIn('FRESHNESS_GUARD_READY:-false', freshness_preflight)
        self.assertIn('guard_entries=("$guard_dir"/*)', freshness_cleanup)
        self.assertIn('"$guard_owner"', freshness_cleanup)
        self.assertIn('expected_guard_owner="$(printf', freshness_cleanup)
        self.assertNotIn(
            '$GITHUB_WORKSPACE/platform/tools/platform_autodeploy_freshness_guard.py',
            workflow,
        )
        auto_caller = self._workflow_step_run(
            workflow, "Authenticate automatic reconciliation caller"
        )
        self.assertIn('trusted_guard="$trusted_root/platform/tools/platform_autodeploy_freshness_guard.py"', auto_caller)
        self.assertIn('/usr/bin/python3 -I -B "$trusted_guard"', auto_caller)
        baseline_runtime = workflow.split("  dispatch-baseline-runtime:\n", 1)[1].split(
            "\n  candidate-acceptance:", 1
        )[0]
        self.assertIn("name: Checkout exact trusted freshness guard source", baseline_runtime)
        self.assertIn("ref: ${{ needs.validate-classifier.outputs.trusted_classifier_sha }}", baseline_runtime)
        self.assertIn("persist-credentials: false", baseline_runtime)
        self.assertIn('test "$(git -C "$GITHUB_WORKSPACE/trusted-classifier" rev-parse HEAD)" = "$TRUSTED_SOURCE_SHA"', baseline_runtime)
        self.assertIn('/usr/bin/python3 -I -B "$trusted_guard"', baseline_runtime)
        self.assertIn("steps.actual_deploy_receipt.outcome == 'success'", production_job)
        receipt_step = self._workflow_step_run(
            workflow, "Create exact actual-deployment mode receipt"
        )
        self.assertIn('/usr/bin/python3 -I -B - "$RUNNER_TEMP/actual-deployment-receipt.json"', receipt_step)
        self.assertNotIn("platform_autodeploy_freshness_guard.py", receipt_step)
        self.assertIn('python3.12 -I -B "$HOST_TOOLS_DISPATCHER" host-verify-opened-release', production_job)
        self.assertNotIn("branches/dev", upload)
        self.assertNotIn("branches/dev", activation)
        self.assertIn("current dev ref could not be verified", upload)
        self.assertIn("dev moved from $TARGET_SHA to a different commit", upload)
        self.assertIn("emit_pre_ssh_diagnostic dev_head_probe_failed", activation)
        self.assertIn("emit_pre_ssh_diagnostic freshness_guard_unavailable", activation)
        self.assertIn('exit 1', activation)
        with tempfile.TemporaryDirectory(prefix="freshness-precredential-") as temporary:
            missing_guard = subprocess.run(
                ["/bin/bash", "-c", freshness_preflight],
                env={
                    **os.environ,
                    "RUNNER_TEMP": temporary,
                    "GITHUB_RUN_ID": "123456789",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "HOST_TOOLS_SHA": "c" * 40,
                    "FRESHNESS_GUARD_READY": "false",
                    "FRESHNESS_GUARD_PATH": "",
                    "FRESHNESS_GUARD_SHA256": "",
                    "FRESHNESS_GUARD_SOURCE_SHA": "",
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        self.assertEqual(missing_guard.returncode, 1)
        self.assertEqual(missing_guard.stdout, "")
        self.assertEqual(
            missing_guard.stderr,
            "Production credentials withheld: exact-source dev freshness guard is unavailable.\n",
        )

        first_api_read = upload.index('"${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/git/ref/heads/dev"')
        first_remote_dispatch = upload.index(
            'production-prepare-artifact < "$input_path"'
        )
        guard_call = upload.index("\nrequire_current_dev_head\n")
        first_ssh = upload.index("ssh -")
        self.assertLess(first_api_read, guard_call)
        self.assertLess(guard_call, first_ssh)
        self.assertLess(first_ssh, first_remote_dispatch)
        self.assertNotIn("bash -s --", upload)
        self.assertNotIn("$DEPLOY_MODE'", upload)
        self.assertNotIn("$RUNTIME_PROFILE'", upload)

        activation_api_read = activation.index("dev_ref=")
        activation_guard_check = activation.index("emit_pre_ssh_diagnostic freshness_guard_unavailable")
        activation_curl = activation.index('if curl --fail-with-body')
        activation_ssh = activation.index("ssh -")
        self.assertLess(activation_guard_check, activation_curl)
        self.assertLess(activation_guard_check, activation_api_read)
        self.assertLess(activation_api_read, activation_curl)
        self.assertLess(activation_api_read, activation_ssh)
        self.assertIn("stage=pre_ssh_dev_head ssh_rc=unavailable", activation)
        self.assertIn('production-deploy < "$input_path"', activation)
        self.assertNotIn("bash -s --", activation)

        validation_step = self._workflow_step_run(
            workflow, "Validate and create closed deployment handoff"
        )
        self.assertIn("platform_workflow_input_guard.py deployment", validation_step)
        self.assertIn("handoff_mode=preflight", validation_step)
        self.assertIn('--mode "$handoff_mode"', validation_step)
        production_input_validation = self._workflow_step_run(
            workflow, "Validate production deployment inputs"
        )
        self.assertIn('payload.get("mode") != "preflight"', production_input_validation)
        handoff_upgrade = self._workflow_step_run(
            workflow, "Revalidate host-tools contract before production side effects"
        )
        self.assertIn('base.get("mode") != "preflight"', handoff_upgrade)
        final_deploy_mode = handoff_upgrade.index('base["mode"] = "deploy"')
        candidate_gate_branch = handoff_upgrade.rindex(
            'if os.environ.get("CANDIDATE_GATE_REQUIRED") == "true":'
        )
        self.assertLess(candidate_gate_branch, final_deploy_mode)
        candidate_guard_start = handoff_upgrade.rfind("\n", 0, candidate_gate_branch) + 1
        candidate_guard_end = handoff_upgrade.index("\n", candidate_gate_branch)
        candidate_guard_line = handoff_upgrade[candidate_guard_start:candidate_guard_end]
        deploy_mode_start = handoff_upgrade.rfind("\n", 0, final_deploy_mode) + 1
        deploy_mode_end = handoff_upgrade.index("\n", final_deploy_mode)
        deploy_mode_line = handoff_upgrade[deploy_mode_start:deploy_mode_end]
        self.assertEqual(
            len(deploy_mode_line) - len(deploy_mode_line.lstrip()),
            len(candidate_guard_line) - len(candidate_guard_line.lstrip()) + 4,
        )
        for authenticated_field in (
            'base["candidate_gate"] = {',
            'base["baseline_candidate_gate"] = {',
            'base["baseline_compatibility_receipt_sha256"] =',
            'base["security_provenance_digest"] =',
            'base["baseline_runtime_proof_digest"] =',
        ):
            self.assertLess(handoff_upgrade.index(authenticated_field), final_deploy_mode)
        self.assertLess(
            workflow.index("Validate and create closed deployment handoff"),
            workflow.index("curl --fail-with-body --silent --show-error"),
        )

        upload_start = workflow.index("      - name: Upload verified CI artifact")
        upload_next_step = workflow.find("\n      - name:", upload_start + 1)
        upload_step = workflow[upload_start:upload_next_step]
        self.assertIn("inputs.mode == 'deploy'", workflow_job(workflow, "production"))
        self.assertIn("GH_TOKEN: ${{ github.token }}", upload_step)
        self.assertIn("PROD_SSH_HOST: ${{ secrets.PROD_SSH_HOST }}", upload_step)

        permissions = workflow[
            workflow.index("permissions:") : workflow.index("concurrency:")
        ]
        self.assertIn("contents: read", permissions)
        self.assertNotIn("actions: read", permissions)
        self.assertNotIn("statuses: write", permissions)
        self.assertNotIn("id-token: write", permissions)
        self.assertNotIn("attestations: write", permissions)
        self.assertNotIn("contents: write", permissions)

        production_permissions = workflow[
            workflow.index("  production:") : workflow.index(
                "    steps:", workflow.index("  production:")
            )
        ]
        self.assertIn("actions: read", production_permissions)
        self.assertIn("contents: read", production_permissions)
        self.assertIn("statuses: write", production_permissions)
        self.assertNotIn("id-token: write", production_permissions)
        self.assertNotIn("attestations: write", production_permissions)
        for job_id in ("build-release", "build-deploy-release"):
            build_permissions = workflow[
                workflow.index(f"  {job_id}:") : workflow.index(
                    "    steps:", workflow.index(f"  {job_id}:")
                )
            ]
            self.assertNotIn("id-token: write", build_permissions)
            self.assertNotIn("attestations: write", build_permissions)

        # Execute the actual upload shell body against a fake authoritative
        # API that returns B while the pinned target remains A.  The first
        # remote command must not be reached.
        target_sha = "a" * 40
        guard_source_sha = "c" * 40
        current_dev_sha = "b" * 40
        self.assertNotEqual(target_sha, current_dev_sha)
        with tempfile.TemporaryDirectory() as directory:
            fake_bin = Path(directory) / "bin"
            fake_bin.mkdir()
            runner_temp = Path(directory) / "runner-temp"
            runner_temp.mkdir()
            (runner_temp / "platform-production-deploy-input.json").write_text(
                '{"schema":"1"}\n', encoding="utf-8"
            )
            guard_dir = runner_temp / "platform-dev-freshness-123-1"
            guard_dir.mkdir(mode=0o700)
            guard_source = REPO_ROOT / "platform/tools/platform_autodeploy_freshness_guard.py"
            guard_path = guard_dir / guard_source.name
            shutil.copyfile(guard_source, guard_path)
            guard_path.chmod(0o600)
            guard_sha256 = hashlib.sha256(guard_path.read_bytes()).hexdigest()
            fake_curl = fake_bin / "curl"
            dev_ref = json.dumps(
                {
                    "ref": "refs/heads/dev",
                    "object": {"type": "commit", "sha": current_dev_sha},
                },
                separators=(",", ":"),
            )
            fake_curl.write_text(
                "#!/bin/sh\n"
                "output=''\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = '--output' ]; then output=$2; shift 2; else shift; fi\n"
                "done\n"
                f"printf '%s\\n' {shlex.quote(dev_ref)} > \"$output\"\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            ssh_called = Path(directory) / "ssh-called"
            fake_ssh = fake_bin / "ssh"
            fake_ssh.write_text(
                "#!/bin/sh\ntouch -- \"$SSH_CALLED\"\n",
                encoding="utf-8",
            )
            fake_ssh.chmod(0o755)
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:/usr/bin:/bin",
                    "GITHUB_WORKSPACE": str(REPO_ROOT),
                    "GITHUB_API_URL": "https://api.github.invalid",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GH_TOKEN": "contract-test-token",
                    "TARGET_SHA": target_sha,
                    "HOST_TOOLS_SHA": guard_source_sha,
                    "FRESHNESS_GUARD_READY": "true",
                    "FRESHNESS_GUARD_PATH": str(guard_path),
                    "FRESHNESS_GUARD_SHA256": guard_sha256,
                    "FRESHNESS_GUARD_SOURCE_SHA": guard_source_sha,
                    "GITHUB_RUN_ID": "123",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "RUNNER_TEMP": str(runner_temp),
                    "SSH_CALLED": str(ssh_called),
                }
            )
            result = subprocess.run(
                ["bash", "-c", upload],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(ssh_called.exists())

    def test_remote_deploy_marker_consumer_matches_closed_c4_shapes(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "if: ${{ success() && steps.cleanup_ssh.outcome == 'success' "
            "&& (inputs.mode == 'deploy' "
            "|| steps.production_deploy.outputs.deployed_source_sha != '') }}",
            workflow,
        )
        self.assertIn(
            "if: ${{ steps.cleanup_ssh.outcome == 'success' "
            "&& steps.actual_deploy_receipt.outcome == 'success' }}",
            workflow,
        )
        activation = self._workflow_step_run(
            workflow, "Run production preflight or deployment"
        )
        freshness_cleanup = self._workflow_step_run(
            workflow, "Remove private release timing files"
        )
        preflight = self._workflow_step_run(workflow, "Run production preflight")
        self.assertIn("remote_diagnostic_pattern=", activation)
        self.assertNotIn("remote_diagnostic_pattern=", preflight)
        self.assertIn('stdout_bytes="$(wc -c < "$remote_log"', preflight)
        self.assertIn('stderr_bytes="$(wc -c < "$remote_error"', preflight)
        marker_patterns = []
        for step_name in ("Run production preflight", "Run production preflight or deployment"):
            body = self._workflow_step_run(workflow, step_name)
            patterns = re.findall(r"^\s*marker_pattern='([^']+)'$", body, re.MULTILINE)
            self.assertEqual(len(patterns), 1, step_name)
            marker_patterns.append(patterns[0])
        self.assertTrue(marker_patterns[1].startswith(marker_patterns[0][:-1] + "|"))
        marker_pattern = marker_patterns[1]

        slug = "gha-123456789-1-aaaaaaaaaaaa"
        sha = "a" * 40
        accepted = (
            f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=baseline_changed release_slug={slug} source_sha={sha}",
            f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=release_open release_slug={slug} source_sha={sha}",
            f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock release_slug={slug} source_sha={sha}",
        ) + tuple(
            "RELEASE_DEPLOY schema=1 status=failed class=deployment "
            "phase=candidate reason=activation_failed "
            "candidate_diag_state=classified candidate_diag_reason=matched "
            "candidate_class=liveqa_runtime "
            f"candidate_stage={stage} candidate_exit_status=1 "
            f"release_slug={slug} source_sha={sha}"
            for stage in sorted(platform_live_qa_runtime_install.PREFLIGHT_DIAGNOSTIC_STAGES)
        )
        rejected = (
            f"RELEASE_DEPLOY schema=1 status=failed class=artifact phase=preflight reason=baseline_changed release_slug={slug} source_sha={sha}",
            f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=unknown release_slug={slug} source_sha={sha}",
            f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=release_open extra=x release_slug={slug} source_sha={sha}",
            f"RELEASE_DEPLOY schema=1 status=passed class=preflight phase=preflight reason=lock lock_stage=release_open release_slug={slug} source_sha={sha}",
            "RELEASE_DEPLOY schema=1 status=failed class=deployment "
            "phase=candidate reason=activation_failed "
            "candidate_diag_state=classified candidate_diag_reason=matched "
            "candidate_class=liveqa_runtime candidate_stage=runtime_preflight_unknown "
            f"candidate_exit_status=1 release_slug={slug} source_sha={sha}",
        )
        for marker in accepted:
            with self.subTest(marker=marker):
                result = subprocess.run(
                    ["grep", "-E", marker_pattern],
                    input=marker + "\n",
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(result.stdout, marker + "\n")
        for marker in rejected:
            with self.subTest(marker=marker):
                result = subprocess.run(
                    ["grep", "-E", marker_pattern],
                    input=marker + "\n",
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")

        # Exercise the real extracted activation shell block. The stubs emit
        # private sentinels into the same capture files used by SSH; only the
        # fixed public fallback and bounded metadata may reach stdout.
        with tempfile.TemporaryDirectory(prefix="release-marker-contract-") as tmp:
            root = Path(tmp)
            runner_temp = root / "runner"
            fake_bin = root / "bin"
            (runner_temp / "deploy-input").mkdir(parents=True)
            fake_bin.mkdir()
            (runner_temp / "deploy-input/platform-production-deploy-input.json").write_text(
                "{}\n", encoding="utf-8"
            )
            guard_source_sha = "c" * 40
            guard_dir = runner_temp / "platform-dev-freshness-123456789-1"
            guard_dir.mkdir(mode=0o700)
            guard_source = REPO_ROOT / "platform/tools/platform_autodeploy_freshness_guard.py"
            guard_path = guard_dir / guard_source.name
            shutil.copyfile(guard_source, guard_path)
            guard_path.chmod(0o600)
            guard_sha256 = hashlib.sha256(guard_path.read_bytes()).hexdigest()
            curl = fake_bin / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                "touch \"$TEST_CURL_CALLED\"\n"
                "if [ \"$TEST_CURL_STATUS\" != 0 ]; then "
                "printf '%s\\n' 'private curl sentinel' >&2; exit \"$TEST_CURL_STATUS\"; fi\n"
                "output=''\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = '--output' ]; then output=$2; shift 2; else shift; fi\n"
                "done\n"
                "printf '{\"ref\":\"refs/heads/dev\",\"object\":{\"type\":\"commit\",\"sha\":\"%s\"}}\\n' \"$TEST_BRANCH_SHA\" > \"$output\"\n",
                encoding="utf-8",
            )
            timeout = fake_bin / "timeout"
            timeout.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n", encoding="utf-8")
            ssh = fake_bin / "ssh"
            ssh.write_text(
                "#!/bin/sh\ntouch \"$TEST_SSH_CALLED\"\n"
                "cat \"$TEST_REMOTE_STDOUT\"\n"
                "cat \"$TEST_REMOTE_STDERR\" >&2\n"
                "exit \"$TEST_REMOTE_STATUS\"\n",
                encoding="utf-8",
            )
            for script in (curl, timeout, ssh):
                script.chmod(0o755)

            private_stdout = root / "remote.stdout"
            private_stderr = root / "remote.stderr"
            curl_called = root / "curl-called"
            private_stdout.write_text("private stdout payload\n", encoding="utf-8")
            private_stderr.write_text("private stderr payload\n", encoding="utf-8")
            environment = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "GITHUB_WORKSPACE": str(REPO_ROOT),
                "RUNNER_TEMP": str(runner_temp),
                "TARGET_SHA": sha,
                "GITHUB_API_URL": "https://api.github.com",
                "GITHUB_REPOSITORY": "example/oldsparky",
                "GITHUB_RUN_ID": "123456789",
                "GITHUB_RUN_ATTEMPT": "1",
                "WORKFLOW_MODE": "deploy",
                "TRUSTED_SOURCE_SHA": sha,
                "HOST_TOOLS_SHA": guard_source_sha,
                "FRESHNESS_GUARD_READY": "true",
                "FRESHNESS_GUARD_PATH": str(guard_path),
                "FRESHNESS_GUARD_SHA256": guard_sha256,
                "FRESHNESS_GUARD_SOURCE_SHA": guard_source_sha,
                "AVAILABILITY_HELPER_READY": "false",
                "AVAILABILITY_HELPER_PATH": "",
                "AVAILABILITY_HELPER_SHA256": "",
                "AVAILABILITY_HELPER_SOURCE_SHA": "",
                "GITHUB_OUTPUT": str(root / "github-output"),
                "GH_TOKEN": "test-token-not-used-by-stub",
                "SSH_DIR": str(root / "ssh-config"),
                "HOST_TOOLS_DISPATCHER": "/unused/host-tools-dispatcher.py",
                "PROD_SSH_HOST": "production.invalid",
                "PROD_SSH_USER": "deploy",
                "TEST_REMOTE_STDOUT": str(private_stdout),
                "TEST_REMOTE_STDERR": str(private_stderr),
                "TEST_REMOTE_STATUS": "255",
                "TEST_SSH_CALLED": str(root / "ssh-called"),
                "TEST_CURL_CALLED": str(curl_called),
                "TEST_CURL_STATUS": "0",
                "TEST_BRANCH_SHA": sha,
            }

            def run_pre_ssh(*, curl_status: str, branch_sha: str) -> subprocess.CompletedProcess[str]:
                called = Path(environment["TEST_SSH_CALLED"])
                called.unlink(missing_ok=True)
                curl_called.unlink(missing_ok=True)
                return subprocess.run(
                    ["/bin/bash", "-c", activation],
                    env={
                        **environment,
                        "TEST_CURL_STATUS": curl_status,
                        "TEST_BRANCH_SHA": branch_sha,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )

            for curl_status, branch_sha, expected_status, reason in (
                ("22", sha, 22, "dev_head_probe_failed"),
                ("0", "malformed", 1, "dev_head_probe_failed"),
                ("0", "b" * 40, 1, "dev_head_mismatch"),
            ):
                with self.subTest(pre_ssh=(curl_status, branch_sha, reason)):
                    result = run_pre_ssh(curl_status=curl_status, branch_sha=branch_sha)
                    self.assertEqual(result.returncode, expected_status, result.stderr)
                    self.assertEqual(
                        result.stdout,
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        "stage=pre_ssh_dev_head ssh_rc=unavailable "
                        f"reason={reason} stdout_bytes=0 stderr_bytes=0\n",
                    )
                    self.assertFalse(Path(environment["TEST_SSH_CALLED"]).exists())
                    self.assertTrue(curl_called.exists())
                    self.assertNotIn("private", result.stdout + result.stderr)

            Path(environment["TEST_SSH_CALLED"]).unlink(missing_ok=True)
            curl_called.unlink(missing_ok=True)
            missing_guard_environment = dict(environment)
            for name in (
                "FRESHNESS_GUARD_READY",
                "FRESHNESS_GUARD_PATH",
                "FRESHNESS_GUARD_SHA256",
                "FRESHNESS_GUARD_SOURCE_SHA",
            ):
                missing_guard_environment.pop(name, None)
            missing_guard = subprocess.run(
                ["/bin/bash", "-c", activation],
                env=missing_guard_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(missing_guard.returncode, 1, missing_guard.stderr)
            self.assertEqual(
                missing_guard.stdout,
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                "stage=pre_ssh_dev_head ssh_rc=unavailable "
                "reason=freshness_guard_unavailable stdout_bytes=0 stderr_bytes=0\n",
            )
            self.assertFalse(curl_called.exists())
            self.assertFalse(Path(environment["TEST_SSH_CALLED"]).exists())

            fallback = subprocess.run(
                ["/bin/bash", "-c", activation],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(fallback.returncode, 255, fallback.stderr)
            self.assertEqual(
                fallback.stdout,
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                "stage=remote_dispatch ssh_rc=255 reason=remote_failed_without_marker "
                "stdout_bytes=23 stderr_bytes=23\n",
            )
            self.assertNotIn("private", fallback.stdout + fallback.stderr)

            cleanup_environment = {
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_RUN_ID": "987654321",
                "GITHUB_RUN_ATTEMPT": "1",
                "HOST_TOOLS_SHA": guard_source_sha,
                "AVAILABILITY_HELPER_READY": "false",
                "AVAILABILITY_HELPER_PATH": "",
                "FRESHNESS_GUARD_READY": "false",
                "FRESHNESS_GUARD_PATH": "",
            }
            guard_dir = runner_temp / "platform-dev-freshness-987654321-1"
            guard_dir.mkdir(mode=0o700)
            partial_cleanup = subprocess.run(
                ["/bin/bash", "-c", freshness_cleanup],
                env=cleanup_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(partial_cleanup.returncode, 0, partial_cleanup.stderr)
            self.assertFalse(guard_dir.exists())

            guard_dir.mkdir(mode=0o700)
            (guard_dir / ".owner").write_text(
                "schema=1\nrun_id=987654321\nrun_attempt=1\n"
                f"source_sha={guard_source_sha}\n",
                encoding="ascii",
            )
            (guard_dir / ".owner").chmod(0o600)
            partial_cleanup = subprocess.run(
                ["/bin/bash", "-c", freshness_cleanup],
                env=cleanup_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(partial_cleanup.returncode, 0, partial_cleanup.stderr)
            self.assertFalse(guard_dir.exists())

            def run_outer_consumer(
                marker: str,
                *,
                status: int,
                remote_stderr: str = "private stderr sentinel\n",
                mode: str = "deploy",
                run_id: str = "123456789",
                attempt: str = "1",
                target: str = sha,
            ) -> subprocess.CompletedProcess[str]:
                private_stdout.write_text(marker + "\n", encoding="utf-8")
                private_stderr.write_text(remote_stderr, encoding="utf-8")
                output_path = Path(environment["GITHUB_OUTPUT"])
                output_path.unlink(missing_ok=True)
                run_environment = {
                    **environment,
                    "TEST_REMOTE_STATUS": str(status),
                    "WORKFLOW_MODE": mode,
                    "GITHUB_RUN_ID": run_id,
                    "GITHUB_RUN_ATTEMPT": attempt,
                    "TARGET_SHA": target,
                }
                return subprocess.run(
                    ["/bin/bash", "-c", activation],
                    env=run_environment,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )

            # Drive every closed failure shape from the dispatcher's actual
            # authoritative table through the extracted production shell
            # consumer, rather than maintaining a test-only reason allowlist.
            failure_markers = []
            for (marker_class, phase), reasons in (
                platform_workflow_remote_dispatch.RELEASE_FAILURE_REASONS.items()
            ):
                for reason in sorted(reasons):
                    failure_markers.append(
                        "RELEASE_DEPLOY schema=1 status=failed "
                        f"class={marker_class} phase={phase} reason={reason} "
                        f"release_slug={slug} source_sha={sha}"
                    )
            failure_markers.extend(
                "RELEASE_DEPLOY schema=1 status=failed class=preflight "
                f"phase=preflight reason=lock lock_stage={stage} "
                f"release_slug={slug} source_sha={sha}"
                for stage in (
                    "helper_metadata",
                    "release_supervise",
                    "release_open",
                    "retained_supervise",
                    "retained_open",
                )
            )
            for marker in failure_markers:
                with self.subTest(marker=marker):
                    result = run_outer_consumer(marker, status=1)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, marker + "\n")
                    self.assertNotIn("private", result.stdout + result.stderr)

            candidate_markers = (
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=classified candidate_diag_reason=matched "
                "candidate_class=artifact candidate_stage=artifact_validation "
                "candidate_exit_status=1 "
                f"release_slug={slug} source_sha={sha}",
                "RELEASE_DEPLOY schema=1 status=failed class=deployment "
                "phase=candidate reason=activation_failed "
                "candidate_diag_state=unknown candidate_diag_reason=truncated "
                "candidate_class=unknown candidate_stage=unknown "
                "candidate_exit_status=255 "
                f"release_slug={slug} source_sha={sha}",
            )
            for marker in candidate_markers:
                with self.subTest(candidate_marker=marker):
                    result = run_outer_consumer(marker, status=1)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, marker + "\n")
                    self.assertNotIn("private", result.stdout + result.stderr)

            zero_status = run_outer_consumer(candidate_markers[0], status=0)
            self.assertEqual(zero_status.returncode, 1, zero_status.stderr)
            self.assertEqual(
                zero_status.stdout,
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                "stage=marker_validation ssh_rc=0 reason=marker_missing_or_invalid "
                f"stdout_bytes={len((candidate_markers[0] + chr(10)).encode())} stderr_bytes=24\n",
            )
            self.assertNotIn(candidate_markers[0], zero_status.stdout)
            self.assertNotIn("private", zero_status.stdout + zero_status.stderr)

            rejected_candidate_markers = (
                candidate_markers[0].replace("candidate_exit_status=1 ", "", 1),
                candidate_markers[0].replace("phase=candidate", "phase=readiness", 1),
                candidate_markers[0].replace(
                    "candidate_exit_status=1", "candidate_exit_status=0", 1
                ),
                candidate_markers[0].replace(
                    "candidate_exit_status=1", "candidate_exit_status=256", 1
                ),
                candidate_markers[0].replace(
                    "candidate_class=artifact", "candidate_class=invalid", 1
                ),
                candidate_markers[0].replace(
                    "candidate_diag_reason=matched", "candidate_diag_reason=missing", 1
                ),
                candidate_markers[1].replace(
                    "candidate_diag_reason=truncated", "candidate_diag_reason=matched", 1
                ),
                candidate_markers[1].replace(
                    "candidate_class=unknown", "candidate_class=artifact", 1
                ),
                candidate_markers[1].replace(
                    "candidate_stage=unknown", "candidate_stage=artifact_validation", 1
                ),
                candidate_markers[0].replace("status=failed", "status=passed", 1),
                candidate_markers[0].replace(
                    "release_slug=",
                    "candidate_diag_state=classified candidate_diag_reason=matched "
                    "candidate_class=artifact candidate_stage=artifact_validation "
                    "candidate_exit_status=1 release_slug=",
                    1,
                ),
                candidate_markers[0] + " extra=x",
                candidate_markers[0].replace(
                    "candidate_stage=artifact_validation",
                    "candidate_stage=runtime_preflight_unknown",
                    1,
                ),
            )
            for marker in rejected_candidate_markers:
                with self.subTest(rejected_candidate_marker=marker):
                    result = run_outer_consumer(marker, status=1)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(
                        result.stdout,
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        "stage=remote_dispatch ssh_rc=1 reason=remote_failed_without_marker "
                        f"stdout_bytes={len((marker + chr(10)).encode())} stderr_bytes=24\n",
                    )
                    self.assertNotIn(marker, result.stdout)
                    self.assertNotIn("private", result.stdout + result.stderr)

            for marker_class in ("preflight", "deployment"):
                passed_marker = (
                    "RELEASE_DEPLOY schema=1 status=passed "
                    f"class={marker_class} release_slug={slug} source_sha={sha}"
                )
                with self.subTest(marker=passed_marker):
                    result = run_outer_consumer(passed_marker, status=0)
                    if marker_class == "deployment":
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, passed_marker + "\n")
                        self.assertEqual(
                            Path(environment["GITHUB_OUTPUT"]).read_text(encoding="ascii"),
                            f"deployed_release_slug={slug}\n"
                            f"deployed_source_sha={sha}\n"
                            "deployment_outcome=remote_marker\n",
                        )
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        self.assertIn("passed deployment marker", result.stderr)
                        self.assertFalse(Path(environment["GITHUB_OUTPUT"]).exists())
                    self.assertNotIn("private", result.stdout + result.stderr)

            for marker, overrides in (
                (
                    f"RELEASE_DEPLOY schema=1 status=passed class=deployment "
                    f"release_slug=gha-123456789-2-{sha[:12]} source_sha={sha}",
                    {},
                ),
                (
                    f"RELEASE_DEPLOY schema=1 status=passed class=deployment "
                    f"release_slug={slug} source_sha={'b' * 40}",
                    {},
                ),
                (
                    f"RELEASE_DEPLOY schema=1 status=passed class=deployment "
                    f"release_slug={slug} source_sha={sha}",
                    {"mode": "preflight"},
                ),
            ):
                with self.subTest(passed_deployment_binding=(marker, overrides)):
                    result = run_outer_consumer(marker, status=0, **overrides)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("passed deployment marker", result.stderr)
                    self.assertFalse(Path(environment["GITHUB_OUTPUT"]).exists())

            diagnostic_cases = (
                ("missing_marker", 7, 0, 7, 7),
                ("invalid_marker", 1, 1, 1, 1),
                ("invalid_marker", 1, 31, 1, 1),
                ("invalid_marker", 1, 512, 1, 1),
                ("oversized_marker", 5, 513, 5, 5),
                ("invalid_marker", 0, 1, 2, 2),
                ("invalid_marker", -9, 1, 247, 247),
            )
            for reason, child_exit, observed_bytes, dispatcher_exit, remote_status in diagnostic_cases:
                diagnostic = (
                    "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                    f"reason={reason} child_exit={child_exit} "
                    f"observed_bytes={observed_bytes} "
                    f"dispatcher_exit={dispatcher_exit}"
                )
                with self.subTest(remote_diagnostic=diagnostic):
                    result = run_outer_consumer(
                        diagnostic, status=remote_status, remote_stderr=""
                    )
                    remote_dispatch_line = (
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        f"stage=remote_dispatch ssh_rc={remote_status} "
                        f"reason={reason} child_exit={child_exit} "
                        f"observed_bytes={observed_bytes} dispatcher_exit={dispatcher_exit} "
                        f"stdout_bytes={len((diagnostic + chr(10)).encode())} stderr_bytes=0\n"
                    )
                    if reason == "missing_marker":
                        # Deploy mode makes one read-only reconciliation attempt
                        # after this valid diagnostic. With no proof response,
                        # the workflow must fail closed instead of returning
                        # the original dispatcher status as if reconciliation
                        # had not been attempted.
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertEqual(
                            result.stdout,
                            remote_dispatch_line
                            + "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                            "stage=reconciliation ssh_rc=7 reason=proof_unavailable "
                            f"stdout_bytes={len((diagnostic + chr(10)).encode())} stderr_bytes=0\n",
                        )
                        self.assertFalse(Path(environment["GITHUB_OUTPUT"]).exists())
                    else:
                        self.assertEqual(result.returncode, remote_status, result.stderr)
                        self.assertEqual(result.stdout, remote_dispatch_line)
                    self.assertEqual(result.stderr, "")

            rejected_diagnostics = (
                ("invalid_marker", 1, 0, 1, 1),
                ("invalid_marker", 1, 513, 1, 1),
                ("oversized_marker", 5, 512, 5, 5),
                ("oversized_marker", 5, 514, 5, 5),
                ("missing_marker", 7, 1, 7, 7),
                ("unknown_reason", 7, 1, 7, 7),
                ("invalid_marker", 1, 1, 2, 1),
                ("invalid_marker", 1, 1, 1, 0),
            )
            for reason, child_exit, observed_bytes, dispatcher_exit, remote_status in rejected_diagnostics:
                diagnostic = (
                    "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                    f"reason={reason} child_exit={child_exit} "
                    f"observed_bytes={observed_bytes} "
                    f"dispatcher_exit={dispatcher_exit}"
                )
                with self.subTest(rejected_remote_diagnostic=diagnostic):
                    result = run_outer_consumer(
                        diagnostic, status=remote_status, remote_stderr=""
                    )
                    self.assertEqual(result.returncode, remote_status or 1)
                    expected_stage = "remote_dispatch" if remote_status else "marker_validation"
                    expected_reason = (
                        "remote_failed_without_marker"
                        if remote_status
                        else "marker_missing_or_invalid"
                    )
                    self.assertEqual(
                        result.stdout,
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        f"stage={expected_stage} ssh_rc={remote_status} reason={expected_reason} "
                        f"stdout_bytes={len((diagnostic + chr(10)).encode())} stderr_bytes=0\n",
                    )
                    self.assertNotIn(diagnostic, result.stdout)
                    self.assertNotIn("private", result.stdout + result.stderr)

            for malformed_stdout, remote_stderr in (
                (
                    "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed reason=missing_marker "
                    "child_exit=7 observed_bytes=0 dispatcher_exit=7\nextra line",
                    "",
                ),
                (
                    "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed reason=missing_marker "
                    "child_exit=7 observed_bytes=0 dispatcher_exit=7",
                    "private stderr sentinel\n",
                ),
            ):
                with self.subTest(remote_diagnostic_extra=malformed_stdout):
                    result = run_outer_consumer(
                        malformed_stdout,
                        status=7,
                        remote_stderr=remote_stderr,
                    )
                    self.assertEqual(result.returncode, 7)
                    self.assertEqual(
                        result.stdout,
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        "stage=remote_dispatch ssh_rc=7 reason=remote_failed_without_marker "
                        f"stdout_bytes={len((malformed_stdout + chr(10)).encode())} "
                        f"stderr_bytes={len(remote_stderr.encode())}\n",
                    )
                    self.assertNotIn("private", result.stdout + result.stderr)

            malformed_markers = (
                f"RELEASE_DEPLOY schema=1 status=failed class=artifact phase=preflight reason=baseline_changed release_slug={slug} source_sha={sha}",
                f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=candidate reason=baseline_changed release_slug={slug} source_sha={sha}",
                f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=unknown release_slug={slug} source_sha={sha}",
                f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=release_open lock_stage=retained_open release_slug={slug} source_sha={sha}",
                f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=release_open extra=x release_slug={slug} source_sha={sha}",
                f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=release_open release_slug=bad/slug source_sha={sha}",
                f"RELEASE_DEPLOY schema=1 status=failed class=preflight phase=preflight reason=lock lock_stage=release_open release_slug={slug} source_sha=bad",
            )
            for marker in malformed_markers:
                with self.subTest(malformed_marker=marker):
                    result = run_outer_consumer(marker, status=1)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(
                        result.stdout,
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        "stage=remote_dispatch ssh_rc=1 reason=remote_failed_without_marker "
                        f"stdout_bytes={len((marker + chr(10)).encode())} "
                        f"stderr_bytes={len(remote_stderr.encode())}\n",
                    )
                    self.assertNotIn(marker, result.stdout)
                    self.assertNotIn("private", result.stdout + result.stderr)

    def test_preflight_remote_empty_output_fallback_keeps_closed_diagnostics(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        preflight = self._workflow_step_run(workflow, "Run production preflight")

        with tempfile.TemporaryDirectory(prefix="preflight-empty-output-") as tmp:
            root = Path(tmp)
            runner_temp = root / "runner"
            fake_bin = root / "bin"
            deploy_input = runner_temp / "deploy-input"
            deploy_input.mkdir(parents=True)
            fake_bin.mkdir()
            (deploy_input / "platform-production-deploy-input.json").write_text(
                "{}\n", encoding="utf-8"
            )
            timeout = fake_bin / "timeout"
            timeout.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n", encoding="ascii")
            ssh = fake_bin / "ssh"
            ssh.write_text("#!/bin/sh\nexit 7\n", encoding="ascii")
            timeout.chmod(0o755)
            ssh.chmod(0o755)
            environment = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(runner_temp),
                "PREFLIGHT_SSH_DIR": str(root / "ssh-config"),
                "HOST_TOOLS_DISPATCHER": "/unused/host-tools-dispatcher.py",
                "PROD_SSH_HOST": "production.invalid",
                "PROD_SSH_USER": "deploy",
            }
            result = subprocess.run(
                ["/bin/bash", "-c", preflight],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )

        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(
            result.stdout,
            "RELEASE_DEPLOY schema=1 status=failed class=remote_or_transport "
            "release_slug=unavailable source_sha=unavailable\n"
            "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed reason=empty_output "
            "remote_exit=7 stdout_bytes=0 stderr_bytes=0\n",
        )
        self.assertNotIn("unbound variable", result.stderr)

    def test_production_host_tools_handoff_allows_nonroot_runner_owner(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        handoff = self._workflow_step_run(
            workflow, "Create closed host-tools handoff after final verification"
        )
        owner_check_lines = [
            line.strip()
            for line in handoff.splitlines()
            if line.strip().startswith("expected_owner=")
            or line.strip().startswith('test "$(stat -c')
        ]
        self.assertEqual(
            owner_check_lines,
            [
                'expected_owner="$(id -u)"',
                'test "$(stat -c \'%F:%u:%h:%a\' -- "$handoff")" = '
                '"regular file:${expected_owner}:1:600"',
            ],
        )
        owner_check = "\n".join(owner_check_lines)

        # This fixture drops to nobody; keep its parent outside the runner's
        # private 0700 task scratch root so that the child identity can traverse.
        with tempfile.TemporaryDirectory(
            prefix="host-handoff-owner-", dir="/tmp"
        ) as temporary:
            root = Path(temporary)
            root.chmod(0o711)
            handoff_dir = root / "runner-owned"
            handoff_dir.mkdir()
            drop_privileges = None
            if os.geteuid() == 0:
                import pwd

                unprivileged = pwd.getpwnam("nobody")

                def drop_privileges() -> None:
                    os.setgroups([])
                    os.setgid(unprivileged.pw_gid)
                    os.setuid(unprivileged.pw_uid)

                expected_uid = unprivileged.pw_uid
                os.chown(handoff_dir, unprivileged.pw_uid, unprivileged.pw_gid)
            else:
                expected_uid = os.geteuid()
            handoff_dir.chmod(0o700)
            handoff_path = handoff_dir / "handoff.json"

            unprivileged_setup = (
                "if os.geteuid() == 0:\n"
                "    import pwd\n"
                "    user = pwd.getpwnam('nobody')\n"
                "    os.setgroups([])\n"
                "    os.setgid(user.pw_gid)\n"
                "    os.setuid(user.pw_uid)\n"
            )
            writer = (
                "import os\nimport sys\n"
                f"sys.path.insert(0, {str(REPO_ROOT / 'platform')!r})\n"
                "from tools.platform_workflow_input_guard import main\n"
                + unprivileged_setup
                + "raise SystemExit(main(['host-tools', '--output', sys.argv[1], "
                "'--target-sha', 'a' * 40, '--host-tools-sha', 'b' * 40, "
                "'--artifact-id', '123456', '--artifact-name', "
                "'platform-host-tools-bundle-123456-2', '--artifact-size', '4096', "
                "'--artifact-digest', 'c' * 64, '--bundle-sha256', 'd' * 64, "
                "'--manifest-sha256', 'e' * 64, '--capabilities-sha256', 'f' * 64, "
                "'--files-contract-sha256', '0' * 64, '--modes-contract-sha256', "
                "'1' * 64, '--producer-workflow-path', "
                "'.github/workflows/platform-production-deploy.yml', "
                "'--source-ref', 'refs/heads/dev', '--source-digest', 'a' * 40, "
                "'--producer-run-id', '123456', '--producer-run-attempt', '2', "
                "'--producer-job-id', '654321']))"
            )
            write_result = subprocess.run(
                ["/usr/bin/python3", "-c", writer, str(handoff_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(write_result.returncode, 0, write_result.stderr)
            metadata = handoff_path.lstat()
            self.assertEqual(metadata.st_uid, expected_uid)
            self.assertEqual(metadata.st_mode & 0o777, 0o600)
            self.assertEqual(metadata.st_nlink, 1)

            roundtrip = subprocess.run(
                [
                    "/usr/bin/python3",
                    "-c",
                    "import os\nimport sys\n"
                    f"sys.path.insert(0, {str(REPO_ROOT / 'platform')!r})\n"
                    "from tools.platform_workflow_input_guard import main\n"
                    + unprivileged_setup
                    + "raise SystemExit(main(['host-tools', '--input', sys.argv[1]]))",
                    str(handoff_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(roundtrip.returncode, 0, roundtrip.stderr)

            def check_handoff(path: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", "-c", owner_check],
                    env={**os.environ, "handoff": str(path)},
                    capture_output=True,
                    text=True,
                    preexec_fn=drop_privileges,
                    check=False,
                )

            old_root_check = subprocess.run(
                [
                    "bash",
                    "-c",
                    'test "$(stat -c \'%F:%u:%h:%a\' -- "$handoff")" = '
                    '"regular file:0:1:600"',
                ],
                env={**os.environ, "handoff": str(handoff_path)},
                capture_output=True,
                text=True,
                preexec_fn=drop_privileges,
                check=False,
            )
            self.assertNotEqual(old_root_check.returncode, 0)
            self.assertEqual(check_handoff(handoff_path).returncode, 0)

            handoff_path.chmod(0o640)
            self.assertNotEqual(check_handoff(handoff_path).returncode, 0)
            handoff_path.chmod(0o600)
            hard_link = handoff_dir / "handoff-hard-link.json"
            os.link(handoff_path, hard_link)
            self.assertNotEqual(check_handoff(handoff_path).returncode, 0)
            hard_link.unlink()
            symlink = handoff_dir / "handoff-symlink.json"
            symlink.symlink_to(handoff_path)
            self.assertNotEqual(check_handoff(symlink).returncode, 0)

            if os.geteuid() == 0:
                root_owned = root / "root-owned.json"
                root_owned.write_text("{}\n", encoding="ascii")
                root_owned.chmod(0o600)
                self.assertNotEqual(check_handoff(root_owned).returncode, 0)

    def test_host_capability_probe_matches_pinned_dispatcher_contract(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        dispatcher = (
            TOOLS_DIR / "platform_workflow_remote_dispatch.py"
        ).read_text(encoding="utf-8")
        dispatcher_match = re.search(r'"dispatcher=[^"]+"', dispatcher)
        self.assertIsNotNone(dispatcher_match)
        assert dispatcher_match is not None
        helper = (TOOLS_DIR / "platform_host_tools_installed_check.py").read_text(
            encoding="utf-8"
        )
        self.assertRegex(
            helper,
            r'_remote\(\s*remote,\s*"/usr/bin/python3\.12",\s*"-I",\s*"-B",\s*dispatcher,\s*"host-capabilities",\s*stage="capability_self_test",\s*timeout=20,\s*max_output=512,\s*\)',
        )
        for capability_field in dispatcher_match.group(0)[1:-1].split():
            self.assertIn(capability_field, helper)
        self.assertIn("release_baseline=1", helper)
        preflight = workflow.split("  host-capability-preflight:", 1)[1].split(
            "  build-release:", 1
        )[0]
        self.assertIn("platform_host_tools_installed_check.py", preflight)
        self.assertIn("--contract-dir", preflight)

    def test_host_tools_handoff_digest_matches_action_and_api_formats(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        deploy = self._workflow_step_run(
            workflow, "Revalidate host-tools contract before production side effects"
        )
        self.assertIn(
            "host_tools_handoff_artifact_digest: ${{ steps.publish-host-tools-handoff.outputs.artifact-digest }}",
            workflow,
        )
        action_digest_check = re.search(
            r'^\[\[ "\$HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST" =~ (?P<pattern>.+?) \]\]$',
            deploy,
            re.MULTILINE,
        )
        self.assertIsNotNone(action_digest_check)
        self.assertEqual(action_digest_check.group("pattern"), r"^[0-9a-f]{64}$")

        with tempfile.TemporaryDirectory(prefix="host-tools-action-digest-") as temporary:
            handoff_path = Path(temporary) / "handoff.json"
            from tools.platform_workflow_input_guard import main as input_guard_main

            artifact_id = "123456"
            run_id = artifact_id
            attempt = "2"
            target_sha = "a" * 40
            raw_digest = "c" * 64
            attempt_parser = re.search(
                r"""^/usr/bin/python3 - "\$attempt_metadata" [^\n]+<<'PY'\n(.*?)\nPY$""",
                deploy,
                re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(attempt_parser)
            attempt_path = Path(temporary) / "attempt.json"
            repository = "StrayForest/old_sparky"
            attempt_payload = {
                "id": int(run_id), "run_attempt": int(attempt), "head_sha": target_sha,
                "head_branch": "dev", "event": "workflow_dispatch",
                "repository": {"full_name": repository},
                "head_commit": {"message": "Проверка релиза"},
            }

            def validate_attempt(raw: bytes) -> subprocess.CompletedProcess[str]:
                attempt_path.write_bytes(raw)
                return subprocess.run(
                    [sys.executable, "-I", "-B", "-c", attempt_parser.group(1),
                     str(attempt_path), run_id, attempt, target_sha, repository],
                    capture_output=True, text=True, check=False, timeout=10,
                )

            encoded = json.dumps(attempt_payload, ensure_ascii=False).encode("utf-8")
            accepted = validate_attempt(encoded)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            invalid = validate_attempt(encoded.replace("П".encode("utf-8"), b"\xff"))
            self.assertNotEqual(invalid.returncode, 0)
            self.assertIn("attempt metadata is invalid", invalid.stderr)
            for key, value in (
                ("id", 1), ("run_attempt", 3), ("head_sha", "b" * 40),
                ("head_branch", "other"), ("event", "push"),
                ("repository", {"full_name": "other/repo"}),
            ):
                with self.subTest(field=key):
                    changed = json.dumps({**attempt_payload, key: value}, ensure_ascii=False)
                    rejected = validate_attempt(changed.encode("utf-8"))
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertIn("workflow attempt is not exact", rejected.stderr)

            self.assertEqual(
                input_guard_main(
                    [
                        "host-tools",
                        "--output",
                        str(handoff_path),
                        "--target-sha",
                        target_sha,
                        "--host-tools-sha",
                        "b" * 40,
                        "--artifact-id",
                        artifact_id,
                        "--artifact-name",
                        f"platform-host-tools-bundle-{run_id}-{attempt}",
                        "--artifact-size",
                        "4096",
                        "--artifact-digest",
                        raw_digest,
                        "--bundle-sha256",
                        "d" * 64,
                        "--manifest-sha256",
                        "e" * 64,
                        "--capabilities-sha256",
                        "f" * 64,
                        "--files-contract-sha256",
                        "0" * 64,
                        "--modes-contract-sha256",
                        "1" * 64,
                        "--producer-workflow-path",
                        ".github/workflows/platform-production-deploy.yml",
                        "--source-ref",
                        "refs/heads/dev",
                        "--source-digest",
                        target_sha,
                        "--producer-run-id",
                        run_id,
                        "--producer-run-attempt",
                        attempt,
                        "--producer-job-id",
                        "654321",
                    ]
                ),
                0,
            )
            self.assertEqual(json.loads(handoff_path.read_text())["artifact_digest"], raw_digest)

            shell_check = (
                '[[ "$HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST" =~ '
                f'{action_digest_check.group("pattern")} ]]'
            )
            accepted_action_digest = subprocess.run(
                ["bash", "-c", shell_check],
                env={**os.environ, "HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST": raw_digest},
                check=False,
            )
            self.assertEqual(accepted_action_digest.returncode, 0)
            prefixed_action_digest = subprocess.run(
                ["bash", "-c", shell_check],
                env={
                    **os.environ,
                    "HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST": f"sha256:{raw_digest}",
                },
                check=False,
            )
            self.assertNotEqual(prefixed_action_digest.returncode, 0)

            parser_match = re.search(
                r'/usr/bin/python3 - "\$handoff_metadata".*?<<\'PY\'\n(?P<script>.*?)\nPY\n',
                deploy,
                re.DOTALL,
            )
            self.assertIsNotNone(parser_match)
            parser = textwrap.dedent(parser_match.group("script"))
            metadata_path = Path(temporary) / "api-artifact.json"
            metadata = {
                "id": int(artifact_id),
                "name": f"platform-host-tools-handoff-{run_id}-{attempt}",
                "expired": False,
                "digest": f"sha256:{raw_digest}",
                "workflow_run": {
                    "id": int(run_id),
                    "run_attempt": int(attempt),
                    "head_sha": target_sha,
                    "head_branch": "dev",
                },
            }

            def validate_api_metadata() -> subprocess.CompletedProcess[str]:
                metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
                return subprocess.run(
                    [
                        "/usr/bin/python3",
                        "-c",
                        parser,
                        str(metadata_path),
                        artifact_id,
                        raw_digest,
                        run_id,
                        attempt,
                        target_sha,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            accepted_api_digest = validate_api_metadata()
            self.assertEqual(accepted_api_digest.returncode, 0, accepted_api_digest.stderr)
            metadata["digest"] = "sha256:" + "9" * 64
            rejected_api_digest = validate_api_metadata()
            self.assertNotEqual(rejected_api_digest.returncode, 0)
            metadata["digest"] = raw_digest
            rejected_unprefixed_api_digest = validate_api_metadata()
            self.assertNotEqual(rejected_unprefixed_api_digest.returncode, 0)

    def test_external_load_checked_out_client_has_no_ssh_material_or_persisted_creds(
        self,
    ) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-external-load.yml"
        ).read_text()

        # Candidate checkout/evaluation steps receive no fixture or SSH secret.
        # load-client has one exception: the fixture-only age identity is
        # exposed only to its named temporary-file staging step.
        for job_name in (
            "validate-external-inputs",
            "load-client",
            "evaluate-load",
        ):
            job = workflow_job(workflow, job_name)
            action_expressions = re.findall(r"\$\{\{(.*?)\}\}", job, re.DOTALL)
            secret_contexts = [
                re.sub(r"\s+", "", expression)
                for expression in action_expressions
                if re.search(r"\bsecrets\b", expression)
            ]
            expected_refs = (
                ["secrets.FIXTURE_MANIFEST_AGE_IDENTITY"]
                if job_name == "load-client"
                else []
            )
            self.assertEqual(secret_contexts, expected_refs, job_name)
            self.assertNotRegex(
                job,
                r"(?:PROD_SSH_(?:HOST|USER|KEY):|SSH_DIR=|id_ed25519)",
                job_name,
            )
            if job_name == "load-client":
                identity_step_start = job.index(
                    "      - name: Stage the fixture-only decrypt identity"
                )
                identity_step_end = job.find("\n      - name:", identity_step_start + 1)
                identity_step = (
                    job[identity_step_start:]
                    if identity_step_end == -1
                    else job[identity_step_start:identity_step_end]
                )
                self.assertIn("environment: fixture-manifest", job)
                self.assertIn(
                    "FIXTURE_MANIFEST_AGE_IDENTITY: ${{ "
                    "secrets.FIXTURE_MANIFEST_AGE_IDENTITY }}",
                    identity_step,
                )
        for job_name in ("fixture-setup", "fixture-finalize"):
            job = workflow_job(workflow, job_name)
            self.assertIn("environment: production", job, job_name)
            self.assertIn("secrets.PROD_SSH_KEY", job, job_name)

        checkout_start = workflow.index("      - name: Checkout reviewed load client")
        checkout_end = workflow.index("      - name:", checkout_start + 1)
        checkout = workflow[checkout_start:checkout_end]
        self.assertIn("persist-credentials: false", checkout)
        self.assertNotIn("persist-credentials: true", checkout)

        decrypt_start = workflow.index(
            "      - name: Decrypt fixture manifest for the trusted load client"
        )
        decrypt_end = workflow.find("\n      - name:", decrypt_start + 1)
        decrypt_step = (
            workflow[decrypt_start:]
            if decrypt_end == -1
            else workflow[decrypt_start:decrypt_end]
        )
        self.assertIn('rm -f -- "$age_identity" "$age_archive"', decrypt_step)
        self.assertIn('test ! -e "$age_identity"', decrypt_step)
        self.assertLess(decrypt_start, checkout_start)

        client_step_names = (
            "Validate exact fixture descriptor and decrypted manifest",
            "Run checked-out external HTTP load client",
            "Evaluate checked-out load report",
        )
        for name in client_step_names:
            step_start = workflow.index(f"      - name: {name}")
            next_step = workflow.find("\n      - name:", step_start + 1)
            step = workflow[step_start:] if next_step == -1 else workflow[step_start:next_step]
            self.assertNotIn("PROD_SSH_HOST:", step, name)
            self.assertNotIn("PROD_SSH_USER:", step, name)
            self.assertNotIn("PROD_SSH_KEY:", step, name)
            self.assertNotIn("SSH_DIR=", step, name)
            self.assertNotIn("SSH_CONTROL_PATH=", step, name)
            self.assertNotIn("FIXTURE_MANIFEST_AGE_IDENTITY", step, name)
            if name == "Run checked-out external HTTP load client":
                self.assertIn("run_checked_out_client", step, name)
                self.assertIn("env -i", step, name)
                self.assertIn("SOURCE_GIT_SHA=", step, name)
                self.assertIn('GITHUB_RUN_ID="$GITHUB_RUN_ID"', step, name)
            if name == "Validate exact fixture descriptor and decrypted manifest":
                self.assertIn(
                    "platform_fixture_credential_transport.py validate-descriptor",
                    step,
                )
                self.assertIn("platform_load.py export-source-binding-env", step)
            self.assertNotIn("SSH_AUTH_SOCK", step, name)
            self.assertNotIn("id_ed25519", step, name)
            self.assertNotIn("ssh_dir", step, name)
            self.assertNotIn("control_path", step, name)

        for name in (
            "Prepare external fixture with ephemeral SSH",
            "Signal fixture completion and collect origin evidence",
            "Exact cleanup of external fixture",
        ):
            step_start = workflow.index(f"      - name: {name}")
            next_step = workflow.find("\n      - name:", step_start + 1)
            step = workflow[step_start:] if next_step == -1 else workflow[step_start:next_step]
            self.assertIn("id_ed25519", step, name)

        self.assertIn("id: fixture-setup", workflow)
        self.assertIn("id: external-finalize", workflow)
        self.assertIn("- name: Remove fixture-setup SSH material", workflow)
        self.assertIn("- name: Remove finalizer SSH material", workflow)
        self.assertIn("if: ${{ always() }}", workflow)
        self.assertIn(
            "needs:\n      - validate-external-inputs\n      - fixture-setup\n      - load-client",
            workflow,
        )
        self.assertIn("steps.fixture-setup.outputs.setup_status", workflow)
        self.assertIn("steps.external-finalize.outputs.remote_status", workflow)
        self.assertIn("steps.external-finalize.outputs.observer_ready", workflow)
        self.assertIn("steps.external-finalize.outputs.finalize_status", workflow)
        self.assertIn("steps.cleanup.outputs.cleanup_status", workflow)

    def test_browser_qa_does_not_silently_fallback_to_production_env(self) -> None:
        qa_source = (REPO_ROOT / "platform/tools/platform_production_qa.py").read_text()

        self.assertIn(
            'configured_env = os.environ.get("PLATFORM_ENV_FILE", "").strip()',
            qa_source,
        )
        self.assertIn(
            'env_file = Path(configured_env) if configured_env else PLATFORM_ROOT / ".env.platform"',
            qa_source,
        )
        self.assertNotIn(
            'live_env = Path("/opt/oldsparky/platform/shared/.env.platform")',
            qa_source,
        )
        self.assertIn(
            "ANALYZE platform.users, platform.sessions, platform.user_roles",
            qa_source,
        )
        self.assertIn("wait_state_counts", qa_source)
        self.assertNotIn("active_query_samples", qa_source)
        self.assertNotIn("activity.query", qa_source)

    def test_release_ref_is_rejected_before_any_build_or_network_work(self) -> None:
        unsafe_refs = ("../escape", "bad/ref", 'bad"json', "-leading", "x" * 101)
        with tempfile.TemporaryDirectory() as temp_dir:
            for release_ref in unsafe_refs:
                with self.subTest(release_ref=release_ref):
                    result = subprocess.run(
                        [str(BUILD_SCRIPT), release_ref],
                        cwd=REPO_ROOT,
                        env={
                            **os.environ,
                            "PLATFORM_RELEASE_OUTPUT_DIR": str(
                                Path(temp_dir) / "releases"
                            ),
                        },
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Release ref", result.stderr)
            self.assertFalse((Path(temp_dir) / "releases").exists())

    def test_dispatch_release_slug_is_exact_and_source_bound(self) -> None:
        script = BUILD_SCRIPT.read_text()
        self.assertIn("--release-slug", script)
        self.assertIn("RELEASE_SLUG_OVERRIDE", script)
        self.assertIn(
            '"$RELEASE_SLUG_OVERRIDE" != *"-${SOURCE_GIT_COMMIT:0:12}"',
            script,
        )
        unsafe_slugs = (
            "gha-123456-2",
            "gha-123456-2-aaaaaaaaaaa",
            "gha-123456-2-AAAAAAAAAAAA",
            "gha-0-2-aaaaaaaaaaaa",
            "gha-123456-0-aaaaaaaaaaaa",
            "gha-123456-2-aaaaaaaaaaaa/escape",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            for release_slug in unsafe_slugs:
                with self.subTest(release_slug=release_slug):
                    result = subprocess.run(
                        [str(BUILD_SCRIPT), "--release-slug", release_slug],
                        cwd=REPO_ROOT,
                        env={
                            **os.environ,
                            "PLATFORM_RELEASE_OUTPUT_DIR": str(
                                Path(temp_dir) / "releases"
                            ),
                        },
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Release slug", result.stderr)
            self.assertFalse((Path(temp_dir) / "releases").exists())

    def test_build_uses_only_tracked_source_and_lock_driven_node_install(self) -> None:
        script = BUILD_SCRIPT.read_text()

        self.assertIn(
            'git -C "$REPO_ROOT" archive --format=tar "$SOURCE_GIT_COMMIT" platform',
            script,
        )
        self.assertIn('"tools/platform_nginx_error_summary.py"', script)
        self.assertIn(
            '"tools/platform_web_runtime_diagnostics_summary.py"', script
        )
        self.assertIn('"tools/platform_storage_evidence_summary.py"', script)
        self.assertIn(
            '"tools/platform_media_migration_diagnostics_summary.py"', script
        )
        self.assertIn("tracked runtime diagnostic helper is missing", script)
        archive_start = script.index(
            'git -C "$REPO_ROOT" archive --format=tar "$SOURCE_GIT_COMMIT" platform'
        )
        helper_check = script.index('"tools/platform_nginx_error_summary.py"')
        prune_start = script.index('rm -rf \\\n  "$STAGING_DIR/.github"')
        self.assertLess(archive_start, helper_check)
        self.assertLess(helper_check, prune_start)
        self.assertIn("/usr/bin/tar --no-same-permissions -xf -", script)
        self.assertIn("status --porcelain=v1 --untracked-files=all -- platform", script)
        self.assertIn('"$PLATFORM_NODE_BIN" "$NPM_CLI" ci', script)
        self.assertIn("Tracked package.json must pin an exact npm version", script)
        self.assertNotIn("rsync", script)
        self.assertNotIn('node_modules/" "$STAGING_DIR', script)
        self.assertIn("rm -rf node_modules .next/cache", script)

        cache_source = (TOOLS_DIR / "platform_build_node_cache.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("def evict_pinned_build_node_cache(", cache_source)
        self.assertIn("caller must hold all four canonical locks", cache_source)
        self.assertIn("node-v26.3.1", cache_source)
        self.assertIn("pinned_archive_required", cache_source)
        self.assertNotIn("def main(", cache_source)

        def record_callbacks(records: list[tuple[str, dict[str, object]]]):
            def write_intent(record: object) -> None:
                assert isinstance(record, dict)
                records.append(("intent", record))

            def write_completion(record: object) -> None:
                assert isinstance(record, dict)
                records.append(("completion", record))

            return write_intent, write_completion

        def no_op_receipts() -> tuple[object, object]:
            return (lambda _record: None, lambda _record: None)

        def make_pinned_cache(base: Path) -> tuple[Path, Path, Path]:
            build_root = base / "build-root"
            build_root.mkdir(mode=0o755)
            os.chmod(build_root, 0o755)
            cache = build_root / f"node-v{platform_live_qa_guard.NODE_VERSION}"
            node_dir = cache / "bin"
            node_dir.mkdir(parents=True)
            node_file = node_dir / "node"
            node_file.write_bytes(b"pinned-node-fixture\n")
            os.chmod(node_file, 0o555)
            os.chmod(node_dir, 0o555)
            tree_sha = platform_live_qa_guard._tree_digest(cache)
            manifest = cache / ".manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "node_archive_sha256": platform_live_qa_guard.NODE_ARCHIVE_SHA256,
                        "tree_sha256": tree_sha,
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            os.chmod(manifest, 0o444)
            os.chmod(cache, 0o555)
            return build_root, cache, node_file

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-empty"
            proc_root.mkdir()
            records: list[tuple[str, dict[str, object]]] = []
            write_intent, write_completion = record_callbacks(records)
            with patch.object(platform_live_qa_guard, "BUILD_NODE_ROOT", build_root):
                result = platform_build_node_cache._evict_cache(
                    build_root,
                    proc_root,
                    write_intent=write_intent,
                    write_completion=write_completion,
                )
            self.assertEqual(result["status"], "removed")
            self.assertEqual(result["node_version"], "26.3.1")
            self.assertEqual(result["regeneration"], "pinned_archive_required")
            self.assertGreater(result["reclaimed_bytes"], 0)
            self.assertFalse(cache.exists())
            self.assertEqual([kind for kind, _ in records], ["intent", "completion"])
            self.assertEqual(records[0][1]["status"], "intent")
            self.assertEqual(records[1][1]["status"], "removed")
            for field in ("cache_dev", "cache_ino", "manifest_tree_sha256"):
                self.assertEqual(records[0][1][field], records[1][1][field])
            self.assertEqual(records[0][1]["total_bytes"], records[1][1]["total_bytes"])
            self.assertEqual(
                set(records[0][1]),
                {
                    "schema",
                    "event",
                    "node_version",
                    "cache_dev",
                    "cache_ino",
                    "manifest_tree_sha256",
                    "total_bytes",
                    "status",
                },
            )
            self.assertEqual(records[1][1]["regeneration"], "pinned_archive_required")

            absent_records: list[tuple[str, dict[str, object]]] = []
            absent_intent, absent_completion = record_callbacks(absent_records)
            absent_result = platform_build_node_cache._evict_cache(
                build_root,
                proc_root,
                write_intent=absent_intent,
                write_completion=absent_completion,
            )
            self.assertEqual(absent_result["status"], "already-absent")
            self.assertIsNone(absent_records[0][1]["cache_ino"])
            self.assertEqual(absent_records[0][1]["total_bytes"], 0)
            self.assertEqual(absent_records[1][1]["status"], "already-absent")
            self.assertNotIn("regeneration", absent_records[1][1])

            def fake_pinned_download(stage: Path) -> None:
                regenerated_node = stage / "node" / "bin" / "node"
                regenerated_node.parent.mkdir(parents=True)
                regenerated_node.write_bytes(b"regenerated-from-pinned-fixture\n")

            with (
                patch.object(platform_live_qa_guard, "BUILD_NODE_ROOT", build_root),
                patch.object(
                    platform_live_qa_guard,
                    "_download_node_runtime",
                    side_effect=fake_pinned_download,
                ) as download,
            ):
                regenerated = platform_live_qa_guard.prepare_build_node()
            download.assert_called_once()
            regenerated_manifest = json.loads(
                (regenerated / ".manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(regenerated, cache)
            self.assertEqual(
                regenerated_manifest["node_archive_sha256"],
                platform_live_qa_guard.NODE_ARCHIVE_SHA256,
            )

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-active"
            fake_process = proc_root / "12345"
            fake_process.mkdir(parents=True)
            (fake_process / "fd").mkdir()
            (fake_process / "exe").symlink_to("/usr/bin/python3")
            (fake_process / "cwd").symlink_to(fixture_root)
            (fake_process / "root").symlink_to("/")
            node_metadata = node_file.stat()
            maps_prefix = (
                f"1000-2000 r-xp 00000000 "
                f"{os.major(node_metadata.st_dev):x}:{os.minor(node_metadata.st_dev):x} "
            ).encode("ascii")
            maps_row = (
                maps_prefix
                + f"{node_metadata.st_ino} /different-mount/node".encode("ascii")
            )
            # Split the identity-bearing maps row exactly across the scanner's
            # 64 KiB read boundary. The inode must still be detected even
            # though the path is an alias outside the cache's textual prefix.
            maps_path = fake_process / "maps"
            row_start = 64 * 1024 - len(maps_prefix)
            maps_path.write_bytes(b"x" * (row_start - 1) + b"\n" + maps_row)
            self.assertEqual(
                maps_path.read_bytes()[64 * 1024 - 1 : 64 * 1024],
                maps_prefix[-1:],
            )
            with self.assertRaisesRegex(
                platform_build_node_cache.BuildNodeCacheError, "is in use"
            ):
                platform_build_node_cache._evict_cache(
                    build_root,
                    proc_root,
                    write_intent=no_op_receipts()[0],
                    write_completion=no_op_receipts()[1],
                )
            self.assertTrue(cache.exists())

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-closing-fd"
            fake_process = proc_root / "12346"
            fd_root = fake_process / "fd"
            fd_root.mkdir(parents=True)
            (fake_process / "exe").symlink_to("/usr/bin/python3")
            (fake_process / "cwd").symlink_to(fixture_root)
            (fake_process / "root").symlink_to("/")
            closing_fd = fd_root / "7"
            closing_fd.symlink_to(node_file)
            node_metadata = node_file.stat()
            maps_row = (
                "1000-2000 r-xp 00000000 "
                f"{os.major(node_metadata.st_dev):x}:{os.minor(node_metadata.st_dev):x} "
                f"{node_metadata.st_ino} /different-mount/node\n"
            ).encode("ascii")
            (fake_process / "maps").write_bytes(maps_row)
            real_readlink = os.readlink

            def fd_closes_during_enumeration(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> str:
                if Path(path) == closing_fd:
                    raise FileNotFoundError("fixture fd closed during scan")
                return real_readlink(path, *args, **kwargs)

            with patch.object(
                platform_build_node_cache.os,
                "readlink",
                side_effect=fd_closes_during_enumeration,
            ):
                with self.assertRaisesRegex(
                    platform_build_node_cache.BuildNodeCacheError, "is in use"
                ):
                    platform_build_node_cache._evict_cache(
                        build_root,
                        proc_root,
                        write_intent=no_op_receipts()[0],
                        write_completion=no_op_receipts()[1],
                    )
            self.assertTrue(cache.exists())

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-empty"
            proc_root.mkdir()
            unexpected = cache / "unexpected"
            unexpected.write_bytes(b"extra")
            os.chmod(unexpected, 0o444)
            with self.assertRaisesRegex(
                platform_build_node_cache.BuildNodeCacheError, "manifest"
            ):
                platform_build_node_cache._evict_cache(
                    build_root,
                    proc_root,
                    write_intent=no_op_receipts()[0],
                    write_completion=no_op_receipts()[1],
                )
            self.assertTrue(cache.exists())

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-empty"
            proc_root.mkdir()
            outside_link = fixture_root / "outside-hardlink"
            os.link(node_file, outside_link)
            with self.assertRaisesRegex(
                platform_build_node_cache.BuildNodeCacheError, "failed validation"
            ):
                platform_build_node_cache._evict_cache(
                    build_root,
                    proc_root,
                    write_intent=no_op_receipts()[0],
                    write_completion=no_op_receipts()[1],
                )
            self.assertTrue(cache.exists())
            self.assertTrue(outside_link.exists())

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root = fixture_root / "build-root"
            build_root.mkdir(mode=0o755)
            os.chmod(build_root, 0o755)
            outside = fixture_root / "outside"
            outside.mkdir()
            cache = build_root / f"node-v{platform_live_qa_guard.NODE_VERSION}"
            cache.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(
                platform_build_node_cache.BuildNodeCacheError, "root is unsafe"
            ):
                platform_build_node_cache._evict_cache(
                    build_root,
                    fixture_root / "proc-empty",
                    write_intent=no_op_receipts()[0],
                    write_completion=no_op_receipts()[1],
                )
            self.assertTrue(outside.exists())

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-empty"
            proc_root.mkdir()
            original_reference_check = platform_build_node_cache._process_references
            calls = 0

            def mutate_after_reference_scan(
                snapshot: object, *, build_root: Path, proc_root: Path
            ) -> bool:
                nonlocal calls
                calls += 1
                if calls == 1:
                    metadata = node_file.stat()
                    os.utime(
                        node_file,
                        ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000_000),
                    )
                return original_reference_check(
                    snapshot, build_root=build_root, proc_root=proc_root
                )

            with patch.object(
                platform_build_node_cache,
                "_process_references",
                side_effect=mutate_after_reference_scan,
            ):
                with self.assertRaisesRegex(
                    platform_build_node_cache.BuildNodeCacheError,
                    "changed during preflight",
                ):
                    platform_build_node_cache._evict_cache(
                        build_root,
                        proc_root,
                        write_intent=no_op_receipts()[0],
                        write_completion=no_op_receipts()[1],
                    )
            self.assertTrue(cache.exists())

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, _node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-empty"
            proc_root.mkdir()
            completion_calls: list[dict[str, object]] = []

            def fail_intent(_record: object) -> None:
                raise OSError("synthetic receipt failure")

            def forbidden_completion(record: object) -> None:
                assert isinstance(record, dict)
                completion_calls.append(record)

            with self.assertRaisesRegex(
                platform_build_node_cache.BuildNodeCacheError, "intent was not durable"
            ):
                platform_build_node_cache._evict_cache(
                    build_root,
                    proc_root,
                    write_intent=fail_intent,
                    write_completion=forbidden_completion,
                )
            self.assertTrue(cache.exists())
            self.assertEqual(completion_calls, [])

        with tempfile.TemporaryDirectory() as temporary:
            fixture_root = Path(temporary)
            build_root, cache, _node_file = make_pinned_cache(fixture_root)
            proc_root = fixture_root / "proc-empty"
            proc_root.mkdir()
            intents: list[dict[str, object]] = []

            def accept_intent(record: object) -> None:
                assert isinstance(record, dict)
                intents.append(record)

            def fail_completion(_record: object) -> None:
                raise OSError("synthetic completion failure")

            with self.assertRaisesRegex(
                platform_build_node_cache.BuildNodeCacheError,
                "removed but completion receipt failed",
            ):
                platform_build_node_cache._evict_cache(
                    build_root,
                    proc_root,
                    write_intent=accept_intent,
                    write_completion=fail_completion,
                )
            self.assertFalse(cache.exists())
            self.assertEqual(intents[0]["status"], "intent")

    def test_clean_git_archive_preserves_runtime_helper_paths_and_bytes(self) -> None:
        helper_names = (
            "platform_nginx_error_summary.py",
            "platform_web_runtime_diagnostics_summary.py",
            "platform_storage_evidence_summary.py",
            "platform_media_migration_diagnostics_summary.py",
        )
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary) / "source"
            for name in helper_names:
                destination = fixture / "platform/tools" / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((TOOLS_DIR / name).read_bytes())
            (fixture / "platform/README.md").write_text("tracked\n", encoding="utf-8")

            subprocess.run(
                ["git", "init", "--quiet", str(fixture)], check=True
            )
            subprocess.run(
                ["git", "-C", str(fixture), "add", "--", "platform"],
                check=True,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(fixture),
                    "-c",
                    "user.name=Platform contract",
                    "-c",
                    "user.email=platform-contract@example.invalid",
                    "commit",
                    "--quiet",
                    "-m",
                    "tracked helpers",
                ],
                check=True,
            )
            archive = subprocess.run(
                ["git", "-C", str(fixture), "archive", "--format=tar", "HEAD", "platform"],
                check=True,
                stdout=subprocess.PIPE,
            )

            with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
                for name in helper_names:
                    member = tar.getmember(f"platform/tools/{name}")
                    extracted = tar.extractfile(member)
                    self.assertIsNotNone(extracted)
                    assert extracted is not None
                    self.assertEqual(extracted.read(), (TOOLS_DIR / name).read_bytes())

    def test_build_resolves_and_freezes_python_dependencies_into_artifact(self) -> None:
        script = BUILD_SCRIPT.read_text()

        self.assertIn(
            'PLATFORM_RELEASE_PYTHON="${PLATFORM_RELEASE_PYTHON:-/usr/bin/python3.12}"',
            script,
        )
        self.assertIn('"$PLATFORM_RELEASE_PYTHON" -I -m venv "$VERIFY_VENV"', script)
        self.assertIn('"$venv_base_python" != "$expected_python"', script)
        self.assertIn('"$python_contract" != "3.12 linux x86_64"', script)
        self.assertIn(
            '"$ROOT_DIR/.venv_platform/bin/python" -I -m pip download', script
        )
        self.assertIn("--only-binary=:all:", script)
        self.assertIn("--require-hashes", script)
        self.assertIn('"$VERIFY_VENV/bin/python" -I -m pip check', script)
        self.assertNotIn('bin/python" -m pip', script)
        self.assertNotIn("/usr/bin/python3 -m venv", script)
        self.assertIn("requirements-platform.lock.txt", script)
        self.assertIn("Resolved Python freeze does not match the tracked lock", script)
        self.assertIn("requirements-platform.freeze.txt", script)
        self.assertIn('platform_validate_wheelhouse.py" create', script)
        self.assertIn('platform_validate_wheelhouse.py" verify', script)
        self.assertIn('platform_validate_release_artifact.py"', script)
        self.assertIn('platform_release_venv_capacity.py" measure', script)
        self.assertIn('python_venv_install_evidence', script)
        self.assertIn('"$VERIFY_VENV"', script)

    def test_build_derives_pip_wheel_from_tracked_lock(self) -> None:
        script = BUILD_SCRIPT.read_text()

        self.assertIn('PINNED_PIP_VERSION="$(\n', script)
        self.assertIn(
            '/usr/bin/python3 -I - "$STAGING_DIR/requirements-platform.lock.txt"',
            script,
        )
        self.assertIn(
            "Tracked Python lock must contain exactly one pinned pip version", script
        )
        self.assertIn(
            'PIP_WHEELS=("$WHEELHOUSE_DIR"/pip-"$PINNED_PIP_VERSION"-*.whl)',
            script,
        )
        self.assertNotIn("pip-26.1.2-", script)

    def test_checksum_record_is_portable_and_installer_validator_is_authoritative(
        self,
    ) -> None:
        build = BUILD_SCRIPT.read_text()
        install = (REPO_ROOT / "platform/tools/platform_release_install.sh").read_text()

        self.assertIn('cd "$OUTPUT_DIR"', build)
        self.assertIn('/usr/bin/sha256sum "$(basename "$ARTIFACT_PATH")"', build)
        self.assertIn("--extract-to", install)
        self.assertNotIn("sha256sum -c", install)
        self.assertIn('/usr/bin/python3 -I -m venv "$NEW_VENV_DIR"', install)
        self.assertIn("--no-index", install)
        self.assertIn(
            'run_isolated_python "$venv_dir/bin/python" -I -B -m pip check',
            install,
        )
        self.assertIn("/usr/bin/env -i", install)
        self.assertIn("PIP_CONFIG_FILE=/dev/null", install)
        self.assertIn(
            '--requirement "$RELEASE_DIR/requirements-platform.lock.txt"',
            install,
        )
        self.assertIn("--require-hashes", install)
        self.assertNotIn('"$SHARED_VENV_DIR/bin/pip" install', install)

        self.assertLess(
            install.index("if ! enforce_required_venv_reuse; then"),
            install.index('NEW_VENV_DIR="$(mktemp -d'),
        )
        self.assertIn("(( SKIP_PYTHON_DEPS == 0 )) || return 1", install)

        policy = (REPO_ROOT / "platform/deploy/python-venv-policy.json").read_text()
        self.assertEqual(
            json.loads(policy),
            {"schema": 1, "transition": "require_fresh_venv"},
        )

        # Exercise the production parser and reuse guard in isolation. The
        # verifier is a harmless test executable; the real production guard
        # still receives the same fixed argument vector and owns the decision.
        function_start = install.index('VENV_INSTALL_POLICY="legacy"')
        function_end = install.index("\nLOCK_HELPER=", function_start)
        production_functions = install[function_start:function_end]
        diagnostic_start = install.index("emit_install_failure_diagnostic() {")
        diagnostic_end = install.index("\ntrap cleanup_failed_install EXIT", diagnostic_start)
        production_diagnostic = install[diagnostic_start:diagnostic_end]

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            release = root / "release"
            deploy = release / "deploy"
            tools = root / "tools"
            shared = root / "shared"
            app = root / "app"
            for directory in (deploy, tools, shared, app):
                directory.mkdir(parents=True, mode=0o700)

            policy_archive = root / f"{RELEASE_SLUG}.tar.gz"
            archive_builder = ReleaseArtifactFixtureBuilder(policy_archive)
            archive_builder.add_file(
                f"{RELEASE_SLUG}/deploy/python-venv-policy.json",
                b'{"schema":1,"transition":"require_proven_reuse"}\n',
                mode=0o644,
            )
            archive_builder.write()
            policy_checksum = Path(f"{policy_archive}.sha256")
            policy_checksum.write_text(
                f"{hashlib.sha256(policy_archive.read_bytes()).hexdigest()}  "
                f"{policy_archive.name}\n",
                encoding="ascii",
            )
            extraction_root = root / "extracted-releases"
            extraction_root.mkdir(mode=0o700)
            with tarfile.open(policy_archive, "r:gz") as archive:
                archived_policy = archive.getmember(
                    f"{RELEASE_SLUG}/deploy/python-venv-policy.json"
                )
                self.assertEqual(archived_policy.mode & 0o777, 0o644)
            extracted = subprocess.run(
                [
                    "/usr/bin/python3",
                    "-I",
                    str(VALIDATOR_SCRIPT),
                    "--artifact",
                    str(policy_archive),
                    "--checksum",
                    str(policy_checksum),
                    "--release-slug",
                    RELEASE_SLUG,
                    "--extract-to",
                    str(extraction_root),
                ],
                cwd=REPO_ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=30,
            )
            self.assertEqual(extracted.returncode, 0, extracted.stderr)
            release = extraction_root / RELEASE_SLUG
            deploy = release / "deploy"
            extracted_policy = deploy / "python-venv-policy.json"
            extracted_metadata = extracted_policy.stat(follow_symlinks=False)
            self.assertEqual(stat.S_IMODE(extracted_metadata.st_mode), 0o644)
            self.assertEqual(extracted_metadata.st_uid, 0)
            self.assertEqual(extracted_metadata.st_gid, 0)
            self.assertEqual(extracted_metadata.st_nlink, 1)

            verifier = tools / "platform_verify_venv_reuse.py"
            verifier_proof = json.dumps(
                {
                    "schema": 1,
                    "release_slug": RELEASE_SLUG,
                    "release_source_sha": "a" * 40,
                    "release_json_sha256": "b" * 64,
                    "venv_dev": 1,
                    "venv_ino": 2,
                    "freeze_sha256": "c" * 64,
                    "wheelhouse_manifest_sha256": "d" * 64,
                    "origin_release_slug": "origin-release",
                    "origin_source_sha": "e" * 40,
                    "origin_release_json_sha256": "f" * 64,
                    "activation_sha256": "0" * 64,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            verifier.write_text(
                "import os, sys\n"
                "with open(os.environ['VERIFIER_MARKER'], 'a', encoding='utf-8') as f:\n"
                "    f.write('called\\n')\n"
                "if int(os.environ['VERIFIER_RC']):\n"
                "    raise SystemExit(int(os.environ['VERIFIER_RC']))\n"
                "print(os.environ['VERIFIER_PROOF'])\n"
            )
            verifier.chmod(0o644)
            capacity_helper = tools / "platform_release_venv_capacity.py"
            capacity_helper.write_text(
                "import os, sys\n"
                "if int(os.environ.get('CAPACITY_RC', '0')):\n"
                "    raise SystemExit(int(os.environ['CAPACITY_RC']))\n"
                "print(os.environ.get('CAPACITY_OUTPUT', '1048576 2097152 134217728'))\n"
            )
            capacity_helper.chmod(0o644)

            # The production disk reader is checked against a real directory;
            # guard threshold cases below use deterministic capacity tuples.
            guard_harness = (
                production_functions
                + "\n"
                + production_diagnostic
                + "\nPREVIOUS_TARGET=/previous\n"
                + "ORIGINAL_PREVIOUS_TARGET=/older\n"
                + "TRANSACTION_STATE=/state\n"
                + "SHARED_VENV_DIR=/shared/.venv\n"
                + "INSTALL_SPACE=$(read_install_space) || exit 91\n"
                + "read -r real_available real_total <<<\"$INSTALL_SPACE\"\n"
                + "[[ \"$real_available\" =~ ^[0-9]+$ && \"$real_total\" =~ ^[1-9][0-9]*$ ]] || exit 92\n"
                + "read_install_space() { printf '%s\\n' \"$TEST_SPACE\"; }\n"
                + "if enforce_required_venv_reuse; then\n"
                + "  : >\"$NEW_VENV_SENTINEL\"\n"
                + "  printf 'accepted:%s' \"$SKIP_PYTHON_DEPS\"\n"
                + "  if [[ -n \"${VENV_REUSE_PROOF:-}\" ]]; then printf ':%s' \"$VENV_REUSE_PROOF\"; fi\n"
                + "  printf '\\n'\n"
                + "else\n"
                + "  printf 'rejected:%s\\n' \"$SKIP_PYTHON_DEPS\"\n"
                + "  INSTALL_DIAGNOSTIC_CLASS=venv_policy\n"
                + f"  PUBLIC_RELEASE_SLUG={RELEASE_SLUG!r}\n"
                + "  emit_install_failure_diagnostic 1\n"
                + "fi\n"
            )

            def run_guard(
                policy_text: str | None,
                *,
                verifier_rc: int = 0,
                verifier_output: str = verifier_proof,
                skip: int = 0,
                space: str = "7516192768 42949672960",
                capacity_rc: int = 0,
                capacity_output: str = "1048576 2097152 134217728",
                policy_shape: str = "regular",
            ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
                policy_path = deploy / "python-venv-policy.json"
                external_policy = deploy / "external-policy.json"
                policy_path.unlink(missing_ok=True)
                external_policy.unlink(missing_ok=True)
                if policy_shape == "regular" and policy_text is not None:
                    policy_path.write_text(policy_text)
                    policy_path.chmod(0o644)
                elif policy_shape == "symlink" and policy_text is not None:
                    external_policy.write_text(policy_text)
                    external_policy.chmod(0o644)
                    policy_path.symlink_to(external_policy.name)
                elif policy_shape == "hardlink" and policy_text is not None:
                    external_policy.write_text(policy_text)
                    external_policy.chmod(0o644)
                    os.link(external_policy, policy_path)
                elif policy_shape == "wrong_mode" and policy_text is not None:
                    policy_path.write_text(policy_text)
                    policy_path.chmod(0o600)
                elif policy_shape == "dangling":
                    policy_path.symlink_to("missing-policy-target.json")
                elif policy_shape == "fifo":
                    os.mkfifo(policy_path, 0o644)
                elif policy_shape != "regular" or policy_text is not None:
                    raise AssertionError("invalid policy test fixture shape")
                marker = root / "verifier-called"
                marker.unlink(missing_ok=True)
                sentinel = root / "new-venv-created"
                sentinel.unlink(missing_ok=True)
                result = subprocess.run(
                    ["/bin/bash", "-c", guard_harness],
                    env={
                        **os.environ,
                        "RELEASE_DIR": str(release),
                        "TOOLS_DIR": str(tools),
                        "SHARED_DIR": str(shared),
                        "APP_DIR": str(app),
                        "SHARED_VENV_DIR": str(shared / ".venv"),
                        "VERIFIER_MARKER": str(marker),
                        "VERIFIER_RC": str(verifier_rc),
                        "VERIFIER_PROOF": verifier_output,
                        "CAPACITY_RC": str(capacity_rc),
                        "CAPACITY_OUTPUT": capacity_output,
                        "TEST_SPACE": space,
                        "NEW_VENV_SENTINEL": str(sentinel),
                        "SKIP_PYTHON_DEPS": str(skip),
                    },
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                return result, marker, sentinel

            valid_policy = '{"schema":1,"transition":"require_proven_reuse"}\n'
            accepted, marker, sentinel = run_guard(valid_policy)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(accepted.stdout.strip(), f"accepted:1:{verifier_proof}")
            self.assertTrue(marker.is_file())
            self.assertTrue(sentinel.is_file())

            empty_proof, marker, sentinel = run_guard(valid_policy, verifier_output="")
            self.assertEqual(empty_proof.returncode, 0, empty_proof.stderr)
            self.assertEqual(empty_proof.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_proof", empty_proof.stderr)
            self.assertTrue(marker.is_file())
            self.assertFalse(sentinel.exists())

            missed, marker, sentinel = run_guard(valid_policy, verifier_rc=1)
            self.assertEqual(missed.returncode, 0, missed.stderr)
            self.assertEqual(missed.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_proof", missed.stderr)
            self.assertTrue(marker.is_file())
            self.assertFalse(sentinel.exists())

            bypass, marker, sentinel = run_guard(valid_policy, skip=1)
            self.assertEqual(bypass.returncode, 0, bypass.stderr)
            self.assertEqual(bypass.stdout.strip(), "rejected:1")
            self.assertIn("stage=venv_policy_preconditions", bypass.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(sentinel.exists())

            malformed, marker, sentinel = run_guard('{"schema":true,"transition":"require_proven_reuse"}\n')
            self.assertEqual(malformed.returncode, 0, malformed.stderr)
            self.assertEqual(malformed.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_parse", malformed.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(sentinel.exists())

            for invalid_policy in (
                '{"schema":1,"transition":"require_proven_reuse","extra":0}\n',
                '{"schema":1,"transition":"allow_cold_install"}\n',
                '{"schema":1,"schema":1,"transition":"require_proven_reuse"}\n',
            ):
                rejected, marker, sentinel = run_guard(invalid_policy)
                self.assertEqual(rejected.returncode, 0, rejected.stderr)
                self.assertEqual(rejected.stdout.strip(), "rejected:0")
                self.assertFalse(marker.exists())
                self.assertFalse(sentinel.exists())

            for invalid_shape in (
                "symlink",
                "hardlink",
                "wrong_mode",
                "dangling",
                "fifo",
            ):
                rejected, marker, sentinel = run_guard(
                    valid_policy
                    if invalid_shape not in {"dangling", "fifo"}
                    else None,
                    policy_shape=invalid_shape,
                )
                self.assertEqual(rejected.returncode, 0, rejected.stderr)
                self.assertEqual(rejected.stdout.strip(), "rejected:0")
                self.assertFalse(marker.exists())
                self.assertFalse(sentinel.exists())

            low_space, marker, sentinel = run_guard(
                valid_policy,
                space=f"{5 * 1024**3 + 128 * 1024**2 - 1} {40 * 1024**3}",
            )
            self.assertEqual(low_space.returncode, 0, low_space.stderr)
            self.assertEqual(low_space.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_space", low_space.stderr)
            self.assertTrue(marker.is_file())
            self.assertFalse(sentinel.exists())

            legacy, marker, sentinel = run_guard(None)
            self.assertEqual(legacy.returncode, 0, legacy.stderr)
            self.assertEqual(legacy.stdout.strip(), "accepted:0")
            self.assertFalse(marker.exists())
            self.assertTrue(sentinel.is_file())

            fresh_policy = '{"schema":1,"transition":"require_fresh_venv"}\n'
            cold_install, marker, sentinel = run_guard(fresh_policy)
            self.assertEqual(cold_install.returncode, 0, cold_install.stderr)
            self.assertEqual(cold_install.stdout.strip(), "accepted:0")
            self.assertFalse(marker.exists(), "fresh policy must bypass reuse proof")
            self.assertTrue(sentinel.is_file())

            fresh_skip, marker, sentinel = run_guard(fresh_policy, skip=1)
            self.assertEqual(fresh_skip.returncode, 0, fresh_skip.stderr)
            self.assertEqual(fresh_skip.stdout.strip(), "rejected:1")
            self.assertIn("stage=venv_policy_preconditions", fresh_skip.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(sentinel.exists())

            fresh_bad_evidence, marker, sentinel = run_guard(
                fresh_policy, capacity_rc=1
            )
            self.assertEqual(fresh_bad_evidence.returncode, 0, fresh_bad_evidence.stderr)
            self.assertEqual(fresh_bad_evidence.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_proof", fresh_bad_evidence.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(sentinel.exists())

            fresh_low_space, marker, sentinel = run_guard(
                fresh_policy,
                space=(
                    f"{5 * 1024**3 + 128 * 1024**2 + 1 * 1024**2 + 2 * 1024**2 + 128 * 1024**2 - 1} "
                    f"{40 * 1024**3}"
                ),
            )
            self.assertEqual(fresh_low_space.returncode, 0, fresh_low_space.stderr)
            self.assertEqual(fresh_low_space.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_space", fresh_low_space.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(sentinel.exists())

            fresh_malformed_evidence, marker, sentinel = run_guard(
                fresh_policy, capacity_output="1048576 2097152"
            )
            self.assertEqual(
                fresh_malformed_evidence.returncode, 0, fresh_malformed_evidence.stderr
            )
            self.assertEqual(fresh_malformed_evidence.stdout.strip(), "rejected:0")
            self.assertIn("stage=venv_policy_proof", fresh_malformed_evidence.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse(sentinel.exists())

        floor_function = production_functions + "\ninstall_space_floor_ok \"$1\" \"$2\"\n"
        threshold_cases = (
            (5 * 1024**3 + 128 * 1024**2, 10 * 1024**3, True),
            (5 * 1024**3 + 128 * 1024**2 - 1, 10 * 1024**3, False),
            (5 * 1024**3 + 128 * 1024**2, 40 * 1024**3, True),
            (5 * 1024**3 + 128 * 1024**2 - 1, 40 * 1024**3, False),
            (10 * 1024**3 + 128 * 1024**2, 100 * 1024**3, True),
            (10 * 1024**3 + 128 * 1024**2 - 1, 100 * 1024**3, False),
        )
        for available, total, expected in threshold_cases:
            result = subprocess.run(
                ["/bin/bash", "-c", floor_function, "bash", str(available), str(total)],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode == 0, expected, result.stderr)

        fresh_threshold_function = (
            production_functions
            + "\ninstall_space_fresh_ok \"$1\" \"$2\" \"$3\"\n"
        )
        additional = 256 * 1024 * 1024
        fresh_threshold_cases = (
            (5 * 1024**3 + 128 * 1024**2 + additional, 10 * 1024**3, additional, True),
            (5 * 1024**3 + 128 * 1024**2 + additional - 1, 10 * 1024**3, additional, False),
            (5 * 1024**3 + 128 * 1024**2 + additional, 40 * 1024**3, additional, True),
            (5 * 1024**3 + 128 * 1024**2 + additional - 1, 40 * 1024**3, additional, False),
            (10 * 1024**3 + 128 * 1024**2 + additional, 100 * 1024**3, additional, True),
            (10 * 1024**3 + 128 * 1024**2 + additional - 1, 100 * 1024**3, additional, False),
            (10 * 1024**3, 40 * 1024**3, 0, False),
        )
        for available, total, required, expected in fresh_threshold_cases:
            result = subprocess.run(
                [
                    "/bin/bash",
                    "-c",
                    fresh_threshold_function,
                    "bash",
                    str(available),
                    str(total),
                    str(required),
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode == 0, expected, result.stderr)

    def test_build_lock_contention_exits_before_source_or_target_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "releases"
            output.mkdir()
            lock_fd = os.open(output, os.O_RDONLY)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = subprocess.run(
                    [str(BUILD_SCRIPT), "contention"],
                    cwd=REPO_ROOT,
                    env={
                        **os.environ,
                        "PLATFORM_RELEASE_OUTPUT_DIR": str(output),
                        "PLATFORM_RELEASE_PYTHON": sys._base_executable,
                    },
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

            self.assertEqual(result.returncode, 3)
            self.assertIn("output lock", result.stderr)
            self.assertEqual(list(output.iterdir()), [])

    def test_dependency_baseline_cli_and_exact_comparison_contract(self) -> None:
        script = BUILD_SCRIPT.read_text()

        self.assertIn("--dependency-baseline", script)
        self.assertIn(
            "Dependency baseline must be a direct release in the output root", script
        )
        for relative in (
            "requirements-platform.txt",
            "requirements-platform.lock.txt",
            "requirements-platform.freeze.txt",
            "wheelhouse/WHEELHOUSE.sha256",
            "apps/platform_web/package-lock.json",
        ):
            self.assertIn(relative, script)
        self.assertIn("/usr/bin/cmp -s", script)
        self.assertIn(
            '"$(path_identity "$DEPENDENCY_BASELINE")" != "$BASELINE_ID"', script
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "releases"
            result = subprocess.run(
                [
                    str(BUILD_SCRIPT),
                    "--dependency-baseline",
                    "relative/release",
                    "enforce",
                ],
                cwd=REPO_ROOT,
                env={
                    **os.environ,
                    "PLATFORM_RELEASE_OUTPUT_DIR": str(output),
                    "PLATFORM_RELEASE_PYTHON": sys._base_executable,
                },
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("absolute", result.stderr)
            self.assertFalse(output.exists())

    def test_baseline_hardlinked_file_is_rejected_before_build_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "releases"
            baseline = output / "candidate-20260811T120000Z"
            (baseline / "wheelhouse").mkdir(parents=True)
            (baseline / "apps/platform_web").mkdir(parents=True)
            for relative in (
                "requirements-platform.txt",
                "requirements-platform.lock.txt",
                "requirements-platform.freeze.txt",
                "wheelhouse/WHEELHOUSE.sha256",
                "apps/platform_web/package-lock.json",
            ):
                path = baseline / relative
                path.write_text("locked\n")
            os.link(
                baseline / "requirements-platform.txt",
                baseline / "requirements-platform.hardlink",
            )

            result = subprocess.run(
                [
                    str(BUILD_SCRIPT),
                    "--dependency-baseline",
                    str(baseline),
                    "enforce",
                ],
                cwd=REPO_ROOT,
                env={
                    **os.environ,
                    "PLATFORM_RELEASE_OUTPUT_DIR": str(output),
                    "PLATFORM_RELEASE_PYTHON": sys._base_executable,
                },
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("metadata is unsafe", result.stderr)
            self.assertEqual(
                sorted(path.name for path in output.iterdir()),
                [baseline.name],
            )

    def test_build_uses_exclusive_promotions_and_records_exact_js_runtime(self) -> None:
        script = BUILD_SCRIPT.read_text()

        self.assertIn('/usr/bin/flock -n "$BUILD_LOCK_FD"', script)
        self.assertIn(
            'STAGING_DIR="$(mktemp -d "$OUTPUT_DIR/.build-stage.XXXXXX")"',
            script,
        )
        self.assertNotIn(".build-$RELEASE_SLUG", script)
        self.assertIn("create_staging_tree", script)
        self.assertIn('STAGING_ID="$(path_identity "$STAGING_DIR")"', script)
        self.assertIn("stat -c '%u:%a:%F'", script)
        self.assertEqual(
            len(re.findall(r"(?m)^[ \t]*create_staging_tree[ \t]*$", script)),
            2,
        )
        self.assertIn('$(path_identity "$STAGING_DIR")" == "$STAGING_ID"', script)
        self.assertIn("REUSE_RELEASE_SLUG%-*", script)
        self.assertIn(
            '"$RELEASE_SLUG" "$RELEASE_REF" "$REUSE_RELEASE_SLUG" "$source_release_ref"',
            script,
        )
        self.assertIn('release_identity" && "$STAGING_DIR"', script)
        self.assertIn('chmod 0755 "$STAGING_DIR"', script)
        self.assertIn('if [[ "$RELEASE_ID" != "$STAGING_ID" ]]; then', script)
        self.assertIn('/usr/bin/mv -nT -- "$STAGING_DIR" "$RELEASE_DIR"', script)
        self.assertIn('"node_version": node_version', script)
        self.assertIn('"npm_version": npm_version', script)
        self.assertIn('EXPECTED_NODE_VERSION="26.3.1"', script)
        self.assertIn('EXPECTED_NPM_VERSION="11.16.0"', script)
        self.assertIn('/usr/bin/chmod -R go-w -- "$STAGING_DIR"', script)
        self.assertIn("! -type l -perm /022 -print -quit", script)

    def test_deployment_handoff_accepts_only_closed_baseline_tuple(self) -> None:
        from tools.platform_workflow_input_guard import WorkflowInputError
        from tools.platform_workflow_input_guard import (
            validate_deployment_payload,
            validate_release_baseline_payload,
        )

        target_sha = "a" * 40
        host_tools = {
            "schema": "1",
            "target_sha": target_sha,
            "host_tools_sha": "b" * 40,
            "artifact_id": "123456",
            "artifact_name": "platform-host-tools-bundle-123456-2",
            "artifact_size": "4096",
            "artifact_digest": "c" * 64,
            "bundle_sha256": "d" * 64,
            "manifest_sha256": "e" * 64,
            "capabilities_sha256": "f" * 64,
            "files_contract_sha256": "0" * 64,
            "modes_contract_sha256": "1" * 64,
            "producer_workflow_path": ".github/workflows/platform-production-deploy.yml",
            "source_ref": "refs/heads/dev",
            "source_digest": target_sha,
            "producer_run_id": "123456",
            "producer_run_attempt": "2",
            "producer_job_id": "123457",
        }
        baseline = {
            "schema": 1,
            "source_sha": "87547df2abd4aa06a07f4dd4b4f730e9912707e1",
            "release_slug": "gha-35511236041-1-87547df2abd4",
            "release_json_sha256": "2" * 64,
            "current_link_dev": 7,
            "current_link_ino": 8,
            "release_dev": 7,
            "release_ino": 9,
            "pending_operation": False,
        }
        validated = validate_release_baseline_payload(baseline)
        self.assertEqual(validated, baseline)

        for field, invalid_value in (
            ("pending_operation", True),
            ("source_sha", "not-a-source-sha"),
            ("current_link_ino", True),
        ):
            with self.subTest(field=field):
                invalid = {**baseline, field: invalid_value}
                with self.assertRaises(WorkflowInputError):
                    validate_release_baseline_payload(invalid)
        extra = {**baseline, "caller_claim": "ignored"}
        with self.assertRaises(WorkflowInputError):
            validate_release_baseline_payload(extra)

        dispatch_bootstrap = {
            "schema": 1,
            "mode": "preflight",
            "runtime_profile": "baseline",
            "release_slug": "gha-37120000000-1-aaaaaaaaaaaa",
            "target_sha": target_sha,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-37120000000-1",
            "classifier_run_id": "37120000000",
            "classifier_run_attempt": "1",
            "web_compression": "enabled",
        }
        validated_bootstrap = validate_deployment_payload(dispatch_bootstrap)
        self.assertEqual(validated_bootstrap["mode"], "preflight")
        self.assertEqual(validated_bootstrap["schema"], "1")
        with self.assertRaises(WorkflowInputError):
            validate_deployment_payload({**dispatch_bootstrap, "mode": "deploy"})

        # The former schema-3 host-tools-plus-baseline tuple is not a runtime
        # deployment authorization. Deploys now require the exact accepted
        # candidate, active-baseline and compatibility evidence envelope.
        preflight = {
            "schema": 3,
            "mode": "deploy",
            "runtime_profile": "baseline",
            "release_slug": "gha-37120000000-1-aaaaaaaaaaaa",
            "target_sha": target_sha,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-37120000000-1",
            "classifier_run_id": "37120000000",
            "classifier_run_attempt": "1",
            "web_compression": "enabled",
            "host_tools": host_tools,
            "baseline_identity": baseline,
        }
        with self.assertRaises(WorkflowInputError):
            validate_deployment_payload(preflight)

    def test_supervisor_rechecks_active_baseline_under_both_release_locks(self) -> None:
        supervisor = DEPLOY_SUPERVISOR.read_text(encoding="utf-8")
        retained_lock = supervisor.index("platform_retained_load_lock_open \\")
        baseline_query = supervisor.index("host-release-baseline-match")
        candidate_artifact = supervisor.index('find "$artifact_dir" -maxdepth 1')
        self.assertLess(retained_lock, baseline_query)
        self.assertLess(baseline_query, candidate_artifact)
        self.assertIn("platform_release_lock_open ||", supervisor)
        self.assertIn("platform_retained_load_lock_open \\\n  || fail", supervisor)
        self.assertIn("baseline_identity_b64", supervisor)

    def test_baseline_reconcile_build_and_deploy_require_cumulative_authorization(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-production-deploy.yml").read_text(
            encoding="utf-8"
        )
        baseline = workflow_job(workflow, "validate-active-baseline")
        dispatch = workflow_job(workflow, "dispatch-baseline-runtime")
        proof = workflow_job(workflow, "validate-baseline-runtime-proof")
        build = workflow_job(workflow, "build-release")
        production = workflow_job(workflow, "production")

        self.assertIn("name: Dispatch exact-target baseline runtime proof", dispatch)
        self.assertIn("actions: write", dispatch)
        self.assertIn("needs.validate-active-baseline.outputs.runtime_required == 'true'", dispatch)
        self.assertIn("platform-security.yml/dispatches", dispatch)
        self.assertIn("validate_security_marker(", baseline)
        self.assertIn("validate_autodeploy_dispatch(", baseline)
        self.assertIn("classify_cumulative_baseline(", baseline)
        self.assertIn("validate_cumulative_reconcile_route(cumulative_result)", baseline)
        self.assertIn('runtime_required = reconcile_route["runtime_required"]', baseline)
        self.assertNotIn(
            "recovery target is not a runtime-sensitive cumulative no-op route",
            baseline,
        )
        self.assertIn("platform_baseline_runtime_proof.py", proof)
        self.assertIn("needs.dispatch-baseline-runtime.result == 'success'", proof)
        self.assertIn("needs.validate-baseline-runtime-proof", build)
        self.assertIn("needs.validate-active-baseline.result == 'success'", build)
        self.assertIn("needs.validate-active-baseline.outputs.cumulative_no_op == 'false'", build)
        self.assertIn("needs.validate-active-baseline.outputs.runtime_required == 'false' ||", build)
        self.assertIn("needs.validate-baseline-runtime-proof.result == 'success'", build)
        self.assertIn("needs.validate-baseline-runtime-proof", production)
        self.assertIn("needs.validate-active-baseline.outputs.runtime_required == 'true'", proof)
        self.assertIn("needs.validate-active-baseline.result == 'success'", production)
        self.assertIn("needs.validate-active-baseline.outputs.cumulative_no_op == 'false'", production)
        self.assertIn("needs.validate-active-baseline.outputs.runtime_required == 'false' ||", production)
        self.assertIn("needs.validate-baseline-runtime-proof.result == 'success'", production)
        self.assertIn("inputs.no_backup_noop_only != true", production)
        self.assertIn("needs.candidate-acceptance.result == 'success'", production)
        self.assertIn("inputs.mode == 'deploy'", production)
        dispatch_validator = workflow_job(workflow, "validate-dispatch")
        self.assertIn("DEPLOY_MODE: ${{ inputs.mode }}", dispatch_validator)
        self.assertIn("handoff_mode=preflight", dispatch_validator)
        self.assertNotIn("handoff_mode=deploy", dispatch_validator)
        self.assertNotIn("DEPLOY_MODE: deploy", build)
        self.assertNotIn("DEPLOY_MODE: ${{ inputs.mode }}", build)

    def test_security_reuse_input_is_origin_bound_and_repackages_canonically(self) -> None:
        source_sha = subprocess.run(
            ["/usr/bin/git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        source_epoch = int(
            subprocess.run(
                ["/usr/bin/git", "-C", str(REPO_ROOT), "show", "-s", "--format=%ct", source_sha],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout.strip()
        )
        run_id = "123456789"
        attempt = "1"
        timestamp = "20260811T120000Z"
        source_ref = f"gha-runtime-{run_id}-{attempt}"
        source_slug = f"{source_ref}-{timestamp}"
        target_slug = f"gha-987654321-2-{source_sha[:12]}"

        def pack_canonical_tree(root: Path, slug: str, epoch: int, destination: Path) -> None:
            tar_process = subprocess.Popen(
                [
                    "/usr/bin/tar",
                    "--sort=name",
                    "--format=posix",
                    "--pax-option=delete=atime,delete=ctime",
                    "--owner=0",
                    "--group=0",
                    "--numeric-owner",
                    f"--mtime=@{epoch}",
                    "-cf",
                    "-",
                    slug,
                ],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert tar_process.stdout is not None
            with destination.open("wb") as archive_output:
                gzip_process = subprocess.run(
                    ["/usr/bin/gzip", "-n"],
                    stdin=tar_process.stdout,
                    stdout=archive_output,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=30,
                )
            tar_process.stdout.close()
            tar_stderr = tar_process.stderr.read() if tar_process.stderr is not None else b""
            tar_status = tar_process.wait(timeout=30)
            self.assertEqual(tar_status, 0, tar_stderr.decode("utf-8", errors="replace"))
            self.assertEqual(
                gzip_process.returncode,
                0,
                gzip_process.stderr.decode("utf-8", errors="replace"),
            )
            destination.chmod(0o600)

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            release_artifact_fixture, "RELEASE_SLUG", source_slug
        ):
            root = Path(temporary)
            source_archive = root / f"{source_slug}.tar.gz"
            source_fixture_archive = root / "validated-fixture.tar.gz"
            source_tree = root / "validated-source-tree"
            payload = release_payload(
                release_slug=source_slug,
                release_ref=source_ref,
                built_at_utc=timestamp,
                source_git_commit=source_sha,
                web_build_id="safe-build-id_123",
                node_version="26.3.1",
                npm_version="11.16.0",
            )
            builder = ReleaseArtifactFixtureBuilder(source_fixture_archive, payload)
            for index, (member, _content) in enumerate(builder.entries):
                member.mtime = source_epoch
                if member.name == f"{source_slug}/RELEASE.json":
                    canonical_release = (
                        json.dumps(
                            payload,
                            indent=2,
                            sort_keys=True,
                            ensure_ascii=True,
                        )
                        + "\n"
                    ).encode("ascii")
                    member.size = len(canonical_release)
                    builder.entries[index] = (member, canonical_release)
            builder.write()
            source_tree.mkdir(mode=0o700)
            artifact_validator.validate_archive(
                source_fixture_archive,
                release_slug=source_slug,
                expected_source_commit=source_sha,
                extract_to=source_tree,
            )
            pack_canonical_tree(source_tree, source_slug, source_epoch, source_archive)
            source_checksum = Path(f"{source_archive}.sha256")
            source_checksum.write_text(
                f"{hashlib.sha256(source_archive.read_bytes()).hexdigest()}  {source_archive.name}\n",
                encoding="ascii",
            )
            reuse_manifest = platform_release_reuse.create_manifest(
                repository_root=REPO_ROOT,
                artifact=source_archive,
                checksum=source_checksum,
                release_slug=source_slug,
                repository="StrayForest/old_sparky",
                source_sha=source_sha,
                security_run_id=run_id,
                security_run_attempt=attempt,
                compression="true",
                python_contract="3.12 linux x86_64",
            )
            manifest_path = root / "reuse-manifest.json"
            manifest_path.write_bytes(
                (
                    json.dumps(reuse_manifest, sort_keys=True, separators=(",", ":"))
                    + "\n"
                ).encode("ascii")
            )
            manifest_path.chmod(0o600)

            outer_path = root / "outer.zip"
            members = (
                (source_archive.name, source_archive.read_bytes()),
                (source_checksum.name, source_checksum.read_bytes()),
                (manifest_path.name, manifest_path.read_bytes()),
            )
            with zipfile.ZipFile(outer_path, "w", compression=zipfile.ZIP_STORED) as outer:
                for name, content in members:
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.compress_type = zipfile.ZIP_STORED
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    outer.writestr(info, content)
            outer_bytes = outer_path.read_bytes()
            artifact_id = 456789
            artifact_name = f"platform-release-reuse-{run_id}-{attempt}"
            artifact_metadata = {
                "id": artifact_id,
                "name": artifact_name,
                "size_in_bytes": len(outer_bytes),
                "digest": f"sha256:{hashlib.sha256(outer_bytes).hexdigest()}",
                "expired": False,
                "workflow_run": {
                    "id": int(run_id),
                    "run_attempt": int(attempt),
                    "head_sha": source_sha,
                    "head_branch": "dev",
                },
            }
            run = {
                "id": int(run_id),
                "run_attempt": int(attempt),
                "workflow_id": 321,
                "path": ".github/workflows/platform-security.yml",
                "name": "Platform security and build",
                "event": "push",
                "head_branch": "dev",
                "head_sha": source_sha,
                "status": "completed",
                "conclusion": "success",
                "html_url": f"https://github.com/StrayForest/old_sparky/actions/runs/{run_id}",
                "repository": {
                    "id": 789,
                    "full_name": "StrayForest/old_sparky",
                    "name": "old_sparky",
                    "owner": {"id": 12, "login": "StrayForest"},
                },
            }
            workflow = {
                "id": 321,
                "path": ".github/workflows/platform-security.yml",
                "name": "Platform security and build",
            }
            required_steps = [
                "Run canonical immutable release builder on trusted dev",
                "Create source-bound canonical release reuse manifest",
                "Upload canonical immutable release reuse input",
            ]
            job = {
                "id": 3210,
                "name": "Trusted dev immutable release runtime",
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {"name": name, "status": "completed", "conclusion": "success"}
                    for name in required_steps
                ],
            }

            class FakeApi:
                def __init__(
                    self,
                    downloaded: bytes = outer_bytes,
                    metadata: dict[str, object] = artifact_metadata,
                    run_payload: dict[str, object] = run,
                ) -> None:
                    self.downloaded = downloaded
                    self.metadata = metadata
                    self.run_payload = run_payload
                    self.download_calls = 0

                def json(self, path: str) -> object:
                    if path == "repos/StrayForest/old_sparky/actions/workflows/platform-security.yml":
                        return workflow
                    if path == f"repos/StrayForest/old_sparky/actions/runs/{run_id}/attempts/{attempt}":
                        return self.run_payload
                    if path == f"repos/StrayForest/old_sparky/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page=1":
                        return {"total_count": 1, "jobs": [job]}
                    if path == f"repos/StrayForest/old_sparky/actions/runs/{run_id}/artifacts?per_page=100&page=1":
                        return {"total_count": 1, "artifacts": [self.metadata]}
                    if path == f"repos/StrayForest/old_sparky/actions/artifacts/{artifact_id}":
                        return self.metadata
                    raise AssertionError(f"unexpected fake API request: {path}")

                def download(self, path: str, destination: Path, *, maximum_bytes: int) -> None:
                    self.download_calls += 1
                    self.asserted_path = path
                    if len(self.downloaded) > maximum_bytes:
                        raise AssertionError("fixture exceeded artifact download limit")
                    destination.write_bytes(self.downloaded)
                    destination.chmod(0o600)

            output_dir = root / "fetched"
            api = FakeApi()
            fetched = platform_security_release_reuse.fetch_reusable_archive(
                api=api,
                repository="StrayForest/old_sparky",
                repository_root=REPO_ROOT,
                run_id=run_id,
                attempt=attempt,
                source_sha=source_sha,
                output_dir=output_dir,
            )
            self.assertEqual(api.download_calls, 1)
            self.assertEqual(
                api.asserted_path,
                f"repos/StrayForest/old_sparky/actions/artifacts/{artifact_id}/zip",
            )
            self.assertEqual(fetched["artifact_id"], str(artifact_id))
            self.assertEqual(fetched["artifact_digest"], artifact_metadata["digest"])
            self.assertEqual(fetched["source_release_slug"], source_slug)
            self.assertEqual(
                fetched["source_archive_sha256"],
                reuse_manifest["source_archive_sha256"],
            )
            self.assertEqual(
                fetched["source_checksum_sha256"],
                hashlib.sha256(source_checksum.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                fetched["source_reuse_manifest_sha256"],
                hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            )
            self.assertEqual(
                {path.name for path in output_dir.iterdir()},
                {
                    source_archive.name,
                    source_checksum.name,
                    "reuse-manifest.json",
                    "source-artifact-identity.json",
                },
            )

            probe_dir = root / "runtime-slug-probe"
            probe_dir.mkdir(mode=0o700)
            probe_tree = probe_dir / "tree"
            probe_tree.mkdir(mode=0o700)
            artifact_validator.validate_archive(
                source_archive,
                release_slug=source_slug,
                expected_source_commit=source_sha,
                extract_to=probe_tree,
            )
            generated_relative_paths = (
                "apps/platform_web/.next/required-server-files.js",
                "apps/platform_web/.next/required-server-files.json",
                "apps/platform_web/.next/standalone/.next/required-server-files.json",
                "apps/platform_web/.next/standalone/server.js",
            )
            for relative in generated_relative_paths:
                generated_file = probe_tree / source_slug / relative
                generated_file.parent.mkdir(parents=True, exist_ok=True)
                generated_file.write_bytes(
                    f"{source_slug}\n{source_ref}\n".encode("ascii")
                )
                generated_file.chmod(0o644)
            probe_archive = probe_dir / f"{source_slug}.tar.gz"
            pack_canonical_tree(probe_tree, source_slug, source_epoch, probe_archive)
            probe_verified_tree = probe_dir / "verified"
            probe_verified_tree.mkdir(mode=0o700)
            artifact_validator.validate_archive(
                probe_archive,
                release_slug=source_slug,
                expected_source_commit=source_sha,
                extract_to=probe_verified_tree,
            )
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "runtime-slug-reference",
            ):
                platform_release_reuse.scan_archive_runtime_slug(
                    probe_archive,
                    release_slug=source_slug,
                    release_ref=source_ref,
                )
            probe_checksum = Path(f"{probe_archive}.sha256")
            probe_checksum.write_text(
                f"{hashlib.sha256(probe_archive.read_bytes()).hexdigest()}  {probe_archive.name}\n",
                encoding="ascii",
            )
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "runtime-slug-reference",
            ):
                platform_release_reuse.create_manifest(
                    repository_root=REPO_ROOT,
                    artifact=probe_archive,
                    checksum=probe_checksum,
                    release_slug=source_slug,
                    repository="StrayForest/old_sparky",
                    source_sha=source_sha,
                    security_run_id=run_id,
                    security_run_attempt=attempt,
                    compression="true",
                    python_contract="3.12 linux x86_64",
                )
            diagnostic_output = io.StringIO()
            with redirect_stderr(diagnostic_output):
                diagnostic_rc = platform_release_reuse.main(
                    [
                        "create-manifest",
                        "--repository-root",
                        str(REPO_ROOT),
                        "--artifact",
                        str(probe_archive),
                        "--checksum",
                        str(probe_checksum),
                        "--release-slug",
                        source_slug,
                        "--repository",
                        "StrayForest/old_sparky",
                        "--source-sha",
                        source_sha,
                        "--security-run-id",
                        run_id,
                        "--security-run-attempt",
                        attempt,
                        "--compression",
                        "true",
                        "--python-contract",
                        "3.12 linux x86_64",
                        "--output",
                        str(probe_dir / "unused-manifest.json"),
                    ]
                )
            self.assertEqual(diagnostic_rc, 1)
            self.assertIn("reason=runtime-slug-reference", diagnostic_output.getvalue())
            self.assertNotIn(str(probe_archive), diagnostic_output.getvalue())
            self.assertEqual(
                platform_release_reuse.diagnostic_reason(
                    platform_release_reuse.ReuseError(str(probe_archive))
                ),
                "validation",
            )
            self.assertEqual(
                platform_security_release_reuse._diagnostic_reason(
                    platform_security_release_reuse.ReuseFetchError(
                        str(probe_archive)
                    )
                ),
                "validation",
            )

            probe_manifest = {
                **reuse_manifest,
                "source_archive_sha256": hashlib.sha256(
                    probe_archive.read_bytes()
                ).hexdigest(),
            }
            probe_manifest_path = probe_dir / "reuse-manifest.json"
            probe_manifest_path.write_bytes(
                (
                    json.dumps(probe_manifest, sort_keys=True, separators=(",", ":"))
                    + "\n"
                ).encode("ascii")
            )
            probe_members = (
                (probe_archive.name, probe_archive.read_bytes()),
                (probe_checksum.name, probe_checksum.read_bytes()),
                (probe_manifest_path.name, probe_manifest_path.read_bytes()),
            )
            probe_outer_path = probe_dir / "outer.zip"
            with zipfile.ZipFile(
                probe_outer_path,
                "w",
                compression=zipfile.ZIP_STORED,
            ) as probe_outer:
                for name, content in probe_members:
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.compress_type = zipfile.ZIP_STORED
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    probe_outer.writestr(info, content)
            probe_outer_bytes = probe_outer_path.read_bytes()
            probe_metadata = {
                **artifact_metadata,
                "size_in_bytes": len(probe_outer_bytes),
                "digest": f"sha256:{hashlib.sha256(probe_outer_bytes).hexdigest()}",
            }
            probe_api = FakeApi(
                probe_outer_bytes,
                metadata=probe_metadata,
            )
            probe_fetch_dir = probe_dir / "fetched"
            with self.assertRaisesRegex(
                platform_security_release_reuse.ReuseFetchError,
                "inner-content-runtime-slug-reference",
            ):
                platform_security_release_reuse.fetch_reusable_archive(
                    api=probe_api,
                    repository="StrayForest/old_sparky",
                    repository_root=REPO_ROOT,
                    run_id=run_id,
                    attempt=attempt,
                    source_sha=source_sha,
                    output_dir=probe_fetch_dir,
                )
            self.assertEqual(probe_api.download_calls, 1)
            self.assertFalse(probe_fetch_dir.exists())

            target_tree = root / target_slug
            target_tree.mkdir(mode=0o755)
            metadata_output = root / "reuse-metadata.json"
            platform_release_reuse.prepare_reuse_tree(
                repository_root=REPO_ROOT,
                artifact=Path(fetched["archive_path"]),
                checksum=Path(fetched["checksum_path"]),
                manifest_path=Path(fetched["manifest_path"]),
                output_tree=target_tree,
                metadata_output=metadata_output,
                source_release_slug=source_slug,
                target_release_slug=target_slug,
                repository="StrayForest/old_sparky",
                source_sha=source_sha,
                security_run_id=run_id,
                security_run_attempt=attempt,
            )
            target_archive = root / f"{target_slug}.tar.gz"
            pack_canonical_tree(root, target_slug, source_epoch, target_archive)
            pax_relative = (
                "liveqa-runtime/browsers/chromium-1228/"
                "chrome-linux64/chrome_sandbox"
            )
            with (
                tarfile.open(Path(fetched["archive_path"]), mode="r:gz") as source_tar,
                tarfile.open(target_archive, mode="r:gz") as target_tar,
            ):
                source_member = source_tar.getmember(f"{source_slug}/{pax_relative}")
                target_member = target_tar.getmember(f"{target_slug}/{pax_relative}")
                self.assertNotEqual(
                    source_member.pax_headers.get("path"),
                    target_member.pax_headers.get("path"),
                )
                self.assertEqual(
                    platform_release_reuse._normalized_member_pax_headers(
                        source_member,
                        release_slug=source_slug,
                        release_ref=source_ref,
                    ),
                    platform_release_reuse._normalized_member_pax_headers(
                        target_member,
                        release_slug=target_slug,
                        release_ref=target_slug,
                    ),
                )
            directory_pax_records: dict[
                str, dict[str, tuple[str | None, tuple[tuple[str, str], ...]]]
            ] = {}
            trailing_directory_pax_count = 0
            for archive_path, slug, release_ref in (
                (Path(fetched["archive_path"]), source_slug, source_ref),
                (target_archive, target_slug, target_slug),
            ):
                records: dict[str, tuple[str | None, tuple[tuple[str, str], ...]]] = {}
                with tarfile.open(archive_path, mode="r:gz") as archive:
                    for member in archive:
                        if not member.isdir():
                            continue
                        relative = platform_release_reuse._normalized_member_relative_path(
                            member,
                            release_slug=slug,
                            release_ref=release_ref,
                        )
                        pax_path = member.pax_headers.get("path")
                        if pax_path is not None:
                            self.assertIn(pax_path, {member.name, f"{member.name}/"})
                            trailing_directory_pax_count += int(
                                pax_path == f"{member.name}/"
                            )
                        records[relative] = (
                            pax_path,
                            platform_release_reuse._normalized_member_pax_headers(
                                member,
                                release_slug=slug,
                                release_ref=release_ref,
                            ),
                        )
                directory_pax_records[slug] = records
            self.assertGreater(trailing_directory_pax_count, 0)
            self.assertEqual(
                set(directory_pax_records[source_slug]),
                set(directory_pax_records[target_slug]),
            )
            self.assertTrue(
                any(
                    directory_pax_records[source_slug][relative][0]
                    != directory_pax_records[target_slug][relative][0]
                    and directory_pax_records[source_slug][relative][1]
                    == directory_pax_records[target_slug][relative][1]
                    for relative in directory_pax_records[source_slug]
                )
            )
            pax_boundary_directory = (
                "liveqa-runtime/browsers/chromium-1228/"
                "chrome-linux64/resources/accessibility"
            )
            self.assertGreater(
                len(f"{source_slug}/{pax_boundary_directory}".encode("utf-8")),
                100,
            )
            self.assertGreater(
                len(f"{target_slug}/{pax_boundary_directory}".encode("utf-8")),
                100,
            )
            with (
                tarfile.open(Path(fetched["archive_path"]), mode="r:gz") as source_tar,
                tarfile.open(target_archive, mode="r:gz") as target_tar,
            ):
                source_directory = source_tar.getmember(
                    f"{source_slug}/{pax_boundary_directory}"
                )
                target_directory = target_tar.getmember(
                    f"{target_slug}/{pax_boundary_directory}"
                )
                self.assertTrue(source_directory.isdir())
                self.assertTrue(target_directory.isdir())
                self.assertEqual(
                    source_directory.pax_headers.get("path"),
                    f"{source_directory.name}/",
                )
                self.assertEqual(
                    target_directory.pax_headers.get("path"),
                    f"{target_directory.name}/",
                )
                self.assertEqual(
                    platform_release_reuse._normalized_member_relative_path(
                        source_directory,
                        release_slug=source_slug,
                        release_ref=source_ref,
                    ),
                    pax_boundary_directory,
                )
                self.assertEqual(
                    platform_release_reuse._normalized_member_relative_path(
                        target_directory,
                        release_slug=target_slug,
                        release_ref=target_slug,
                    ),
                    pax_boundary_directory,
                )
            nonpath_pax_source = tarfile.TarInfo(f"{source_slug}/{pax_relative}")
            nonpath_pax_source.pax_headers = {"comment": "source"}
            nonpath_pax_target = tarfile.TarInfo(f"{target_slug}/{pax_relative}")
            nonpath_pax_target.pax_headers = {"comment": "target"}
            self.assertNotEqual(
                platform_release_reuse._normalized_member_pax_headers(
                    nonpath_pax_source,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                platform_release_reuse._normalized_member_pax_headers(
                    nonpath_pax_target,
                    release_slug=target_slug,
                    release_ref=target_slug,
                ),
            )
            self.assertGreater(
                len(f"{source_slug}/{pax_relative}".encode("utf-8")),
                100,
            )
            self.assertLess(
                len(f"{target_slug}/{pax_relative}".encode("utf-8")),
                100,
            )
            tampered_path_member = tarfile.TarInfo(f"{source_slug}/{pax_relative}")
            tampered_path_member.pax_headers = {
                "path": f"{source_slug}/{pax_relative}.tampered"
            }
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "pax-path-member-mismatch",
            ):
                platform_release_reuse._normalized_member_pax_headers(
                    tampered_path_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                )
            canonical_directory_member = tarfile.TarInfo(
                f"{source_slug}/apps/platform_web/directory"
            )
            canonical_directory_member.type = tarfile.DIRTYPE
            canonical_directory_member.pax_headers = {
                "path": f"{canonical_directory_member.name}/"
            }
            self.assertEqual(
                platform_release_reuse._normalized_member_pax_headers(
                    canonical_directory_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                (),
            )
            double_slash_directory = tarfile.TarInfo(canonical_directory_member.name)
            double_slash_directory.type = tarfile.DIRTYPE
            double_slash_directory.pax_headers = {
                "path": f"{double_slash_directory.name}//"
            }
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "pax-path-member-mismatch",
            ):
                platform_release_reuse._normalized_member_pax_headers(
                    double_slash_directory,
                    release_slug=source_slug,
                    release_ref=source_ref,
                )
            trailing_slash_file = tarfile.TarInfo(
                f"{source_slug}/apps/platform_web/file"
            )
            trailing_slash_file.pax_headers = {
                "path": f"{trailing_slash_file.name}/"
            }
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "pax-path-member-mismatch",
            ):
                platform_release_reuse._normalized_member_pax_headers(
                    trailing_slash_file,
                    release_slug=source_slug,
                    release_ref=source_ref,
                )
            unicode_path_member = tarfile.TarInfo(
                f"{source_slug}/apps/platform_web/épreuve.js"
            )
            unicode_path_member.pax_headers = {"path": unicode_path_member.name}
            self.assertEqual(
                platform_release_reuse._normalized_member_pax_headers(
                    unicode_path_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                (),
            )
            self.assertEqual(
                platform_release_reuse._normalized_member_relative_path(
                    unicode_path_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                "apps/platform_web/épreuve.js",
            )
            unicode_directory_member = tarfile.TarInfo(
                f"{source_slug}/apps/platform_web/épreuve"
            )
            unicode_directory_member.type = tarfile.DIRTYPE
            unicode_directory_member.pax_headers = {
                "path": f"{unicode_directory_member.name}/"
            }
            self.assertEqual(
                platform_release_reuse._normalized_member_pax_headers(
                    unicode_directory_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                (),
            )
            trailing_slash_member = tarfile.TarInfo(
                f"{source_slug}/apps/platform_web/directory/"
            )
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "archive-member-path",
            ):
                platform_release_reuse._normalized_member_relative_path(
                    trailing_slash_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                )
            source_link_member = tarfile.TarInfo(f"{source_slug}/links/current")
            source_link_member.type = tarfile.SYMTYPE
            source_link_member.linkname = "releases/current"
            source_link_member.pax_headers = {"linkpath": "releases/current"}
            target_link_member = tarfile.TarInfo(f"{target_slug}/links/current")
            target_link_member.type = tarfile.SYMTYPE
            target_link_member.linkname = "releases/current"
            target_link_member.pax_headers = {"linkpath": "releases/current"}
            self.assertEqual(
                platform_release_reuse._normalized_member_pax_headers(
                    source_link_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                platform_release_reuse._normalized_member_pax_headers(
                    target_link_member,
                    release_slug=target_slug,
                    release_ref=target_slug,
                ),
            )
            target_link_member.pax_headers = {"linkpath": "releases/forged"}
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "pax-linkpath-member-mismatch",
            ):
                platform_release_reuse._normalized_member_pax_headers(
                    target_link_member,
                    release_slug=target_slug,
                    release_ref=target_slug,
                )
            target_link_member.linkname = "releases/other"
            target_link_member.pax_headers = {"linkpath": "releases/other"}
            self.assertNotEqual(
                platform_release_reuse._normalized_member_pax_headers(
                    source_link_member,
                    release_slug=source_slug,
                    release_ref=source_ref,
                ),
                platform_release_reuse._normalized_member_pax_headers(
                    target_link_member,
                    release_slug=target_slug,
                    release_ref=target_slug,
                ),
            )
            compared = platform_release_reuse.compare_archives(
                source_archive=Path(fetched["archive_path"]),
                source_slug=source_slug,
                target_archive=target_archive,
                target_slug=target_slug,
                expected_source_sha=source_sha,
            )
            self.assertGreater(compared, 1)
            cli_compare = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    str(TOOLS_DIR / "platform_release_reuse.py"),
                    "compare",
                    "--source-archive",
                    str(fetched["archive_path"]),
                    "--source-slug",
                    source_slug,
                    "--target-archive",
                    str(target_archive),
                    "--target-slug",
                    target_slug,
                    "--expected-source-sha",
                    source_sha,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(cli_compare.returncode, 0, cli_compare.stderr)
            self.assertIn("RELEASE_REUSE_EQUIVALENCE schema=1", cli_compare.stdout)

            long_target_slug = f"gha-{'9' * 32}-{'8' * 32}-{source_sha[:12]}"
            long_target_tree = root / long_target_slug
            long_target_tree.mkdir(mode=0o755)
            platform_release_reuse.prepare_reuse_tree(
                repository_root=REPO_ROOT,
                artifact=Path(fetched["archive_path"]),
                checksum=Path(fetched["checksum_path"]),
                manifest_path=Path(fetched["manifest_path"]),
                output_tree=long_target_tree,
                metadata_output=root / "long-target-reuse-metadata.json",
                source_release_slug=source_slug,
                target_release_slug=long_target_slug,
                repository="StrayForest/old_sparky",
                source_sha=source_sha,
                security_run_id=run_id,
                security_run_attempt=attempt,
            )
            long_target_archive = root / f"{long_target_slug}.tar.gz"
            pack_canonical_tree(root, long_target_slug, source_epoch, long_target_archive)
            reverse_pax_relative = "apps/platform_web/package-lock.json"
            self.assertLess(
                len(f"{source_slug}/{reverse_pax_relative}".encode("utf-8")),
                100,
            )
            self.assertGreater(
                len(f"{long_target_slug}/{reverse_pax_relative}".encode("utf-8")),
                100,
            )
            with (
                tarfile.open(Path(fetched["archive_path"]), mode="r:gz") as source_tar,
                tarfile.open(long_target_archive, mode="r:gz") as target_tar,
            ):
                source_member = source_tar.getmember(
                    f"{source_slug}/{reverse_pax_relative}"
                )
                target_member = target_tar.getmember(
                    f"{long_target_slug}/{reverse_pax_relative}"
                )
                self.assertNotEqual(
                    source_member.pax_headers.get("path"),
                    target_member.pax_headers.get("path"),
                )
                self.assertEqual(
                    platform_release_reuse._normalized_member_pax_headers(
                        source_member,
                        release_slug=source_slug,
                        release_ref=source_ref,
                    ),
                    platform_release_reuse._normalized_member_pax_headers(
                        target_member,
                        release_slug=long_target_slug,
                        release_ref=long_target_slug,
                    ),
                )
            self.assertGreater(
                platform_release_reuse.compare_archives(
                    source_archive=Path(fetched["archive_path"]),
                    source_slug=source_slug,
                    target_archive=long_target_archive,
                    target_slug=long_target_slug,
                    expected_source_sha=source_sha,
                ),
                1,
            )

            changed_path = target_tree / "requirements-platform.txt"
            self.assertTrue(changed_path.is_file())
            original_bytes = changed_path.read_bytes()
            original_mode = stat.S_IMODE(changed_path.stat().st_mode)
            changed_path.chmod(original_mode | stat.S_IWUSR)
            changed_path.write_bytes(original_bytes + b"tampered")
            changed_path.chmod(original_mode)
            tampered_target_archive = root / "tampered-target.tar.gz"
            pack_canonical_tree(root, target_slug, source_epoch, tampered_target_archive)
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "equivalence-content",
            ):
                platform_release_reuse.compare_archives(
                    source_archive=Path(fetched["archive_path"]),
                    source_slug=source_slug,
                    target_archive=tampered_target_archive,
                    target_slug=target_slug,
                    expected_source_sha=source_sha,
                )
            changed_path.chmod(original_mode | stat.S_IWUSR)
            changed_path.write_bytes(original_bytes)
            changed_path.chmod(original_mode)

            target_release_path = target_tree / "RELEASE.json"
            original_release_bytes = target_release_path.read_bytes()
            original_release_mode = stat.S_IMODE(target_release_path.stat().st_mode)
            target_release = json.loads(original_release_bytes.decode("ascii"))
            target_release["web_build_id"] = "different-build-id_123"
            changed_release_bytes = (
                json.dumps(
                    target_release,
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=True,
                )
                + "\n"
            ).encode("ascii")
            target_release_path.chmod(original_release_mode | stat.S_IWUSR)
            target_release_path.write_bytes(changed_release_bytes)
            target_release_path.chmod(original_release_mode)
            tampered_identity_archive = root / "tampered-identity.tar.gz"
            pack_canonical_tree(root, target_slug, source_epoch, tampered_identity_archive)
            with self.assertRaisesRegex(
                platform_release_reuse.ReuseError,
                "equivalence-release-fields",
            ):
                platform_release_reuse.compare_archives(
                    source_archive=Path(fetched["archive_path"]),
                    source_slug=source_slug,
                    target_archive=tampered_identity_archive,
                    target_slug=target_slug,
                    expected_source_sha=source_sha,
                )
            target_release_path.chmod(original_release_mode | stat.S_IWUSR)
            target_release_path.write_bytes(original_release_bytes)
            target_release_path.chmod(original_release_mode)

            reordered_job = {
                **job,
                "steps": [
                    {"name": name, "status": "completed", "conclusion": "success"}
                    for name in reversed(required_steps)
                ],
            }
            with self.assertRaisesRegex(
                platform_security_release_reuse.ReuseFetchError,
                "producer-proof-step-order",
            ):
                platform_security_release_reuse._validate_producer_job([reordered_job])

            tampered_api = FakeApi(b"not a zip")
            tampered_output = root / "tampered"
            with self.assertRaisesRegex(
                platform_security_release_reuse.ReuseFetchError,
                "reuse-outer-digest",
            ):
                platform_security_release_reuse.fetch_reusable_archive(
                    api=tampered_api,
                    repository="StrayForest/old_sparky",
                    repository_root=REPO_ROOT,
                    run_id=run_id,
                    attempt=attempt,
                    source_sha=source_sha,
                    output_dir=tampered_output,
                )
            self.assertEqual(tampered_api.download_calls, 1)
            self.assertFalse(tampered_output.exists())

            malicious_outer_path = root / "malicious-outer.zip"
            with zipfile.ZipFile(
                malicious_outer_path, "w", compression=zipfile.ZIP_STORED
            ) as malicious_outer:
                for name, content in (
                    *members,
                    ("unexpected.txt", b"extra member"),
                ):
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.compress_type = zipfile.ZIP_STORED
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    malicious_outer.writestr(info, content)
            malicious_bytes = malicious_outer_path.read_bytes()
            malicious_metadata = {
                **artifact_metadata,
                "size_in_bytes": len(malicious_bytes),
                "digest": f"sha256:{hashlib.sha256(malicious_bytes).hexdigest()}",
            }
            malicious_api = FakeApi(
                malicious_bytes,
                metadata=malicious_metadata,
            )
            malicious_output = root / "malicious"
            with self.assertRaisesRegex(
                platform_security_release_reuse.ReuseFetchError,
                "reuse-outer-members",
            ):
                platform_security_release_reuse.fetch_reusable_archive(
                    api=malicious_api,
                    repository="StrayForest/old_sparky",
                    repository_root=REPO_ROOT,
                    run_id=run_id,
                    attempt=attempt,
                    source_sha=source_sha,
                    output_dir=malicious_output,
                )
            self.assertEqual(malicious_api.download_calls, 1)
            self.assertFalse(malicious_output.exists())

            untrusted_run_api = FakeApi(
                run_payload={**run, "event": "pull_request"}
            )
            untrusted_run_output = root / "untrusted-run"
            with self.assertRaisesRegex(
                platform_security_release_reuse.ReuseFetchError,
                "security-run-identity",
            ):
                platform_security_release_reuse.fetch_reusable_archive(
                    api=untrusted_run_api,
                    repository="StrayForest/old_sparky",
                    repository_root=REPO_ROOT,
                    run_id=run_id,
                    attempt=attempt,
                    source_sha=source_sha,
                    output_dir=untrusted_run_output,
                )
            self.assertEqual(untrusted_run_api.download_calls, 0)
            self.assertFalse(untrusted_run_output.exists())

    def test_production_release_reuse_is_required_and_fails_closed(self) -> None:
        action = (REPO_ROOT / ".github/actions/platform-release-build/build.sh").read_text(
            encoding="utf-8"
        )
        action_contract = (
            REPO_ROOT / ".github/actions/platform-release-build/action.yml"
        ).read_text(encoding="utf-8")
        builder = BUILD_SCRIPT.read_text(encoding="utf-8")
        production_workflow = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        production_build = workflow_job(production_workflow, "build-release")
        deploy_only_build = workflow_job(production_workflow, "build-deploy-release")
        classifier = workflow_job(production_workflow, "validate-classifier")
        reuse_predicate_start = classifier.index("required = bool(")
        reuse_predicate_end = classifier.index(
            "print(str(required).lower())", reuse_predicate_start
        )
        reuse_predicate = classifier[reuse_predicate_start:reuse_predicate_end]
        self.assertIn('mode in {"deploy", "baseline-reconcile"}', reuse_predicate)
        self.assertIn('compression == "enabled"', reuse_predicate)
        self.assertIn('manifest["class"] == "full"', reuse_predicate)
        self.assertIn('manifest["deployable"] is True', reuse_predicate)
        self.assertIn(
            '(manifest["runtime_sensitive"] is True or manifest["fallback"] is True)',
            reuse_predicate,
        )
        self.assertNotIn('"recovery-deploy"', reuse_predicate)
        self.assertIn('if [[ "$REUSE_REQUIRED" == true ]]; then', action)
        self.assertIn('platform_security_release_reuse.py" fetch', action)
        self.assertIn("--reuse-artifact", action)
        fetch_index = action.index('platform_security_release_reuse.py" fetch')
        fetch_command_end = action.index('--github-output "$GITHUB_OUTPUT"', fetch_index)
        self.assertIn(
            '--repository-root "$GITHUB_WORKSPACE/target-source"',
            action[fetch_index:fetch_command_end],
        )
        self.assertLess(fetch_index, action.index('sudo install -d -o root -g root -m 0700 "$reuse_input"'))
        self.assertIn("source_archive_sha256", action)
        self.assertIn("source_checksum_sha256", action)
        self.assertIn("source_reuse_manifest_sha256", action)
        self.assertIn('sudo sha256sum -- "$root_file"', action)
        self.assertIn('platform_release_reuse.py" prepare', builder)
        self.assertIn("set -euo pipefail", action[:100])
        self.assertNotIn("||", action[fetch_index:fetch_command_end])
        self.assertIn('CURRENT_PHASE="archive-reuse"', builder)
        self.assertIn('if (( reuse_argument_count == 6 )); then', builder)
        self.assertIn('platform_release_reuse.py" prepare', builder)
        for marker in (
            "--sort=name",
            "--format=posix",
            "--pax-option=delete=atime,delete=ctime",
            "--owner=0",
            "--group=0",
            "--numeric-owner",
            '--mtime="@$SOURCE_DATE_EPOCH"',
            "/usr/bin/gzip -n >\"$ARTIFACT_TEMP\"",
        ):
            self.assertIn(marker, builder)
        validate_index = builder.index('platform_validate_release_artifact.py"')
        equivalence_index = builder.index('CURRENT_PHASE="archive-reuse-equivalence"')
        publish_index = action_contract.index('- name: Publish immutable release artifact')
        build_index = action_contract.index('- name: Build immutable release artifact in CI')
        self.assertLess(validate_index, equivalence_index)
        self.assertLess(build_index, publish_index)
        self.assertIn('platform_release_reuse.py" compare', builder[equivalence_index:])
        self.assertIn('--source-archive "$REUSE_ARTIFACT"', builder[equivalence_index:])
        self.assertIn('--target-archive "$ARTIFACT_PATH"', builder[equivalence_index:])
        self.assertIn('--expected-source-sha "$SOURCE_GIT_COMMIT"', builder[equivalence_index:])
        self.assertIn("ref: ${{ github.workflow_sha }}", production_build)
        self.assertIn("ref: ${{ github.workflow_sha }}", deploy_only_build)
        self.assertIn("target-sha: ${{ env.TARGET_SHA }}", production_build)
        self.assertIn("target-sha: ${{ env.TARGET_SHA }}", deploy_only_build)
        self.assertIn('"$GITHUB_SHA" != "$TARGET_SHA"', action)
        self.assertIn("reuse_required: ${{ steps.validate_manifest.outputs.reuse_required }}", production_workflow)
        self.assertIn("reuse-required: ${{ needs.validate-classifier.outputs.reuse_required }}", production_workflow)
        self.assertIn("actions: read", workflow_job(production_workflow, "build-release"))


if __name__ == "__main__":
    unittest.main()
