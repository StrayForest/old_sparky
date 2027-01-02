"""Static and adversarial contracts for production SSH workflow boundaries."""

from __future__ import annotations

import json
import hashlib
import contextlib
import io
import os
import re
from pathlib import Path
import sys
import tempfile
import subprocess
import textwrap
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from urllib.response import addinfourl
import uuid
import zipfile
import warnings

import yaml


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLATFORM_ROOT.parent
WORKFLOW_ROOT = REPO_ROOT / ".github/workflows"
sys.path.insert(0, str(PLATFORM_ROOT))

from tools.platform_workflow_input_guard import (  # noqa: E402
    WorkflowInputError,
    _write_private_json,
    validate_confirmation,
    validate_control_email,
    validate_external_payload,
    validate_target_sha,
    validate_utc_timestamp,
)
from tools import (  # noqa: E402
    platform_media_migration_diagnostics_summary,
    platform_prepare_artifact_dir,
    platform_live_qa_sequence,
    platform_workflow_remote_dispatch,
)


WORKFLOWS = {
    "as12": "platform-production-as12-proof.yml",
    "runtime": "platform-production-web-runtime-diagnostics.yml",
    "profile": "platform-production-profile-review-fixture.yml",
    "live": "platform-live-user-qa.yml",
    "translation": "platform-patch-translation-qa.yml",
}


def _handoff_receipt_identity(
    *, mode: str = "deploy", target_sha: str = "a" * 40
) -> dict[str, str]:
    return {
        "actual_deployment_receipt_artifact_id": "81",
        "actual_deployment_receipt_artifact_digest": "sha256:" + "b" * 64,
        "actual_deployment_receipt_sha256": "c" * 64,
        "actual_deployment_receipt_mode": mode,
        "actual_deployment_receipt_source_sha": target_sha,
        "actual_deployment_receipt_release_slug": f"gha-12-2-{target_sha[:12]}",
    }


class AutomaticLiveQASequenceContractTests(unittest.TestCase):
    def test_parent_handoff_authorization_binds_exact_receipt_and_both_runs(self) -> None:
        target = "a" * 40
        slug = "gha-12-2-aaaaaaaaaaaa"
        document = {
            "schema": 2,
            "kind": platform_live_qa_sequence.HANDOFF_AUTH_KIND,
            "repository": "StrayForest/old_sparky",
            "deploy_workflow_path": platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH,
            "deploy_run_id": "12",
            "deploy_run_attempt": "2",
            **_handoff_receipt_identity(),
            "sequence_workflow_path": platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
            "sequence_workflow_id": 77,
            "sequence_run_id": "90",
            "sequence_run_attempt": "1",
        }
        kwargs = {
            "repository": "StrayForest/old_sparky",
            "parent_run_id": 12,
            "parent_attempt": 2,
            "target_sha": target,
            "release_slug": slug,
            "receipt_identity": _handoff_receipt_identity(),
            "sequence_run_id": 90,
            "sequence_attempt": 1,
            "sequence_workflow_id": 77,
        }
        self.assertEqual(
            platform_live_qa_sequence.validate_handoff_authorization(document, **kwargs),
            document,
        )
        baseline_document = {
            **document,
            **_handoff_receipt_identity(mode="baseline-reconcile"),
        }
        self.assertEqual(
            platform_live_qa_sequence.validate_handoff_authorization(
                baseline_document,
                **{
                    **kwargs,
                    "receipt_identity": _handoff_receipt_identity(
                        mode="baseline-reconcile"
                    ),
                },
            ),
            baseline_document,
        )
        for changes in (
            {"deploy_run_id": "13"},
            {"deploy_run_attempt": "1"},
            {"actual_deployment_receipt_source_sha": "b" * 40},
            {"actual_deployment_receipt_mode": "recovery-deploy"},
            {"actual_deployment_receipt_artifact_id": "0"},
            {"actual_deployment_receipt_artifact_digest": "sha256:invalid"},
            {"actual_deployment_receipt_sha256": "not-a-digest"},
            {"actual_deployment_receipt_release_slug": "unsafe"},
            {"schema": 1},
            {"sequence_run_id": "91"},
            {"sequence_run_attempt": "2"},
            {"sequence_workflow_id": 78},
            {"unexpected": "field"},
        ):
            with self.subTest(changes=changes), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ):
                platform_live_qa_sequence.validate_handoff_authorization(
                    {**document, **changes}, **kwargs
                )

    def test_exact_deployment_receipt_binds_upload_id_digest_and_raw_receipt_sha(self) -> None:
        target = "a" * 40
        receipt = {
            "schema": 1,
            "kind": platform_live_qa_sequence.DEPLOY_RECEIPT_KIND,
            "repository": "StrayForest/old_sparky",
            "workflow_path": platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH,
            "run_id": "12",
            "run_attempt": "2",
            "runner_sha": target,
            "mode": "baseline-reconcile",
            "source_sha": target,
            "release_slug": f"gha-12-2-{target[:12]}",
        }
        raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w") as archive:
            member = zipfile.ZipInfo(platform_live_qa_sequence.DEPLOY_RECEIPT_FILE)
            member.external_attr = 0o100600 << 16
            archive.writestr(member, raw)
        archive_bytes = archive_buffer.getvalue()
        artifact_id = 81
        artifact_name = f"{platform_live_qa_sequence.DEPLOY_RECEIPT_NAME_PREFIX}12-2"
        artifact_digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
        api_row = {
            "id": artifact_id,
            "name": artifact_name,
            "expired": False,
            "size_in_bytes": len(archive_bytes),
            "digest": artifact_digest,
        }
        metadata = {
            **api_row,
            "workflow_run": {"id": 12, "head_sha": target, "run_attempt": 2},
        }

        client = platform_live_qa_sequence.GitHubActions(
            "https://api.github.com", "StrayForest/old_sparky", "test-token"
        )

        def request(_method: str, path: str) -> object:
            if path == "/actions/runs/12/artifacts?per_page=100&page=1":
                return {"total_count": 1, "artifacts": [api_row]}
            if path == "/actions/artifacts/81":
                return metadata
            raise AssertionError(path)

        client.request = request
        client.artifact_bytes = lambda _path: archive_bytes
        identity = _handoff_receipt_identity(mode="baseline-reconcile")
        identity.update(
            {
                "actual_deployment_receipt_artifact_digest": artifact_digest,
                "actual_deployment_receipt_sha256": hashlib.sha256(raw).hexdigest(),
            }
        )
        verified = client.exact_deployment_receipt(
            parent_id=12,
            attempt=2,
            target_sha=target,
            expected_identity=identity,
        )
        self.assertEqual(verified["verified_mode"], "baseline-reconcile")
        self.assertEqual(verified["actual_deployment_receipt_artifact_id"], "81")
        self.assertEqual(verified["actual_deployment_receipt_artifact_digest"], artifact_digest)
        self.assertEqual(verified["actual_deployment_receipt_sha256"], hashlib.sha256(raw).hexdigest())

        for field, invalid in (
            ("actual_deployment_receipt_artifact_id", "82"),
            ("actual_deployment_receipt_artifact_digest", "sha256:" + "e" * 64),
            ("actual_deployment_receipt_sha256", "f" * 64),
            ("actual_deployment_receipt_mode", "deploy"),
            ("actual_deployment_receipt_release_slug", f"gha-9-9-{target[:12]}"),
        ):
            with self.subTest(field=field), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ):
                client.exact_deployment_receipt(
                    parent_id=12,
                    attempt=2,
                    target_sha=target,
                    expected_identity={**identity, field: invalid},
                )

    def test_handoff_requires_completed_deploy_job_and_active_parent(self) -> None:
        class FakeActions(platform_live_qa_sequence.GitHubActions):
            def __init__(self, *, run_changes=None, jobs=None, mode="deploy"):
                self.repository = "StrayForest/old_sparky"
                self.run_changes = run_changes or {}
                self.jobs = jobs or [{
                    "name": "Deploy production", "status": "completed", "conclusion": "success",
                }]
                self.mode = mode

            def workflow_id(self, path: str) -> int:
                if path != platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH:
                    raise AssertionError(path)
                return 19

            def request(self, _method: str, path: str) -> object:
                if path == "/actions/workflows/platform-production-deploy.yml":
                    return {"id": 19, "path": platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH, "state": "active"}
                if path == "/actions/runs/12":
                    return {
                        "id": 12, "run_attempt": 2, "workflow_id": 19,
                        "path": platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH,
                        "event": "workflow_dispatch", "head_branch": "dev",
                        "head_sha": "a" * 40, "name": platform_live_qa_sequence.DEPLOY_WORKFLOW_NAME,
                        "display_title": platform_live_qa_sequence.DEPLOY_WORKFLOW_NAME,
                        "status": "in_progress", "conclusion": None,
                        **self.run_changes,
                    }
                if path == "/actions/runs/12/attempts/2/jobs?per_page=100&page=1":
                    return {"total_count": len(self.jobs), "jobs": self.jobs}
                raise AssertionError(path)

            def exact_deployment_receipt(self, **_kwargs: object) -> dict[str, object]:
                identity = _handoff_receipt_identity(mode=self.mode)
                return {
                    **identity,
                    "verified_mode": self.mode,
                    "release_slug": identity[
                        "actual_deployment_receipt_release_slug"
                    ],
                }

            def current_dev_sha(self) -> str:
                return "a" * 40

        good = FakeActions()
        expected_identity = _handoff_receipt_identity()
        self.assertEqual(
            good.verify_parent_handoff_ready(
                parent_id=12,
                attempt=2,
                target_sha="a" * 40,
                expected_identity=expected_identity,
            ),
            (
                19,
                {
                    **expected_identity,
                    "verified_mode": "deploy",
                    "release_slug": "gha-12-2-aaaaaaaaaaaa",
                },
            ),
        )
        baseline_title = (
            "Platform production deploy mode=baseline-reconcile "
            f"target={'a' * 40} source=6.1 auto=7.1"
        )
        baseline = FakeActions(
            mode="baseline-reconcile",
            run_changes={"name": baseline_title, "display_title": baseline_title},
        )
        baseline_identity = _handoff_receipt_identity(mode="baseline-reconcile")
        self.assertEqual(
            baseline.verify_parent_handoff_ready(
                parent_id=12,
                attempt=2,
                target_sha="a" * 40,
                expected_identity=baseline_identity,
            )[1]["verified_mode"],
            "baseline-reconcile",
        )
        cases = (
            (FakeActions(run_changes={"status": "completed", "conclusion": "success"}), "parent_run_identity_invalid"),
            (FakeActions(run_changes={"id": True}), "parent_run_identity_invalid"),
            (FakeActions(run_changes={"workflow_id": True}), "parent_run_identity_invalid"),
            (FakeActions(jobs=[{"name": "Deploy production", "status": "in_progress"}]), "production_job_not_successful"),
            (FakeActions(jobs=[{"name": "Deploy production", "status": "completed", "conclusion": "failure"}]), "production_job_not_successful"),
            (FakeActions(jobs=[None]), "parent_jobs_invalid"),
        )
        for fake, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(
                (platform_live_qa_sequence.SequenceError, platform_live_qa_sequence.SequenceSkipped)
            ) as caught:
                fake.verify_parent_handoff_ready(
                    parent_id=12,
                    attempt=2,
                    target_sha="a" * 40,
                    expected_identity=expected_identity,
                )
            self.assertEqual(caught.exception.reason, reason)
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            good.verify_parent_handoff_ready(
                parent_id=12,
                attempt=2,
                target_sha="a" * 40,
                expected_identity=_handoff_receipt_identity(mode="recovery-deploy"),
            )
        self.assertEqual(caught.exception.reason, "receipt_identity_invalid")

    def test_terminal_parent_verifies_actual_deploy_for_deploy_and_reconcile(self) -> None:
        class FakeActions(platform_live_qa_sequence.GitHubActions):
            def __init__(self, *, mode: str, actual_deploy: bool = True) -> None:
                self.repository = "StrayForest/old_sparky"
                self.mode = mode
                self.actual_deploy = actual_deploy

            def request(self, _method: str, path: str) -> object:
                if path == "/actions/workflows/platform-production-deploy.yml":
                    return {
                        "id": 19,
                        "path": platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH,
                        "name": platform_live_qa_sequence.DEPLOY_WORKFLOW_NAME,
                        "state": "active",
                    }
                if path == "/actions/runs/12":
                    if self.mode == "deploy":
                        run_name = platform_live_qa_sequence.DEPLOY_WORKFLOW_NAME
                    else:
                        run_name = (
                            "Platform production deploy mode=baseline-reconcile "
                            f"target={'a' * 40} source=6.1 auto=7.1"
                        )
                    return {
                        "id": 12,
                        "run_attempt": 2,
                        "workflow_id": 19,
                        "path": platform_live_qa_sequence.DEPLOY_WORKFLOW_PATH,
                        "event": "workflow_dispatch",
                        "head_branch": "dev",
                        "head_sha": "a" * 40,
                        "name": run_name,
                        "display_title": run_name,
                        "status": "completed",
                        "conclusion": "success",
                    }
                if path == "/actions/runs/12/attempts/2/jobs?per_page=100&page=1":
                    return {
                        "total_count": 1,
                        "jobs": [{
                            "name": "Deploy production",
                            "status": "completed",
                            "conclusion": "success",
                        }],
                    }
                if path == "/commits/" + "a" * 40 + "/statuses?per_page=100&page=1":
                    return []
                raise AssertionError(path)

            def exact_deployment_receipt(self, **kwargs: object) -> dict[str, object]:
                identity = dict(kwargs["expected_identity"])
                return {
                    **identity,
                    "verified_mode": self.mode,
                    "release_slug": identity[
                        "actual_deployment_receipt_release_slug"
                    ],
                }

        for mode in ("deploy", "baseline-reconcile"):
            fake = FakeActions(mode=mode)
            identity = _handoff_receipt_identity(mode=mode)
            with self.subTest(mode=mode), mock.patch.object(
                platform_live_qa_sequence,
                "validate_deployment_event",
                return_value=True,
            ) as validate_event:
                self.assertEqual(
                    fake.verify_parent_deploy(
                        parent_id=12,
                        attempt=2,
                        target_sha="a" * 40,
                        expected_identity=identity,
                    ),
                    (mode, 19, "gha-12-2-aaaaaaaaaaaa"),
                )
                validate_event.assert_called_once()

        no_op = FakeActions(mode="baseline-reconcile", actual_deploy=False)
        with mock.patch.object(
            platform_live_qa_sequence,
            "validate_deployment_event",
            return_value=False,
        ), mock.patch.object(no_op, "exact_deployment_receipt") as receipt_fetch:
            with self.assertRaises(platform_live_qa_sequence.SequenceSkipped) as caught:
                no_op.verify_parent_deploy(
                    parent_id=12,
                    attempt=2,
                    target_sha="a" * 40,
                    expected_identity=_handoff_receipt_identity(
                        mode="baseline-reconcile"
                    ),
                )
            self.assertEqual(caught.exception.reason, "no_actual_deployment")
            receipt_fetch.assert_not_called()

    def test_dispatch_handoff_binds_acknowledged_child_to_parent_artifact(self) -> None:
        from unittest.mock import patch

        class FakeActions:
            repository = "StrayForest/old_sparky"

            def __init__(self) -> None:
                self.dispatch_args = None

            def verify_parent_handoff_ready(
                self, **kwargs: object
            ) -> tuple[int, dict[str, object]]:
                self.assert_parent = kwargs
                identity = dict(kwargs["expected_identity"])
                return 19, {
                    **identity,
                    "verified_mode": identity[
                        "actual_deployment_receipt_mode"
                    ],
                    "release_slug": identity[
                        "actual_deployment_receipt_release_slug"
                    ],
                }

            def workflow_id(self, path: str) -> int:
                if path != platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH:
                    raise AssertionError(path)
                return 77

            def dispatch(self, path: str, workflow_id: int, inputs: dict[str, str]) -> int:
                self.dispatch_args = (path, workflow_id, inputs)
                return 90

        fake = FakeActions()
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "output"
            output.touch()
            env = {
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF": "refs/heads/dev",
                "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                "GITHUB_RUN_ID": "12",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_SHA": "a" * 40,
                "GITHUB_API_URL": "https://api.github.com",
                "GH_TOKEN": "test-token",
                "WORKFLOW_MODE": "baseline-reconcile",
                **_handoff_receipt_identity(mode="baseline-reconcile"),
                "RUNNER_TEMP": temp_dir,
                "GITHUB_OUTPUT": str(output),
            }
            with patch.dict("os.environ", env, clear=True), patch.object(
                platform_live_qa_sequence, "GitHubActions", return_value=fake
            ):
                self.assertEqual(platform_live_qa_sequence.dispatch_handoff(), 90)
            self.assertEqual(
                fake.dispatch_args,
                (
                    platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
                    77,
                    {"deploy_run_id": "12", "deploy_run_attempt": "2", "target_sha": "a" * 40},
                ),
            )
            receipt_path = Path(temp_dir) / "postdeploy-handoff-authorization" / platform_live_qa_sequence.HANDOFF_AUTH_FILE
            mode = platform_live_qa_sequence.stat.S_IMODE(receipt_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
            document = json.loads(receipt_path.read_text(encoding="ascii"))
            self.assertEqual(document["sequence_run_id"], "90")
            self.assertEqual(document["deploy_run_attempt"], "2")
            self.assertEqual(document["schema"], 2)
            self.assertEqual(
                document["actual_deployment_receipt_mode"], "baseline-reconcile"
            )
            self.assertEqual(
                document["actual_deployment_receipt_artifact_id"], "81"
            )
            self.assertEqual(
                document["actual_deployment_receipt_artifact_digest"],
                "sha256:" + "b" * 64,
            )
            self.assertEqual(document["actual_deployment_receipt_sha256"], "c" * 64)
            self.assertIn("receipt_path=", output.read_text(encoding="ascii"))

    def test_dispatch_handoff_rejects_missing_stale_noop_and_recovery_outputs(self) -> None:
        from unittest.mock import patch

        class FakeActions:
            repository = "StrayForest/old_sparky"

            def __init__(self) -> None:
                self.dispatched = False

            def verify_parent_handoff_ready(self, **_kwargs: object):
                raise AssertionError("invalid handoff outputs must fail before API verification")

            def dispatch(self, *_args: object, **_kwargs: object) -> int:
                self.dispatched = True
                return 90

        base_env = {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/dev",
            "GITHUB_REPOSITORY": "StrayForest/old_sparky",
            "GITHUB_RUN_ID": "12",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_SHA": "a" * 40,
            "GITHUB_API_URL": "https://api.github.com",
            "GH_TOKEN": "test-token",
            "WORKFLOW_MODE": "baseline-reconcile",
            **_handoff_receipt_identity(mode="baseline-reconcile"),
        }
        mutations = (
            ({"actual_deployment_receipt_artifact_id": ""}, "receipt_outputs_invalid"),
            ({"actual_deployment_receipt_mode": "deploy"}, "receipt_outputs_invalid"),
            ({"actual_deployment_receipt_mode": "recovery-deploy"}, "receipt_outputs_invalid"),
            ({"actual_deployment_receipt_source_sha": "b" * 40}, "receipt_outputs_invalid"),
            ({"actual_deployment_receipt_artifact_digest": "sha256:unknown"}, "receipt_outputs_invalid"),
            ({"WORKFLOW_MODE": "deploy"}, "receipt_outputs_invalid"),
        )
        for changes, reason in mutations:
            fake = FakeActions()
            with self.subTest(changes=changes), patch.dict(
                "os.environ", {**base_env, **changes}, clear=True
            ), patch.object(
                platform_live_qa_sequence, "GitHubActions", return_value=fake
            ), self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
                platform_live_qa_sequence.dispatch_handoff()
            self.assertEqual(caught.exception.reason, reason)
            self.assertFalse(fake.dispatched)

    def test_public_dispatch_waits_for_terminal_success_of_parent_workflow(self) -> None:
        from unittest.mock import patch

        class FakeActions:
            repository = "StrayForest/old_sparky"

            def __init__(self, *, authorization_available: bool = True) -> None:
                self.dispatched: list[str] = []
                self.calls: list[str] = []
                self.authorization_available = authorization_available

            def exact_deployment_receipt(self, **_kwargs: object) -> dict[str, object]:
                self.calls.append("deploy_receipt")
                identity = _handoff_receipt_identity(mode="deploy")
                return {
                    **identity,
                    "verified_mode": "deploy",
                    "release_slug": identity["actual_deployment_receipt_release_slug"],
                }

            def workflow_id(self, _path: str) -> int:
                return 77

            def exact_handoff_authorization(self, **_kwargs: object) -> dict[str, object]:
                self.calls.append("authorization")
                if not self.authorization_available:
                    raise platform_live_qa_sequence.SequenceError(
                        "authorization", "artifact_unavailable"
                    )
                return {"sequence_run_id": "90"}

            def wait_for_parent_success(self, **_kwargs: object) -> None:
                self.calls.append("parent_wait")
                raise platform_live_qa_sequence.SequenceError("parent", "run_not_successful")

            def dispatch(self, path: str, **_kwargs: object) -> int:
                self.dispatched.append(path)
                return 431

        env = {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/dev",
            "GITHUB_REPOSITORY": "StrayForest/old_sparky", "GITHUB_SHA": "a" * 40,
            "GITHUB_RUN_ID": "90", "GITHUB_RUN_ATTEMPT": "1",
            "DEPLOY_TARGET_SHA": "a" * 40, "DEPLOY_RUN_ID": "12", "DEPLOY_RUN_ATTEMPT": "2",
        }
        fake = FakeActions()
        with patch.dict("os.environ", env, clear=True), patch.object(
            platform_live_qa_sequence, "GitHubActions", return_value=fake
        ), self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            platform_live_qa_sequence.dispatch_public()
        self.assertEqual(caught.exception.reason, "run_not_successful")
        self.assertEqual(fake.calls, ["deploy_receipt", "authorization", "parent_wait"])
        self.assertEqual(fake.dispatched, [])

        missing_receipt = FakeActions(authorization_available=False)
        with patch.dict("os.environ", env, clear=True), patch.object(
            platform_live_qa_sequence, "GitHubActions", return_value=missing_receipt
        ), self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            platform_live_qa_sequence.dispatch_public()
        self.assertEqual(caught.exception.reason, "artifact_unavailable")
        self.assertEqual(missing_receipt.calls, ["deploy_receipt", "authorization"])
        self.assertEqual(missing_receipt.dispatched, [])

    def test_dispatch_ack_requires_exact_documented_run_identity(self) -> None:
        self.assertEqual(
            platform_live_qa_sequence.parse_dispatch_ack(
                {
                    "workflow_run_id": 431,
                    "run_url": "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/431",
                    "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/431",
                }
            ),
            431,
        )
        for invalid in (
            {},
            {
                "workflow_run_id": 431,
                "run_url": "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/431?token=x",
                "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/431",
            },
            {
                "workflow_run_id": 431,
                "run_url": "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/432",
                "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/431",
            },
            {
                "workflow_run_id": 431,
                "run_url": "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/431",
                "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/431",
                "unexpected": True,
            },
        ):
            with self.subTest(invalid=invalid), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ):
                platform_live_qa_sequence.parse_dispatch_ack(invalid)

    def test_child_run_must_bind_exact_dispatch_target(self) -> None:
        valid = {
            "id": 431,
            "run_attempt": 1,
            "workflow_id": 55,
            "head_sha": "a" * 40,
            "head_branch": "dev",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
        }
        self.assertEqual(
            platform_live_qa_sequence.validate_run_identity(
                valid, run_id=431, workflow_id=55, target_sha="a" * 40
            ),
            ("completed", "success"),
        )
        for changes in (
            {"head_sha": "b" * 40},
            {"head_branch": "main"},
            {"event": "push"},
            {"run_attempt": 2},
            {"conclusion": "failure"},
        ):
            with self.subTest(changes=changes), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ):
                platform_live_qa_sequence.validate_run_identity(
                    {**valid, **changes}, run_id=431, workflow_id=55, target_sha="a" * 40
                )

    def test_required_jobs_must_all_be_completed_successfully(self) -> None:
        expected = ("public", "report")
        good = {
            "total_count": 2,
            "jobs": [
                {"name": "public", "status": "completed", "conclusion": "success"},
                {"name": "report", "status": "completed", "conclusion": "success"},
            ],
        }
        platform_live_qa_sequence.validate_required_jobs(good, expected)
        for bad in (
            {"total_count": 1, "jobs": good["jobs"]},
            {
                "total_count": 2,
                "jobs": [good["jobs"][0], {**good["jobs"][1], "conclusion": "skipped"}],
            },
            {"total_count": 2, "jobs": [*good["jobs"], good["jobs"][0]]},
        ):
            with self.subTest(bad=bad), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ):
                platform_live_qa_sequence.validate_required_jobs(bad, expected)

    def test_child_receipt_binds_role_child_attempt_and_source(self) -> None:
        valid = {
            "schema": 1,
            "kind": "platform-live-qa-child-dispatch",
            "repository": "StrayForest/old_sparky",
            "sequence_workflow_path": ".github/workflows/platform-postdeploy-live-qa.yml",
            "sequence_run_id": "90",
            "sequence_run_attempt": "1",
            "sequence_source_sha": "a" * 40,
            "deploy_run_id": "12",
            "deploy_run_attempt": "2",
            "source_sha": "a" * 40,
            "role": "public",
            "child_workflow_path": ".github/workflows/platform-live-launch.yml",
            "child_workflow_id": 51,
            "child_run_id": "431",
            "child_run_attempt": "1",
            "expected_target_sha": "a" * 40,
            "public_run_id": "431",
            "marker": platform_live_qa_sequence._marker("12", "2", "a" * 40),
        }
        args = {
            "repository": "StrayForest/old_sparky",
            "role": "public",
            "sequence_run_id": 90,
            "sequence_attempt": 1,
            "sequence_source_sha": "a" * 40,
            "deploy_run_id": 12,
            "deploy_attempt": 2,
            "child_run_id": 431,
            "child_attempt": 1,
            "child_workflow_id": 51,
            "target_sha": "a" * 40,
        }
        self.assertEqual(platform_live_qa_sequence.validate_child_receipt(valid, **args), valid)
        for changes in (
            {"role": "user-qa"},
            {"child_run_id": "432"},
            {"child_run_attempt": "2"},
            {"sequence_source_sha": "b" * 40},
            {"marker": "liveqa-auto-000000000000000000000000"},
        ):
            with self.subTest(changes=changes), self.assertRaises(platform_live_qa_sequence.SequenceError):
                platform_live_qa_sequence.validate_child_receipt({**valid, **changes}, **args)

    def test_userqa_receipt_binds_exact_public_run_and_marker(self) -> None:
        document = {
            "schema": 1,
            "kind": "platform-live-qa-child-dispatch",
            "repository": "StrayForest/old_sparky",
            "sequence_workflow_path": ".github/workflows/platform-postdeploy-live-qa.yml",
            "sequence_run_id": "90",
            "sequence_run_attempt": "1",
            "sequence_source_sha": "a" * 40,
            "deploy_run_id": "12",
            "deploy_run_attempt": "2",
            "source_sha": "a" * 40,
            "role": "user-qa",
            "child_workflow_path": ".github/workflows/platform-live-user-qa.yml",
            "child_workflow_id": 52,
            "child_run_id": "432",
            "child_run_attempt": "1",
            "expected_target_sha": "a" * 40,
            "public_run_id": "431",
            "marker": platform_live_qa_sequence._marker("12", "2", "a" * 40),
        }
        self.assertEqual(
            platform_live_qa_sequence.validate_child_receipt(
                document,
                repository="StrayForest/old_sparky",
                role="user-qa",
                sequence_run_id=90,
                sequence_attempt=1,
                sequence_source_sha="a" * 40,
                deploy_run_id=12,
                deploy_attempt=2,
                child_run_id=432,
                child_attempt=1,
                child_workflow_id=52,
                target_sha="a" * 40,
                expected_public_run_id="431",
            )["public_run_id"],
            "431",
        )
        with self.assertRaises(platform_live_qa_sequence.SequenceError):
            platform_live_qa_sequence.validate_child_receipt(
                {**document, "public_run_id": "433"},
                repository="StrayForest/old_sparky",
                role="user-qa",
                sequence_run_id=90,
                sequence_attempt=1,
                sequence_source_sha="a" * 40,
                deploy_run_id=12,
                deploy_attempt=2,
                child_run_id=432,
                child_attempt=1,
                child_workflow_id=52,
                target_sha="a" * 40,
                expected_public_run_id="431",
            )

    def test_child_receipt_artifact_is_source_and_run_bound(self) -> None:
        body = json.dumps(
            {"schema": 1, "kind": "platform-live-qa-child-dispatch"},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii") + b"\n"

        def make_zip(*members: tuple[str, bytes, int]) -> bytes:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                for name, payload, mode in members:
                    info = zipfile.ZipInfo(name)
                    info.external_attr = mode << 16
                    archive.writestr(info, payload)
            return buffer.getvalue()

        def client_for(*, raw: bytes, archive_override: bytes | None = None,
                       listing_rows: list[dict[str, object]] | None = None,
                       metadata_changes: dict[str, object] | None = None,
                       listing_total: int | None = None):
            archive = archive_override or make_zip(
                (platform_live_qa_sequence.CHILD_RECEIPT_FILE, raw, 0o100600)
            )
            digest = "sha256:" + hashlib.sha256(archive).hexdigest()
            row = {
                "id": 91,
                "name": platform_live_qa_sequence.child_receipt_name("public", 90, 1),
                "expired": False,
                "size_in_bytes": len(archive),
                "digest": digest,
            }
            metadata = {
                "id": 91,
                "name": row["name"],
                "expired": False,
                "size_in_bytes": len(archive),
                "digest": digest,
                "workflow_run": {
                    "id": 90,
                    "run_attempt": None,
                    "head_branch": "dev",
                    "head_sha": "a" * 40,
                },
            }
            metadata.update(metadata_changes or {})

            class FakeActions(platform_live_qa_sequence.GitHubActions):
                def __init__(self) -> None:
                    self.repository = "StrayForest/old_sparky"

                def request(self, _method: str, path: str) -> object:
                    if path == "/actions/runs/90/artifacts?per_page=100&page=1":
                        rows = [row] if listing_rows is None else listing_rows
                        return {"total_count": len(rows) if listing_total is None else listing_total,
                                "artifacts": rows}
                    if path == "/actions/artifacts/91":
                        return metadata
                    raise AssertionError(path)

                def artifact_bytes(self, _path: str) -> bytes:
                    return archive

            return FakeActions()

        good = client_for(raw=body)
        receipt = good.exact_child_receipt(
            sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
        )
        self.assertEqual(receipt["kind"], "platform-live-qa-child-dispatch")

        cases = (
            (client_for(raw=body, listing_rows=[]), "artifact_unavailable"),
            (client_for(raw=body, listing_rows=[
                {"id": 91, "name": platform_live_qa_sequence.child_receipt_name("public", 90, 1)},
                {"id": 92, "name": platform_live_qa_sequence.child_receipt_name("public", 90, 1)},
            ]), "artifact_ambiguous"),
            (client_for(raw=body, metadata_changes={"workflow_run": {
                "id": 90, "run_attempt": "1", "head_branch": "dev", "head_sha": "a" * 40,
            }}), "artifact_metadata_invalid"),
            (client_for(raw=body, metadata_changes={"workflow_run": {
                "id": 90, "run_attempt": None, "head_branch": "dev", "head_sha": "b" * 40,
            }}), "artifact_metadata_invalid"),
            (client_for(raw=body, metadata_changes={"digest": "sha256:" + "0" * 64}), "artifact_metadata_invalid"),
            (client_for(raw=body.replace(b'{"kind":', b'{ "kind":')), "receipt_encoding_invalid"),
        )
        for client, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ) as caught:
                client.exact_child_receipt(
                    sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
                    timeout_seconds=0,
                )
            self.assertEqual(caught.exception.reason, reason)

        wrong_attempt = client_for(raw=body, metadata_changes={"workflow_run": {
            "id": 90, "run_attempt": 2, "head_branch": "dev", "head_sha": "a" * 40,
        }})
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            wrong_attempt.exact_child_receipt(
                sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
                timeout_seconds=0,
            )
        self.assertEqual(caught.exception.reason, "artifact_metadata_invalid")

        extra_member = make_zip(
            (platform_live_qa_sequence.CHILD_RECEIPT_FILE, body, 0o100600),
            ("unexpected.txt", b"x", 0o100600),
        )
        client = client_for(raw=body, archive_override=extra_member)
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            client.exact_child_receipt(
                sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
            )
        self.assertEqual(caught.exception.reason, "artifact_member_invalid")

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            duplicate_member = make_zip(
                (platform_live_qa_sequence.CHILD_RECEIPT_FILE, body, 0o100600),
                (platform_live_qa_sequence.CHILD_RECEIPT_FILE, body, 0o100600),
            )
        client = client_for(raw=body, archive_override=duplicate_member)
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            client.exact_child_receipt(
                sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
            )
        self.assertEqual(caught.exception.reason, "artifact_member_invalid")
        symlink_member = make_zip((
            platform_live_qa_sequence.CHILD_RECEIPT_FILE, body, 0o120777,
        ))
        client = client_for(raw=body, archive_override=symlink_member)
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            client.exact_child_receipt(
                sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
            )
        self.assertEqual(caught.exception.reason, "artifact_member_invalid")
        client = good
        client.artifact_bytes = lambda _path: b"x" * len(make_zip((
            platform_live_qa_sequence.CHILD_RECEIPT_FILE, body, 0o100600,
        )))  # type: ignore[method-assign]
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            client.exact_child_receipt(
                sequence_run_id=90, sequence_attempt=1, role="public", target_sha="a" * 40,
            )
        self.assertEqual(caught.exception.reason, "artifact_digest_invalid")

    def test_active_sequence_requires_exact_parent_run_job_and_deploy_mode(self) -> None:
        class FakeActions(platform_live_qa_sequence.GitHubActions):
            def __init__(
                self,
                *,
                mode: str = "deploy",
                job_status: str = "in_progress",
                job_name: str = platform_live_qa_sequence.SEQUENCE_JOB_NAME,
                run_changes: dict[str, object] | None = None,
                dev_sha: str = "a" * 40,
            ) -> None:
                self.mode = mode
                self.job_status = job_status
                self.job_name = job_name
                self.run_changes = run_changes or {}
                self.dev_sha = dev_sha
                self.repository = "StrayForest/old_sparky"

            def workflow_id(self, _path: str) -> int:
                return 77

            def request(self, _method: str, path: str) -> object:
                if path == "/actions/runs/90":
                    return {
                        "id": 90, "run_attempt": 1, "workflow_id": 77,
                        "path": platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
                        "event": "workflow_dispatch", "head_branch": "dev", "head_sha": "a" * 40,
                        "name": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                        "display_title": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                        "status": "in_progress", "conclusion": None,
                        **self.run_changes,
                    }
                if path.endswith("/jobs?per_page=100&page=1"):
                    return {"total_count": 1, "jobs": [{
                        "name": self.job_name,
                        "status": self.job_status,
                    }]}
                raise AssertionError(path)

            def verify_parent_deploy(self, **_kwargs: object) -> tuple[str, int, str]:
                return self.mode, 12, "gha-12-2-aaaaaaaaaaaa"

            def exact_handoff_authorization(self, **_kwargs: object) -> dict[str, object]:
                return {"sequence_run_id": "90"}

            def current_dev_sha(self) -> str:
                return self.dev_sha

        FakeActions().verify_active_sequence(
            sequence_run_id=90, sequence_attempt=1, target_sha="a" * 40,
            deploy_run_id=12, deploy_attempt=2,
        )
        FakeActions(mode="baseline-reconcile").verify_active_sequence(
            sequence_run_id=90, sequence_attempt=1, target_sha="a" * 40,
            deploy_run_id=12, deploy_attempt=2,
        )
        cases = (
            (FakeActions(mode="recovery-deploy"), "parent_mode_invalid"),
            (FakeActions(job_status="completed"), "sequence_job_not_active"),
            (FakeActions(job_name="Unrelated job"), "sequence_job_not_active"),
            (FakeActions(run_changes={"run_attempt": 2}), "sequence_identity_invalid"),
            (FakeActions(run_changes={"head_sha": "b" * 40}), "sequence_identity_invalid"),
            (
                FakeActions(run_changes={"display_title": "Wrong parent title"}),
                "sequence_identity_invalid",
            ),
            (FakeActions(dev_sha="b" * 40), "dev_head_mismatch"),
        )
        for fake, reason in cases:
            with self.subTest(reason=reason), self.assertRaises(
                platform_live_qa_sequence.SequenceError
            ) as caught:
                fake.verify_active_sequence(
                    sequence_run_id=90, sequence_attempt=1, target_sha="a" * 40,
                    deploy_run_id=12, deploy_attempt=2,
                )
            self.assertEqual(caught.exception.reason, reason)

    def test_dynamic_run_name_uses_display_title_not_static_name(self) -> None:
        class FakeActions(platform_live_qa_sequence.GitHubActions):
            def __init__(self) -> None:
                self.repository = "StrayForest/old_sparky"
                self.calls = 0

            def workflow_id(self, _path: str) -> int:
                return 77

            def request(self, _method: str, _path: str) -> object:
                self.calls += 1
                if self.calls == 1:
                    return {
                        "id": 90, "run_attempt": 1, "workflow_id": 77,
                        "path": platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
                        "event": "workflow_dispatch", "head_branch": "dev",
                        "head_sha": "a" * 40,
                        "name": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                        "display_title": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                    }
                return {"total_count": 1, "workflow_runs": [{
                    "id": 90, "run_attempt": 1, "workflow_id": 77,
                    "path": platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
                    "event": "workflow_dispatch", "head_branch": "dev", "head_sha": "a" * 40,
                    "name": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                    "display_title": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                }]}

        fake = FakeActions()
        self.assertTrue(fake.verify_sequence_first_delivery(
            current_run_id=90, current_attempt=1, workflow_source_sha="a" * 40,
            expected_name=platform_live_qa_sequence._run_name("12", "2", "a" * 40),
            parent_run_id="12", parent_attempt="2", target_sha="a" * 40,
            release_slug="gha-12-2-aaaaaaaaaaaa",
        ))
        fake = FakeActions()
        original = fake.request
        def wrong_parent_title(method: str, path: str) -> object:
            value = original(method, path)
            if isinstance(value, dict) and value.get("id") == 90:
                wrong_title = platform_live_qa_sequence._run_name("13", "2", "a" * 40)
                return {**value, "display_title": wrong_title}
            return value
        fake.request = wrong_parent_title  # type: ignore[method-assign]
        with self.assertRaises(platform_live_qa_sequence.SequenceError):
            fake.verify_sequence_first_delivery(
                current_run_id=90, current_attempt=1, workflow_source_sha="a" * 40,
                expected_name=platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                parent_run_id="12", parent_attempt="2", target_sha="a" * 40,
                release_slug="gha-12-2-aaaaaaaaaaaa",
            )

    def test_first_delivery_rejects_reruns_and_honors_older_claimed_run(self) -> None:
        class FakeActions(platform_live_qa_sequence.GitHubActions):
            def __init__(self, *, authorized_prior: bool, prior_claimed: bool,
                         prior_conclusion: str = "cancelled") -> None:
                super().__init__("https://api.invalid", platform_live_qa_sequence.REPO, "test")
                self.authorized_prior = authorized_prior
                self.prior_claimed = prior_claimed
                self.prior_conclusion = prior_conclusion
                self.calls: list[str] = []

            def workflow_id(self, _path: str) -> int:
                return 77

            def request(self, _method: str, path: str) -> object:
                self.calls.append(path)
                current = {
                    "id": 90, "run_attempt": 1, "workflow_id": 77,
                    "path": platform_live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
                    "event": "workflow_dispatch", "head_branch": "dev", "head_sha": "a" * 40,
                    "name": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                    "display_title": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
                }
                if path == "/actions/runs/90":
                    return current
                if path.startswith("/actions/workflows/platform-postdeploy-live-qa.yml/runs?"):
                    query = parse_qs(urlsplit(path).query)
                    size, page = int(query["per_page"][0]), int(query["page"][0])
                    # The 82 runs exceed 1 MiB together. The prior claim is on page two.
                    rows = [
                        {**current, "id": run_id, "display_title": "Other deployment",
                         "head_commit": {"message": "x" * 13_000}}
                        for run_id in range(170, 90, -1)
                    ] + [current, {**current, "id": 89}]
                    body = json.dumps({
                        "total_count": len(rows),
                        "workflow_runs": rows[(page - 1) * size:page * size],
                    }).encode()
                    response = addinfourl(io.BytesIO(body), {}, self.prefix + path, 200)
                    with mock.patch.object(self.opener, "open", return_value=response):
                        return super().request(_method, path)
                if path == "/actions/runs/89":
                    return {
                        **current,
                        "id": 89,
                        "status": "completed",
                        "conclusion": self.prior_conclusion,
                    }
                raise AssertionError(path)

            def exact_handoff_authorization(self, **_kwargs: object) -> dict[str, object]:
                return {"sequence_run_id": "89" if self.authorized_prior else "90"}

            def _has_prior_child_receipt(self, **kwargs: object) -> bool:
                if kwargs.get("sequence_run_id") != 89:
                    raise AssertionError("prior run identity was not checked")
                return self.prior_claimed

        args = {
            "current_run_id": 90,
            "current_attempt": 1,
            "workflow_source_sha": "a" * 40,
            "expected_name": platform_live_qa_sequence._run_name("12", "2", "a" * 40),
            "parent_run_id": "12",
            "parent_attempt": "2",
            "target_sha": "a" * 40,
            "release_slug": "gha-12-2-aaaaaaaaaaaa",
        }
        prior_claimed = FakeActions(authorized_prior=True, prior_claimed=True)
        self.assertFalse(prior_claimed.verify_sequence_first_delivery(**args))
        listing = (
            "/actions/workflows/platform-postdeploy-live-qa.yml/runs?"
            "event=workflow_dispatch&branch=dev&per_page=50&page="
        )
        self.assertEqual(prior_claimed.calls, [
            "/actions/runs/90", listing + "1", listing + "2", "/actions/runs/89",
        ])

        unauthorized_prior = FakeActions(authorized_prior=False, prior_claimed=False)
        self.assertTrue(unauthorized_prior.verify_sequence_first_delivery(**args))

        cancelled_without_receipt = FakeActions(authorized_prior=True, prior_claimed=False)
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            cancelled_without_receipt.verify_sequence_first_delivery(**args)
        self.assertEqual(caught.exception.reason, "prior_authorized_without_child_receipt")

        rerun = FakeActions(authorized_prior=False, prior_claimed=False)
        with self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
            rerun.verify_sequence_first_delivery(**{**args, "current_attempt": 2})
        self.assertEqual(caught.exception.reason, "successor_rerun_refused")
        self.assertEqual(rerun.calls, [])

    def test_child_validation_binds_run_and_dispatch_inputs_not_actor(self) -> None:
        from unittest.mock import patch

        target = "a" * 40

        class ReceiptWriter:
            def workflow_id(self, path: str) -> int:
                if path == platform_live_qa_sequence.PUBLIC_WORKFLOW_PATH:
                    return 51
                if path == platform_live_qa_sequence.USER_QA_WORKFLOW_PATH:
                    return 52
                raise AssertionError(path)

        with tempfile.TemporaryDirectory() as temp_dir:
            writer_env = {
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF": "refs/heads/dev",
                "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                "GITHUB_RUN_ID": "90",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": target,
                "GITHUB_API_URL": "https://api.github.com",
                "GH_TOKEN": "test-token",
                "DEPLOY_TARGET_SHA": target,
                "DEPLOY_RUN_ID": "12",
                "DEPLOY_RUN_ATTEMPT": "2",
                "CHILD_RUN_ID": "431",
                "RUNNER_TEMP": temp_dir,
            }
            with patch.dict("os.environ", writer_env, clear=True), patch.object(
                platform_live_qa_sequence, "GitHubActions", return_value=ReceiptWriter()
            ), patch("builtins.print"):
                self.assertEqual(platform_live_qa_sequence.main(["write-receipt", "public"]), 0)
            public_receipt_path = (
                Path(temp_dir) / "child-receipt-public"
                / platform_live_qa_sequence.CHILD_RECEIPT_FILE
            )
            receipt = json.loads(public_receipt_path.read_text(encoding="ascii"))
            self.assertEqual(receipt["sequence_run_id"], "90")
            self.assertEqual(receipt["child_run_id"], "431")
            self.assertEqual(receipt["role"], "public")
            platform_live_qa_sequence.validate_child_receipt(
                receipt,
                repository="StrayForest/old_sparky",
                role="public",
                sequence_run_id=90,
                sequence_attempt=1,
                sequence_source_sha=target,
                deploy_run_id=12,
                deploy_attempt=2,
                child_run_id=431,
                child_attempt=1,
                child_workflow_id=51,
                target_sha=target,
            )

            with patch.dict(
                "os.environ",
                {**writer_env, "CHILD_RUN_ID": "432", "PUBLIC_CHILD_RUN_ID": "431"},
                clear=True,
            ), patch.object(
                platform_live_qa_sequence, "GitHubActions", return_value=ReceiptWriter()
            ), patch("builtins.print"):
                self.assertEqual(platform_live_qa_sequence.main(["write-receipt", "user-qa"]), 0)
            user_receipt_path = (
                Path(temp_dir) / "child-receipt-user-qa"
                / platform_live_qa_sequence.CHILD_RECEIPT_FILE
            )
            user_receipt = json.loads(user_receipt_path.read_text(encoding="ascii"))
            self.assertEqual(user_receipt["child_run_id"], "432")
            self.assertEqual(user_receipt["public_run_id"], "431")
            platform_live_qa_sequence.validate_child_receipt(
                user_receipt,
                repository="StrayForest/old_sparky",
                role="user-qa",
                sequence_run_id=90,
                sequence_attempt=1,
                sequence_source_sha=target,
                deploy_run_id=12,
                deploy_attempt=2,
                child_run_id=432,
                child_attempt=1,
                child_workflow_id=52,
                target_sha=target,
                expected_public_run_id="431",
            )

        class FakeActions:
            repository = "StrayForest/old_sparky"

            def __init__(
                self,
                *,
                role: str = "public",
                child_id: int = 431,
                child_receipt: dict[str, object] | None = None,
                run_changes: dict[str, object] | None = None,
            ) -> None:
                self.role = role
                self.child_id = child_id
                self.child_receipt = receipt if child_receipt is None else child_receipt
                self.run_changes = run_changes or {}

            def workflow_id(self, path: str) -> int:
                expected_path = (
                    platform_live_qa_sequence.PUBLIC_WORKFLOW_PATH
                    if self.role == "public"
                    else platform_live_qa_sequence.USER_QA_WORKFLOW_PATH
                )
                if path != expected_path:
                    raise AssertionError(path)
                return 51 if self.role == "public" else 52

            def request(self, _method: str, path: str) -> object:
                match = re.fullmatch(r"/actions/runs/([0-9]+)", path)
                if match is None:
                    raise AssertionError(path)
                requested_id = int(match.group(1))
                child_path = (
                    platform_live_qa_sequence.PUBLIC_WORKFLOW_PATH
                    if self.role == "public"
                    else platform_live_qa_sequence.USER_QA_WORKFLOW_PATH
                )
                return {
                    "id": requested_id, "run_attempt": 1,
                    "workflow_id": 51 if self.role == "public" else 52,
                    "path": child_path,
                    "event": "workflow_dispatch", "head_branch": "dev", "head_sha": target,
                    "status": "in_progress", "conclusion": None,
                    "actor": {"login": "github-actions[bot]"},
                    **self.run_changes,
                }

            def verify_active_sequence(self, **_kwargs: object) -> None:
                return None

            def exact_child_receipt(self, **_kwargs: object) -> dict[str, object]:
                return self.child_receipt

        env = {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/dev",
            "GITHUB_REPOSITORY": "StrayForest/old_sparky",
            "GITHUB_ACTOR": "github-actions[bot]",
            "GITHUB_RUN_ID": "431",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": target,
            "GITHUB_API_URL": "https://api.github.com",
            "GH_TOKEN": "test-token",
            "EXPECTED_TARGET_SHA": target,
            "SEQUENCE_RUN_ID": "90",
            "SEQUENCE_RUN_ATTEMPT": "1",
            "SEQUENCE_DEPLOY_RUN_ID": "12",
            "SEQUENCE_DEPLOY_RUN_ATTEMPT": "2",
            "SEQUENCE_SOURCE_SHA": target,
            "SEQUENCE_CHILD_ROLE": "public",
            "LIVE_PROVISION": "true",
            "LIVE_MARKER": receipt["marker"],
        }
        fake = FakeActions()
        with patch.dict("os.environ", env, clear=True), patch.object(
            platform_live_qa_sequence, "GitHubActions", return_value=fake
        ):
            platform_live_qa_sequence.validate_active_child_from_environment()

        # Actor metadata is not dispatch authority. The parent sequence
        # artifact and exact child run binding establish that authority.
        arbitrary_actor = FakeActions(run_changes={"actor": {"login": "untrusted-user"}})
        with patch.dict(
            "os.environ", {**env, "GITHUB_ACTOR": "untrusted-user"}, clear=True
        ), patch.object(
            platform_live_qa_sequence, "GitHubActions", return_value=arbitrary_actor
        ):
            platform_live_qa_sequence.validate_active_child_from_environment()

        userqa_env = {
            **env,
            "GITHUB_RUN_ID": "432",
            "SEQUENCE_CHILD_ROLE": "user-qa",
            "SEQUENCE_PUBLIC_RUN_ID": "431",
        }
        userqa = FakeActions(role="user-qa", child_id=432, child_receipt=user_receipt)
        with patch.dict("os.environ", userqa_env, clear=True), patch.object(
            platform_live_qa_sequence, "GitHubActions", return_value=userqa
        ):
            platform_live_qa_sequence.validate_active_child_from_environment()

        cases = (
            ({"EXPECTED_TARGET_SHA": "b" * 40}, {}, "child_event_invalid", "public"),
            ({"SEQUENCE_RUN_ID": "0"}, {}, "run_id_invalid", "public"),
            ({}, {"head_sha": "b" * 40}, "child_run_identity_invalid", "public"),
            ({"GITHUB_RUN_ID": "432"}, {}, "receipt_identity_invalid", "public"),
            ({"SEQUENCE_CHILD_ROLE": "user-qa"}, {}, "receipt_identity_invalid", "user-qa"),
            ({"SEQUENCE_SOURCE_SHA": "b" * 40}, {}, "receipt_identity_invalid", "public"),
        )
        for env_changes, run_changes, reason, fake_role in cases:
            with self.subTest(reason=reason):
                fake = FakeActions(role=fake_role, run_changes=run_changes)
                with patch.dict("os.environ", {**env, **env_changes}, clear=True), patch.object(
                    platform_live_qa_sequence, "GitHubActions", return_value=fake
                ), self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
                    platform_live_qa_sequence.validate_active_child_from_environment()
                self.assertEqual(caught.exception.reason, reason)

    def test_redirect_origins_and_duplicate_json_keys_fail_closed(self) -> None:
        with self.assertRaises(platform_live_qa_sequence.SequenceError):
            platform_live_qa_sequence._api_root("https://api.github.com/org")
        with self.assertRaises(ValueError):
            platform_live_qa_sequence._strict_json(b'{"id":1,"id":2}')
        client = platform_live_qa_sequence.GitHubActions(
            "https://api.github.com", "StrayForest/old_sparky", "test-token"
        )
        self.assertTrue(any(isinstance(item, platform_live_qa_sequence._NoRedirect) for item in client.opener.handlers))

    def test_child_workflows_gate_host_effects_and_hold_parent_lock(self) -> None:
        production = (WORKFLOW_ROOT / "platform-production-deploy.yml").read_text(encoding="utf-8")
        launch = (WORKFLOW_ROOT / "platform-live-launch.yml").read_text(encoding="utf-8")
        userqa = (WORKFLOW_ROOT / "platform-live-user-qa.yml").read_text(encoding="utf-8")
        successor = (WORKFLOW_ROOT / "platform-postdeploy-live-qa.yml").read_text(encoding="utf-8")
        for source in (launch, userqa):
            validator = source.index("platform_live_qa_sequence.py validate-child")
            first_live_operation = source.index("Authenticate and validate live-launch handoff artifact") if source == launch else source.index("Run live-user QA on the production server")
            self.assertLess(validator, first_live_operation)
            self.assertIn("sequence_run_id", source)
            self.assertIn("platform-live-qa-sequenced-child-", source)
        userqa_job = _job_block(userqa, "live-user-qa")
        self.assertIn("- name: Remove production SSH material", userqa_job)
        self.assertIn("steps.cleanup_ssh.outcome == 'success'", userqa_job)
        self.assertIn("group: platform-live-qa", successor)
        self.assertIn("workflow_dispatch:", successor)
        self.assertNotIn("workflow_run:", successor)
        self.assertIn("queue: max", successor)
        self.assertIn("cancel-in-progress: false", successor)
        sequence_job = _job_block(successor, "sequence")
        ordered_steps = (
            "Dispatch public production QA",
            "Create exact public child receipt",
            "Upload exact public child receipt",
            "Require exact public success and dispatch UserQA",
            "Create exact UserQA child receipt",
            "Upload exact UserQA child receipt",
            "Require exact UserQA and cleanup success",
        )
        positions = [sequence_job.index(f"- name: {name}") for name in ordered_steps]
        self.assertEqual(positions, sorted(positions))
        for source in (launch, userqa):
            self.assertIn("queue: max", source)
            self.assertEqual(source.count("queue:"), 1)
            self.assertIn("cancel-in-progress: false", source)
        self.assertEqual(successor.count("queue:"), 1)
        self.assertIn("platform-postdeploy-live-qa-child-public-", successor)
        self.assertIn("platform-postdeploy-live-qa-child-user-qa-", successor)
        self.assertIn("ref: ${{ github.sha }}", successor)
        self.assertIn('test "$(git rev-parse HEAD)" = "$GITHUB_SHA"', successor)
        self.assertEqual(
            successor.count("/usr/bin/python3 -I -B platform/tools/platform_live_qa_sequence.py"),
            5,
        )
        self.assertNotIn(
            "/usr/bin/python3 platform/tools/platform_live_qa_sequence.py", successor
        )
        production_job = _job_block(production, "production")
        self.assertIn("      - candidate-acceptance", production_job)
        self.assertIn("needs.candidate-acceptance.result == 'success'", production_job)
        target_receipt = production_job.index(
            "- name: Download and verify exact prepublication candidate receipt"
        )
        baseline_receipt = production_job.index(
            "- name: Download and verify baseline journey plus compatibility artifact"
        )
        release_transfer = production_job.index("- name: Upload verified CI artifact")
        self.assertLess(target_receipt, release_transfer)
        self.assertLess(baseline_receipt, release_transfer)
        handoff_job = _job_block(production, "postdeploy-handoff")
        self.assertIn("needs:\n      - production", handoff_job)
        self.assertIn("continue-on-error: true", handoff_job)
        self.assertIn("actions: write", handoff_job)
        self.assertIn("contents: read", handoff_job)
        self.assertNotIn("statuses: write", handoff_job)
        self.assertNotIn("environment: production", handoff_job)
        self.assertNotIn("secrets.", handoff_job)
        self.assertIn("ref: ${{ github.sha }}", handoff_job)
        self.assertIn('test "$(git rev-parse HEAD)" = "$GITHUB_SHA"', handoff_job)
        self.assertIn("platform_live_qa_sequence.py dispatch-handoff", handoff_job)
        self.assertIn("platform-postdeploy-live-qa-authorization-${{ github.run_id }}-${{ github.run_attempt }}", handoff_job)
        self.assertIn("${{ steps.authorize_sequence.outputs.receipt_path }}", handoff_job)
        self.assertIn("Record bounded QA handoff outcome", handoff_job)
        self.assertIn("::warning::Automatic post-deploy QA handoff not confirmed", handoff_job)
        workflow_definition = yaml.safe_load(production)
        handoff_definition = workflow_definition["jobs"]["postdeploy-handoff"]
        self.assertEqual(
            " ".join(handoff_definition["if"].split()),
            "${{ !cancelled() && needs.production.result == 'success' && "
            "(inputs.mode == 'deploy' || inputs.mode == 'baseline-reconcile') && "
            "needs.production.outputs.actual_deployment_receipt_artifact_id != '' && "
            "needs.production.outputs.actual_deployment_receipt_artifact_digest != '' && "
            "needs.production.outputs.actual_deployment_receipt_sha256 != '' && "
            "needs.production.outputs.actual_deployment_receipt_mode == inputs.mode }}",
        )
        self.assertEqual(
            handoff_definition["permissions"],
            {"actions": "write", "contents": "read"},
        )
        self.assertEqual(
            handoff_definition["env"],
            {
                "GH_TOKEN": "${{ github.token }}",
                "GITHUB_REPOSITORY": "${{ github.repository }}",
                "GITHUB_API_URL": "${{ github.api_url }}",
                "WORKFLOW_MODE": "${{ inputs.mode }}",
                "actual_deployment_receipt_artifact_id": "${{ needs.production.outputs.actual_deployment_receipt_artifact_id }}",
                "actual_deployment_receipt_artifact_digest": "${{ needs.production.outputs.actual_deployment_receipt_artifact_digest }}",
                "actual_deployment_receipt_sha256": "${{ needs.production.outputs.actual_deployment_receipt_sha256 }}",
                "actual_deployment_receipt_mode": "${{ needs.production.outputs.actual_deployment_receipt_mode }}",
                "actual_deployment_receipt_source_sha": "${{ github.sha }}",
            },
        )
        self.assertIn(
            'export actual_deployment_receipt_release_slug="gha-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-${GITHUB_SHA:0:12}"',
            handoff_job,
        )

        deploy_job = _job_block(production, "production")
        deploy_step = deploy_job[
            deploy_job.index("      - name: Run production preflight or deployment") :
            deploy_job.index("      - name: Assemble source-bound release timing evidence")
        ]
        self.assertIn('"$WORKFLOW_MODE" == deploy && "$diagnostic_reason" == missing_marker', deploy_step)
        self.assertIn('"$ssh_rc" == 255 && "$stdout_bytes" == 0', deploy_step)
        self.assertIn('"$remote_diagnostic_count" == 0', deploy_step)
        self.assertIn("for reconciliation_try in 1 2", deploy_step)
        self.assertIn('"$reconciliation_rc" != 255', deploy_step)
        self.assertIn("reconciliation_stdout_bytes > 2048", deploy_step)
        self.assertIn("host-verify-opened-release", deploy_step)
        self.assertIn("--run-id \"$GITHUB_RUN_ID\" --run-attempt \"$GITHUB_RUN_ATTEMPT\"", deploy_step)
        self.assertIn("HOST_RELEASE_RECONCILIATION schema=1 status=passed", deploy_step)
        self.assertIn('"reconciled"', deploy_step)
        self.assertIn('"deployment_outcome=remote_marker\\n"', deploy_step)
        self.assertIn("platform-actual-deployment-reconciliation-", production)
        self.assertIn('"actual_deployment_receipt": receipt', production)
        self.assertIn("actual_deployment_receipt_sha256", production)
        self.assertIn("/usr/bin/python3.12 -I -B \"$HOST_TOOLS_DISPATCHER\" host-verify-opened-release", deploy_step)

        run_start = deploy_step.index("        run: |\n") + len("        run: |\n")
        run_source = textwrap.dedent(deploy_step[run_start:])
        target_sha = "a" * 40
        release_slug = f"gha-123-1-{target_sha[:12]}"
        reconciliation_line = (
            "HOST_RELEASE_RECONCILIATION schema=1 status=passed "
            f"release_slug={release_slug} source_sha={target_sha} run_id=123 run_attempt=1 "
            f"operation_id={'5' * 32} candidate_receipt_sha256={'b' * 64} "
            f"candidate_unit_config_sha256={'c' * 64} opened_receipt_sha256={'d' * 64} "
            f"host_proof_sha256={'e' * 64}"
        )

        def run_deploy_step(scenario: str, proof: str = reconciliation_line) -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory(prefix="workflow-reconcile-") as temporary:
                root = Path(temporary)
                bin_dir = root / "bin"
                bin_dir.mkdir()
                runner_temp = root / "runner"
                (runner_temp / "deploy-input").mkdir(parents=True)
                (runner_temp / "deploy-input/platform-production-deploy-input.json").write_bytes(b"{}\n")
                freshness_dir = runner_temp / "platform-dev-freshness-123-1"
                freshness_dir.mkdir(mode=0o700)
                freshness_source = REPO_ROOT / "platform/tools/platform_autodeploy_freshness_guard.py"
                freshness_path = freshness_dir / freshness_source.name
                freshness_path.write_bytes(freshness_source.read_bytes())
                freshness_path.chmod(0o600)
                freshness_sha256 = hashlib.sha256(freshness_path.read_bytes()).hexdigest()
                ssh_dir = root / "ssh"
                ssh_dir.mkdir()
                call_log = root / "ssh-calls"
                curl = bin_dir / "curl"
                curl.write_text(textwrap.dedent("""\
                    #!/usr/bin/python3
                    import json, os, sys
                    args = sys.argv[1:]
                    output = args[args.index("--output") + 1]
                    value = {"ref": "refs/heads/dev", "object": {"type": "commit", "sha": os.environ["TARGET_SHA"]}}
                    with open(output, "w", encoding="ascii") as stream:
                        json.dump(value, stream, sort_keys=True, separators=(",", ":"))
                        stream.write("\\n")
                """), encoding="ascii")
                curl.chmod(0o755)
                ssh = bin_dir / "ssh"
                ssh.write_text(textwrap.dedent("""\
                    #!/usr/bin/python3
                    import os, sys
                    args = sys.argv[1:]
                    with open(os.environ["SSH_CALL_LOG"], "a", encoding="ascii") as stream:
                        if "host-verify-opened-release" in args:
                            stream.write("host-verify-opened-release\\n")
                            if os.environ["SCENARIO"] == "refused":
                                raise SystemExit(1)
                            print(os.environ["HOST_PROOF"])
                            raise SystemExit(0)
                        if "production-deploy" not in args:
                            raise SystemExit(90)
                        stream.write("production-deploy\\n")
                    scenario = os.environ["SCENARIO"]
                    if scenario == "explicit-failure":
                        print("RELEASE_DEPLOY schema=1 status=failed class=deployment release_slug=" + os.environ["RELEASE_SLUG"] + " source_sha=" + os.environ["TARGET_SHA"])
                        raise SystemExit(1)
                    if scenario == "normal-success":
                        print("RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug=" + os.environ["RELEASE_SLUG"] + " source_sha=" + os.environ["TARGET_SHA"])
                        raise SystemExit(0)
                    if scenario == "invalid-marker":
                        print("RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed reason=invalid_marker child_exit=1 observed_bytes=3 dispatcher_exit=1")
                        raise SystemExit(1)
                    if scenario == "transport":
                        raise SystemExit(255)
                    print("RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed reason=missing_marker child_exit=0 observed_bytes=0 dispatcher_exit=2")
                    raise SystemExit(2)
                """), encoding="ascii")
                ssh.chmod(0o755)
                output_path = root / "github-output"
                output_path.write_text("", encoding="ascii")
                guard_source_sha = "c" * 40
                environment = {
                    **os.environ,
                    "PATH": f"{bin_dir}:/usr/bin:/bin",
                    "RUNNER_TEMP": str(runner_temp), "GITHUB_RUN_ID": "123",
                    "GITHUB_RUN_ATTEMPT": "1", "TARGET_SHA": target_sha,
                    "GITHUB_OUTPUT": str(output_path), "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky", "GITHUB_WORKSPACE": str(REPO_ROOT),
                    "GH_TOKEN": "fixture", "PROD_SSH_HOST": "production.invalid",
                    "PROD_SSH_USER": "deploy", "WORKFLOW_MODE": "deploy",
                    "TRUSTED_SOURCE_SHA": target_sha, "AVAILABILITY_HELPER_READY": "false",
                    "HOST_TOOLS_SHA": guard_source_sha,
                    "AVAILABILITY_HELPER_PATH": "", "AVAILABILITY_HELPER_SHA256": "",
                    "AVAILABILITY_HELPER_SOURCE_SHA": "", "HOST_TOOLS_DISPATCHER": str(REPO_ROOT / "platform/tools/platform_workflow_remote_dispatch.py"),
                    "FRESHNESS_GUARD_READY": "true", "FRESHNESS_GUARD_PATH": str(freshness_path),
                    "FRESHNESS_GUARD_SHA256": freshness_sha256, "FRESHNESS_GUARD_SOURCE_SHA": guard_source_sha,
                    "SSH_DIR": str(ssh_dir), "SSH_CALL_LOG": str(call_log),
                    "SCENARIO": scenario, "HOST_PROOF": proof, "RELEASE_SLUG": release_slug,
                }
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", run_source], cwd=REPO_ROOT,
                    env=environment, text=True, capture_output=True, timeout=30, check=False,
                )
                result.output_file = output_path.read_text(encoding="ascii")
                result.call_log = call_log.read_text(encoding="ascii") if call_log.exists() else ""
                return result

        recovered = run_deploy_step("missing-marker")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIn(f"deployed_release_slug={release_slug}\n", recovered.output_file)
        self.assertIn(f"deployed_source_sha={target_sha}\n", recovered.output_file)
        self.assertIn("deployment_outcome=reconciled\n", recovered.output_file)
        self.assertEqual(recovered.call_log, "production-deploy\nhost-verify-opened-release\n")
        normal_success = run_deploy_step("normal-success")
        self.assertEqual(normal_success.returncode, 0, normal_success.stderr)
        self.assertIn(f"deployed_release_slug={release_slug}\n", normal_success.output_file)
        self.assertIn("deployment_outcome=remote_marker\n", normal_success.output_file)
        self.assertEqual(normal_success.call_log, "production-deploy\n")
        transported = run_deploy_step("transport")
        self.assertEqual(transported.returncode, 0, transported.stderr)
        self.assertEqual(transported.call_log, "production-deploy\nhost-verify-opened-release\n")
        explicit_failure = run_deploy_step("explicit-failure")
        self.assertNotEqual(explicit_failure.returncode, 0)
        self.assertEqual(explicit_failure.call_log, "production-deploy\n")
        self.assertEqual(explicit_failure.output_file, "")
        invalid_marker = run_deploy_step("invalid-marker")
        self.assertNotEqual(invalid_marker.returncode, 0)
        self.assertEqual(invalid_marker.call_log, "production-deploy\n")
        refused = run_deploy_step("refused")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.call_log, "production-deploy\nhost-verify-opened-release\n")
        self.assertEqual(refused.output_file, "")
        bad_proof = run_deploy_step("missing-marker", reconciliation_line.replace("source_sha=" + target_sha, "source_sha=" + "9" * 40))
        self.assertNotEqual(bad_proof.returncode, 0)
        self.assertEqual(bad_proof.output_file, "")
        malformed_digest = run_deploy_step("missing-marker", reconciliation_line.replace("host_proof_sha256=" + "e" * 64, "host_proof_sha256=invalid"))
        self.assertNotEqual(malformed_digest.returncode, 0)
        self.assertEqual(malformed_digest.output_file, "")

        receipt_start = production_job.index("      - name: Create exact actual-deployment mode receipt")
        receipt_run_start = production_job.index("        run: |\n", receipt_start) + len("        run: |\n")
        receipt_end = production_job.index("\n      - name: Upload exact actual-deployment mode receipt", receipt_run_start)
        receipt_script = textwrap.dedent(production_job[receipt_run_start:receipt_end])
        with tempfile.TemporaryDirectory(prefix="workflow-reconciliation-receipt-") as temporary:
            receipt_root = Path(temporary)
            github_output = receipt_root / "github-output"
            github_output.write_text("", encoding="ascii")
            receipt_env = {
                **os.environ,
                "RUNNER_TEMP": str(receipt_root), "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": target_sha,
                "GITHUB_OUTPUT": str(github_output),
                "WORKFLOW_MODE": "deploy", "DEPLOYED_SOURCE_SHA": target_sha,
                "DEPLOYED_RELEASE_SLUG": release_slug, "DEPLOYMENT_OUTCOME": "reconciled",
                "RECONCILIATION_OPERATION_ID": "5" * 32,
                "RECONCILIATION_CANDIDATE_RECEIPT_SHA256": "b" * 64,
                "RECONCILIATION_UNIT_CONFIG_SHA256": "c" * 64,
                "RECONCILIATION_OPENED_RECEIPT_SHA256": "d" * 64,
                "RECONCILIATION_HOST_PROOF_SHA256": "e" * 64,
            }
            receipt_result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", receipt_script], cwd=REPO_ROOT,
                env=receipt_env, text=True, capture_output=True, timeout=10, check=False,
            )
            self.assertEqual(receipt_result.returncode, 0, receipt_result.stderr)
            regular_raw = (receipt_root / "actual-deployment-receipt.json").read_bytes()
            regular_receipt = json.loads(regular_raw)
            self.assertEqual(
                github_output.read_text(encoding="ascii").splitlines(),
                [
                    f"receipt_sha256={hashlib.sha256(regular_raw).hexdigest()}",
                    "mode=deploy",
                    f"source_sha={target_sha}",
                    f"release_slug={release_slug}",
                ],
            )
            sidecar = json.loads((receipt_root / "actual-deployment-reconciliation.json").read_bytes())
            self.assertEqual(set(regular_receipt), {
                "schema", "kind", "repository", "workflow_path", "run_id", "run_attempt",
                "runner_sha", "mode", "source_sha", "release_slug",
            })
            self.assertEqual(sidecar["actual_deployment_receipt"], regular_receipt)
            self.assertEqual(sidecar["actual_deployment_receipt_sha256"], hashlib.sha256(regular_raw).hexdigest())
            self.assertEqual(sidecar["release_slug"], release_slug)
            self.assertEqual(sidecar["opened_receipt_sha256"], "d" * 64)
        dispatcher = platform_workflow_remote_dispatch
        source_sha = "a" * 40
        run_id = "123"
        attempt = "1"
        release_slug = f"gha-{run_id}-{attempt}-{source_sha[:12]}"
        candidate_receipt = "b" * 64
        release_json = "c" * 64
        archive = "d" * 64
        baseline_sha = "e" * 40
        baseline_slug = f"gha-789-1-{baseline_sha[:12]}"
        baseline_json = "f" * 64
        baseline_archive = "1" * 64
        baseline_receipt = "2" * 64
        compatibility = "3" * 64
        payload = {
            "mode": "deploy", "target_sha": source_sha, "release_slug": release_slug,
            "classifier_run_id": "456", "classifier_run_attempt": "1",
            "candidate_gate": {
                "workflow_run_id": run_id, "workflow_run_attempt": attempt,
                "receipt_sha256": candidate_receipt,
                "archive_origin": {"release_json_sha256": release_json, "artifact_sha256": archive},
            },
            "baseline_candidate_gate": {
                "receipt_sha256": baseline_receipt,
                "archive_origin": {"release_json_sha256": baseline_json, "artifact_sha256": baseline_archive},
            },
            "baseline_identity": {
                "source_sha": baseline_sha, "release_slug": baseline_slug,
                "release_json_sha256": baseline_json,
            },
            "baseline_compatibility_receipt_sha256": compatibility,
        }
        helper_result = {
            "schema": 1, "status": "opened_release_verified", "source_sha": source_sha,
            "release_slug": release_slug, "release_json_sha256": release_json,
            "archive_sha256": archive, "candidate_receipt_sha256": candidate_receipt,
            "candidate_unit_config_sha256": "4" * 64,
            "baseline_source_sha": baseline_sha, "baseline_release_slug": baseline_slug,
            "baseline_release_json_sha256": baseline_json,
            "baseline_receipt_sha256": baseline_receipt,
            "baseline_compatibility_receipt_sha256": compatibility,
            "workflow_run_id": run_id, "workflow_run_attempt": attempt,
            "classifier_run_id": "456", "classifier_run_attempt": "1",
            "operation_id": "5" * 32, "opened_receipt_sha256": "6" * 64,
            "host_proof_sha256": "7" * 64, "transaction_pending": False,
            "systemd_runtime_policy_validated": True, "http_health_validated": True,
            "write_performed": False,
        }

        def dispatch_opened_proof(*, helper: dict[str, object], helper_rc: int = 0,
                                  workflow_payload: dict[str, object] | None = None,
                                  cli_run_id: str = run_id) -> tuple[int, str, list[str]]:
            helper_process = subprocess.CompletedProcess(
                args=["sudo", "candidate-acceptance-helper"], returncode=helper_rc,
                stdout=(json.dumps(helper, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii"),
                stderr=b"",
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(dispatcher, "_trusted_generation", return_value=True),
                mock.patch.object(dispatcher, "_host_baseline_generation_ready", return_value=True),
                mock.patch.object(dispatcher, "_verify_host_tools_contract", return_value=True),
                mock.patch.object(dispatcher, "load_stdin_payload", return_value=workflow_payload or payload),
                mock.patch.object(dispatcher.subprocess, "run", return_value=helper_process) as run_helper,
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                result = dispatcher.main([
                    "host-verify-opened-release", "--run-id", cli_run_id,
                    "--run-attempt", attempt,
                ])
            return result, stdout.getvalue(), run_helper.call_args.args[0]

        dispatch_status, reconciliation_marker, helper_call = dispatch_opened_proof(helper=helper_result)
        self.assertEqual(dispatch_status, 0)
        self.assertEqual(
            helper_call[:8],
            [dispatcher.SUDO, "-n", "--", "/usr/bin/python3.12", "-I", "-B",
             str(dispatcher.CANDIDATE_ACCEPTANCE_RECEIPT_HELPER), "verify-active-release"],
        )
        self.assertRegex(
            reconciliation_marker,
            rf"^HOST_RELEASE_RECONCILIATION schema=1 status=passed release_slug={release_slug} source_sha={source_sha} run_id={run_id} run_attempt={attempt} operation_id={'5' * 32} candidate_receipt_sha256={candidate_receipt} candidate_unit_config_sha256={'4' * 64} opened_receipt_sha256={'6' * 64} host_proof_sha256={'7' * 64}\n$",
        )
        wrong_digest = dict(helper_result, candidate_unit_config_sha256="not-a-digest")
        status, marker, _ = dispatch_opened_proof(helper=wrong_digest)
        self.assertNotEqual(status, 0)
        self.assertEqual(marker, "")
        wrong_tuple = dict(helper_result, source_sha="9" * 40)
        status, marker, _ = dispatch_opened_proof(helper=wrong_tuple)
        self.assertNotEqual(status, 0)
        self.assertEqual(marker, "")
        status, marker, _ = dispatch_opened_proof(helper=helper_result, helper_rc=1)
        self.assertNotEqual(status, 0)
        self.assertEqual(marker, "")

    def test_public_failure_or_dev_advance_never_dispatches_userqa(self) -> None:
        from unittest.mock import patch

        class FakeActions:
            def __init__(
                self,
                advance_after_public: bool,
                *,
                public_success: bool = False,
            ) -> None:
                self.dev_reads = 0
                self.advance_after_public = advance_after_public
                self.public_success = public_success
                self.dispatches: list[tuple[str, int, dict[str, str]]] = []
                self.waits: list[tuple[int, int, str, tuple[str, ...]]] = []

            def verify_parent_deploy(self, **_kwargs: object) -> tuple[str, int, str]:
                return "deploy", 12, "gha-12-2-aaaaaaaaaaaa"

            def exact_deployment_receipt(self, **_kwargs: object) -> dict[str, object]:
                identity = _handoff_receipt_identity(mode="deploy")
                return {
                    **identity,
                    "verified_mode": "deploy",
                    "release_slug": identity["actual_deployment_receipt_release_slug"],
                }

            def exact_handoff_authorization(self, **_kwargs: object) -> dict[str, object]:
                return {"sequence_run_id": "90"}

            def wait_for_parent_success(self, **_kwargs: object) -> None:
                return None

            def verify_sequence_first_delivery(self, **_kwargs: object) -> bool:
                return True

            def current_dev_sha(self) -> str:
                self.dev_reads += 1
                return "b" * 40 if self.advance_after_public and self.dev_reads > 1 else "a" * 40

            def workflow_id(self, path: str) -> int:
                return 51 if path.endswith("platform-live-launch.yml") else 52

            def verify_active_sequence(self, **_kwargs: object) -> None:
                return None

            def wait_for_run(
                self,
                *,
                run_id: int,
                workflow_id: int,
                target_sha: str,
                expected_jobs: tuple[str, ...],
            ) -> None:
                self.waits.append((run_id, workflow_id, target_sha, expected_jobs))
                if run_id == 431:
                    jobs = (
                        "Validate live-launch handoff",
                        "live-sanity",
                        "Sanitize live-launch report",
                    )
                    if not self.public_success:
                        raise platform_live_qa_sequence.SequenceError("child", "run_not_successful")
                else:
                    jobs = (
                        "Validate live-user QA handoff",
                        "Automated live-user QA on production server",
                    )
                rows = [
                    {"name": name, "status": "completed", "conclusion": "success"}
                    for name in jobs
                ]
                platform_live_qa_sequence.validate_required_jobs(
                    {"total_count": len(rows), "jobs": rows}, expected_jobs
                )

            def dispatch(
                self, path: str, workflow_id: int, inputs: dict[str, str]
            ) -> int:
                self.dispatches.append((path, workflow_id, inputs))
                return 432

        env = {
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/dev",
            "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "90", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": "StrayForest/old_sparky", "GITHUB_API_URL": "https://api.github.com",
            "GH_TOKEN": "test-token", "DEPLOY_TARGET_SHA": "a" * 40,
            "DEPLOY_RUN_ID": "12", "DEPLOY_RUN_ATTEMPT": "2",
            "PUBLIC_CHILD_RUN_ID": "431",
        }
        cases = (
            (False, False, "run_not_successful"),
            (True, True, "dev_head_mismatch"),
        )
        for advances, public_success, reason in cases:
            fake = FakeActions(advances, public_success=public_success)
            with patch.dict("os.environ", env, clear=True), patch.object(
                platform_live_qa_sequence, "GitHubActions", return_value=fake
            ), self.assertRaises(platform_live_qa_sequence.SequenceError) as caught:
                platform_live_qa_sequence.finish_public_and_dispatch_userqa()
            self.assertEqual(caught.exception.reason, reason)
            self.assertEqual(fake.dispatches, [])

        completed = FakeActions(False, public_success=True)
        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "github-output"
            output_path.touch()
            with patch.dict(
                "os.environ", {**env, "GITHUB_OUTPUT": str(output_path)}, clear=True
            ), patch.object(
                platform_live_qa_sequence, "GitHubActions", return_value=completed
            ):
                self.assertEqual(platform_live_qa_sequence.finish_public_and_dispatch_userqa(), 432)
                self.assertEqual(
                    completed.dispatches,
                    [(
                        platform_live_qa_sequence.USER_QA_WORKFLOW_PATH,
                        52,
                        {
                            "confirmation": "RUN-LIVE-USER-QA",
                            "expected_target_sha": "a" * 40,
                            "sequence_run_id": "90",
                            "sequence_run_attempt": "1",
                            "sequence_deploy_run_id": "12",
                            "sequence_deploy_run_attempt": "2",
                            "sequence_source_sha": "a" * 40,
                            "sequence_public_run_id": "431",
                        },
                    )],
                )
                with patch.dict(
                    "os.environ",
                    {**env, "USER_QA_CHILD_RUN_ID": "432", "GITHUB_OUTPUT": str(output_path)},
                    clear=True,
                ):
                    self.assertEqual(
                        platform_live_qa_sequence.wait_userqa(),
                        (432, "a" * 40),
                    )
            self.assertEqual(
                output_path.read_text(encoding="ascii").splitlines(),
                [
                    "run_id=432",
                    "workflow_id=52",
                    "public_run_id=431",
                    f"marker={platform_live_qa_sequence._marker('12', '2', 'a' * 40)}",
                ],
            )
        self.assertEqual(
            completed.waits,
            [
                (
                    431,
                    51,
                    "a" * 40,
                    (
                        "Validate live-launch handoff",
                        "live-sanity",
                        "Sanitize live-launch report",
                    ),
                ),
                (
                    432,
                    52,
                    "a" * 40,
                    (
                        "Validate live-user QA handoff",
                        "Automated live-user QA on production server",
                    ),
                ),
            ],
        )


def _job_block(source: str, name: str) -> str:
    match = re.search(
        rf"^  {re.escape(name)}:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        source,
        re.MULTILINE | re.DOTALL,
    )
    if match is None:
        raise AssertionError(f"workflow job is missing: {name}")
    return match.group("body")


def _media_report_payload() -> dict[str, object]:
    return {
        "ok": True,
        "mode": "check",
        "mutated": False,
        "inventory_before": {
            "legacy_upload_references": 2,
            "packaged_asset_references": 3,
            "manual_conflicts": 0,
        },
        "inventory_after": {
            "legacy_upload_references": 0,
            "packaged_asset_references": 3,
            "manual_conflicts": 0,
        },
        "source_locations": {"r2": 1},
        "operations": {"r2_gets": 4},
    }


def _media_projection_script() -> str:
    """Extract the runner-side scalar projection for deterministic tests."""

    workflow = (
        WORKFLOW_ROOT / "platform-media-migration-diagnostics.yml"
    ).read_text(encoding="utf-8")
    start = workflow.index("      - name: Inspect production legacy media sources")
    end = workflow.index("      - name: Remove private media diagnostic capture", start)
    block = workflow[start:end]
    marker = (
        "/usr/bin/python3 - \"$public_line\" \"$precondition_line\" "
        '\"$remote_status\" \"$remote_stderr_bytes\" '
        '\"$TARGET_SHA\" \"$deployed_sha\" <<\'PY\'\n'
    )
    script = block.split(marker, 1)[1].split("\n          PY", 1)[0]
    return textwrap.dedent(script)


def _run_media_projection(
    public_line: str,
    *,
    remote_status: str = "0",
    remote_stderr_bytes: str = "0",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-",
            public_line,
            "",
            remote_status,
            remote_stderr_bytes,
            "a" * 40,
            "a" * 40,
        ],
        input=_media_projection_script(),
        text=True,
        capture_output=True,
        check=False,
    )


def _media_summary_script() -> str:
    """Extract the final safe step-summary renderer for adversarial tests."""

    workflow = (
        WORKFLOW_ROOT / "platform-media-migration-diagnostics.yml"
    ).read_text(encoding="utf-8")
    block = workflow[workflow.index("      - name: Write media inventory summary") :]
    marker = (
        "/usr/bin/python3 - \"$MEDIA_SUMMARY\" \"$TARGET_SHA\" "
        ">> \"$GITHUB_STEP_SUMMARY\" <<'PY'\n"
    )
    script = block.split(marker, 1)[1].split("\n          PY", 1)[0]
    return textwrap.dedent(script)


class RemoteWorkflowGuardContractTests(unittest.TestCase):
    def _source(self, key: str) -> str:
        return (WORKFLOW_ROOT / WORKFLOWS[key]).read_text(encoding="utf-8")

    def test_secret_jobs_are_fresh_no_checkout_jobs_with_data_only_handoffs(self) -> None:
        secret_jobs = {
            "as12": "proof",
            "runtime": "collect",
            "profile": "create-fixture",
            "live": "live-user-qa",
            "translation": "regression",
        }
        for key, job_name in secret_jobs.items():
            with self.subTest(workflow=key):
                job = _job_block(self._source(key), job_name)
                self.assertIn("environment: production", job)
                self.assertNotIn("actions/checkout@", job)
                self.assertIn("closed", job.lower())
                self.assertNotIn("platform_live_launch_report.py", job)
                self.assertNotIn("platform/tools/platform_workflow_input_guard.py", job)
                if key == "live":
                    # The secret consumer authenticates the exact current-run
                    # artifact through the API and hashes the downloaded ZIP
                    # itself. It must not execute candidate code or rely on
                    # download-artifact's weaker action-side digest output.
                    self.assertNotIn("actions/download-artifact@", job)
                    self.assertIn("HANDOFF_ARTIFACT_ID", job)
                    self.assertIn("/actions/runs/", job)
                    self.assertIn("/actions/artifacts/", job)
                    self.assertIn("metadata.get(\"digest\")", job)
                    self.assertIn("hashlib.sha256(archive_bytes).hexdigest()", job)
                    self.assertIn("len(matches) != 1", job)
                    self.assertIn(
                        'entries[0].filename != "live-user-qa-input.json"', job
                    )
                    self.assertIn("os.O_EXCL", job)
                    self.assertIn(
                        "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                        job,
                    )
                else:
                    self.assertIn("actions/download-artifact@", job)

        for key, validator_job in {
            "as12": "validate-proof-inputs",
            "runtime": "validate-runtime-inputs",
            "profile": "validate-fixture-inputs",
            "live": "validate-live-user-inputs",
            "translation": "validate-translation-inputs",
        }.items():
            with self.subTest(validator=key):
                validator = _job_block(self._source(key), validator_job)
                self.assertIn("actions/checkout@", validator)
                self.assertNotIn("secrets.PROD_SSH_", validator)
                self.assertIn("persist-credentials: false", validator)

    def _assert_tournament_lifecycle_dispatch(self) -> None:
        dispatch = platform_workflow_remote_dispatch
        confirmation = "RUN-PRODUCTION-TOURNAMENT-LIFECYCLE-10K"
        fixture = {
            "schema": "1", "target_sha": "a" * 40, "control_email": "qa.control@example.test",
            "run_id": "567890", "run_attempt": "3", "confirmation": confirmation,
            "profile": "tournament-lifecycle-10k-v1", "fixture_kind": "tournament_lifecycle_10k_v1",
            "setup_concurrency": "20", "tournament_count": "20", "users_per_tournament": "500",
            "timeout_diagnostics": "false",
        }
        binding = {
            "schema": 1, "binding_mode": "verified-noop", "runner_sha": fixture["target_sha"],
            "app_target_sha": "b" * 40,
            "baseline_identity": {
                "schema": 1, "source_sha": "b" * 40, "release_slug": "gha-123456-1-bbbbbbbbbbbb",
                "release_json_sha256": "c" * 64, "current_link_dev": 100, "current_link_ino": 101,
                "release_dev": 100, "release_ino": 102, "pending_operation": False,
            },
            "receipt_document_sha256": "e" * 64, "receipt_artifact_id": "456789",
            "receipt_artifact_name": "platform-production-noop-source-receipt-123456-2",
            "receipt_artifact_digest": "sha256:" + "d" * 64, "receipt_archive_sha256": "d" * 64,
            "cumulative_manifest_sha256": "f" * 64,
            "source_security_run_id": "234567", "source_security_run_attempt": "1",
            "autodeploy_run_id": "345678", "autodeploy_run_attempt": "3",
            "production_deploy_run_id": "123456", "production_deploy_run_attempt": "2",
        }
        bound = dict(fixture, schema="2", source_binding=binding)
        self.assertEqual(validate_confirmation(confirmation, confirmation), confirmation)
        legacy = dict(fixture, profile="external-vote", confirmation="RUN-PRODUCTION-EXTERNAL-LOAD")
        del legacy["fixture_kind"], legacy["run_attempt"]
        self.assertEqual(validate_external_payload(legacy), legacy)
        for invalid in (
            *(dict(fixture, **{key: value}) for key, value in (
                ("profile", "external-vote"), ("fixture_kind", "external_load"),
                ("confirmation", legacy["confirmation"]), ("timeout_diagnostics", "true"),
                ("tournament_count", "19"), ("setup_concurrency", "21"),
                ("users_per_tournament", "499"), ("run_attempt", "0"), ("run_attempt", "03"),
                ("run_attempt", 3), ("run_attempt", "1000000000"),
                ("fixture_schedule", "read-mix-concurrency-ramp-v1"),
                ("ssr_capacity_concurrency", "8"), ("concurrency", "128"),
                ("invite_code", "unused"), ("origin", "https://example.test"),
            )),
            {key: value for key, value in fixture.items() if key != "run_attempt"},
            {key: value for key, value in fixture.items() if key != "fixture_kind"},
            dict(fixture, schema="2"), dict(fixture, source_binding=binding),
            dict(bound, target_sha="c" * 40), dict(bound, source_binding=dict(binding, extra="1")),
            dict(legacy, confirmation=confirmation), dict(legacy, profile=fixture["profile"]),
            dict(legacy, run_attempt="3"),
        ):
            with self.subTest(fields=sorted(invalid)), self.assertRaises(WorkflowInputError):
                validate_external_payload(invalid)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            helper = root / "current" / "tools" / "platform_production_external_fixture_qa.sh"
            helper.parent.mkdir(parents=True)
            helper.touch()
            with (
                mock.patch.object(dispatch, "RUNTIME_ROOT", root),
                mock.patch.object(dispatch, "ACTIVE_TOOLS_DIR", helper.parent),
                mock.patch.object(dispatch, "EXTERNAL_HELPER", helper),
                mock.patch.object(dispatch, "_trusted_helper", return_value=True) as trusted,
                mock.patch.object(dispatch, "_touch_complete") as legacy_marker,
                mock.patch.object(dispatch, "_run_bounded_child", return_value=0) as signal,
                mock.patch.object(dispatch.subprocess, "Popen") as launch,
            ):
                def invoke(arguments: list[str], payload: dict[str, object]) -> int:
                    stream = io.BytesIO(json.dumps(payload).encode("ascii"))
                    with mock.patch.object(sys, "stdin", mock.Mock(buffer=stream)):
                        return dispatch.main(arguments)

                setup = ["external-fixture", "--run-id", "567890", "--run-attempt", "3"]
                finalize = ["external-finalize", *setup[1:]]
                self.assertEqual(invoke(finalize, legacy), 2)
                trusted.return_value = False
                self.assertEqual(invoke(finalize, fixture), 2)
                self.assertEqual(invoke(setup, fixture), 2)
                trusted.return_value = True
                for payload in (fixture, bound):
                    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
                    self.assertEqual(invoke(["external-finalize"], payload), 2)
                    for cli in (setup, finalize):
                        for index, wrong in ((2, "567891"), (4, "4")):
                            mismatched = cli.copy()
                            mismatched[index] = wrong
                            self.assertEqual(invoke(mismatched, payload), 2)
                    launch.assert_not_called()
                    signal.assert_not_called()
                    self.assertEqual(invoke(setup, payload), 0)
                    launch.assert_called_once()
                    command = launch.call_args.args[0]
                    self.assertEqual(command[:12], [
                        dispatch.SUDO, "-n", "--", str(helper), confirmation, fixture["target_sha"],
                        "20", "567890", fixture["profile"], "20", "500", "false",
                    ])
                    self.assertEqual("--source-binding-base64" in command, payload is bound)
                    self.assertEqual(command[-6:], [
                        "--run-attempt", "3", "--input-handoff-sha256", hashlib.sha256(raw).hexdigest(),
                        "--fixture-kind", fixture["fixture_kind"],
                    ])
                    self.assertNotIn(fixture["control_email"], " ".join(command))
                    launch.return_value.stdin.write.assert_called_once_with(
                        b'{"schema":1,"control_email":"qa.control@example.test"}\n'
                    )
                    launch.reset_mock()
                    self.assertEqual(invoke(finalize, payload), 0)
                    signal.assert_called_once_with(
                        [
                            dispatch.SUDO, "-n", "--", str(helper), "--finalize-tournament-lifecycle-v1",
                            fixture["target_sha"], "567890", "3", hashlib.sha256(raw).hexdigest(),
                            *command[12:-6],
                        ],
                        timeout_seconds=30, expected_release_marker=None,
                    )
                    signal.reset_mock()
                signal.return_value = 1
                self.assertEqual(invoke(finalize, fixture), 1)
                legacy_marker.assert_not_called()
                launch.assert_not_called()

    def test_handoffs_have_strict_schema_and_no_shell_newline_surfaces(self) -> None:
        self._assert_tournament_lifecycle_dispatch()
        for key in WORKFLOWS:
            with self.subTest(workflow=key):
                source = self._source(key)
                self.assertIn('"schema": 1', source)
                self.assertIn("set(payload)", source)
                self.assertIn("test ! -L", source)
                self.assertIn("install -m 600", source)
                self.assertRegex(source, r"fullmatch\(r?['\"]\[0-9a-f\]\{40\}")
                if key == "runtime":
                    self.assertIn("utc-timestamp", source)
                    self.assertIn("timestamp_re", source)
                elif key == "live":
                    # The live handoff has both a legacy same-source schema
                    # and the exact receipt-backed no-op schema. Require the
                    # closed key sets, canonical JSON, bounded member, and
                    # exclusive private-file creation in the inline verifier.
                    self.assertIn("base_keys = {", source)
                    self.assertIn("set(payload) != base_keys", source)
                    self.assertIn("binding_keys = {", source)
                    self.assertIn("set(binding) != binding_keys", source)
                    self.assertIn("raw[:-1] != canonical(payload)", source)
                    self.assertIn("len(binding_bytes) > MAX_BINDING", source)
                    self.assertIn("archive.open(info)", source)
                    self.assertIn("os.O_EXCL", source)
                else:
                    self.assertIn("handoff schema is invalid", source)

    def test_installed_sha_and_runtime_window_are_checked_before_lock(self) -> None:
        for key in WORKFLOWS:
            with self.subTest(workflow=key):
                source = self._source(key)
                if key == "live":
                    # The secret workflow enters through the fixed C2 remote
                    # dispatcher. Its manifest-bound app helper verifies the
                    # installed app payload before re-entering under the
                    # canonical lock, then compares the receipt tuple before
                    # starting any browser/mailbox helper.
                    self.assertIn(
                        "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                        source,
                    )
                    remote_dispatcher = (
                        PLATFORM_ROOT / "tools/platform_workflow_remote_dispatch.py"
                    ).read_text(encoding="utf-8")
                    self.assertIn(
                        'LIVE_USER_QA_HELPER = ACTIVE_TOOLS_DIR / "platform_live_user_qa_dispatch.py"',
                        remote_dispatcher,
                    )
                    self.assertIn('if arguments == ["live-user-qa"]:', remote_dispatcher)
                    dispatch_start = remote_dispatcher.index(
                        '        if arguments == ["live-user-qa"]:',
                        remote_dispatcher.index("payload = load_stdin_payload(mode=mode)"),
                    )
                    dispatch_end_match = re.search(
                        r"(?m)^        app_target_sha, _expected_baseline, source_arguments = _source_binding_context\(payload\)$",
                        remote_dispatcher[dispatch_start + 1 :],
                    )
                    self.assertIsNotNone(dispatch_end_match)
                    dispatch_end = dispatch_start + 1 + dispatch_end_match.start()
                    live_user_route = remote_dispatcher[dispatch_start:dispatch_end]
                    self.assertIn("return _run_live_user_qa_sudo(", live_user_route)
                    self.assertIn(
                        "[payload[\"target_sha\"], *source_arguments]", live_user_route
                    )
                    self.assertIn("expected_sha=payload[\"target_sha\"]", live_user_route)
                    self.assertIn("expected_app_sha=app_target_sha", live_user_route)
                    trusted_helper = (
                        PLATFORM_ROOT / "tools/platform_live_user_qa_dispatch.py"
                    ).read_text(encoding="utf-8")
                    main = trusted_helper[trusted_helper.index("def main(") :]
                    verify_position = main.index("manifest = _verify_install(app_target_sha)")
                    lock_position = main.index("str(RELEASE_LOCK_EXEC)")
                    self.assertLess(verify_position, lock_position)
                    self.assertLess(
                        main.index("_validate_source_binding_schema("), lock_position
                    )
                    supervisor_position = main.index("_require_release_lock_supervisor()")
                    tuple_position = main.index("_validate_source_binding_under_lock(")
                    helper_exec_position = main.index('wrapper = payload / "platform/tools/platform_live_user_qa.sh"')
                    self.assertLess(lock_position, supervisor_position)
                    self.assertLess(supervisor_position, tuple_position)
                    self.assertLess(tuple_position, helper_exec_position)
                    continue
                guard_positions = [
                    position
                    for position in range(len(source))
                    if source.startswith('/bin/bash "$guard"', position)
                ]
                self.assertTrue(guard_positions)
                first_guard = guard_positions[0]
                self.assertLess(source.index('test -f "$guard"'), first_guard)
                self.assertLess(source.index('test ! -L "$guard"'), first_guard)
                sha_check = re.search(
                    r'test "\$active_sha" = "\$(?:expected_sha|target_sha)"',
                    source,
                )
                self.assertIsNotNone(sha_check)
                self.assertLess(sha_check.start(), first_guard)
                self.assertIn('"source_git_commit"', source)
        runtime = self._source("runtime")
        self.assertLess(runtime.index("utc-timestamp"), runtime.index('/bin/bash "$guard"'))
        self.assertLess(runtime.index("diagnostic window is invalid"), runtime.index('/bin/bash "$guard"'))

    def test_every_remote_helper_path_is_regular_and_not_a_symlink(self) -> None:
        helper_paths = {
            "as12": ("$input_guard", "$edge_policy_tool"),
            "runtime": ("$input_guard", "$summary_tool", "$nginx_summary_tool", "$nginx_error_log"),
            "profile": ("$input_guard", "$runtime_common", "$seed_tool"),
            "live": ("$input_guard", "$qa_script", "$reviewed_helper", "$installed_helper"),
            "translation": ("$input_guard", "$runtime_common", "$translation_summary"),
        }
        for key, paths in helper_paths.items():
            with self.subTest(workflow=key):
                source = self._source(key)
                if key == "live":
                    self.assertIn(
                        "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                        source,
                    )
                    self.assertNotIn("/opt/oldsparky/platform/current/tools/", source)
                    remote_dispatcher = (
                        PLATFORM_ROOT / "tools/platform_workflow_remote_dispatch.py"
                    ).read_text(encoding="utf-8")
                    self.assertIn(
                        'LIVE_USER_QA_HELPER = ACTIVE_TOOLS_DIR / "platform_live_user_qa_dispatch.py"',
                        remote_dispatcher,
                    )
                    installed_dispatcher = (
                        PLATFORM_ROOT / "tools/platform_live_user_qa_dispatch.py"
                    ).read_text(encoding="utf-8")
                    self.assertIn(
                        '(QA_HELPER, 0o755, "platform/tools/platform_live_user_qa_trusted.sh")',
                        installed_dispatcher,
                    )
                    self.assertIn("for path, mode, relative in bound_paths", installed_dispatcher)
                    self.assertIn("_regular(path, mode=mode", installed_dispatcher)
                    continue
                for path in paths:
                    self.assertIn(f'test -f "{path}"', source, path)
                    self.assertIn(f'test ! -L "{path}"', source, path)
        for key in WORKFLOWS:
            source = self._source(key)
            if key == "live":
                continue
            self.assertRegex(source, r'test -f "\$guard" && test ! -L "\$guard" && test -x "\$guard"')

    def test_adversarial_values_and_symlink_handoffs_fail_closed(self) -> None:
        for value in (
            "a" * 39,
            "A" * 40,
            "a" * 40 + "\n",
            "a" * 20 + "\n" + "a" * 19,
            "$(id)",
            "a" * 39 + "\x00",
        ):
            with self.subTest(sha=repr(value)):
                with self.assertRaises(WorkflowInputError):
                    validate_target_sha(value)
        for value in (
            "2026-09-09T09:33:00Z\n",
            "2026-09-09T09:33:00+00:00",
            "2026-09-09T09:33:00Z$(id)",
            "2026-09-09T09:33:00Z\x00",
        ):
            with self.subTest(timestamp=repr(value)):
                with self.assertRaises(WorkflowInputError):
                    validate_utc_timestamp(value)
        for value in ("operator@example.com\n", "operator@example.com$(id)", "é@example.com"):
            with self.subTest(email=repr(value)):
                with self.assertRaises(WorkflowInputError):
                    validate_control_email(value)

        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            root = Path(temporary)
            real = root / "real.json"
            real.write_text("{}\n", encoding="utf-8")
            symlink = root / "handoff.json"
            symlink.symlink_to(real)
            with self.assertRaises(WorkflowInputError):
                _write_private_json(symlink, {"schema": "1"})

    def test_missing_helper_contracts_fail_before_remote_side_effects(self) -> None:
        for key in WORKFLOWS:
            with self.subTest(workflow=key):
                source = self._source(key)
                if key == "live":
                    self.assertIn(
                        "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                        source,
                    )
                    self.assertNotIn("bash -s", source)
                    remote_dispatcher = (
                        PLATFORM_ROOT / "tools/platform_workflow_remote_dispatch.py"
                    ).read_text(encoding="utf-8")
                    self.assertIn(
                        'LIVE_USER_QA_HELPER = ACTIVE_TOOLS_DIR / "platform_live_user_qa_dispatch.py"',
                        remote_dispatcher,
                    )
                    installed_dispatcher = (
                        PLATFORM_ROOT / "tools/platform_live_user_qa_dispatch.py"
                    ).read_text(encoding="utf-8")
                    self.assertIn(
                        "installed live-QA trusted entrypoint is not bound to the manifest",
                        installed_dispatcher,
                    )
                    continue
                self.assertRegex(
                    source,
                    r"missing(?: or unsafe|)\"?",
                )
                self.assertNotIn("test -x \"$guard\" ||", source)
                self.assertIn("test -f \"$guard\" && test ! -L \"$guard\"", source)

    def test_remote_artifact_directory_uses_atomic_nofollow_helper(self) -> None:
        source = (PLATFORM_ROOT / "tools/platform_workflow_remote_dispatch.py").read_text(
            encoding="utf-8"
        )
        helper = (PLATFORM_ROOT / "tools/platform_prepare_artifact_dir.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("ARTIFACT_DIR_HELPER", source)
        self.assertNotIn('"/usr/bin/install"', source)
        self.assertIn("os.mkdir(leaf, 0o700, dir_fd=parent_fd)", helper)
        self.assertIn("os.O_NOFOLLOW", helper)
        self.assertIn("os.fstat(child_fd)", helper)

        run_id = str((uuid.uuid4().int % (10**30 - 1)) + 1)
        while any(
            Path(f"/tmp/old-sparky-platform-artifact-{run_id}-{attempt}").exists()
            or Path(f"/tmp/old-sparky-platform-artifact-{run_id}-{attempt}").is_symlink()
            for attempt in (1, 2, 3, 4)
        ):
            run_id = str((uuid.uuid4().int % (10**30 - 1)) + 1)
        path = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
        try:
            platform_prepare_artifact_dir.prepare(str(path))
            metadata = path.lstat()
            self.assertTrue(metadata.st_mode & 0o700 == 0o700)
            self.assertFalse(path.is_symlink())
            marker = path / platform_prepare_artifact_dir.OWNER_MARKER_NAME
            marker_content = marker.read_text(encoding="ascii")
            self.assertTrue(
                marker_content.startswith(
                    platform_prepare_artifact_dir.OWNER_MARKER_PREFIX.decode("ascii")
                    + " dev="
                )
            )
            self.assertIn(f" ino={metadata.st_ino}\n", marker_content)
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        finally:
            if path.is_dir() and not path.is_symlink():
                marker = path / platform_prepare_artifact_dir.OWNER_MARKER_NAME
                if marker.is_file() and not marker.is_symlink():
                    marker.unlink()
                path.rmdir()

        existing = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-4")
        existing.mkdir(mode=0o700)
        try:
            sentinel = existing / "sentinel"
            sentinel.write_bytes(b"preserve\n")
            with self.assertRaises((OSError, RuntimeError)):
                platform_prepare_artifact_dir.prepare(str(existing))
            self.assertEqual(sentinel.read_bytes(), b"preserve\n")
        finally:
            if existing.is_dir() and not existing.is_symlink():
                sentinel = existing / "sentinel"
                if sentinel.is_file() and not sentinel.is_symlink():
                    sentinel.unlink()
                existing.rmdir()

        target = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-2")
        target.mkdir()
        link = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-3")
        try:
            link.symlink_to(target)
            with self.assertRaises((OSError, RuntimeError)):
                platform_prepare_artifact_dir.prepare(str(link))
            self.assertTrue(link.is_symlink())
        finally:
            if link.is_symlink():
                link.unlink()
            if target.is_dir() and not target.is_symlink():
                target.rmdir()

    def test_media_remote_exit_and_stderr_bytes_are_actual_values(self) -> None:
        report = platform_media_migration_diagnostics_summary.public_summary(
            payload=_media_report_payload(),
            producer_exit_code=1,
            stderr_bytes=17,
            remote_exit_code=1,
            remote_stderr_bytes=23,
        )

        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["producer_exit_code"], 1)
        self.assertEqual(report["stderr_bytes"], 17)
        self.assertEqual(report["remote_exit_code"], 1)
        self.assertEqual(report["remote_stderr_bytes"], 23)
        self.assertFalse(report["mutated"])
        self.assertEqual(report["inventory_before_legacy_upload_references"], 2)
        self.assertNotIn('"remote_exit_code":255', json.dumps(report))

    def test_media_transport_exit_255_is_distinct_from_precondition(self) -> None:
        report = platform_media_migration_diagnostics_summary.public_summary(
            payload=None,
            producer_exit_code=None,
            stderr_bytes=None,
            remote_exit_code=255,
            remote_stderr_bytes=31,
            precondition_error_class="remote_precondition",
            parse_ok=False,
        )

        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["error_class"], "remote_or_transport")
        self.assertIsNone(report["producer_exit_code"])
        self.assertIsNone(report["stderr_bytes"])
        self.assertEqual(report["remote_exit_code"], 255)
        self.assertEqual(report["remote_stderr_bytes"], 31)

    def test_media_remote_precondition_exit_is_explicit(self) -> None:
        report = platform_media_migration_diagnostics_summary.public_summary(
            payload=None,
            producer_exit_code=None,
            stderr_bytes=None,
            remote_exit_code=1,
            remote_stderr_bytes=7,
            precondition_error_class="remote_precondition",
            parse_ok=False,
        )

        self.assertEqual(report["error_class"], "remote_precondition")
        self.assertEqual(report["remote_exit_code"], 1)
        self.assertEqual(report["remote_stderr_bytes"], 7)
        self.assertIsNone(report["producer_exit_code"])
        self.assertIsNone(report["stderr_bytes"])

    def test_media_projection_rejects_malformed_old_schema_and_boundary_values(self) -> None:
        valid_report = platform_media_migration_diagnostics_summary.public_summary(
            payload=_media_report_payload(),
            producer_exit_code=0,
            stderr_bytes=0,
            remote_exit_code=0,
            remote_stderr_bytes=0,
        )
        valid_line = "MEDIA_INVENTORY " + json.dumps(
            valid_report,
            separators=(",", ":"),
        )
        accepted = _run_media_projection(valid_line)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(len(accepted.stdout.splitlines()), 1)

        old_schema = dict(valid_report)
        old_schema.pop("remote_exit_code")
        old_schema.pop("remote_stderr_bytes")
        cases: dict[str, str] = {
            "old-schema": "MEDIA_INVENTORY " + json.dumps(old_schema),
            "malformed": 'MEDIA_INVENTORY {"secret":"must-not-leak"',
        }
        for field, value in (
            ("schema", True),
            ("producer_exit_code", False),
            ("stderr_bytes", None),
            ("remote_exit_code", 256),
            ("remote_stderr_bytes", -1),
            ("processed_count", 1_000_001),
            ("mutated", 1),
            ("status", "unknown"),
        ):
            invalid = dict(valid_report)
            invalid[field] = value
            cases[f"invalid-{field}"] = "MEDIA_INVENTORY " + json.dumps(
                invalid,
                separators=(",", ":"),
            )

        for name, public_line in cases.items():
            with self.subTest(case=name):
                rejected = _run_media_projection(public_line)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertNotIn("must-not-leak", rejected.stdout)
                self.assertEqual(len(rejected.stdout.splitlines()), 1)
                safe_report = json.loads(rejected.stdout.split(" ", 1)[1])
                self.assertEqual(safe_report["status"], "failed")
                self.assertEqual(safe_report["remote_exit_code"], 0)
                self.assertEqual(safe_report["remote_stderr_bytes"], 0)

        for status, stderr_bytes in (
            ("256", "0"),
            ("-1", "0"),
            ("0", "1000001"),
            ("0", "-1"),
        ):
            with self.subTest(remote_status=status, remote_stderr=stderr_bytes):
                rejected = _run_media_projection(
                    valid_line,
                    remote_status=status,
                    remote_stderr_bytes=stderr_bytes,
                )
                self.assertNotEqual(rejected.returncode, 0)
                safe_report = json.loads(rejected.stdout.split(" ", 1)[1])
                self.assertEqual(safe_report["status"], "failed")
                self.assertEqual(safe_report["error_class"], "internal")
                self.assertIsNone(safe_report["remote_exit_code"])
                self.assertIsNone(safe_report["remote_stderr_bytes"])

        transport = _run_media_projection(
            valid_line,
            remote_status="255",
            remote_stderr_bytes="31",
        )
        self.assertNotEqual(transport.returncode, 0)
        transport_report = json.loads(transport.stdout.split(" ", 1)[1])
        self.assertEqual(transport_report["status"], "failed")
        self.assertEqual(transport_report["error_class"], "remote_or_transport")
        self.assertEqual(transport_report["remote_exit_code"], 255)
        self.assertEqual(transport_report["remote_stderr_bytes"], 31)

    def test_media_workflow_is_manual_sha_locked_and_safe(self) -> None:
        workflow = (
            WORKFLOW_ROOT / "platform-media-migration-diagnostics.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("  workflow_dispatch:\n    inputs:\n      expected_sha:", workflow)
        self.assertIn("        required: true", workflow)
        self.assertNotIn("\n  push:", workflow)
        self.assertNotIn("statuses: write", workflow)
        self.assertNotIn("platform-media-inventory", workflow)
        self.assertNotIn("/statuses/", workflow)
        self.assertNotIn("Mark media inventory", workflow)
        self.assertNotIn("GH_TOKEN", workflow)
        self.assertNotIn("curl --fail-with-body", workflow)
        self.assertIn("GITHUB_STEP_SUMMARY", workflow)
        self.assertIn("Write media inventory summary", workflow)
        self.assertIn("MEDIA_SUMMARY", workflow)
        self.assertIn("Expected SHA:", workflow)
        self.assertIn("Deployed SHA:", workflow)
        self.assertIn("Aggregate counter", workflow)
        self.assertIn("group: platform-production-deploy", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn('test -n "${PROD_SSH_USER:-}"', workflow)
        self.assertIn(
            '[[ "$PROD_SSH_USER" =~ ^[A-Za-z_][A-Za-z0-9._-]{0,31}$ ]]',
            workflow,
        )
        self.assertNotIn('echo "$PROD_SSH_USER"', workflow)
        self.assertNotIn('printf \'%s\\n\' "$PROD_SSH_USER"', workflow)

        sha_read = workflow.index(
            'active_sha="$(/usr/bin/python3.12 -I - "$release_json"'
        )
        sha_compare = workflow.index(
            'test "$active_sha" = "$expected_sha" || precondition'
        )
        helper_check = workflow.index('test -f "$lock_guard"')
        lock_call = workflow.index('/bin/bash "$lock_guard"')
        producer_call = workflow.index('producer_exit="$?"')
        self.assertLess(sha_read, sha_compare)
        self.assertLess(sha_compare, helper_check)
        self.assertLess(helper_check, lock_call)
        self.assertLess(lock_call, producer_call)
        self.assertIn('"source_git_commit"', workflow)
        self.assertIn("remote_precondition", workflow)
        self.assertIn(
            'test -f "$producer_tool" && test ! -L "$producer_tool" && test -x "$producer_tool" || precondition',
            workflow,
        )
        self.assertIn(
            'test -f "$summary_tool" && test ! -L "$summary_tool" || precondition',
            workflow,
        )
        self.assertIn('remote_status="$?"', workflow)
        self.assertIn('remote_stderr_bytes="$(wc -c <"$remote_error"', workflow)
        self.assertIn('"remote_exit_code"', workflow)
        self.assertIn('"remote_stderr_bytes"', workflow)
        self.assertIn(
            'rm -f -- "$private_report" "$private_error" "$projector_error"',
            workflow,
        )
        self.assertIn('rm -f -- "$public_report"', workflow)
        self.assertIn('if: ${{ always() }}', workflow)
        self.assertIn('"mutated"', workflow)
        self.assertIn('"inventory_before_legacy_upload_references"', workflow)
        self.assertNotIn('"producer_exit_code":255', workflow)
        self.assertNotIn('"producer_exit_code":0,"stderr_bytes":0', workflow)

        hostile_summary = json.dumps(
            {
                "expected_sha": "a" * 40,
                "deployed_sha": "b" * 40,
                "status": "passed",
                "error_class": "none",
                "producer_exit_code": None,
                "stderr_bytes": None,
                "remote_exit_code": None,
                "remote_stderr_bytes": None,
                "failed_count": 10**40,
                "raw_stderr": "secret-stderr",
                "ssh_user": "operator",
                "ssh_host": "production.example.test",
            },
            separators=(",", ":"),
        )
        rendered = subprocess.run(
            [sys.executable, "-", hostile_summary, "a" * 40],
            input=_media_summary_script(),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("Status: **failed**", rendered.stdout)
        self.assertIn("Error class: `internal`", rendered.stdout)
        self.assertNotIn("secret-stderr", rendered.stdout)
        self.assertNotIn("operator", rendered.stdout)
        self.assertNotIn("production.example.test", rendered.stdout)


if __name__ == "__main__":
    unittest.main()
