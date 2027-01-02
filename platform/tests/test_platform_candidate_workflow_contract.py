from __future__ import annotations

import ast
import builtins
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tarfile
import textwrap
import types
import zipfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from tools import platform_candidate_acceptance as candidate_acceptance
from tools import platform_ci_classifier as ci_classifier
from tools import platform_host_tools_bundle as host_tools
from tools import platform_incident_deploy_baseline as incident_baseline
from tools import platform_p9_predecessor_attestation as p9_attestation
from tools import platform_p12_predecessor_attestation as p12_attestation
from tools import platform_p12_sidecar_disposition as p12_disposition
from tools import platform_playwright_apt_scope as playwright_apt_scope

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPOSITORY_ROOT / ".github/workflows/platform-production-deploy.yml"
AUTODEPLOY_WORKFLOW = REPOSITORY_ROOT / ".github/workflows/platform-production-autodeploy.yml"
HOST_TOOLS_SOURCE_SHA = str(
    json.loads(
        (REPOSITORY_ROOT / "platform/contracts/host_tools_pin.json").read_text(
            encoding="ascii"
        )
    )["host_tools_sha"]
)


def _job_block(source: str, job_id: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(job_id)}:\n(?P<body>.*?)(?=^  [a-z0-9-]+:\n|\Z)",
        source,
    )
    if match is None:
        raise AssertionError(f"workflow job {job_id!r} is missing")
    return match.group("body")


def _named_step_block(job_block: str, step_name: str) -> str:
    match = re.search(
        rf"(?ms)^      - name: {re.escape(step_name)}\n(?P<body>.*?)(?=^      - name:|\Z)",
        job_block,
    )
    if match is None:
        raise AssertionError(f"workflow step {step_name!r} is missing")
    return match.group("body")


def _job_if_expression(job_block: str) -> str:
    match = re.search(
        r"(?m)^    if: >-\n(?P<expression>(?:^      .*\n)+)",
        job_block,
    )
    if match is None:
        raise AssertionError("workflow job is missing its folded if expression")
    return " ".join(line.strip() for line in match.group("expression").splitlines())


def _evaluate_workflow_if(expression: str, values: dict[str, object]) -> bool:
    translated = expression
    variables: dict[str, object] = {}
    for index, (reference, value) in enumerate(
        sorted(values.items(), key=lambda item: len(item[0]), reverse=True)
    ):
        if reference in translated:
            name = f"context_{index}"
            translated = translated.replace(reference, name)
            variables[name] = value
    translated = (
        translated.replace("always()", "True")
        .replace("cancelled()", "False")
        .replace("&&", " and ")
        .replace("||", " or ")
    )
    translated = re.sub(r"(?<![=!<>])!(?!=)", " not ", translated)
    translated = re.sub(r"(?<!['\"])\btrue\b(?!['\"])", "True", translated)
    tree = ast.parse(translated.strip(), mode="eval")

    def evaluate(node: ast.AST) -> object:
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name) and node.id in variables:
            return variables[node.id]
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(evaluate(value)) for value in node.values)
            if isinstance(node.op, ast.Or):
                return any(bool(evaluate(value)) for value in node.values)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not bool(evaluate(node.operand))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left = evaluate(node.left)
            right = evaluate(node.comparators[0])
            if isinstance(node.ops[0], ast.Eq):
                return left == right
            if isinstance(node.ops[0], ast.NotEq):
                return left != right
        raise AssertionError(f"unsupported workflow if expression node: {type(node).__name__}")

    return bool(evaluate(tree))


class CandidateWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = WORKFLOW.read_text(encoding="utf-8")
        cls.autodeploy_source = AUTODEPLOY_WORKFLOW.read_text(encoding="utf-8")

    @classmethod
    def _preflight_bundle_validator(cls) -> str:
        start = cls.source.index('expected_members_file="$RUNNER_TEMP/platform-host-tools-expected-members"')
        heredoc = cls.source.index("<<'PY'\n", start) + len("<<'PY'\n")
        end = cls.source.index("\n          PY\n          mapfile -t actual_members", heredoc)
        return textwrap.dedent(cls.source[heredoc:end])

    def _write_candidate_bundle_fixture(self, root: Path) -> tuple[Path, Path]:
        archive_path = root / "host-tools.zip"
        summary = host_tools.build_bundle(REPOSITORY_ROOT, HOST_TOOLS_SOURCE_SHA, archive_path)
        verified = host_tools.verify_bundle(archive_path, expected_source_sha=HOST_TOOLS_SOURCE_SHA)
        inner_root = root / "platform-host-tools"
        inner_root.mkdir()
        for name, data in verified["members"].items():
            (inner_root / name).write_bytes(data)
        contract_dir = root / "contract"
        host_tools.write_contract_files(summary, contract_dir)
        return inner_root, contract_dir

    def _run_preflight_bundle_validator(self, root: Path, *, mutation: str | None = None) -> subprocess.CompletedProcess[str]:
        inner_root, contract_dir = self._write_candidate_bundle_fixture(root)
        manifest_path = inner_root / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="ascii"))
        if mutation == "missing_file":
            manifest["files"] = [row for row in manifest["files"] if row["path"] != "platform_release_deploy.sh"]
            manifest_path.write_text(json.dumps(manifest), encoding="ascii")
        elif mutation == "extra_file":
            manifest["files"].append({"path": "platform_extra.py", "sha256": "0" * 64, "mode": 0o555})
            manifest_path.write_text(json.dumps(manifest), encoding="ascii")
        elif mutation == "wrong_component":
            manifest["components"]["candidate_release_control"].remove("platform_release_deploy.sh")
            manifest_path.write_text(json.dumps(manifest), encoding="ascii")
        elif mutation == "manifest_contract_mismatch":
            manifest["files"][0]["sha256"] = "0" * 64
            manifest_path.write_text(json.dumps(manifest), encoding="ascii")
        elif mutation == "capabilities_mismatch":
            capabilities = inner_root / "capabilities.txt"
            capabilities.write_text(capabilities.read_text(encoding="ascii") + "capability=unexpected\n", encoding="ascii")

        output = root / "expected-members.txt"
        result = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c", self._preflight_bundle_validator(),
                str(manifest_path), str(inner_root / "capabilities.txt"),
                str(contract_dir / "files.sha256"), str(contract_dir / "files.modes"),
                str(contract_dir / "toolset_version"), str(contract_dir / "source_sha"),
                str(output), HOST_TOOLS_SOURCE_SHA, "production-host-tools-v5",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return result

    @staticmethod
    def _p9_current_identity() -> dict[str, object]:
        return {
            "schema": 1,
            "source_sha": p9_attestation.P9_SOURCE_SHA,
            "release_slug": p9_attestation.P9_RELEASE_SLUG,
            "release_json_sha256": p9_attestation.P9_RELEASE_JSON_SHA256,
            "current_link_dev": 21,
            "current_link_ino": 31,
            "release_dev": 21,
            "release_ino": 41,
            "pending_operation": False,
        }

    @staticmethod
    def _p9_producer_fixtures() -> tuple[dict[str, object], dict[str, object], dict[str, object], dict[str, object]]:
        run = {
            "id": int(p9_attestation.P9_RUN_ID),
            "run_attempt": int(p9_attestation.P9_RUN_ATTEMPT),
            "head_sha": p9_attestation.P9_SOURCE_SHA,
            "head_branch": "dev",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "failure",
            "workflow_id": 991,
        }
        workflow = {
            "id": 991,
            "path": ".github/workflows/platform-production-deploy.yml",
        }
        jobs: list[dict[str, object]] = [
            {
                "id": job_id,
                "name": name,
                "run_id": int(p9_attestation.P9_RUN_ID),
                "run_attempt": int(p9_attestation.P9_RUN_ATTEMPT),
                "head_sha": p9_attestation.P9_SOURCE_SHA,
                "head_branch": "dev",
                "status": "completed",
                "conclusion": "success",
            }
            for job_id, name in p9_attestation.P9_SUCCESSFUL_JOBS.items()
        ]
        jobs.append(
            {
                "id": p9_attestation.P9_FAILED_DEPLOY_JOB_ID,
                "name": p9_attestation.P9_FAILED_DEPLOY_JOB_NAME,
                "run_id": int(p9_attestation.P9_RUN_ID),
                "run_attempt": int(p9_attestation.P9_RUN_ATTEMPT),
                "head_sha": p9_attestation.P9_SOURCE_SHA,
                "head_branch": "dev",
                "status": "completed",
                "conclusion": "failure",
                "steps": [
                    {
                        "name": p9_attestation.P9_FAILED_DEPLOY_STEP,
                        "status": "completed",
                        "conclusion": "failure",
                    }
                ],
            }
        )
        jobs.append(
            {
                "id": 153639508825,
                "name": "Production preflight",
                "run_id": int(p9_attestation.P9_RUN_ID),
                "run_attempt": int(p9_attestation.P9_RUN_ATTEMPT),
                "head_sha": p9_attestation.P9_SOURCE_SHA,
                "head_branch": "dev",
                "status": "completed",
                "conclusion": "skipped",
            }
        )
        artifacts = [
            {
                "id": expected["id"],
                "name": name,
                "digest": expected["digest"],
                "size_in_bytes": expected["size"],
                "expired": False,
                "workflow_run": {
                    "id": int(p9_attestation.P9_RUN_ID),
                    "head_sha": p9_attestation.P9_SOURCE_SHA,
                    "head_branch": "dev",
                    "run_attempt": int(p9_attestation.P9_RUN_ATTEMPT),
                },
            }
            for name, expected in p9_attestation.P9_ARTIFACTS.items()
        ]
        return run, workflow, {"total_count": len(jobs), "jobs": jobs}, {
            "total_count": len(artifacts), "artifacts": artifacts
        }

    def test_candidate_browser_process_group_is_owned_and_reaped(self) -> None:
        state = {"process_group_empty": True}
        process = mock.Mock()
        process.pid = 78123
        process.wait.return_value = 0
        with (
            mock.patch.object(candidate_acceptance.subprocess, "Popen", return_value=process) as popen,
            mock.patch.object(candidate_acceptance.os, "killpg", side_effect=ProcessLookupError),
        ):
            candidate_acceptance._run_browser_tests(
                ["playwright", "test"], cwd=Path("/candidate/web"),
                env={"CHROME_DEVEL_SANDBOX": "/fixed/helper"}, timeout=9, state=state,
            )
        self.assertTrue(state["process_group_empty"])

        worker_node = candidate_acceptance._candidate_task_worker_node("123456789-2", "target")
        self.assertEqual(worker_node, "candidate-qa-123456789-2-target@localhost")
        worker_python = Path("/candidate/venv/bin/python")
        worker_argv = candidate_acceptance._candidate_task_worker_argv(worker_python, worker_node)
        self.assertEqual(
            worker_argv,
            [
                str(worker_python), "-m", "celery", "-A", "apps.platform_worker.worker:celery_app",
                "worker", "--queues", "deadlock-platform-default", "--concurrency", "1",
                "--hostname", worker_node, "--loglevel", "WARNING",
            ],
        )
        self.assertNotIn("--beat", worker_argv)

        worker_process = mock.Mock()
        worker_source_env = {
            key: f"test-value-{key.lower()}"
            for key in candidate_acceptance._CANDIDATE_TASK_WORKER_ENV_KEYS
        }
        worker_source_env.update({
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DATABASE_URL": "postgresql+asyncpg://platform_candidate:unreachable@127.0.0.1:5432/platformdb_test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
            "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/14",
            "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/13",
            "PLATFORM_SECRET_KEY": "private-session-signing-marker",
            "PLATFORM_SESSION_COOKIE_NAME": "private-cookie-name-marker",
            "PLATFORM_CANDIDATE_SESSION_FILE": "/private/session-state.json",
            "PLATFORM_CANDIDATE_REPORT": "/private/journeys.json",
            "PLATFORM_WEB_ORIGIN": "https://private-origin.invalid",
            "PLATFORM_API_HOST": "127.0.0.1",
            "PLATFORM_WEB_BIND_HOST": "127.0.0.1",
        })
        worker_env = candidate_acceptance._candidate_task_worker_env(worker_source_env, redis_port=6379)
        self.assertEqual(
            set(worker_env),
            set(candidate_acceptance._CANDIDATE_TASK_WORKER_ENV_KEYS)
            | {"PLATFORM_RUNTIME_SERVICE", "PLATFORM_WORKER_CONCURRENCY"},
        )
        self.assertEqual(worker_env["PLATFORM_RUNTIME_SERVICE"], "worker")
        self.assertEqual(worker_env["PLATFORM_WORKER_CONCURRENCY"], "1")
        self.assertEqual(worker_env["PLATFORM_CELERY_BROKER_URL"], "redis://127.0.0.1:6379/14")
        self.assertEqual(worker_env["PLATFORM_CELERY_RESULT_BACKEND"], "redis://127.0.0.1:6379/13")
        post_migration_worker_source_env = dict(worker_source_env)
        post_migration_worker_source_env.update({
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6380/15",
            "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6380/14",
            "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6380/13",
        })
        post_migration_worker_env = candidate_acceptance._candidate_task_worker_env(
            post_migration_worker_source_env, redis_port=6380
        )
        self.assertEqual(post_migration_worker_env["PLATFORM_REDIS_URL"], "redis://127.0.0.1:6380/15")
        self.assertEqual(post_migration_worker_env["PLATFORM_CELERY_BROKER_URL"], "redis://127.0.0.1:6380/14")
        self.assertEqual(
            post_migration_worker_env["PLATFORM_CELERY_RESULT_BACKEND"],
            "redis://127.0.0.1:6380/13",
        )
        for private_key in (
            "PLATFORM_SECRET_KEY", "PLATFORM_SESSION_COOKIE_NAME", "PLATFORM_CANDIDATE_SESSION_FILE",
            "PLATFORM_CANDIDATE_REPORT", "PLATFORM_WEB_ORIGIN", "PLATFORM_API_HOST", "PLATFORM_WEB_BIND_HOST",
        ):
            self.assertNotIn(private_key, worker_env)
        worker_source = (
            REPOSITORY_ROOT / "platform/apps/platform_worker/worker.py"
        ).read_text(encoding="utf-8")
        self.assertIn("validate_platform_settings(settings, require_api_secret=False)", worker_source)
        with mock.patch.object(candidate_acceptance.subprocess, "Popen", return_value=worker_process) as worker_popen:
            started_worker, started_node = candidate_acceptance._start_candidate_task_worker(
                worker_python, cwd=Path("/candidate"), env=worker_env,
                run_id="123456789-2", role="target",
            )
        self.assertIs(started_worker, worker_process)
        self.assertEqual(started_node, worker_node)
        worker_popen.assert_called_once_with(
            worker_argv, cwd=Path("/candidate"), env=worker_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        worker_process.poll.return_value = None
        with mock.patch.object(
            candidate_acceptance.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0),
        ) as worker_probe:
            candidate_acceptance._wait_candidate_task_worker(
                worker_process, python=worker_python, cwd=Path("/candidate"),
                env=worker_env, node=worker_node, timeout=1,
            )
        probe_args, probe_kwargs = worker_probe.call_args
        self.assertEqual(
            probe_args[0],
            [str(worker_python), "-c", candidate_acceptance._CANDIDATE_WORKER_READINESS_SCRIPT, worker_node],
        )
        self.assertEqual(probe_kwargs["cwd"], Path("/candidate"))
        self.assertEqual(probe_kwargs["env"], worker_env)
        self.assertLessEqual(probe_kwargs["timeout"], 1)
        self.assertIs(probe_kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(probe_kwargs["stderr"], subprocess.DEVNULL)
        self.assertIn("inspect.ping()", candidate_acceptance._CANDIDATE_WORKER_READINESS_SCRIPT)
        self.assertIn("inspect.active_queues()", candidate_acceptance._CANDIDATE_WORKER_READINESS_SCRIPT)
        self.assertIn("deadlock-platform-default", candidate_acceptance._CANDIDATE_WORKER_READINESS_SCRIPT)
        worker_probe.assert_called_once()

        exited_worker = mock.Mock()
        exited_worker.poll.return_value = 17
        with self.assertRaises(candidate_acceptance.CandidateError) as not_ready:
            candidate_acceptance._wait_candidate_task_worker(
                exited_worker, python=worker_python, cwd=Path("/candidate"),
                env=worker_env, node=worker_node, timeout=1,
            )
        self.assertEqual(not_ready.exception.stage_code, "candidate_services")
        self.assertEqual(not_ready.exception.reason_code, "worker_start_failed")

        runner_source = Path(candidate_acceptance.__file__).read_text(encoding="utf-8")
        run_source = runner_source.split("def run_acceptance", 1)[1].split("\ndef main", 1)[0]
        self.assertLess(
            run_source.index("_terminate_candidate_process_group(task_worker"),
            run_source.index('"cleanup", "--marker", run_id'),
        )
        self.assertLess(
            run_source.index("for process in reversed(processes)"),
            run_source.index("if fixture_setup_started and not fixture_cleanup_complete"),
        )
        self.assertIn("all_candidate_processes_empty", run_source)
        popen.assert_called_once_with(
            ["playwright", "test"], cwd=Path("/candidate/web"),
            env={"CHROME_DEVEL_SANDBOX": "/fixed/helper"},
            start_new_session=True, stdin=subprocess.DEVNULL,
        )

        state = {"process_group_empty": True}
        process = mock.Mock()
        process.pid = 78124
        process.wait.return_value = 17
        with (
            mock.patch.object(candidate_acceptance.subprocess, "Popen", return_value=process),
            mock.patch.object(candidate_acceptance.os, "killpg", side_effect=ProcessLookupError),
        ):
            with self.assertRaises(candidate_acceptance.CandidateError):
                candidate_acceptance._run_browser_tests(
                    ["playwright", "test"], cwd=Path("/candidate/web"), env={}, timeout=9, state=state,
                )
        self.assertTrue(state["process_group_empty"])

    def test_candidate_acceptance_sudo_requires_exact_hosted_job_identity(self) -> None:
        github_identity = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "StrayForest/old_sparky",
            "GITHUB_WORKFLOW": "Platform production deploy",
            "GITHUB_RUN_ID": "123456789",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        for role, job in (
            ("target", "target-candidate-acceptance"),
            ("baseline", "baseline-candidate-acceptance"),
        ):
            with self.subTest(role=role), mock.patch.dict(
                os.environ, {**github_identity, "GITHUB_JOB": job}
            ):
                args = candidate_acceptance.argparse.Namespace(
                    role=role, github_run_id="123456789", github_run_attempt="2"
                )
                candidate_acceptance._validate_candidate_acceptance_ci_identity(args)
        for mutation in (
            {"GITHUB_ACTIONS": "false"},
            {"GITHUB_REPOSITORY": "other/repository"},
            {"GITHUB_WORKFLOW": "other workflow"},
            {"GITHUB_JOB": "other-job"},
            {"GITHUB_RUN_ID": "different"},
            {"GITHUB_RUN_ATTEMPT": "different"},
        ):
            with self.subTest(mutation=mutation), mock.patch.dict(
                os.environ,
                {**github_identity, "GITHUB_JOB": "target-candidate-acceptance", **mutation},
            ):
                args = candidate_acceptance.argparse.Namespace(
                    role="target", github_run_id="123456789", github_run_attempt="2"
                )
                with self.assertRaises(candidate_acceptance.CandidateError):
                    candidate_acceptance._validate_candidate_acceptance_ci_identity(args)

        success = subprocess.CompletedProcess(["sudo"], 0)
        with mock.patch.object(candidate_acceptance.subprocess, "run", return_value=success) as sudo:
            candidate_acceptance._sudo_python("pass")
        self.assertEqual(sudo.call_args.args[0][:3], ["sudo", "-n", "/usr/bin/python3"])

    def _assert_host_tools_handoff_source(self) -> None:
        self.assertNotIn("host_tools_source_digest", self.source.lower())
        self.assertIn('--source-digest "$TARGET_SHA"', self.source)
        step = _named_step_block(
            _job_block(self.source, "production"),
            "Revalidate host-tools contract before production side effects",
        )
        body = textwrap.dedent(step.split("        run: |\n", 1)[1])
        first = body.index('handoff_sha256="$(/usr/bin/python3 -I -B - "$handoff_path" "$TARGET_SHA"')
        api = body.index("api_headers=(")
        archive = body.index('/usr/bin/python3 -I -B - "$handoff_zip" "$handoff_path" "$handoff_sha256"')
        self.assertLess(first, api)
        self.assertLess(api, archive)
        self.assertIn('printf \'%s  %s\\n\' "$HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST" "$handoff_zip" | sha256sum -c', body[api:archive])
        self.assertIn('"source_digest": target_sha', body[archive:])
        self.assertIn("if handoff != expected_values:", body[archive:])
        # Exercise only the local file checks, with no inherited job outputs,
        # token, API calls or SSH material.
        commands = body[first:api] + body[archive:body.index("outer_metadata=", archive)]
        target = "a" * 40
        fields = {"source_digest": target, "target_sha": target, "source_ref": "refs/heads/dev"}
        valid = json.dumps(fields).encode("ascii")
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "platform-host-tools-handoff.json"
            archive_path = Path(temporary) / "handoff.zip"

            def validate(raw: bytes, member: bytes) -> subprocess.CompletedProcess[str]:
                path.write_bytes(raw)
                with zipfile.ZipFile(archive_path, "w") as bundle:
                    bundle.writestr(path.name, member)
                return subprocess.run(
                    ["/bin/bash", "-euo", "pipefail", "-c", commands],
                    env={"PATH": "/usr/bin:/bin", "handoff_path": str(path),
                         "handoff_zip": str(archive_path), "TARGET_SHA": target},
                    check=False, capture_output=True, text=True, timeout=10,
                )

            accepted = validate(valid, valid)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(path.read_bytes(), valid)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            for raw in (
                b"{}", b"[]", b"{", b"\xff", valid + b" " * 65536,
                b'{"source_digest":"wrong",' + valid[1:],
                json.dumps({**fields, "source_digest": "b" * 40}).encode("ascii"),
                json.dumps({**fields, "target_sha": "b" * 40}).encode("ascii"),
                json.dumps({**fields, "source_ref": "refs/heads/other"}).encode("ascii"),
            ):
                refused = validate(raw, raw)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("host-tools handoff source is invalid", refused.stderr)
            refused = validate(valid, valid + b"\n")
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("host-tools handoff bytes differ", refused.stderr)
            self.assertEqual(path.read_bytes(), valid)

    def test_source_bound_preflight_bundle_validator_accepts_v5_and_rejects_drift(self) -> None:
        self._assert_host_tools_handoff_source()
        preflight = _job_block(self.source, "host-capability-preflight")
        self.assertLess(
            preflight.index("Rebind outer artifact and verify source-bound inner bundle before extraction"),
            preflight.index("Validate host-tools artifact envelope and bundle"),
        )
        self.assertIn('actions/artifacts/${HOST_TOOLS_ARTIFACT_ID}', preflight)
        self.assertIn('payload.get("id") != int(artifact_id)', preflight)
        self.assertIn('payload.get("name") != artifact_name', preflight)
        self.assertIn('payload.get("expired") is not False', preflight)
        self.assertIn('payload.get("size_in_bytes") <= 0', preflight)
        self.assertIn('payload.get("digest") != digest', preflight)
        self.assertIn('workflow_run.get("id") != int(run_id)', preflight)
        self.assertIn('workflow_run.get("head_sha") != source_sha', preflight)
        self.assertIn('HOST_TOOLS_ARTIFACT_NAME: platform-host-tools-bundle-${{ github.run_id }}-${{ github.run_attempt }}', preflight)
        self.assertIn('HOST_TOOLS_ARTIFACT_DIGEST: ${{ needs.build-host-tools.outputs.artifact_digest }}', preflight)
        self.assertIn('printf \'%s  %s\\n\' "$outer_digest" "$outer_path" | sha256sum -c', preflight)
        self.assertIn('sha256:[0-9a-f]{64}', preflight)
        self.assertIn('--expected-source-sha "$HOST_TOOLS_SHA"', preflight)
        self.assertIn('--source-root "$GITHUB_WORKSPACE/host-tools-source"', preflight)
        self.assertIn('cmp -- "$artifact_contract_dir/$contract_file" "$verified_contract_dir/$contract_file"', preflight)
        self.assertNotIn("gh attestation verify", preflight)
        self.assertIn('"candidate_release_control"', preflight)
        self.assertIn('"max_file_count": 43 if version == "production-host-tools-v5" else 32', preflight)
        self.assertIn('"max_file_count": 43 if expected_toolset_version == "production-host-tools-v5" else 32', self.source)
        with tempfile.TemporaryDirectory(prefix="candidate-preflight-v5-") as temporary:
            root = Path(temporary)
            result = self._run_preflight_bundle_validator(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len((root / "expected-members.txt").read_text(encoding="ascii").splitlines()), 45)
        for mutation in ("missing_file", "extra_file", "wrong_component", "manifest_contract_mismatch", "capabilities_mismatch"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory(prefix="candidate-preflight-v5-invalid-") as temporary:
                result = self._run_preflight_bundle_validator(Path(temporary), mutation=mutation)
                self.assertNotEqual(result.returncode, 0, mutation)

    def test_autodeploy_verifies_v5_bundle_and_installed_generation(self) -> None:
        source = self.autodeploy_source
        self.assertIn("production-host-tools-v3|production-host-tools-v4|production-host-tools-v5", source)
        self.assertIn("^production-host-tools-v[345]$", source)
        self.assertIn('platform_host_tools_bundle.py" verify', source)
        self.assertIn('platform_host_tools_installed_check.py', source)
        self.assertIn('--toolset-version "$HOST_TOOLS_TOOLSET_VERSION"', source)
        with tempfile.TemporaryDirectory(prefix="candidate-autodeploy-v5-") as temporary:
            root = Path(temporary)
            archive = root / "bundle.zip"
            host_tools.build_bundle(REPOSITORY_ROOT, HOST_TOOLS_SOURCE_SHA, archive)
            verified = host_tools.verify_bundle(archive, expected_source_sha=HOST_TOOLS_SOURCE_SHA)
            self.assertEqual(verified["manifest"]["toolset_version"], "production-host-tools-v5")
            self.assertEqual(len(verified["members"]), 45)
            self._assert_v5_bundle_variants_rejected(root, archive, verified)

    def test_workflow_impact_manifest_covers_both_production_workflows(self) -> None:
        impact = (REPOSITORY_ROOT / "platform/tools/platform_verify.py").read_text(encoding="utf-8")
        self.assertIn('".github/workflows/platform-production-deploy.yml"', impact)
        self.assertIn('".github/workflows/platform-production-autodeploy.yml"', impact)

    def _assert_v5_bundle_variants_rejected(self, root: Path, archive: Path, verified: dict[str, object]) -> None:
        members = verified["members"]
        variants = {}
        for name, data in members.items():
            if name not in {"manifest.json", "capabilities.txt"}:
                variants["missing_file"] = {key: value for key, value in members.items() if key != name}
                break
        variants["extra_file"] = {**members, "platform-host-tools/platform_extra.py": b"extra"}
        wrong_component = dict(members)
        manifest = json.loads(wrong_component["manifest.json"])
        manifest["components"]["candidate_release_control"].remove("platform_release_deploy.sh")
        wrong_component["manifest.json"] = host_tools._canonical_json(manifest)
        variants["wrong_component"] = wrong_component
        mismatch = dict(members)
        mismatch["platform_release_deploy.sh"] = mismatch["platform_release_deploy.sh"] + b"\n# drift\n"
        variants["member_mismatch"] = mismatch
        for label, variant in variants.items():
            with self.subTest(auto_variant=label):
                variant_archive = root / f"{label}.zip"
                with zipfile.ZipFile(variant_archive, "w") as output:
                    for name, data in variant.items():
                        info = zipfile.ZipInfo(f"platform-host-tools/{name}")
                        info.create_system = 3
                        mode = host_tools.DATA_MODE if name in {"manifest.json", "capabilities.txt"} else host_tools.EXECUTABLE_MODE
                        info.external_attr = (stat.S_IFREG | mode) << 16
                        output.writestr(info, data)
                with self.assertRaises(host_tools.HostToolsBundleError):
                    host_tools.verify_bundle(variant_archive, expected_source_sha=HOST_TOOLS_SOURCE_SHA)

    def test_target_and_baseline_acceptance_use_isolated_runner_services(self) -> None:
        target = _job_block(self.source, "target-candidate-acceptance")
        baseline = _job_block(self.source, "baseline-candidate-acceptance")
        browser_cache_cases = (
            (
                target,
                (
                    ("Install candidate Node dependencies", 10, "npm_ci", "npm ci"),
                    (
                        "Install candidate Playwright browsers and OS dependencies",
                        20,
                        "playwright_install",
                        'python3 "$GITHUB_WORKSPACE/target-source/platform/tools/platform_playwright_apt_scope.py" -- ./node_modules/.bin/playwright install --with-deps chromium webkit',
                    ),
                    (
                        "Install candidate NSS tools",
                        5,
                        "nss_tools",
                        'python3 "$GITHUB_WORKSPACE/target-source/platform/tools/platform_playwright_apt_scope.py" -- --install-ubuntu-packages libnss3-tools',
                    ),
                ),
                "Run full journeys against the immutable candidate artifact",
                "platform-candidate-playwright-browsers",
                "Authenticate sealed inputs independently for target acceptance",
            ),
            (
                baseline,
                (
                    ("Install baseline Node dependencies", 10, "npm_ci", "npm ci"),
                    (
                        "Install baseline Playwright browsers and OS dependencies",
                        20,
                        "playwright_install",
                        'python3 "$GITHUB_WORKSPACE/target-source/platform/tools/platform_playwright_apt_scope.py" -- ./node_modules/.bin/playwright install --with-deps chromium webkit',
                    ),
                    (
                        "Install baseline NSS tools",
                        5,
                        "nss_tools",
                        'python3 "$GITHUB_WORKSPACE/target-source/platform/tools/platform_playwright_apt_scope.py" -- --install-ubuntu-packages libnss3-tools',
                    ),
                ),
                "Run the full journey suite against the exact active baseline E artifact",
                "platform-baseline-playwright-browsers",
                "Authenticate sealed inputs independently for baseline acceptance",
            ),
        )
        for block, install_steps, acceptance_name, cache_name, materialize_name in browser_cache_cases:
            self.assertEqual(block.count("\n          path: target-source\n"), 1)
            self.assertIn("POSTGRES_DB: platformdb_test", block)
            self.assertIn("POSTGRES_USER: platform_candidate", block)
            self.assertIn(
                "PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID: ${{ job.services.postgres.id }}",
                block,
            )
            self.assertIn(
                '--health-cmd="pg_isready -U platform_candidate -d platformdb_test"',
                block,
            )
            self.assertIn("image: redis:7", block)
            self.assertIn(
                'target-source/platform/tools/platform_playwright_apt_scope.py" -- ./node_modules/.bin/playwright install --with-deps chromium webkit',
                block,
            )
            self.assertIn(
                'python3 "$GITHUB_WORKSPACE/target-source/platform/tools/platform_playwright_apt_scope.py" -- --install-ubuntu-packages libnss3-tools',
                block,
            )
            self.assertNotIn(
                '$GITHUB_WORKSPACE/platform/tools/platform_playwright_apt_scope.py',
                block,
            )
            cache_binding = f"PLAYWRIGHT_BROWSERS_PATH: ${{{{ runner.temp }}}}/{cache_name}"
            acceptance_step = _named_step_block(block, acceptance_name)
            materialize_step = _named_step_block(block, materialize_name)
            self.assertIn(cache_binding, acceptance_step)
            self.assertIn("platform_candidate_acceptance.py", acceptance_step)
            handoff = "sealed_handoff" if block == target else "handoff"
            self.assertIn(f"id: {handoff}\n", materialize_step)
            self.assertIn("ARCHIVE_ORIGINS: ${{ steps." + handoff + ".outputs.origins_json }}", acceptance_step)
            for step in (materialize_step, acceptance_step):
                self.assertIn("EXPECTED_ARCHIVE_ORIGINS_SHA256: ${{ steps.authority.outputs.origins_sha256 }}", step)
            self.assertNotIn("PLATFORM_CANDIDATE_R893_OWNER", block)
            self.assertNotIn("PLATFORM_CANDIDATE_E5D3_OWNER", block)
            self.assertNotIn("PLATFORM_CANDIDATE_75F9_OWNER", block)
            parent_lookup = (
                'TARGET_FIRST_PARENT_SHA="$(git -C target-source --no-replace-objects '
                'cat-file commit "$TARGET_SHA" | sed -n \'2s/^parent //p\')"'
            )
            self.assertEqual(acceptance_step.count("TARGET_FIRST_PARENT_SHA="), 1)
            self.assertLess(
                acceptance_step.index(
                    'git -C target-source diff --quiet "$TARGET_SHA" -- platform/tools platform/tests/fixtures/r893-public-content'
                ),
                acceptance_step.index(parent_lookup),
            )
            self.assertLess(acceptance_step.index(parent_lookup), acceptance_step.index("export TARGET_FIRST_PARENT_SHA"))
            self.assertLess(
                acceptance_step.index("export TARGET_FIRST_PARENT_SHA"),
                acceptance_step.index("target-source/platform/tools/platform_candidate_acceptance.py"),
            )
            for install_name, timeout, phase, command in install_steps:
                install_step = _named_step_block(block, install_name)
                self.assertIn(f"timeout-minutes: {timeout}", install_step)
                self.assertIn(command, install_step)
                self.assertIn(f"phase={phase} event=start", install_step)
                self.assertIn(f"phase={phase} event=finish", install_step)
                self.assertLess(block.index(install_name), block.index(materialize_name))
                if phase == "playwright_install":
                    self.assertIn(cache_binding, install_step)
            self.assertLess(block.index(materialize_name), block.index(acceptance_name))
            self.assertNotIn(cache_name, materialize_step)
            self.assertIn("total\": 10, \"passed\": 10, \"failed\": 0, \"skipped\": 0, \"flaky\": 0", self.source)

        self.assertEqual(target.count("image: redis:7"), 1)
        self.assertNotIn("redis_post_migration:", target)
        self.assertEqual(baseline.count("image: redis:7"), 2)
        self.assertIn("redis_baseline:\n        image: redis:7", baseline)
        self.assertIn('          - "127.0.0.1:6379:6379"', baseline)
        self.assertIn("redis_post_migration:\n        image: redis:7", baseline)
        self.assertIn('          - "127.0.0.1:6380:6379"', baseline)
        baseline_acceptance = _named_step_block(
            baseline, "Run the full journey suite against the exact active baseline E artifact"
        )
        self.assertIn(
            "PLATFORM_CANDIDATE_REDIS_BASELINE_SERVICE_ID: ${{ job.services.redis_baseline.id }}",
            baseline_acceptance,
        )
        self.assertIn(
            "PLATFORM_CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID: ${{ job.services.redis_post_migration.id }}",
            baseline_acceptance,
        )
        self.assertNotRegex(baseline.lower(), r"\b(?:flushdb|flushall)\b")
        self.assertEqual(baseline.count("POSTGRES_DB: platformdb_test"), 1)
        self.assertEqual(
            baseline.count("PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID: ${{ job.services.postgres.id }}"),
            1,
        )
        runner_source = (REPOSITORY_ROOT / "platform/tools/platform_candidate_acceptance.py").read_text(
            encoding="utf-8"
        )
        fixture_counts = dict(candidate_acceptance._CANDIDATE_FIXTURE_CREATED_COUNTS)
        fixture_absence = dict(candidate_acceptance._CANDIDATE_FIXTURE_ABSENCE_COUNTS)
        self.assertEqual(fixture_counts, {
            "users": 14,
            "sessions": 42,
            "player_profiles": 14,
            "deadlock_profiles": 14,
            "tournaments": 2,
            "redis_keys": 8,
        })
        self.assertEqual(set(fixture_absence), {
            "users", "sessions", "player_profiles", "deadlock_profiles",
            "tournaments", "audit_logs", "redis_keys",
        })
        with tempfile.TemporaryDirectory(prefix="candidate-receipt-counts-") as temporary:
            temp_root = Path(temporary)
            fixture_receipt = temp_root / "fixture-cleanup.json"
            report_path = temp_root / "journeys.json"
            session_file = temp_root / "session-state.json"
            source_sha = "a" * 40
            run_id = "123456-1"
            fixture_value = {
                "schema_version": 1,
                "marker": run_id,
                "source_sha": source_sha,
                "public_fixture_manifest_sha256": "b" * 64,
                "public_source_id": "https://old-sparky.com/api/v1/content/patch-index",
                "postgres_identity_digest": "c" * 64,
                "redis_identity_digest": "d" * 64,
                "session_file_sha256": "e" * 64,
                "created_counts": fixture_counts,
                "cleanup": {
                    "status": "passed",
                    "exact_created_rows_absent": True,
                    "absence_counts": fixture_absence,
                    "session_file_absent": True,
                },
            }
            report_value = {
                "schema_version": 1,
                "status": "passed",
                "source_sha": source_sha,
                "release_slug": "gha-1-1-aaaaaaaaaaaa",
                "run_id": run_id,
                "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0},
                "test_identity_sha256": "f" * 64,
                "journeys": candidate_acceptance.REQUIRED_JOURNEYS,
                "public_fixture_manifest_sha256": "b" * 64,
                "public_source_id": "https://old-sparky.com/api/v1/content/patch-index",
            }

            def validate_fixture_receipt() -> None:
                fixture_receipt.write_text(json.dumps(fixture_value), encoding="utf-8")
                report_value["cleanup_receipt_sha256"] = candidate_acceptance._sha(fixture_receipt)
                report_path.write_text(json.dumps(report_value), encoding="utf-8")
                candidate_acceptance._validate_report(
                    report_path,
                    source_sha=source_sha,
                    release_slug="gha-1-1-aaaaaaaaaaaa",
                    run_id=run_id,
                    fixture_receipt=fixture_receipt,
                    session_file=session_file,
                )

            validate_fixture_receipt()
            for bad_session_count in (14, True):
                with self.subTest(bad_session_count=bad_session_count):
                    fixture_value["created_counts"] = {**fixture_counts, "sessions": bad_session_count}
                    with self.assertRaises(candidate_acceptance.CandidateError):
                        validate_fixture_receipt()
            fixture_value["created_counts"] = {**fixture_counts, "sessions": 42}
            fixture_value["cleanup"] = {
                **fixture_value["cleanup"],
                "absence_counts": {**fixture_absence, "sessions": 1},
            }
            with self.assertRaises(candidate_acceptance.CandidateError):
                validate_fixture_receipt()
            fixture_value["cleanup"] = {
                **fixture_value["cleanup"],
                "absence_counts": {**fixture_absence, "sessions": True},
            }
            with self.assertRaises(candidate_acceptance.CandidateError):
                validate_fixture_receipt()
        runner_tree = ast.parse(runner_source)
        run_acceptance = next(
            node
            for node in runner_tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "run_acceptance"
        )
        candidate_env_assignment = next(
            node
            for node in ast.walk(run_acceptance)
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "child_env" for target in node.targets)
        )
        candidate_env = {
            key.value: value.value
            for key, value in zip(candidate_env_assignment.value.keys, candidate_env_assignment.value.values)
            if isinstance(key, ast.Constant)
            and isinstance(value, ast.Constant)
            and isinstance(key.value, str)
        }
        self.assertNotIn("PLATFORM_ADSENSE_ENABLED", candidate_env)
        self.assertNotIn("PLATFORM_ADSENSE_ENABLED", candidate_acceptance._CANDIDATE_TASK_WORKER_ENV_KEYS)
        predecessor = "313b4f702248f8d320fb0f47cb156c45ff048826"
        for role in ("baseline", "target"):
            for source_sha in (predecessor, "a" * 40):
                with self.subTest(role=role, source_sha=source_sha):
                    shared_env = {"PLATFORM_CANDIDATE_SOURCE_SHA": source_sha}
                    web_env = candidate_acceptance._candidate_web_env(shared_env, role=role)
                    expected = {**shared_env, "PLATFORM_CANDIDATE_ROLE": role}
                    if role == "baseline" and source_sha == predecessor:
                        expected["PLATFORM_ADSENSE_ENABLED"] = "false"
                    self.assertEqual(web_env, expected)
                    self.assertNotIn("PLATFORM_ADSENSE_ENABLED", shared_env)
        self.assertIn("web_env = _candidate_web_env(child_env, role=args.role)", runner_source)
        self.assertIn("web_env, report_path, runner_temp=runner_temp", runner_source)
        self.assertIn("env=web_env,", runner_source)
        candidate_spec = (
            REPOSITORY_ROOT
            / "platform/apps/platform_web/tests/candidate-release/candidate-acceptance.spec.ts"
        ).read_text(encoding="utf-8")
        candidate_reporter = (
            REPOSITORY_ROOT
            / "platform/apps/platform_web/tests/candidate-release/candidate-qa-reporter.cjs"
        ).read_text(encoding="utf-8")
        candidate_reporter_contract = (
            REPOSITORY_ROOT
            / "platform/apps/platform_web/tests/candidate-release/candidate-qa-reporter-contract.cjs"
        ).read_text(encoding="utf-8")
        user_workflow = candidate_spec.split('test("candidate:user-workflow"', 1)[1].split("\n});", 1)[0]
        self.assertLess(user_workflow.index("try {"), user_workflow.index(
            "contextWithSession(browser, projectSessions.organizer"
        ))
        self.assertLess(user_workflow.index("contextWithSession(browser, projectSessions.organizer"),
                        user_workflow.index("contextWithSession(browser, projectSessions.player"))
        self.assertIn("primaryFailurePresent = true;", user_workflow)
        workflow_diagnostic_call = (
            "emitCandidateWorkflowCheckpointDiagnostic(testInfo, workflowCheckpoint, workflowApiTrace, error);"
        )
        outer_failure = user_workflow.split("primaryFailurePresent = true;", 1)[1].split("  } finally {", 1)[0]
        self.assertIn(workflow_diagnostic_call, outer_failure)
        self.assertLess(
            outer_failure.index(workflow_diagnostic_call),
            outer_failure.index("throw error;"),
        )
        self.assertIn("candidateLifecycle.settleCandidateLifecycle(", user_workflow)
        self.assertIn("emitCandidateLifecycleDiagnostic", user_workflow)
        session_context = candidate_spec.split("async function contextWithSession", 1)[1].split(
            "async function csrf", 1
        )[0]
        self.assertIn(
            "await Promise.allSettled([Promise.resolve().then(() => context.close())])",
            session_context,
        )
        self.assertIn("throw error;", session_context)
        reporter_source = (
            REPOSITORY_ROOT
            / "platform/apps/platform_web/tests/candidate-release/candidate-qa-reporter.cjs"
        ).read_text(encoding="utf-8")
        lifecycle_helper = reporter_source.split("async function settleCandidateLifecycle", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertLess(lifecycle_helper.index("const logoutResults = await Promise.allSettled"),
                        lifecycle_helper.index("const policyResults = await Promise.allSettled"))
        self.assertLess(lifecycle_helper.index("const policyResults = await Promise.allSettled"),
                        lifecycle_helper.index("const closeResults = await Promise.allSettled"))
        self.assertIn("onFailure(failures)", lifecycle_helper)
        self.assertIn("if (!primaryFailurePresent)", lifecycle_helper)
        self.assertIn('throw new Error("Candidate user workflow cleanup failed.")', lifecycle_helper)
        self.assertEqual(
            ast.dump(run_acceptance.body[0].value, include_attributes=False),
            ast.dump(ast.parse("_validate_candidate_acceptance_ci_identity(args)", mode="eval").body,
                     include_attributes=False),
        )
        cleanup_guard = runner_source.split(
            'if not browser_process_state["process_group_empty"]:', 1
        )[1].split('if browser_process_state["process_group_empty"]:', 1)[0]
        self.assertLess(
            cleanup_guard.index("elif chromium_sandbox_installed"),
            cleanup_guard.index("_cleanup_candidate_chromium_sandbox"),
        )
        self.assertIn("_cleanup_candidate_chromium_sandbox(run_id=run_id, role=role, runtime_token=runtime_token)",
                      runner_source)
        self.assertIn("if identity is None", runner_source)
        self.assertIn("not same_identity(item, identity)", runner_source)
        self.assertIn('RUNTIME_TOKEN = re.compile(r"^[a-f0-9]{32}$")', runner_source)
        trust_setup = next(
            node
            for node in ast.walk(run_acceptance)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_install_candidate_ca_in_chromium_nss"
        )
        alembic_start = next(
            node
            for node in ast.walk(run_acceptance)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_run"
            and any(
                isinstance(child, ast.Constant) and child.value == "alembic"
                for child in ast.walk(node)
            )
        )
        self.assertLess(trust_setup.lineno, alembic_start.lineno)

        with tempfile.TemporaryDirectory(prefix="candidate-nss-contract-") as temporary:
            home = Path(temporary) / "runner-home"
            home.mkdir(mode=0o700)
            certificate = home / "candidate.crt"
            certificate.write_text("synthetic certificate input", encoding="ascii")
            expected_database = home / ".local" / "share" / "pki" / "nssdb"
            success = subprocess.CompletedProcess(["certutil"], 0)
            with mock.patch.object(
                candidate_acceptance.subprocess,
                "run",
                side_effect=(success, success),
            ) as certutil:
                database = candidate_acceptance._install_candidate_ca_in_chromium_nss(
                    certificate, home=home
                )
            self.assertEqual(database, expected_database)
            self.assertTrue(database.is_dir())
            self.assertEqual(stat.S_IMODE(database.stat().st_mode), 0o700)
            self.assertEqual(
                [call.args[0] for call in certutil.call_args_list],
                [
                    ["certutil", "-N", "-d", f"sql:{database}", "--empty-password"],
                    [
                        "certutil", "-A", "-d", f"sql:{database}", "-n",
                        "OldSparky candidate local", "-t", "P,,", "-i", str(certificate),
                    ],
                ],
            )
            for call in certutil.call_args_list:
                self.assertEqual(call.kwargs["cwd"], home)
                self.assertEqual(
                    call.kwargs["env"],
                    {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C", "LC_ALL": "C"},
                )
                self.assertEqual(call.kwargs["timeout"], 30)
                self.assertTrue(call.kwargs["check"])
                self.assertIs(call.kwargs["stdout"], subprocess.DEVNULL)
                self.assertIs(call.kwargs["stderr"], subprocess.DEVNULL)

            child_env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
            runner_temp = home / "runner-temp"
            runner_temp.mkdir(mode=0o700)
            browser_root = runner_temp / "platform-candidate-playwright-browsers"
            browser_root.mkdir(mode=0o700)
            baseline_browser_root = runner_temp / "platform-baseline-playwright-browsers"
            baseline_browser_root.mkdir(mode=0o700)
            cached_sandbox = (
                browser_root / "chromium-1228/chrome-linux64/chrome_sandbox"
            )
            cached_sandbox.parent.mkdir(parents=True, mode=0o700)
            cached_sandbox.write_bytes(b"synthetic sandbox cache input")
            runtime_token = "a" * 32
            sandbox_path = Path(
                "/usr/local/lib/oldsparky-candidate-chromium-sandbox-123456-1-target-"
                f"{runtime_token}/chrome_sandbox"
            )
            with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(browser_root)}):
                validated_browser_root = candidate_acceptance._candidate_playwright_browsers_path(
                    runner_temp.resolve(strict=True), role="target"
                )
                browser_env = candidate_acceptance._candidate_browser_env(
                    child_env, home / "journeys.json", runner_temp=runner_temp.resolve(strict=True),
                    chromium_sandbox_path=sandbox_path,
                    browser_cache_root=validated_browser_root,
                )
            self.assertEqual(validated_browser_root, str(browser_root.resolve(strict=True)))
            with mock.patch.dict(
                os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(baseline_browser_root)}
            ):
                self.assertEqual(
                    candidate_acceptance._candidate_playwright_browsers_path(
                        runner_temp.resolve(strict=True), role="baseline"
                    ),
                    str(baseline_browser_root.resolve(strict=True)),
                )
            self.assertEqual(browser_env["NODE_USE_SYSTEM_CA"], "1")
            self.assertEqual(browser_env["CHROME_DEVEL_SANDBOX"], str(sandbox_path))
            self.assertEqual(browser_env["PLATFORM_CANDIDATE_REPORT"], str(home / "journeys.json"))
            self.assertEqual(
                browser_env["PLAYWRIGHT_BROWSERS_PATH"], str(browser_root.resolve(strict=True))
            )
            self.assertNotIn("NODE_USE_SYSTEM_CA", child_env)
            outside_root = home / "outside-browser-cache"
            outside_root.mkdir(mode=0o700)
            symlink_root = runner_temp / "symlink-browser-cache"
            symlink_root.symlink_to(browser_root, target_is_directory=True)
            non_directory = runner_temp / "not-a-browser-cache-directory"
            non_directory.write_text("not a directory\n", encoding="ascii")
            nested_root = runner_temp / "nested" / "browser-cache"
            nested_root.mkdir(parents=True, mode=0o700)
            invalid_cache_paths = (
                ("outside", "target", str(outside_root), "browser_cache_outside_temp"),
                (
                    "missing-directory",
                    "target",
                    str(runner_temp / "missing-browser-cache"),
                    "browser_cache_unavailable",
                ),
                ("symlink", "target", str(symlink_root), "browser_cache_invalid"),
                ("non-directory", "target", str(non_directory), "browser_cache_invalid"),
                ("wrong-target-role-name", "target", str(baseline_browser_root), "browser_cache_invalid"),
                ("wrong-baseline-role-name", "baseline", str(browser_root), "browser_cache_invalid"),
                ("nested-child", "target", str(nested_root), "browser_cache_invalid"),
                ("missing-setting", "target", "", "browser_cache_unavailable"),
            )
            for cache_path_kind, role, cache_path, expected_reason in invalid_cache_paths:
                with self.subTest(cache_path_kind=cache_path_kind):
                    with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": cache_path}):
                        with self.assertRaises(candidate_acceptance.CandidateError) as rejected_cache:
                            candidate_acceptance._candidate_playwright_browsers_path(
                                runner_temp.resolve(strict=True), role=role
                            )
                    self.assertEqual(rejected_cache.exception.stage_code, "browser_environment")
                    self.assertEqual(rejected_cache.exception.reason_code, expected_reason)
            with self.assertRaises(candidate_acceptance.CandidateError):
                candidate_acceptance._candidate_browser_env(
                    child_env, home / "journeys.json", runner_temp=runner_temp.resolve(strict=True),
                    chromium_sandbox_path=Path("chrome_sandbox"),
                    browser_cache_root=str(browser_root.resolve(strict=True)),
                )

            immutable_candidate = home / "immutable-candidate"
            immutable_candidate.mkdir(mode=0o700)
            candidate_artifact_helper = (
                immutable_candidate
                / "liveqa-runtime/browsers/chromium-1228/chrome-linux64/chrome_sandbox"
            )
            self.assertFalse(candidate_artifact_helper.exists())
            self.assertTrue(cached_sandbox.is_file())
            with (
                mock.patch.dict(
                    os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(browser_root)}
                ),
                mock.patch.object(
                    candidate_acceptance, "_sudo_candidate_chromium_sandbox"
                ) as stage,
                mock.patch.object(candidate_acceptance, "_validate_candidate_chromium_sandbox") as validate,
            ):
                installed_helper = candidate_acceptance._install_candidate_chromium_sandbox(
                    Path(candidate_acceptance._candidate_playwright_browsers_path(
                        runner_temp.resolve(strict=True), role="target"
                    )),
                    run_id="123456-1", role="target",
                    runtime_token=runtime_token, runner_temp=runner_temp.resolve(strict=True),
                )
            self.assertEqual(installed_helper, sandbox_path)
            self.assertEqual(stage.call_count, 1)
            stager_script, stager_input = stage.call_args.args
            stager_payload = json.loads(stager_input)
            self.assertEqual(
                stager_payload,
                {
                    "action": "install",
                    "browser_cache_root": str(browser_root.resolve(strict=True)),
                    "runner_temp": str(runner_temp.resolve(strict=True)),
                    "run_id": "123456-1",
                    "role": "target",
                    "runner_uid": os.geteuid(),
                    "runtime_token": runtime_token,
                },
            )
            self.assertEqual(stager_script, candidate_acceptance.CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT)
            self.assertEqual(stage.call_args.kwargs, {"action": "install"})
            self.assertIn(candidate_acceptance.LIVE_QA_SANDBOX_SHA256, stager_script)
            self.assertIn(str(candidate_acceptance.LIVE_QA_SANDBOX_SIZE), stager_script)
            self.assertLess(
                stager_script.index("hashlib.sha256(copied)"),
                stager_script.index("os.fchmod(helper_fd, 0o4755)"),
            )
            self.assertIn("O_NOFOLLOW", stager_script)
            self.assertIn("os.listdir(directory_fd)", stager_script)
            self.assertIn("ownership_marker", stager_script)
            self.assertIn("rollback_install", stager_script)
            self.assertNotIn('getattr(os, "O_NOFOLLOW", 0)', stager_script)
            self.assertIn(
                "def source_bytes(browser_cache_root, runner_temp, runner_uid, role):",
                stager_script,
            )
            self.assertIn("before.st_uid != runner_uid", stager_script)
            self.assertIn("before.st_nlink != 1", stager_script)
            self.assertIn("hashlib.sha256(data).hexdigest() != EXPECTED_SHA256", stager_script)
            self.assertIn(
                '"action", "browser_cache_root", "runner_temp", "run_id", "role", "runner_uid", "runtime_token"',
                stager_script,
            )
            self.assertLess(
                stager_script.index("data = source_bytes("),
                stager_script.index("os.mkdir(directory_name"),
            )
            self.assertIn(
                'value["browser_cache_root"], value["runner_temp"], value["runner_uid"], value["role"]',
                stager_script,
            )
            self.assertIn('if not isinstance(value, dict):\n        fail("request_invalid")', stager_script)
            self.assertIn('except (json.JSONDecodeError, UnicodeDecodeError):\n    fail("request_invalid")', stager_script)
            self.assertIn('sys.stdout.write(PROTOCOL_PREFIX + reason + "\\n")', stager_script)
            self.assertIn('PROTOCOL_PREFIX = "OSCS1:"', stager_script)
            self.assertIn(
                'RELATIVE = Path("chromium-1228/chrome-linux64/chrome_sandbox")',
                stager_script,
            )
            self.assertIn("cache_path.parent != temp_path", stager_script)
            self.assertIn("cache_path.parent != temp_path", stager_script)
            self.assertIn('"target": "platform-candidate-playwright-browsers"', stager_script)
            self.assertIn('"baseline": "platform-baseline-playwright-browsers"', stager_script)
            self.assertNotIn("candidate_root", stager_script)
            self.assertNotIn("traceback", stager_script)
            embedded_reason_block = re.search(
                r"DIAGNOSTIC_REASONS = \{(.*?)\n\}", stager_script, re.DOTALL
            )
            self.assertIsNotNone(embedded_reason_block)
            self.assertEqual(
                set(re.findall(r'"([a-z_]+)"', embedded_reason_block.group(1))),
                candidate_acceptance.CANDIDATE_SANDBOX_HELPER_REASONS,
            )
            validate.assert_called_once_with(
                installed_helper, runner_temp=runner_temp.resolve(strict=True),
                run_id="123456-1", role="target", runtime_token=runtime_token,
            )
            with (
                mock.patch.object(
                    candidate_acceptance, "_sudo_candidate_chromium_sandbox"
                ) as cleanup,
                mock.patch.object(candidate_acceptance.os, "lstat", side_effect=FileNotFoundError),
            ):
                candidate_acceptance._cleanup_candidate_chromium_sandbox(
                    run_id="123456-1", role="target", runtime_token=runtime_token
                )
            cleanup_payload = json.loads(cleanup.call_args.args[1])
            self.assertEqual(
                cleanup_payload,
                {
                    "action": "cleanup", "run_id": "123456-1",
                    "role": "target", "runtime_token": runtime_token,
                },
            )
            self.assertEqual(
                cleanup.call_args.args[0], candidate_acceptance.CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT
            )
            self.assertEqual(cleanup.call_args.kwargs, {"action": "cleanup"})

            privileged_reasons = {
                "request_invalid": ("install", "chromium_sandbox_request"),
                "root_parent_unsafe": ("install", "chromium_sandbox_precondition"),
                "source_unavailable": ("install", "chromium_sandbox_source"),
                "source_identity": ("install", "chromium_sandbox_source"),
                "source_hash_mismatch": ("install", "chromium_sandbox_source"),
                "destination_collision": ("install", "chromium_sandbox_precondition"),
                "privileged_permission": ("install", "chromium_sandbox_install"),
                "copy_failed": ("install", "chromium_sandbox_install"),
                "copy_identity": ("install", "chromium_sandbox_staging"),
                "copy_hash_mismatch": ("install", "chromium_sandbox_staging"),
                "helper_mode_failed": ("install", "chromium_sandbox_install"),
                "runtime_directory_failed": ("install", "chromium_sandbox_install"),
                "cleanup_identity": ("cleanup", "chromium_sandbox_cleanup"),
                "cleanup_failed": ("cleanup", "chromium_sandbox_cleanup"),
                "internal_error": ("install", "chromium_sandbox_install"),
            }
            self.assertEqual(
                candidate_acceptance.CANDIDATE_SANDBOX_HELPER_REASONS,
                frozenset(privileged_reasons),
            )
            self.assertEqual(
                candidate_acceptance.CANDIDATE_ERROR_STAGES,
                frozenset({
                    "candidate_acceptance", "runner_identity", "candidate_artifact",
                    "chromium_sandbox_request", "chromium_sandbox_source",
                    "chromium_sandbox_precondition", "chromium_sandbox_install",
                    "chromium_sandbox_staging", "chromium_sandbox_validation",
                    "chromium_sandbox_cleanup", "browser_environment", "browser_trust",
                    "database_migration", "database_binding", "candidate_services", "candidate_gateway",
                    "public_fixture", "browser_journeys", "candidate_report",
                    "candidate_cleanup",
                }),
            )
            self.assertTrue(
                {
                    "privileged_exit", "privileged_protocol", "privileged_unavailable",
                    "privileged_timeout", *privileged_reasons,
                }.issubset(candidate_acceptance.CANDIDATE_ERROR_REASONS)
            )

            def execute_embedded_request(request_text: str) -> tuple[int, str]:
                fake_stdout = io.StringIO()
                fake_os = types.SimpleNamespace(O_DIRECTORY=0x10000, O_NOFOLLOW=0x20000)
                fake_sys = types.SimpleNamespace(
                    stdin=io.StringIO(request_text), stdout=fake_stdout
                )
                real_import = builtins.__import__

                def guarded_import(
                    name: str,
                    globals: dict[str, object] | None = None,
                    locals: dict[str, object] | None = None,
                    fromlist: tuple[str, ...] = (),
                    level: int = 0,
                ) -> object:
                    if name == "os":
                        return fake_os
                    if name == "sys":
                        return fake_sys
                    if name in {"hashlib", "json", "pathlib", "re", "stat"}:
                        return real_import(name, globals, locals, fromlist, level)
                    raise AssertionError(f"unexpected embedded import: {name}")

                def forbidden_open(*_args: object, **_kwargs: object) -> None:
                    raise AssertionError("embedded script attempted a filesystem open")

                safe_builtins = dict(vars(builtins))
                safe_builtins["__import__"] = guarded_import
                safe_builtins["open"] = forbidden_open
                namespace = {"__builtins__": safe_builtins}
                try:
                    exec(stager_script, namespace)
                except SystemExit as exc:
                    return int(exc.code or 0), fake_stdout.getvalue()
                return 0, fake_stdout.getvalue()

            malformed_requests = (
                "",
                "{",
                "[]",
                "{}",
                json.dumps({
                    "action": "install",
                    "browser_cache_root": "/private/candidate/root",
                    "runner_temp": "/private/runner/temp",
                    "run_id": "123456-1",
                    "role": "target",
                    "runner_uid": 0,
                    "runtime_token": runtime_token,
                }),
                json.dumps({
                    "action": "install",
                    "browser_cache_root": "/private/candidate/root",
                    "runner_temp": "/private/runner/temp",
                    "run_id": "123456-1",
                    "role": "target",
                    "runner_uid": True,
                    "runtime_token": runtime_token,
                }),
            )
            for request_text in malformed_requests:
                with self.subTest(embedded_request=request_text[:24]):
                    exit_code, diagnostic = execute_embedded_request(request_text)
                    self.assertEqual(exit_code, 1)
                    self.assertEqual(diagnostic, "OSCS1:request_invalid\n")
                    self.assertNotIn("/private/candidate/root", diagnostic)
                    self.assertNotIn("/private/runner/temp", diagnostic)
                    self.assertNotIn(runtime_token, diagnostic)

            install_input = stage.call_args.args[1]
            cleanup_input = cleanup.call_args.args[1]
            expected_env = {
                "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "LANG": "C",
                "LC_ALL": "C",
            }

            def invoke_privileged(
                action: str,
                *,
                result: subprocess.CompletedProcess[bytes] | None = None,
                failure: BaseException | None = None,
            ) -> candidate_acceptance.CandidateError | None:
                data = install_input if action == "install" else cleanup_input
                with mock.patch.object(candidate_acceptance.subprocess, "run") as runner:
                    runner.return_value = result
                    if failure is not None:
                        runner.side_effect = failure
                    try:
                        candidate_acceptance._sudo_candidate_chromium_sandbox(
                            stager_script, data, action=action
                        )
                    except candidate_acceptance.CandidateError as error:
                        outcome: candidate_acceptance.CandidateError | None = error
                    else:
                        outcome = None
                runner.assert_called_once()
                call = runner.call_args
                self.assertEqual(
                    call.args[0],
                    ["sudo", "-n", "/usr/bin/python3", "-I", "-c", stager_script],
                )
                self.assertEqual(
                    call.kwargs,
                    {
                        "input": data,
                        "env": expected_env,
                        "timeout": 30,
                        "check": False,
                        "stdout": subprocess.PIPE,
                        "stderr": subprocess.DEVNULL,
                    },
                )
                return outcome

            successful_helper = subprocess.CompletedProcess(
                ["sudo"], 0, stdout=b"", stderr=b"private helper stderr"
            )
            self.assertIsNone(invoke_privileged("install", result=successful_helper))
            for reason, (action, stage_code) in privileged_reasons.items():
                with self.subTest(helper_reason=reason):
                    output = f"OSCS1:{reason}\n".encode("ascii")
                    failure_result = subprocess.CompletedProcess(
                        ["sudo"], 1, stdout=output, stderr=b"private helper stderr"
                    )
                    error = invoke_privileged(action, result=failure_result)
                    self.assertIsNotNone(error)
                    self.assertEqual(error.reason_code, reason)
                    self.assertEqual(error.stage_code, stage_code)
                    diagnostic = candidate_acceptance._safe_candidate_error_line(error)
                    self.assertEqual(
                        diagnostic,
                        f"candidate-acceptance: failed stage={stage_code} reason={reason}",
                    )
                    self.assertNotIn(str(immutable_candidate), diagnostic)
                    self.assertNotIn(runtime_token, diagnostic)
                    self.assertNotIn("private helper stderr", diagnostic)
            cleanup_internal = invoke_privileged(
                "cleanup",
                result=subprocess.CompletedProcess(["sudo"], 1, stdout=b"OSCS1:internal_error\n"),
            )
            self.assertEqual(cleanup_internal.stage_code, "chromium_sandbox_cleanup")
            self.assertEqual(cleanup_internal.reason_code, "internal_error")

            primary_install_error = candidate_acceptance.CandidateError(
                "private copy hash detail",
                stage_code="chromium_sandbox_staging",
                reason_code="copy_hash_mismatch",
            )
            cleanup_error = candidate_acceptance.CandidateError(
                "private cleanup path detail",
                stage_code="chromium_sandbox_cleanup",
                reason_code="cleanup_failed",
            )
            with (
                mock.patch.object(
                    candidate_acceptance,
                    "_candidate_chromium_sandbox_directory",
                    return_value=sandbox_path.parent,
                ),
                mock.patch.object(
                    candidate_acceptance,
                    "_sudo_candidate_chromium_sandbox",
                    side_effect=(primary_install_error, cleanup_error),
            ) as install_and_cleanup,
            ):
                with self.assertRaises(candidate_acceptance.CandidateError) as preserved_install_error:
                    candidate_acceptance._install_candidate_chromium_sandbox(
                        browser_root, run_id="123456-1", role="target",
                        runtime_token=runtime_token, runner_temp=runner_temp.resolve(strict=True),
                    )
            self.assertIs(preserved_install_error.exception, primary_install_error)
            self.assertEqual(install_and_cleanup.call_count, 2)
            self.assertEqual(
                [call.kwargs["action"] for call in install_and_cleanup.call_args_list],
                ["install", "cleanup"],
            )
            self.assertEqual(primary_install_error.stage_code, "chromium_sandbox_staging")
            self.assertEqual(primary_install_error.reason_code, "copy_hash_mismatch")
            self.assertTrue(primary_install_error.cleanup_failed)
            preserved_line = candidate_acceptance._safe_candidate_error_line(primary_install_error)
            self.assertEqual(
                preserved_line,
                "candidate-acceptance: failed stage=chromium_sandbox_staging "
                "reason=copy_hash_mismatch cleanup=cleanup_failed",
            )
            self.assertNotIn("private copy hash detail", preserved_line)
            self.assertNotIn("private cleanup path detail", preserved_line)
            self.assertNotIn(str(browser_root), preserved_line)
            self.assertNotIn(runtime_token, preserved_line)

            cleanup_only_error = candidate_acceptance.CandidateError(
                "private cleanup detail",
                stage_code="chromium_sandbox_cleanup",
                reason_code="cleanup_failed",
            )
            with mock.patch.object(
                candidate_acceptance,
                "_sudo_candidate_chromium_sandbox",
                side_effect=cleanup_only_error,
            ) as cleanup_only:
                with self.assertRaises(candidate_acceptance.CandidateError) as cleanup_only_result:
                    candidate_acceptance._cleanup_candidate_chromium_sandbox(
                        run_id="123456-1", role="target", runtime_token=runtime_token
                    )
            cleanup_only.assert_called_once()
            cleanup_only_line = candidate_acceptance._safe_candidate_error_line(
                cleanup_only_result.exception
            )
            self.assertEqual(
                cleanup_only_line,
                "candidate-acceptance: failed stage=chromium_sandbox_cleanup reason=cleanup_failed",
            )
            self.assertNotIn("private cleanup detail", cleanup_only_line)
            self.assertNotIn(runtime_token, cleanup_only_line)

            protocol_failures = (
                ("unknown-code", "install", 1, b"OSCS1:unknown_reason\n", "privileged_protocol"),
                ("extra-line", "install", 1, b"OSCS1:copy_failed\n/private/path\n", "privileged_protocol"),
                ("carriage-return", "install", 1, b"OSCS1:copy_failed\r\n", "privileged_protocol"),
                ("oversized", "install", 1, b"x" * 129, "privileged_protocol"),
                ("stdout-on-success", "install", 0, b"unexpected output", "privileged_protocol"),
                ("empty-failure", "install", 1, b"", "privileged_exit"),
                ("non-ascii", "cleanup", 1, b"\xff", "privileged_protocol"),
            )
            for case, action, returncode, output, expected_reason in protocol_failures:
                with self.subTest(privileged_protocol=case):
                    result = subprocess.CompletedProcess(
                        ["sudo"], returncode, stdout=output, stderr=b"private stderr path"
                    )
                    error = invoke_privileged(action, result=result)
                    self.assertIsNotNone(error)
                    self.assertEqual(error.stage_code, (
                        "chromium_sandbox_cleanup" if action == "cleanup" else "chromium_sandbox_install"
                    ))
                    self.assertEqual(error.reason_code, expected_reason)
                    diagnostic = candidate_acceptance._safe_candidate_error_line(error)
                    self.assertNotIn("/private/path", diagnostic)
                    self.assertNotIn("private stderr path", diagnostic)
                    self.assertNotIn("unexpected output", diagnostic)
                    self.assertRegex(diagnostic, r"^candidate-acceptance: failed stage=[a-z_]+ reason=[a-z_]+$")

            for action, failure, expected_reason in (
                ("install", FileNotFoundError("/private/sudo-path"), "privileged_unavailable"),
                ("cleanup", subprocess.TimeoutExpired(["sudo", "/private/path"], 30), "privileged_timeout"),
            ):
                with self.subTest(privileged_spawn_failure=expected_reason):
                    error = invoke_privileged(action, failure=failure)
                    expected_stage = (
                        "chromium_sandbox_cleanup" if action == "cleanup" else "chromium_sandbox_install"
                    )
                    self.assertEqual(error.stage_code, expected_stage)
                    self.assertEqual(error.reason_code, expected_reason)
                    diagnostic = candidate_acceptance._safe_candidate_error_line(error)
                    self.assertNotIn("/private/sudo-path", diagnostic)
                    self.assertNotIn("/private/path", diagnostic)

            with mock.patch.object(candidate_acceptance.subprocess, "run") as invalid_action_runner:
                with self.assertRaises(candidate_acceptance.CandidateError) as invalid_action:
                    candidate_acceptance._sudo_candidate_chromium_sandbox(
                        stager_script, install_input, action="install; private command"
                    )
            invalid_action_runner.assert_not_called()
            self.assertEqual(invalid_action.exception.stage_code, "chromium_sandbox_request")
            self.assertEqual(invalid_action.exception.reason_code, "request_invalid")

            with mock.patch.object(
                candidate_acceptance, "_sudo_candidate_chromium_sandbox"
            ) as refused_install:
                with self.assertRaises(candidate_acceptance.CandidateError) as invalid_identity:
                    candidate_acceptance._install_candidate_chromium_sandbox(
                        immutable_candidate, run_id="invalid", role="target",
                        runtime_token=runtime_token, runner_temp=runner_temp.resolve(strict=True),
                    )
            refused_install.assert_not_called()
            self.assertEqual(invalid_identity.exception.stage_code, "chromium_sandbox_request")
            self.assertEqual(invalid_identity.exception.reason_code, "request_invalid")

            with mock.patch.object(
                candidate_acceptance, "_sudo_candidate_chromium_sandbox"
            ) as refused_source:
                with self.assertRaises(candidate_acceptance.CandidateError) as unavailable_source:
                    candidate_acceptance._install_candidate_chromium_sandbox(
                        immutable_candidate / "missing", run_id="123456-1", role="target",
                        runtime_token=runtime_token, runner_temp=runner_temp.resolve(strict=True),
                    )
            refused_source.assert_not_called()
            self.assertEqual(unavailable_source.exception.stage_code, "chromium_sandbox_source")
            self.assertEqual(unavailable_source.exception.reason_code, "source_unavailable")
            self.assertNotIn(str(immutable_candidate), candidate_acceptance._safe_candidate_error_line(
                unavailable_source.exception
            ))

            unsafe_runner_temp = home / "unsafe-runner-temp"
            unsafe_runner_temp.mkdir(mode=0o700)
            unsafe_browser_root = unsafe_runner_temp / "browser-cache"
            unsafe_browser_root.mkdir(mode=0o700)
            with (
                mock.patch.object(
                    candidate_acceptance,
                    "_candidate_chromium_sandbox_directory",
                    return_value=unsafe_runner_temp / "runtime",
                ),
                mock.patch.object(
                    candidate_acceptance, "_sudo_candidate_chromium_sandbox"
                ) as refused_precondition,
            ):
                with self.assertRaises(candidate_acceptance.CandidateError) as unsafe_destination:
                    candidate_acceptance._install_candidate_chromium_sandbox(
                        unsafe_browser_root, run_id="123456-1", role="target",
                        runtime_token=runtime_token, runner_temp=unsafe_runner_temp,
                    )
            refused_precondition.assert_not_called()
            self.assertEqual(unsafe_destination.exception.stage_code, "chromium_sandbox_precondition")
            self.assertEqual(unsafe_destination.exception.reason_code, "root_parent_unsafe")

            with mock.patch.object(candidate_acceptance.os, "geteuid", return_value=0):
                with self.assertRaises(candidate_acceptance.CandidateError) as root_browser:
                    candidate_acceptance._validate_candidate_chromium_sandbox(
                        Path("/private/chrome_sandbox"), runner_temp=runner_temp,
                        run_id="123456-1", role="target", runtime_token=runtime_token,
                    )
            self.assertEqual(root_browser.exception.stage_code, "chromium_sandbox_validation")
            self.assertEqual(root_browser.exception.reason_code, "helper_metadata")

            with mock.patch.object(candidate_acceptance.os, "geteuid", return_value=1234):
                with self.assertRaises(candidate_acceptance.CandidateError) as wrong_helper_path:
                    candidate_acceptance._validate_candidate_chromium_sandbox(
                        Path("/private/wrong-helper"), runner_temp=runner_temp,
                        run_id="123456-1", role="target", runtime_token=runtime_token,
                    )
            self.assertEqual(wrong_helper_path.exception.stage_code, "chromium_sandbox_validation")
            self.assertEqual(wrong_helper_path.exception.reason_code, "helper_identity")
            self.assertNotIn(
                "/private/wrong-helper",
                candidate_acceptance._safe_candidate_error_line(wrong_helper_path.exception),
            )

            for run_id, role, token in (
                ("0-1", "target", runtime_token),
                ("123456-0", "target", runtime_token),
                ("123456-1", "other", runtime_token),
                ("123456-1", "target", "not-a-token"),
            ):
                with self.subTest(run_id=run_id, role=role, token=token):
                    with self.assertRaises(candidate_acceptance.CandidateError):
                        candidate_acceptance._candidate_chromium_sandbox_directory(run_id, role, token)
        playwright_config = (
            REPOSITORY_ROOT / "platform/apps/platform_web/tests/candidate-release/playwright.config.ts"
        ).read_text(encoding="utf-8")
        self.assertIn("ignoreHTTPSErrors: false", playwright_config)
        candidate_spec = (
            REPOSITORY_ROOT / "platform/apps/platform_web/tests/candidate-release/candidate-acceptance.spec.ts"
        ).read_text(encoding="utf-8")
        candidate_reporter = (
            REPOSITORY_ROOT / "platform/apps/platform_web/tests/candidate-release/candidate-qa-reporter.cjs"
        ).read_text(encoding="utf-8")
        candidate_reporter_contract = (
            REPOSITORY_ROOT
            / "platform/apps/platform_web/tests/candidate-release/candidate-qa-reporter-contract.cjs"
        ).read_text(encoding="utf-8")
        tournament_routes = (
            REPOSITORY_ROOT / "platform/apps/platform_api/app/api/routes/tournaments.py"
        ).read_text(encoding="utf-8")
        self.assertIn("ignoreHTTPSErrors: false", candidate_spec)
        self.assertIn(
            '@router.patch("/{slug}/matches/{match_id}/schedule"',
            tournament_routes,
        )
        self.assertIn(
            'apiJson(organizer, "PATCH", `/tournaments/${slug}/matches/${match!.id}/schedule`',
            candidate_spec,
        )
        schedule_route = tournament_routes.split(
            '@router.patch("/{slug}/matches/{match_id}/schedule"', 1
        )[1].split("\n\n@router.", 1)[0]
        report_route = tournament_routes.split(
            '@router.post("/{slug}/matches/{match_id}/report"', 1
        )[1].split("\n\n@router.", 1)[0]
        revision_conflict_guard = (
            "ensure_expected_revision(tournament, payload.expected_revision)\n"
            "    except TournamentWorkflowError as exc:\n"
            "        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc"
        )
        for route in (schedule_route, report_route):
            self.assertIn(revision_conflict_guard, route)
        anonymous_journey = candidate_spec.split(
            'test("candidate:anonymous-public-routes"', 1
        )[1].split('test("candidate:public-content-rendering"', 1)[0]
        link_departure = anonymous_journey.split(
            'await withCandidatePublicPageNavigation(page, "tournament_link_click", async () => {', 1
        )[1].split("});", 1)[0]
        self.assertIn(
            'await expect(page).toHaveURL(/\\/tournaments$/u);\n'
            '    await expect(tournamentNavigationLink).toContainClass("nav-link-active");\n'
            '    await expect(card).toBeVisible();',
            link_departure,
        )
        self.assertIn("await expect.poll(async () => card.evaluate((node) => {", link_departure)
        self.assertIn("return pictures.every((item) => item.complete && item.naturalWidth > 0);", link_departure)
        self.assertEqual(anonymous_journey.count("withCandidatePublicPageNavigation("), 9)
        public_image_settler = candidate_spec.split("async function settleCandidatePageImages(", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn("pendingPageImageRequests.get(page)?.size ?? 0", public_image_settler)
        self.assertIn("requestedPageImageUrls.get(page)", public_image_settler)
        self.assertIn("image.decode()", public_image_settler)
        self.assertIn('requested.has(source) || image.loading !== "lazy"', public_image_settler)
        self.assertIn("image.decode().then(() => true, () => false)", public_image_settler)
        self.assertIn("setTimeout(() => resolve(false), 10_000)", public_image_settler)
        self.assertIn("image.currentSrc === selectedSource", public_image_settler)
        self.assertIn("image.naturalWidth > 0", public_image_settler)
        self.assertIn("image.naturalHeight > 0", public_image_settler)
        self.assertIn("await emitCandidatePageImageStateDiagnostic(page, evidence);", public_image_settler)
        self.assertIn("expect(evidence.policyRequestFailureCount).toBe(0)", public_image_settler)
        self.assertLess(
            public_image_settler.index("await emitCandidatePageImageStateDiagnostic(page, evidence);"),
            public_image_settler.index("expect(evidence.policyRequestFailureCount).toBe(0)"),
        )
        safe_image_state_emitter = candidate_spec.split(
            "async function emitCandidatePageImageStateDiagnostic(", 1
        )[1].split("\n}\n", 1)[0]
        self.assertIn("await collectCandidatePageImageStateDiagnostic(page, evidence)", safe_image_state_emitter)
        self.assertIn("catch {", safe_image_state_emitter)
        image_state_emitter = candidate_spec.split(
            "async function collectCandidatePageImageStateDiagnostic(", 1
        )[1].split("\n}\n", 1)[0]
        self.assertIn('console.info("[candidate-page-image-state-diagnostic] ", JSON.stringify(payload));', image_state_emitter)
        self.assertIn("Promise.race([completedEvaluation, deadline])", image_state_emitter)
        self.assertIn("setTimeout(() => resolve({ kind: \"deadline\" }), 1_500)", image_state_emitter)
        self.assertIn("clearTimeout(timeout)", image_state_emitter)
        self.assertIn('journey: "candidate:anonymous-public-routes"', image_state_emitter)
        self.assertIn("source_class: candidatePageImageSourceClass(failure.requestUrl)", image_state_emitter)
        self.assertIn("document_relation: candidatePageImageDocumentRelation(failure)", image_state_emitter)
        self.assertIn("current_selection: state.current_selection", image_state_emitter)
        self.assertIn("decode_state: state.decode_state", image_state_emitter)
        image_state_payload = image_state_emitter.split("const payload: CandidatePageImageStateDiagnostic = {", 1)[1].split(
            "};", 1
        )[0]
        for private_key in ("requestUrl", "frameUrl", "sourceUrl", "destinationUrl"):
            self.assertNotIn(private_key, image_state_payload)
        image_failure_recorder = candidate_spec.split(
            "function recordCandidatePageImageFailure(", 1
        )[1].split("\n}\n", 1)[0]
        self.assertIn('evidence.journey !== "candidate:anonymous-public-routes"', image_failure_recorder)
        self.assertIn("failures.length >= 64", image_failure_recorder)
        image_types = candidate_spec.split("type CandidatePublicNavigationCheckpoint =", 1)[1].split(";", 1)[0]
        image_checkpoints = set(re.findall(r'"([a-z][a-z0-9_]*)"', image_types))
        reporter_image_checkpoints = candidate_reporter.split(
            "const PAGE_IMAGE_STATE_CHECKPOINTS = new Set([", 1
        )[1].split("]);", 1)[0]
        self.assertEqual(image_checkpoints, set(re.findall(r'"([a-z][a-z0-9_]*)"', reporter_image_checkpoints)))
        image_wrapper = candidate_spec.split(
            "async function withCandidatePublicPageNavigation<T>(", 1
        )[1].split("\n}\n", 1)[0]
        public_navigation = candidate_spec.split(
            "async function withCandidatePublicPageNavigation<T>(", 1
        )[1].split("\n}\n", 1)[0]
        self.assertEqual(public_navigation.count("settleCandidatePageImages(page)"), 2)
        self.assertIn('withCandidatePageDeparture(page, "navigation", perform, checkpoint)', public_navigation)
        self.assertIn("activePageImageNavigation.set(page, navigation)", image_wrapper)
        self.assertIn("sourceUrl: safeCandidatePageUrl(page)", image_wrapper)
        self.assertIn("navigation.destinationUrl = safeCandidatePageUrl(page)", image_wrapper)
        for checkpoint in (
            "home_mobile_navigation",
            "home_desktop_navigation",
            "tournament_list_navigation",
            "tournament_detail_navigation",
            "home_reset_navigation",
            "tournament_link_click",
            "tournament_hard_reload",
        ):
            if checkpoint == "home_reset_navigation":
                self.assertIn(
                    'withCandidatePublicPageNavigation(\n    page,\n    "home_reset_navigation",',
                    anonymous_journey,
                )
            else:
                self.assertIn(f'withCandidatePublicPageNavigation(page, "{checkpoint}"', anonymous_journey)
        # Per-checkpoint navigation-drain call sites are owned by the CJS AST
        # contract; do not mirror them with formatting-sensitive Python strings.
        pending_rsc_drain = candidate_spec.split(
            "async function settleCandidatePendingRscFetchesBeforeNavigation(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn("inFlightRequestsByPage.get(page)", pending_rsc_drain)
        self.assertIn("isCandidateSameOriginRscFetch(request)", pending_rsc_drain)
        self.assertRegex(
            pending_rsc_drain,
            r"const startedAt = Date\.now\(\);\s+const deadline = startedAt \+ 10_000;",
        )
        self.assertIn("waitForStableBrowserFrames = false", pending_rsc_drain)
        self.assertIn("Promise.race([", pending_rsc_drain)
        self.assertIn("await waitForCandidateRequestLedgerChange(", pending_rsc_drain)
        self.assertIn('document.readyState === "complete"', pending_rsc_drain)
        self.assertIn("stableReadinessFrames < 2", pending_rsc_drain)
        self.assertIn("rscRequestStartedDuringReadinessFrame", pending_rsc_drain)
        self.assertLess(
            pending_rsc_drain.index("stableReadinessFrames < 2"),
            pending_rsc_drain.index("observation.pendingSnapshotRequests.add(request)"),
        )
        self.assertNotIn("pendingRscRequests().length === 0", pending_rsc_drain.split(
            "stableReadinessFrames < 2", 1
        )[1].split("observation.readinessFramesActive = false", 1)[0])
        self.assertIn("evidence.contextClosed", pending_rsc_drain)
        self.assertIn("evidence.rscRequestLedgerOverflowByPage.has(page)", pending_rsc_drain)
        self.assertIn("evidence.policyRequestFailuresTruncated", pending_rsc_drain)
        self.assertIn("observation.pendingSnapshotRequests.add(request)", pending_rsc_drain)
        self.assertIn("observation.requestFailureCount > 0", pending_rsc_drain)
        self.assertIn("pending.some((request) => evidence.inFlightRequestsByPage.get(page)?.has(request))", pending_rsc_drain)
        self.assertIn("evidence.policyRequestFailureCount > failuresBefore", pending_rsc_drain)
        self.assertNotIn("request.response()", pending_rsc_drain)
        self.assertNotIn("response.finished()", pending_rsc_drain)
        self.assertNotIn("waitForTimeout", pending_rsc_drain)
        self.assertNotIn("page.goto", pending_rsc_drain)
        self.assertIn('withCandidatePublicPageNavigation(bracketPage, "bracket_navigation"', anonymous_journey)
        self.assertIn('withCandidatePublicPageNavigation(\n      createdAdminPage,\n      "admin_navigation",', anonymous_journey)
        public_content = candidate_spec.split(
            'test("candidate:public-content-rendering"', 1
        )[1].split('test("candidate:user-workflow"', 1)[0]
        self.assertIn("await assertPolicy(page.context());", public_content)
        self.assertNotIn("const failedLocal = new Set<string>()", public_content)
        self.assertNotIn("failedLocal.add(", public_content)
        candidate_policy_listener = candidate_spec.split("async function attachPolicy(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("requestStarted(page, request, {", candidate_policy_listener)
        self.assertIn("method: request.method()", candidate_policy_listener)
        self.assertIn("resourceType: request.resourceType()", candidate_policy_listener)
        self.assertIn("rscHeader: requestHeaders.rsc ?? null", candidate_policy_listener)
        self.assertIn('prefetchTier: requestHeaders["next-router-prefetch"] ?? null', candidate_policy_listener)
        self.assertIn("hasSegmentPrefetch: typeof segmentPrefetch === \"string\" && segmentPrefetch.length > 0", candidate_policy_listener)
        self.assertIn("hasStateTree: typeof stateTree === \"string\" && stateTree.length > 0", candidate_policy_listener)
        self.assertIn('context.on("requestfinished"', candidate_policy_listener)
        self.assertIn("isExpectedCancellation(\n      request,", candidate_policy_listener)
        self.assertLess(
            candidate_policy_listener.index("recordCandidateRscDrainRequestFailure(evidence, request)"),
            candidate_policy_listener.index("isExpectedCancellation(\n      request,"),
        )
        self.assertIn("requestFinished(request)", candidate_policy_listener)
        self.assertIn("failureOwnership(request)", candidate_policy_listener)
        self.assertIn('context.on("close", () => {', candidate_policy_listener)
        self.assertIn("evidence.pendingPageImageRequests.clear()", candidate_policy_listener)
        self.assertIn("evidence.requestedPageImageUrls.clear()", candidate_policy_listener)
        self.assertIn("evidence.requestCancellationTracker.clearContext()", candidate_policy_listener)
        cancellation_tracker_type = candidate_spec.split("type CandidateRequestCancellationTracker = {", 1)[1].split(
            "\n};", 1
        )[0]
        self.assertIn("failureOwnership: (requestKey: object) => CandidateRequestOwnership", cancellation_tracker_type)
        self.assertIn("clearContext: () => void", cancellation_tracker_type)
        rsc_drain_failure_recorder = candidate_spec.split(
            "function recordCandidateRscDrainRequestFailure(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn("metadata.requestPage", rsc_drain_failure_recorder)
        self.assertIn("activeDrain?.pendingSnapshotRequests.has(request)", rsc_drain_failure_recorder)
        self.assertIn("activeDrain.requestFailureCount = Math.min(512", rsc_drain_failure_recorder)
        rsc_drain_start_recorder = candidate_spec.split(
            "function recordCandidateRscDrainRequestStart(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn("activeDrain.readinessFramesActive", rsc_drain_start_recorder)
        self.assertIn("activeDrain.rscRequestStartedDuringReadinessFrame = true", rsc_drain_start_recorder)
        self.assertIn("activeDrain.observedRequests.size >= 512", rsc_drain_start_recorder)
        self.assertIn("evidence.rscRequestLedgerOverflowByPage.add(page)", rsc_drain_start_recorder)
        self.assertNotIn("rscRequestFailureCount", candidate_spec)
        self.assertNotIn("rscRequestFailureCounterOverflow", candidate_spec)
        rsc_drain_diagnostic = candidate_spec.split(
            "function emitCandidateRscDrainDiagnostic(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn("abort_kind: abortKind", rsc_drain_diagnostic)
        self.assertIn("policy_failure_count:", rsc_drain_diagnostic)
        self.assertIn("policy_failures_truncated:", rsc_drain_diagnostic)
        self.assertIn("ledger_overflow:", rsc_drain_diagnostic)
        self.assertIn('phase: "readiness_frames"', candidate_spec)
        request_diagnostic_metadata = candidate_spec.split(
            "function candidateRequestDiagnosticMetadata(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn("request.frame() === page.mainFrame()", request_diagnostic_metadata)
        self.assertIn("candidateRequestMethod(request.method())", request_diagnostic_metadata)
        self.assertIn("targetFamily: candidatePolicyRouteFamilyFromUrl(request.url())", request_diagnostic_metadata)
        request_target_relation = candidate_spec.split(
            "function candidateRequestTargetRelation(", 1
        )[1].split("\n}", 1)[0]
        for relation in (
            "source_family_match",
            "target_family_match",
            "source_and_target_family_match",
            "other_family",
            "unknown",
            "not_applicable",
        ):
            self.assertIn(f'"{relation}"', request_target_relation)
        request_method_type = candidate_spec.split("type CandidateRequestMethod =", 1)[1].split(";", 1)[0]
        reporter_methods = candidate_reporter.split(
            "const REQUEST_FAILURE_METHODS = new Set([", 1
        )[1].split("]);", 1)[0]
        self.assertEqual(
            set(re.findall(r'"([A-Za-z]+)"', request_method_type)),
            set(re.findall(r'"([A-Za-z]+)"', reporter_methods)),
        )
        for type_name, reporter_name in (
            ("CandidateDepartureAction", "REQUEST_FAILURE_DEPARTURE_ACTIONS"),
            ("CandidateRequestPageRelation", "REQUEST_FAILURE_PAGE_RELATIONS"),
            ("CandidateRequestFrameRelation", "REQUEST_FAILURE_FRAME_RELATIONS"),
            ("CandidateRequestTargetRelation", "REQUEST_FAILURE_TARGET_RELATIONS"),
        ):
            type_values = candidate_spec.split(f"type {type_name} =", 1)[1].split(";", 1)[0]
            reporter_values = candidate_reporter.split(
                f"const {reporter_name} = new Set([", 1
            )[1].split("]);", 1)[0]
            expected_values = set(re.findall(r'"([a-z][a-z0-9_]*)"', type_values))
            if type_name == "CandidateDepartureAction":
                expected_values.update({"not_applicable", "unavailable"})
            self.assertEqual(
                expected_values,
                set(re.findall(r'"([a-z][a-z0-9_]*)"', reporter_values)),
            )
        departure_result_type = candidate_spec.split("type CandidateDepartureResult =", 1)[1].split(";", 1)[0]
        departure_result_values = set(re.findall(r'"([a-z][a-z0-9_]*)"', departure_result_type))
        departure_result_values.add("not_applicable")
        reporter_results = candidate_reporter.split(
            "const REQUEST_FAILURE_DEPARTURE_RESULTS = new Set([", 1
        )[1].split("]);", 1)[0]
        self.assertEqual(
            departure_result_values,
            set(re.findall(r'"([a-z][a-z0-9_]*)"', reporter_results)),
        )
        request_failure_emitter = candidate_spec.split(
            "function emitCandidateRequestFailureDiagnostic(", 1
        )[1].split("function candidateCspDirectiveCategory(", 1)[0]
        self.assertIn("departure_checkpoint: diagnostic.departure?.checkpoint ?? \"none\"", request_failure_emitter)
        self.assertIn("departure_action: diagnostic.departure?.action ?? \"not_applicable\"", request_failure_emitter)
        self.assertIn("departure_result: diagnostic.departure?.result ?? \"not_applicable\"", request_failure_emitter)
        self.assertIn("target_relation: candidateRequestTargetRelation(diagnostic)", request_failure_emitter)
        self.assertNotIn("request.url()", request_failure_emitter)
        candidate_failure_classifier = candidate_spec.split("function candidateRequestFailureCode(", 1)[1].split(
            "\n}", 1
        )[0]
        self.assertIn("isRecognizedCancellation(engine, errorText)", candidate_failure_classifier)
        self.assertNotIn('error.includes("ERR_ABORTED")', candidate_failure_classifier)
        candidate_failure_family = candidate_spec.split(
            "function candidateRequestFailureFamily(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn('if (request.headers().rsc === "1") return "next_rsc";', candidate_failure_family)
        page_departure_helper = candidate_spec.split("async function withCandidatePageDeparture<T>(", 1)[1].split(
            "\n}", 1
        )[0]
        self.assertIn("beginOwnedAction(page, action)", page_departure_helper)
        self.assertIn("endOwnedAction(scope)", page_departure_helper)
        self.assertIn("primaryFailure === undefined", page_departure_helper)
        self.assertIn('departure.result = "completed"', page_departure_helper)
        self.assertIn('departure.result = "failed"', page_departure_helper)
        self.assertIn("departure.destinationFamily = candidatePolicyRouteFamilyFromPage(page)", page_departure_helper)
        self.assertIn('withCandidatePageDeparture(coverPage, "page_close"', candidate_spec)
        self.assertNotIn("await page.goto(", candidate_spec)
        self.assertNotIn("await adminPage.goto(", candidate_spec)
        self.assertIn(
            'button.hero-card:has(> span:text-is("${name}"))',
            candidate_spec,
        )
        self.assertNotIn('playerPage.getByRole("button", { name, exact: true })', candidate_spec)
        tournament_identity = candidate_spec.split("function tournamentIdentity", 1)[1].split("\n}", 1)[0]
        self.assertIn('kind === "public" ? "" : `\\0${testInfo.project.name}`', tournament_identity)
        self.assertIn("marker}\\0${kind}${kind === \"public\" ? \"\" : `\\0${testInfo.project.name}`}", tournament_identity)
        self.assertIn('.slice(0, 21)', tournament_identity)
        self.assertIn('name: `CQA-${compactIdentity}`', tournament_identity)
        self.assertEqual(len("CQA-") + 21, 25)
        self.assertIn('Candidate acceptance marker ${marker} public', tournament_identity)
        self.assertIn('Candidate acceptance marker ${marker} ${kind} ${testInfo.project.name}', tournament_identity)
        public_tournament_helper = candidate_spec.split(
            "async function ensureCandidatePublicTournament(", 1
        )[1].split("\n}\n", 1)[0]
        self.assertIn('new URLSearchParams({ search: identity.name, limit: "100" })', public_tournament_helper)
        self.assertIn('headers["x-has-more"]).toBe("false")', public_tournament_helper)
        self.assertIn('headers["x-next-cursor"]).toBeUndefined()', public_tournament_helper)
        self.assertIn('catalog.filter((item) => item.name === identity.name)', public_tournament_helper)
        self.assertIn("expect(exactMatches.length).toBeLessThanOrEqual(1)", public_tournament_helper)
        self.assertIn("expect(summary.organizer_user_id).toBe(organizerUserId)", public_tournament_helper)
        self.assertIn("expect(tournament.description).toBe(identity.description)", public_tournament_helper)
        self.assertIn('expect(["registration_closed", "registration_open"]).toContain(tournament.status)', public_tournament_helper)
        self.assertIn('if (tournament.status === "registration_closed")', public_tournament_helper)
        anonymous_journey = candidate_spec.split('test("candidate:anonymous-public-routes"', 1)[1].split(
            '\ntest("candidate:public-content-rendering"', 1
        )[0]
        self.assertIn("ensureCandidatePublicTournament(", anonymous_journey)
        self.assertNotIn('apiJson<{ slug: string }>(organizer, "POST", "/tournaments"', anonymous_journey)
        session_lifetime = candidate_spec.split("function loadSessions()", 1)[1].split(
            "function readPublicFixtures()", 1
        )[0]
        self.assertIn("created < now - 45 * 60_000", session_lifetime)
        self.assertIn("expires < now + 5 * 60_000", session_lifetime)
        self.assertIn("fixtureLifetime <= 0", session_lifetime)
        self.assertIn("fixtureLifetime > 45 * 60_000", session_lifetime)
        self.assertNotIn("created < now - 5 * 60_000", session_lifetime)
        self.assertIn(
            'page.locator(".patch-section").nth(currentPatch.sections.length + probeIndex)',
            candidate_spec,
        )
        self.assertIn(
            'section.locator(".patch-objective-image")',
            candidate_spec,
        )
        self.assertIn("for (const image of probeImages) await expect(image).toHaveCount(1);", candidate_spec)
        self.assertIn("for (const image of probeImages) await expectDecodedCandidateImage(image);", candidate_spec)
        self.assertIn("expect(currentSources).toEqual(imageProbeUrls);", candidate_spec)
        self.assertNotIn("await expect(objectiveIcons).toHaveCount(2)", candidate_spec)
        self.assertIn(
            "for (const [url, bytes] of publicFixtures.images) renderableSourceImages.set(url, bytes);",
            candidate_spec,
        )
        self.assertIn("for (const state of imageProbeStates)", candidate_spec)
        self.assertLess(
            candidate_spec.index("for (const detail of details) await expectRenderedPublicPatch(page, detail);"),
            candidate_spec.index("for (const state of imageProbeStates)"),
        )
        self.assertLess(
            candidate_spec.index("for (const state of imageProbeStates)"),
            candidate_spec.index("const patchDocumentResponse = await withCandidatePageDeparture"),
        )
        self.assertIn('console.info("[candidate-image-diagnostic]", JSON.stringify({', candidate_spec)
        self.assertIn('console.info("[candidate-auth-diagnostic]", JSON.stringify({', candidate_spec)
        self.assertIn('console.info("[candidate-request-failure-diagnostic]", JSON.stringify(payload));', candidate_spec)
        self.assertIn('console.info("[candidate-api-status-diagnostic]", JSON.stringify(payload));', candidate_spec)
        self.assertIn('checkpoint: "policy_requests"', candidate_spec)
        self.assertIn('"external_origin"', candidate_spec)
        self.assertIn('expect(evidence.externalOrigins.size).toBe(0)', candidate_spec)
        self.assertIn('expect(evidence.failedLocalRequests.size).toBe(0)', candidate_spec)
        policy_emitter = candidate_spec.split("function emitCandidatePolicyStateDiagnostic(", 1)[1].split(
            "\n}\n", 1
        )[0]
        for field in (
            'checkpoint: "assert_policy"',
            "external_origin_count:",
            "failed_local_count:",
            "page_error_count:",
            "console_error_count:",
            "csp_violation_count:",
            "console_errors:",
            "page_errors:",
        ):
            self.assertIn(field, policy_emitter)
        self.assertIn('console.info("[candidate-policy-state-diagnostic] ", JSON.stringify(payload));', policy_emitter)
        self.assertIn("page_error_failure: evidence.pageErrorFailureDetail", policy_emitter)
        page_error_failure_scope = candidate_spec.split(
            "if (\n    evidence.pageErrorFailureDetail === null", 1
        )[1].split("\n  }", 1)[0]
        for field in (
            'evidence.journey === "candidate:anonymous-public-routes"',
            "error instanceof Error",
            "candidatePolicyPageErrorFailureName(error)",
            'candidatePolicyErrorProperty(error, "message", 2048)',
            "candidatePolicyPageErrorStack(error)",
        ):
            self.assertIn(field, page_error_failure_scope)
        failure_name = candidate_spec.split("function candidatePolicyPageErrorFailureName(", 1)[1].split(
            "\n}", 1
        )[0]
        self.assertIn('candidatePolicyPageErrorFailureNames.has(normalizedName)', failure_name)
        self.assertIn('? normalizedName : "other"', failure_name)
        for field in (
            'evidence.project === "iphone-13-webkit"',
            'detail.navigation_checkpoint === "home_reset_navigation"',
            'detail.source_family === "next_static"',
        ):
            self.assertNotIn(field, page_error_failure_scope)
        self.assertIn(
            'withCandidatePublicPageNavigation(page, "home_desktop_navigation", () => page.goto("/"))',
            candidate_spec,
        )
        self.assertIn("expect(evidence.pageErrors).toBe(0);", candidate_spec)
        page_error_stack = candidate_spec.split("function candidatePolicyPageErrorStack(", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn("new URL(origin).origin", page_error_stack)
        self.assertIn('rawFrame.indexOf(sameOrigin)', page_error_stack)
        self.assertIn('segment === "." || segment === ".."', page_error_stack)
        self.assertIn('Buffer.byteLength(normalized, "utf8") > 256', page_error_stack)
        self.assertIn("frames.length >= 4", page_error_stack)
        policy_classifier = candidate_spec.split("function candidatePolicyConsoleFailure(", 1)[1].split(
            "\n}\n", 1
        )[0]
        for signature in (
            "Content Security Policy",
            "the server responded with a status of",
            "Failed to fetch RSC payload",
            "Falling back to browser navigation.",
            "Hydration failed because the server rendered HTML",
            "Minified React error #(?:418|419|422|423);",
            "net::ERR_",
        ):
            self.assertIn(signature, policy_classifier)
        self.assertIn('return { category: "other"', policy_classifier)
        policy_listener = candidate_spec.split("async function attachPolicy(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('page.on("pageerror", (error) => { recordCandidatePolicyPageError(evidence, page, error); });', policy_listener)
        self.assertIn("recordCandidatePolicyConsoleError(evidence, message.text())", policy_listener)
        self.assertIn("const boundPolicyPages = new WeakSet<Page>();", policy_listener)
        self.assertIn("const bindPolicyPage = (page: Page): void => {", policy_listener)
        self.assertIn("if (boundPolicyPages.has(page)) return;", policy_listener)
        self.assertIn('context.on("page", bindPolicyPage);', policy_listener)
        self.assertIn("for (const page of context.pages()) bindPolicyPage(page);", policy_listener)
        self.assertLess(
            policy_listener.index('context.on("page", bindPolicyPage);'),
            policy_listener.index("for (const page of context.pages()) bindPolicyPage(page);"),
        )
        assert_policy = candidate_spec.split("async function assertPolicy(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("emitCandidatePolicyStateDiagnostic(evidence)", assert_policy)
        self.assertLess(
            assert_policy.index("emitCandidatePolicyStateDiagnostic(evidence)"),
            assert_policy.index("expect(evidence.pageErrors).toBe(0)"),
        )
        self.assertIn("expect(evidence.consoleErrors).toBe(0)", assert_policy)
        api_json_helper = candidate_spec.split("async function apiJson<T>(", 1)[1].split("\n}", 1)[0]
        self.assertIn("operation?: CandidateApiOperation", api_json_helper)
        self.assertIn("actualStatus !== expectedStatus && operation", api_json_helper)
        self.assertIn("expect(actualStatus).toBe(expectedStatus)", api_json_helper)
        self.assertIn('workflowTrace.stage = method === "GET" ? "request" : "csrf";', api_json_helper)
        self.assertIn('workflowTrace.stage = "request"', api_json_helper)
        self.assertIn('workflowTrace.stage = "status"', api_json_helper)
        self.assertIn('workflowTrace.stage = "json"', api_json_helper)
        successful_json = api_json_helper.index("const payload = await response.json()")
        successful_clear = api_json_helper.index("clearCandidateWorkflowApiTrace(workflowTrace)", successful_json)
        successful_return = api_json_helper.index("return payload;", successful_clear)
        self.assertLess(successful_json, successful_clear)
        self.assertLess(successful_clear, successful_return)
        workflow_emitter = candidate_spec.split("function emitCandidateWorkflowCheckpointDiagnostic(", 1)[1].split(
            "\n}\n", 1
        )[0]
        self.assertIn('console.info("[candidate-workflow-checkpoint-diagnostic] ", JSON.stringify(payload));', workflow_emitter)
        self.assertIn("api_operation: trace.operation", workflow_emitter)
        self.assertIn("api_stage: trace.stage", workflow_emitter)
        user_workflow = candidate_spec.split('test("candidate:user-workflow"', 1)[1].split("\n});", 1)[0]
        invite_navigation = user_workflow.split("const normalizedInviteCode =", 1)[1].split(
            'workflowCheckpoint = "ready_check";', 1
        )[0]
        self.assertLess(
            invite_navigation.index("waitForCandidateInviteFlight"),
            invite_navigation.index("await inviteInput.fill(invite.code)"),
        )
        self.assertIn("pathname: inviteTargetPath", invite_navigation)
        self.assertIn("inviteCode: normalizedInviteCode", invite_navigation)
        self.assertIn("await expect(playerPage).toHaveURL(", invite_navigation)
        self.assertIn(').toBe("completed");', invite_navigation)
        self.assertIn("const outcome = inviteFlightWaiter.cancel();", invite_navigation.split("finally {", 1)[1])
        self.assertLess(
            invite_navigation.index("await inviteFlightWaiter.promise"),
            invite_navigation.index('.getByRole("button", { name: "Зарегистрироваться" }).click()'),
        )
        self.assertIn("response.request() !== trackedRequest", candidate_reporter)
        self.assertIn("response.status() !== 200", candidate_reporter)
        self.assertIn("const finished = await response.finished();", candidate_reporter)
        self.assertIn('finished === null ? "completed" : "finish_non_null"', candidate_reporter)
        self.assertIn('headers.rsc === "1"', candidate_reporter)
        self.assertIn('"next-router-prefetch"', candidate_reporter)
        self.assertIn('"next-router-segment-prefetch"', candidate_reporter)
        self.assertIn("candidateInviteFlightWaiterContract()", candidate_reporter_contract)
        self.assertIn('request({ headers: () => ({}) })', candidate_reporter_contract)
        self.assertIn("new Promise(() => undefined)", candidate_reporter_contract)
        self.assertLess(user_workflow.index("try {"), user_workflow.index("const sessions = loadSessions();"))
        self.assertIn("workflowApiTraceByContext.set(context, workflowApiTrace);", user_workflow)
        self.assertIn("workflowCheckpoint = \"setup_contexts\"", user_workflow)
        self.assertIn("workflowCheckpoint = \"match_schedule\"", user_workflow)
        for departure_call in (
            'withCandidatePageDeparture(coverPage, "navigation", () => coverPage.goto("/tournaments/new"), "cover_upload")',
            'withCandidatePageDeparture(coverPage, "page_close", () => coverPage.close(), "cover_upload")',
            'withCandidatePageDeparture(playerPage, "navigation", () => playerPage.goto("/profile/me"), "profile_edit")',
            'withCandidatePageDeparture(playerPage, "navigation", () => playerPage.goto("/tournaments"), "registration_ui")',
            '}, "registration_ui");',
            'withCandidatePageDeparture(playerPage, "navigation", () => playerPage.reload(), "ready_check")',
            'withCandidatePageDeparture(playerBracket, "navigation", () => playerBracket.goto(`/tournaments/${slug}/bracket`), "bracket_player_navigation")',
            'withCandidatePageDeparture(organizerPage, "navigation", () => organizerPage.goto(`/tournaments/${slug}/bracket`), "bracket_organizer_navigation")',
            'withCandidatePageDeparture(playerBracket, "navigation", () => playerBracket.reload(), "bracket_player_reload")',
            'withCandidatePageDeparture(organizerPage, "navigation", () => organizerPage.reload(), "bracket_organizer_reload")',
        ):
            self.assertIn(departure_call, user_workflow)
        self.assertIn("emitCandidateWorkflowCheckpointDiagnostic(testInfo, workflowCheckpoint, workflowApiTrace, error);", user_workflow)
        csrf_helper = candidate_spec.split("async function csrf(", 1)[1].split(
            "async function apiJson", 1
        )[0]
        logout_helper = candidate_spec.split("async function logout(", 1)[1].split(
            'test("candidate:artifact-identity"', 1
        )[0]
        self.assertIn("forceFresh = false", csrf_helper)
        self.assertIn("if (cached && !forceFresh) return cached;", csrf_helper)
        self.assertIn("await csrf(context, trace, true)", logout_helper)
        self.assertLess(
            logout_helper.index("await csrf(context, trace, true)"),
            logout_helper.index('context.request.post(`${origin}/api/v1/auth/logout`'),
        )
        policy_context = candidate_spec.split("async function attachPolicy(", 1)[1].split(
            "return evidence;", 1
        )[0]
        self.assertIn('context.on("weberror", (webError) => {', policy_context)
        self.assertIn("evidence.pageErrorLocations.set(error, candidatePolicyPageErrorLocation(webError.location()))", policy_context)
        self.assertEqual(policy_context.count('page.on("pageerror"'), 1)
        self.assertIn("recordCandidatePolicyPageError(evidence, page, error)", policy_context)
        request_correlation = candidate_spec.split(
            "type CandidatePageErrorRequestCorrelation = {", 1
        )[1].split("\n};", 1)[0]
        self.assertIn("ordinal: number;", request_correlation)
        request_correlation_producer = candidate_spec.split(
            "function candidatePageErrorRequestsAtError(", 1
        )[1].split("function recordCandidatePolicyPageError(", 1)[0]
        self.assertIn("return right.startedAtMs - left.startedAtMs || left.ordinal - right.ordinal;", request_correlation_producer)
        self.assertIn("requests.slice(0, 4).map((request, index)", request_correlation_producer)
        self.assertIn("ordinal: index + 1,", request_correlation_producer)
        request_failure_serializer = candidate_spec.split(
            "function candidatePolicyPageErrorFailureDiagnostic(", 1
        )[1].split("function candidateWorkflowErrorClass(", 1)[0]
        self.assertIn("ordinal: correlation.ordinal,", request_failure_serializer)
        policy_state_emitter = candidate_spec.split(
            "function emitCandidatePolicyStateDiagnostic(", 1
        )[1].split("function candidateWorkflowErrorClass(", 1)[0]
        self.assertIn("page_error_details: pageErrorDetails", policy_state_emitter)
        self.assertIn("candidatePolicyPageErrorDetailKey(left).localeCompare", policy_state_emitter)
        self.assertIn("evidence.pageErrorDetailGroups.size < 4", candidate_spec)
        self.assertIn("expect(evidence.pageErrors).toBe(0);", candidate_spec)
        page_error_names = candidate_spec.split("function candidatePolicyPageErrorName(", 1)[1].split(
            "function candidatePolicyReactErrorCode(", 1
        )[0]
        page_error_name_type = candidate_spec.split("type CandidatePolicyPageErrorName =", 1)[1].split(";", 1)[0]
        page_error_name_values = set(re.findall(r'"([a-z][a-z0-9_]*)"', page_error_name_type))
        reporter_page_error_names = candidate_reporter.split(
            "const POLICY_STATE_PAGE_ERROR_NAMES = new Set([", 1
        )[1].split("]);", 1)[0]
        self.assertEqual(
            page_error_name_values,
            set(re.findall(r'"([a-z][a-z0-9_]*)"', reporter_page_error_names)),
        )
        react_code = candidate_spec.split("function candidatePolicyReactErrorCode(", 1)[1].split(
            "function candidatePolicyPageErrorRouteFamily(", 1
        )[0]
        web_error_location = candidate_spec.split("function candidatePolicyPageErrorLocation(", 1)[1].split(
            "function candidatePolicyPageErrorDetailKey(", 1
        )[0]
        self.assertIn('case "Unhandled Promise Rejection":', page_error_names)
        self.assertIn('case "WebKitNetworkError": return "webkit_network_error";', page_error_names)
        self.assertIn('if (constructor?.name === "DOMException") return "dom_exception";', page_error_names)
        for name in (
            "AbortError",
            "InvalidStateError",
            "NotFoundError",
            "SecurityError",
            "NetworkError",
            "DataCloneError",
            "NotReadableError",
        ):
            self.assertIn(f'case "{name}"', page_error_names)
        self.assertIn('return "other"', page_error_names)
        self.assertIn("Error|TypeError|ReferenceError|RangeError|SyntaxError|URIError|EvalError|AggregateError", react_code)
        self.assertIn("^Minified React error #([1-9]\\d{0,3});", react_code)
        self.assertIn(
            "Number.isSafeInteger(value) && value >= 0 && value < 10_000_000 ? value + 1",
            web_error_location,
        )
        asset_identity = candidate_spec.split(
            "function candidatePolicyPageErrorSourceAssetSha256(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn("parsedUrl.origin !== new URL(origin).origin", asset_identity)
        self.assertIn("parsedUrl.pathname", asset_identity)
        self.assertIn("createHash(\"sha256\").update(parsedUrl.pathname, \"utf8\").digest(\"hex\")", asset_identity)
        self.assertIn("\\/_next\\/static\\/", asset_identity)
        self.assertIn("\\.m?js$", asset_identity)
        self.assertIn("source_asset_sha256: candidatePolicyPageErrorSourceAssetSha256(location.url)", web_error_location)
        self.assertIn("detail.source_asset_sha256", candidate_spec.split(
            "function candidatePolicyPageErrorDetailKey(", 1
        )[1].split("\n}", 1)[0])
        page_detail_type = candidate_spec.split("type CandidatePolicyPageErrorDetail = {", 1)[1].split(
            "\n};", 1
        )[0]
        self.assertIn("source_asset_sha256: string | \"unavailable\"", page_detail_type)
        page_detail_keys = candidate_reporter.split(
            "const POLICY_STATE_PAGE_DETAIL_KEYS = new Set([", 1
        )[1].split("]);", 1)[0]
        self.assertIn('"source_asset_sha256"', page_detail_keys)
        self.assertIn("expect(evidence.pageErrors).toBe(0);", candidate_spec)
        checkpoint_type = candidate_spec.split("type CandidateWorkflowCheckpoint =", 1)[1].split(";", 1)[0]
        spec_checkpoints = set(re.findall(r'"([a-z][a-z0-9_]*)"', checkpoint_type))
        reporter_checkpoint_block = candidate_reporter.split(
            "const WORKFLOW_CHECKPOINTS = new Set([", 1
        )[1].split("]);", 1)[0]
        reporter_checkpoints = set(re.findall(r'"([a-z][a-z0-9_]*)"', reporter_checkpoint_block))
        checkpoint_assignments = set(re.findall(r'workflowCheckpoint = "([a-z][a-z0-9_]*)"', user_workflow))
        self.assertEqual(spec_checkpoints, reporter_checkpoints)
        self.assertTrue(checkpoint_assignments.issubset(reporter_checkpoints))
        self.assertNotIn("bracket_view", spec_checkpoints)
        self.assertNotIn("bracket_player_clock_install", spec_checkpoints)
        self.assertIn('workflowCheckpoint = "player_clock_install"', user_workflow)
        self.assertEqual(user_workflow.count("await player.clock.install()"), 1)
        self.assertLess(user_workflow.index("await player.clock.install()"), user_workflow.index("coverPage.goto("))
        self.assertLess(user_workflow.index("await player.clock.install()"), user_workflow.index("playerPage.goto("))
        for checkpoint in (
            "bracket_player_page_create",
            "bracket_player_navigation",
            "bracket_player_shell",
            "bracket_organizer_page_create",
            "bracket_organizer_navigation",
            "bracket_organizer_shell",
            "bracket_summary",
            "bracket_match_lookup",
            "match_schedule_clock",
            "match_schedule_no_refetch_check",
            "bracket_player_reload",
            "bracket_organizer_reload",
            "bracket_schedule_display",
            "bracket_match_card_lookup",
            "bracket_score_focus",
            "bracket_home_score_fill",
            "bracket_away_score_fill",
            "bracket_score_ready",
            "match_report_click",
            "match_report",
            "match_report_response",
            "match_report_ui",
        ):
            self.assertIn(f'workflowCheckpoint = "{checkpoint}"', user_workflow)
        schedule_display = user_workflow.split(
            'workflowCheckpoint = "bracket_schedule_display";', 1
        )[1].split('workflowCheckpoint = "bracket_match_card_lookup";', 1)[0]
        self.assertIn("evaluateAll((items, targetTime) =>", schedule_display)
        self.assertIn("}), expectedTime))", schedule_display)
        self.assertIn('const scheduled = new Date(Date.now() + 60 * 60 * 1000).toISOString();', user_workflow)
        self.assertIn("expected_revision: bracket.revision", user_workflow)
        background_request_tracker = user_workflow.split(
            "const recordBackgroundBracketRequest = (request: Request) => {", 1
        )[1].split("\n    };", 1)[0]
        self.assertIn("backgroundBracketRequests += 1", background_request_tracker)
        schedule_refresh = user_workflow.split(
            'workflowCheckpoint = "match_schedule";', 1
        )[1].split('workflowCheckpoint = "match_report_ui";', 1)[0]
        schedule_refresh_steps = (
            'await apiJson(organizer, "PATCH", `/tournaments/${slug}/matches/${match!.id}/schedule`',
            "expect(backgroundBracketRequests).toBe(0);",
            'await withCandidatePageDeparture(playerBracket, "navigation", () => playerBracket.reload(), "bracket_player_reload");',
            'workflowCheckpoint = "bracket_schedule_display";',
            'await expect.poll(async () => playerBracket.locator("time[datetime]")',
            'workflowCheckpoint = "bracket_organizer_reload";',
            'await withCandidatePageDeparture(organizerPage, "navigation", () => organizerPage.reload(), "bracket_organizer_reload");',
            'await expect(organizerMatchCards).toHaveCount(1);',
            "const organizerMatchCard = organizerMatchCards.first();",
            'await expect(organizerMatchCard.getByRole("button", { name: "ОК" })).toBeVisible();',
            "await expect.poll(async () => [await organizerDateInput.inputValue(), await organizerTimeInput.inputValue()])",
            ".toEqual([expectedOrganizerDate, expectedOrganizerTime]);",
            'workflowCheckpoint = "bracket_match_card_lookup";',
            'const homeScore = matchCard.getByLabel("Счет хозяев");',
            'const awayScore = matchCard.getByLabel("Счет гостей");',
            'const scoreSubmit = matchCard.locator(".match-controls").getByRole("button", { name: "ОК" });',
            'workflowCheckpoint = "bracket_score_focus";',
            "await expect(homeScore).toBeFocused();",
            'workflowCheckpoint = "bracket_home_score_fill";',
            'await homeScore.fill("1", { timeout: 15_000 });',
            'workflowCheckpoint = "bracket_away_score_fill";',
            'await awayScore.fill("0", { timeout: 15_000 });',
            'workflowCheckpoint = "bracket_score_ready";',
            'await expect(homeScore).toHaveValue("1");',
            'await expect(awayScore).toHaveValue("0");',
            "await expect(scoreSubmit).toBeVisible();",
            "await expect(scoreSubmit).toBeEnabled();",
            "`${origin}/api/v1/tournaments/${slug}/matches/${match!.id}/report?return_bracket=summary`",
            'if (request.method() === "POST" && request.url() === reportUrl) report.request ??= request;',
            'workflowCheckpoint = "match_report_click";',
            'organizerPage.on("request", captureReport);',
            "await scoreSubmit.click({ timeout: 15_000 });",
            'workflowCheckpoint = "match_report";',
            "await expect.poll(() => Boolean(report.request)).toBe(true);",
            '} finally {\n      organizerPage.off("request", captureReport);',
            'workflowCheckpoint = "match_report_response";',
            "const scoreRequest = report.request!;",
            "scoreRequest.existingResponse() !== null || scoreRequest.failure() !== null",
            "const scoreResponse = scoreRequest.existingResponse();",
            "if (!scoreResponse) throw",
            "expect(scoreResponse.status()).toBe(200);",
        )
        schedule_refresh_positions = [schedule_refresh.index(step) for step in schedule_refresh_steps]
        self.assertEqual(schedule_refresh_positions, sorted(schedule_refresh_positions))
        self.assertIn('playerBracket.off("request", recordBackgroundBracketRequest);', schedule_refresh)
        self.assertIn('const organizerMatchCards = organizerPage.getByTestId("bracket-match");', schedule_refresh)
        self.assertNotIn('organizerPage.getByTestId("bracket-match").filter(', schedule_refresh)
        self.assertIn("timeZone: \"Europe/Moscow\"", schedule_refresh)
        self.assertIn('organizerMatchCard.locator(\'input[type="date"]\')', schedule_refresh)
        self.assertIn('organizerMatchCard.locator(\'input[type="time"]\')', schedule_refresh)
        self.assertIn("new Date(scheduled)", schedule_refresh)
        self.assertIn("hour12: false", schedule_refresh)
        self.assertIn(
            'const expectedOrganizerDate = `${moscowPart("year")}-${moscowPart("month")}-${moscowPart("day")}`;',
            schedule_refresh,
        )
        self.assertIn(
            'const expectedOrganizerTime = `${moscowPart("hour")}:${moscowPart("minute")}`;',
            schedule_refresh,
        )
        self.assertIn("await expect(organizerDateInput).toBeVisible();", schedule_refresh)
        self.assertIn("await expect(organizerTimeInput).toBeVisible();", schedule_refresh)
        self.assertIn('const matchCard = organizerMatchCard;', schedule_refresh)
        self.assertEqual(schedule_refresh.count("scoreSubmit.click("), 1)
        self.assertNotIn('endsWith("/report")', schedule_refresh)
        self.assertNotIn('organizerMatchCard.locator("time[datetime]")', schedule_refresh)
        self.assertIn('workflowApiTrace.operation = "match_report";', user_workflow)
        self.assertIn('workflowApiTrace.stage = "status";', user_workflow)
        self.assertIn("clearCandidateWorkflowApiTrace(workflowApiTrace);", user_workflow)
        for operation in (
            "tournament_create",
            "registration_open",
            "invite_create",
            "organizer_join",
            "invite_claim",
            "helper_join",
            "registration_close",
            "ready_check_start",
            "ready_check_vote",
            "ready_check_close",
            "captain_round_start",
            "auto_assignment_enqueue",
            "auto_assignment_poll",
            "auto_assignment_publish",
            "auto_assignment_lock",
            "bracket_summary",
            "match_schedule",
            "match_report",
            "final_tournament_read",
            "final_bracket_read",
        ):
            self.assertIn(f'"{operation}"', user_workflow)
        self.assertIn('console.info("[candidate-profile-selection-diagnostic]", JSON.stringify(diagnostic));', candidate_spec)
        self.assertIn('await emitCandidateProfileSelectionDiagnostic(player, playerPage, testInfo, seededHeroes);', candidate_spec)
        self.assertIn(
            '`/tournaments/${slug}/deadlock/captain-round/start`, { teams_count: 2 }, 201, "captain_round_start")',
            candidate_spec,
        )
        self.assertIn(
            'apiJson(organizer, "PATCH", `/tournaments/${slug}/matches/${match!.id}/schedule`',
            candidate_spec,
        )
        session_diagnostic = candidate_spec.split("async function contextWithSession", 1)[1].split(
            "async function csrf", 1
        )[0]
        self.assertLess(
            session_diagnostic.index("await context.addCookies"),
            session_diagnostic.index("sessionCookiePresentBeforeGet"),
        )
        self.assertLess(
            session_diagnostic.index("sessionCookiePresentBeforeGet"),
            session_diagnostic.index("context.request.get"),
        )
        self.assertIn("request.newContext", session_diagnostic)
        self.assertIn("ignoreHTTPSErrors: false", session_diagnostic)
        self.assertIn("maxRedirects: 0", session_diagnostic)
        self.assertIn("timeout: 5_000", session_diagnostic)
        diagnostic_projection = session_diagnostic.split("console.info(\"[candidate-auth-diagnostic]", 1)[1].split(
            "expect(sessionStatus)", 1
        )[0]
        for forbidden in ("token", "headers", "body", "response.text", "response.json"):
            self.assertNotIn(forbidden, diagnostic_projection)
        self.assertIn("expect(sessionStatus).toBe(200)", session_diagnostic)
        self.assertIn("style-src-attr", candidate_spec)
        self.assertIn("candidateInlineProbe", candidate_spec)
        self.assertIn("expectedCspDirectives", candidate_spec)
        self.assertIn(
            f'const usesLegacyBaselineCsp = sourceSha === "{predecessor}"\n'
            '  && process.env.PLATFORM_CANDIDATE_ROLE === "baseline"\n'
            '  && process.env.PLATFORM_ADSENSE_ENABLED === "false";',
            candidate_spec,
        )
        self.assertIn("const expectedScriptSources = (nonce: string) => usesLegacyBaselineCsp", candidate_spec)
        self.assertIn("actualSources !== expectedScriptSources(actualNonceSource)", candidate_spec)
        self.assertIn("const patchDocumentResponse = await withCandidatePageDeparture", candidate_spec)
        self.assertIn('patchDocumentHeaders?.["content-security-policy"]', candidate_spec)
        self.assertIn('expect(documentCspPolicy).toBe("expected")', candidate_spec)
        self.assertIn('} else if (directive === "style-src") {', candidate_spec)
        self.assertIn("const expectedDocumentStyleSources = `'self' ${actualNonceSource}`;", candidate_spec)
        self.assertIn("actualSources !== expectedDocumentStyleSources", candidate_spec)
        self.assertIn('"document_header"', candidate_spec)
        self.assertIn('"negative_probes"', candidate_spec)
        self.assertIn('console.info("[candidate-csp-probe-diagnostic]", JSON.stringify(payload));', candidate_spec)
        csp_probe_builder = candidate_spec.split("function buildCandidateCspProbeDocument(", 1)[1].split(
            "\n}", 1
        )[0]
        self.assertLess(
            csp_probe_builder.index("window.__candidateNonceControlExecuted=true"),
            csp_probe_builder.index("<script>window.__candidateInlineProbe=true;</script>"),
        )
        self.assertNotIn('addEventListener("securitypolicyviolation"', csp_probe_builder)
        self.assertEqual(candidate_spec.count('window.addEventListener("securitypolicyviolation"'), 1)
        self.assertIn('nonce_control_executed:', candidate_spec)
        self.assertIn('expect(await cspProbePage.evaluate(() => (window as unknown as { __candidateNonceControlExecuted?: boolean }).__candidateNonceControlExecuted)).toBe(true);', candidate_spec)
        self.assertIn('expect(await cspProbePage.evaluate(() => (window as unknown as { __candidateInlineProbe?: boolean }).__candidateInlineProbe)).toBe(false);', candidate_spec)
        self.assertIn('headers: { "Content-Security-Policy": documentCspHeader }', candidate_spec)
        self.assertIn('expect(probeResponse?.headers()["content-security-policy"]).toBe(documentCspHeader);', candidate_spec)
        csp_probe_route = public_content.split("const cspProbeDocumentUrl =", 1)[1].split(
            "const directivesBefore =", 1
        )[0]
        self.assertIn("await cspProbePage.route(cspProbeDocumentUrl", csp_probe_route)
        self.assertIn("}, { times: 1 });", csp_probe_route)
        self.assertIn("cspProbePage.evaluate((startCount) => (", candidate_spec)
        self.assertIn(".slice(startCount)\n    ), directivesBefore);", candidate_spec)
        self.assertNotIn("consoleErrors.length).toBeGreaterThanOrEqual(3)", candidate_spec)
        self.assertIn("expect(pageErrors).toEqual([]);", public_content)
        self.assertLess(
            public_content.index("await assertPolicy(page.context());"),
            public_content.index("expect(pageErrors).toEqual([]);"),
        )
        self.assertIn('expect(cspProbes.map((event) => event.effectiveDirective)).toContain("img-src");', candidate_spec)
        self.assertIn('expect(cspProbes.map((event) => event.effectiveDirective)).toContain("connect-src");', candidate_spec)
        self.assertIn('expect(cspProbes.some((event) => event.effectiveDirective === "script-src" || event.effectiveDirective === "script-src-elem")).toBe(true);', candidate_spec)
        self.assertIn('await assertPolicy(page.context());', public_content)
        self.assertIn("expect(consoleErrors).toEqual([]);", public_content)
        self.assertIn("expect(pageErrors).toEqual([]);", public_content)
        self.assertLess(
            public_content.index("await assertPolicy(page.context());"),
            public_content.index("const cspProbeNonce"),
        )
        self.assertLess(
            public_content.index("expect(consoleErrors).toEqual([]);"),
            public_content.index("const cspProbeNonce"),
        )
        for field in (
            "document_csp_present",
            "document_csp_policy",
            "before_count",
            "after_count",
            "delta_count",
            "events_truncated",
            "inline_executed",
            "nonce_control_executed",
            "image_route_hit_count",
            "image_route_abort_count",
            "fetch_route_hit_count",
            "fetch_route_abort_count",
        ):
            self.assertIn(f"{field}:", candidate_spec)
        admin_response_listener = candidate_spec.split("async function attachPolicy(", 1)[1].split("\n}\n", 1)[0]
        self.assertEqual(admin_response_listener.count('context.on("response"'), 1)
        self.assertNotIn('page.on("response"', admin_response_listener)
        self.assertIn("browserNon2xxResponses.length >= 64", admin_response_listener)
        self.assertIn("browserNon2xxResponsesTruncated = true", admin_response_listener)
        browser_route_classifier = candidate_spec.split("function candidateBrowserResponseRoute(", 1)[1].split(
            "\n}", 1
        )[0]
        hero_api_route = (
            r'if (/^\/api\/v1\/content\/game-assets\/heroes\/[^/]+\.png$/u.test(pathname)) '
            'return "hero_image_api";'
        )
        rank_api_route = (
            r'if (/^\/api\/v1\/content\/game-assets\/ranks\/[^/]+\.webp$/u.test(pathname)) '
            'return "rank_image_api";'
        )
        generic_api_route = 'if (pathname.startsWith("/api/v1/")) return "api";'
        self.assertIn(hero_api_route, browser_route_classifier)
        self.assertIn(rank_api_route, browser_route_classifier)
        self.assertLess(
            browser_route_classifier.index(hero_api_route), browser_route_classifier.index(generic_api_route)
        )
        self.assertLess(
            browser_route_classifier.index(rank_api_route), browser_route_classifier.index(generic_api_route)
        )
        self.assertNotIn('pathname.startsWith("/api/v1/content/game-assets/")', browser_route_classifier)
        self.assertIn('if (url.origin !== origin) return "external";', browser_route_classifier)
        self.assertIn('if (typeof status === "number" && status >= 200 && status < 300) return;', admin_response_listener)
        self.assertIn(
            "same_origin_bundle_target: candidateAdminDenial.isApprovedSameOriginBundledGameAssetRedirect({",
            admin_response_listener,
        )
        browser_response_route_type = candidate_spec.split("type CandidateBrowserResponseRoute =", 1)[1].split(
            ";", 1
        )[0]
        for route_key in ('"hero_image_api"', '"rank_image_api"', '"api"', '"external"'):
            self.assertIn(route_key, browser_response_route_type)
        admin_redirect_approval = candidate_reporter.split(
            "function isApprovedSameOriginBundledGameAssetRedirect(", 1
        )[1].split("\n}", 1)[0]
        self.assertIn('import { DEADLOCK_RANK_ASSET_VERSION } from "../../lib/deadlock";', candidate_spec)
        self.assertIn("rankAssetVersion: DEADLOCK_RANK_ASSET_VERSION,", candidate_spec)
        for redirect_guard in (
            'routeKey === "hero_image_api" || routeKey === "rank_image_api"',
            "typeof rankAssetVersion !== \"string\"",
            "const expectedSourceSearch = routeKey === \"rank_image_api\" ? `?v=${rankAssetVersion}` : \"\";",
            "source.search !== expectedSourceSearch",
            'method !== "GET"',
            'resourceType !== "image"',
            "isNavigation !== false",
            "status !== 307",
            "redirectedFrom !== false",
            "source.origin !== base.origin",
            "target.origin !== base.origin",
            r'^\/assets\/heroes\/(?:[A-Za-z0-9_-]+\.png|placeholder\.svg)$',
            r'^\/assets\/ranks\/[A-Za-z0-9_-]+\.webp$',
        ):
            self.assertIn(redirect_guard, admin_redirect_approval)
        self.assertIn('bundledImageRedirect({ routeKey: "api" })', candidate_reporter_contract)
        self.assertIn(
            'bundledImageRedirect({ location: "https://assets.example.invalid/Lady_Geist.png" })',
            candidate_reporter_contract,
        )
        self.assertIn(
            'sourceUrl: "https://other.invalid/api/v1/content/game-assets/heroes/Lady%20Geist.png"',
            candidate_reporter_contract,
        )
        self.assertIn(
            'sourceUrl: "https://old-sparky.com/api/v1/content/game-assets/ranks/Initiate.webp?v=20260731-1"',
            candidate_reporter_contract,
        )
        self.assertIn('rankAssetVersion: "20260731-1"', candidate_reporter_contract)
        admin_probe_helper = candidate_spec.split(
            "function allowOwnedAdminNotFoundConsoleError(", 1
        )[1].split("\n}", 1)[0]
        for invariant in (
            "apiStatus === 404",
            "shape.status === 404",
            'shape.routeKey === "admin_page"',
            'shape.resourceType === "document"',
            "shape.isMainFrameGet",
            "shape.noRedirect",
            "const hasOnlyOwnedNon2xxResponses",
            "!evidence.browserNon2xxResponsesTruncated",
            "adminEntries.length === 1",
            "ledger.every((record) => record === exactAdminEntry || (",
            "record.status === 307",
            'record.route_key === "hero_image_api" || record.route_key === "rank_image_api"',
            'record.resource_type === "image"',
            "!record.is_navigation",
            "record.same_origin_bundle_target",
            'record.method === "GET"',
            "noConsoleError || oneExpectedConsoleError",
            "evidence.pageErrors === 0",
            "evidence.failedLocalRequests.size === 0",
            "evidence.externalOrigins.size === 0",
            "cspViolationCount === 0",
        ):
            self.assertIn(invariant, admin_probe_helper)
        self.assertNotIn('record.route_key === "api"', admin_probe_helper)
        self.assertIn('checkpoint: "admin_denial_probe"', candidate_spec)
        self.assertIn('console.info("[candidate-admin-denial-diagnostic] ", JSON.stringify({', candidate_spec)
        admin_api_guard = anonymous_journey.split(
            'try {\n    const admin = await anonymous.request.get(`${origin}/admin`', 1
        )[1].split("} catch (error)", 1)[0]
        self.assertIn("expect(admin.status()).toBe(404)", admin_api_guard)
        self.assertLess(
            admin_api_guard.index("adminApiStatus = safeHttpStatus(admin.status())"),
            admin_api_guard.index("expect(admin.status()).toBe(404)"),
        )
        self.assertLess(
            anonymous_journey.index("expect(admin.status()).toBe(404)"),
            anonymous_journey.index("const createdAdminPage = await anonymous.newPage()"),
        )
        admin_api_failure = anonymous_journey.split(
            'expect(admin.status()).toBe(404);\n  } catch (error) {', 1
        )[1].split("\n  }\n  try {", 1)[0]
        self.assertIn("await emitAdminDiagnostic();\n    throw error;", admin_api_failure)
        self.assertNotIn("const createdAdminPage = await anonymous.newPage()", admin_api_failure)
        self.assertIn('getByRole("heading", { name: "404", exact: true })', anonymous_journey)
        self.assertIn('getByTestId("admin-console")).toHaveCount(0)', anonymous_journey)
        self.assertIn('expect(admin.status()).toBe(404)', anonymous_journey)
        candidate_url = urlsplit(
            candidate_acceptance._candidate_test_database_url("fixture-password")
        )
        self.assertEqual(candidate_url.path, "/platformdb_test")
        self.assertEqual(candidate_url.username, "platform_candidate")
        self.assertEqual(candidate_url.hostname, "127.0.0.1")
        self.assertEqual(candidate_url.port, 5432)
        fixture_path = REPOSITORY_ROOT / "platform/tools/platform_candidate_qa_fixtures.py"
        fixture_source = fixture_path.read_text(encoding="utf-8")
        fixture_tree = ast.parse(fixture_source)
        prior_env_file = os.environ.get("PLATFORM_ENV_FILE")
        prior_sys_path = list(sys.path)
        fixture_spec = importlib.util.spec_from_file_location("candidate_fixture_contract", fixture_path)
        self.assertIsNotNone(fixture_spec)
        self.assertIsNotNone(fixture_spec.loader)
        fixture_module = importlib.util.module_from_spec(fixture_spec)
        try:
            fixture_spec.loader.exec_module(fixture_module)
        finally:
            sys.path[:] = prior_sys_path
            if prior_env_file is None:
                os.environ.pop("PLATFORM_ENV_FILE", None)
            else:
                os.environ["PLATFORM_ENV_FILE"] = prior_env_file
        self.assertEqual(fixture_module.CANDIDATE_DATABASE_NAME, candidate_url.path.removeprefix("/"))
        with mock.patch.dict(os.environ, {"PLATFORM_DATABASE_URL": candidate_url.geturl()}):
            self.assertEqual(fixture_module._candidate_database_url(), candidate_url.geturl())
        database_guard = next(
            node
            for node in fixture_tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_candidate_database_url"
        )
        self.assertIn(
            "CANDIDATE_DATABASE_NAME",
            {node.id for node in ast.walk(database_guard) if isinstance(node, ast.Name)},
        )
        for rejected_url in (
            "postgresql+asyncpg://platform_candidate:x@127.0.0.1:5432/platformdb_candidate",
            "postgresql+asyncpg://platform_candidate:x@db.example:5432/platformdb_test",
            "postgresql+asyncpg://other_role:x@127.0.0.1:5432/platformdb_test",
            "postgresql+asyncpg://platform_candidate:x@127.0.0.1:5432/platformdb_test?ssl=true",
        ):
            with mock.patch.dict(os.environ, {"PLATFORM_DATABASE_URL": rejected_url}):
                with self.subTest(database_url=rejected_url), self.assertRaises(
                    fixture_module.FixtureError
                ) as caught:
                    fixture_module._candidate_database_url()
            self.assertEqual(caught.exception.reason_code, "database_url_contract")
        fixture_module._validate_postgres_identity("platformdb_test", "platform_candidate", "platform")
        for identity in (
            ("platformdb_candidate", "platform_candidate", "platform"),
            ("platformdb_test", "other_role", "platform"),
            ("platformdb_test", "platform_candidate", "public"),
        ):
            with self.subTest(postgres_identity=identity), self.assertRaises(
                fixture_module.FixtureError
            ) as caught:
                fixture_module._validate_postgres_identity(*identity)
            self.assertEqual(caught.exception.reason_code, "database_service_identity")
        bridge_address = "172.18.0.2"
        with mock.patch.dict(os.environ, {"PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR": bridge_address}):
            fixture_module._validate_postgres_server_endpoint(bridge_address, 5432)
            for server_addr, server_port in (
                ("172.18.0.3", 5432),
                (f"{bridge_address}/32", 5432),
                (bridge_address, 5433),
                ("127.0.0.1", 5432),
            ):
                with self.subTest(postgres_server_endpoint=(server_addr, server_port)), self.assertRaises(
                    fixture_module.FixtureError
                ) as caught:
                    fixture_module._validate_postgres_server_endpoint(server_addr, server_port)
                self.assertEqual(caught.exception.reason_code, "postgres_service_endpoint")
        with mock.patch.dict(os.environ, {"PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR": "8.8.8.8"}):
            with self.assertRaises(fixture_module.FixtureError) as caught:
                fixture_module._validate_postgres_server_endpoint("8.8.8.8", 5432)
        self.assertEqual(caught.exception.reason_code, "postgres_service_endpoint")

        service_id = "a" * 64
        inspect_success = subprocess.CompletedProcess(
            ["docker", "inspect"], 0, stdout=f"{service_id}\ntrue\n{bridge_address}\n"
        )
        with mock.patch.object(candidate_acceptance.subprocess, "run", return_value=inspect_success) as inspect:
            self.assertEqual(candidate_acceptance._candidate_postgres_server_address(service_id), bridge_address)
        inspect_argv = inspect.call_args.args[0]
        inspect_template = inspect_argv[3]
        self.assertEqual(inspect_argv[:3], ["docker", "inspect", "--format"])
        self.assertEqual(inspect_argv[-1], service_id)
        self.assertIn(".Id", inspect_template)
        self.assertIn(".State.Running", inspect_template)
        self.assertIn(".NetworkSettings.Networks", inspect_template)
        self.assertIn(".IPAddress", inspect_template)
        self.assertNotIn(".Config", inspect_template)
        self.assertNotIn(".Ports", inspect_template)
        self.assertEqual(inspect.call_args.kwargs["timeout"], 10)
        self.assertEqual(inspect.call_args.kwargs["stderr"], subprocess.DEVNULL)
        for inspect_stdout, reason in (
            (f"{'b' * 64}\ntrue\n{bridge_address}\n", "postgres_service_state"),
            (f"{service_id}\nfalse\n{bridge_address}\n", "postgres_service_state"),
            (f"{service_id}\ntrue\n{bridge_address}\n172.18.0.3\n", "postgres_service_endpoint"),
            (f"{service_id}\ntrue\n8.8.8.8\n", "postgres_service_endpoint"),
        ):
            with mock.patch.object(
                candidate_acceptance.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["docker", "inspect"], 0, stdout=inspect_stdout),
            ):
                with self.subTest(inspect_stdout=inspect_stdout), self.assertRaises(
                    candidate_acceptance.CandidateError
                ) as caught:
                    candidate_acceptance._candidate_postgres_server_address(service_id)
            self.assertEqual(caught.exception.reason_code, reason)
        with mock.patch.object(
            candidate_acceptance.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["docker", "inspect"], 1, stdout=""),
        ):
            with self.assertRaises(candidate_acceptance.CandidateError) as caught:
                candidate_acceptance._candidate_postgres_server_address(service_id)
        self.assertEqual(caught.exception.reason_code, "postgres_service_inspect")
        with self.assertRaises(candidate_acceptance.CandidateError) as caught:
            candidate_acceptance._candidate_postgres_server_address("bad-service-id")
        self.assertEqual(caught.exception.reason_code, "postgres_service_id")
        safe_runner_line = candidate_acceptance._safe_candidate_error_line(
            candidate_acceptance.CandidateError(
                "private inspect detail",
                stage_code="candidate_services",
                reason_code="postgres_service_endpoint",
            )
        )
        self.assertEqual(
            safe_runner_line,
            "candidate-acceptance: failed stage=candidate_services reason=postgres_service_endpoint",
        )
        self.assertNotIn("private inspect detail", safe_runner_line)
        for reason in fixture_module.PREPARE_FAILURE_REASONS:
            safe_prepare_line = fixture_module._safe_failure_line(
                "prepare", fixture_module.FixtureError("private detail", reason_code=reason)
            )
            self.assertEqual(safe_prepare_line, f"candidate-fixture: phase=prepare reason={reason}")
        private_detail = "postgresql+asyncpg://platform_candidate:private-secret@127.0.0.1/private"
        safe_line = fixture_module._safe_failure_line(
            "prepare",
            fixture_module.FixtureError(private_detail, reason_code="database_url_contract"),
        )
        self.assertEqual(safe_line, "candidate-fixture: phase=prepare reason=database_url_contract")
        self.assertNotIn(private_detail, safe_line)
        self.assertNotIn("private-secret", safe_line)
        class IntegrityError(Exception):
            pass

        IntegrityError.__module__ = "sqlalchemy.exc"
        class PrivateDiagnosticError(Exception):
            pass

        prepare_diagnostic_cases = (
            ("prepare_imports", ImportError("private dependency detail"), "dependency"),
            ("prepare_database_query_commit", IntegrityError("private SQL and row detail"), "database_integrity"),
            ("prepare_redis_seed", TimeoutError("private Redis address"), "timeout"),
            ("prepare_session_receipt", AttributeError("private token field"), "attribute"),
            ("prepare_engine_cleanup", OSError("private filesystem path"), "filesystem"),
            ("prepare_rollback", PrivateDiagnosticError("private credential text"), "other"),
        )
        for stage, failure, family in prepare_diagnostic_cases:
            with self.subTest(prepare_diagnostic=(stage, family)), self.assertRaises(
                fixture_module.FixtureError
            ) as caught:
                with fixture_module._prepare_failure_stage(stage):
                    raise failure
            self.assertEqual(caught.exception.reason_code, fixture_module.PREPARE_UNEXPECTED_REASON)
            self.assertEqual(caught.exception.prepare_stage_code, stage)
            self.assertEqual(caught.exception.exception_family, family)
            diagnostic_line = fixture_module._safe_failure_line("prepare", caught.exception)
            self.assertEqual(
                diagnostic_line,
                f"candidate-fixture: phase=prepare stage={stage} reason=unexpected_error family={family}",
            )
            self.assertNotIn(str(failure), diagnostic_line)
            self.assertNotIn(type(failure).__name__, diagnostic_line)
        with self.assertRaises(fixture_module.FixtureError) as rollback_failure:
            with fixture_module._prepare_failure_stage("prepare_rollback", wrap_fixture_error=True):
                raise fixture_module.FixtureError("private rollback detail", reason_code="receipt_path")
        rollback_line = fixture_module._safe_failure_line("prepare", rollback_failure.exception)
        self.assertEqual(
            rollback_line,
            "candidate-fixture: phase=prepare stage=prepare_rollback reason=unexpected_error family=fixture",
        )
        self.assertNotIn("private rollback detail", rollback_line)
        with self.assertRaises(fixture_module.FixtureError) as preserved_refusal:
            with fixture_module._prepare_failure_stage("prepare_request_validation"):
                raise fixture_module.FixtureError("private path detail", reason_code="session_path")
        self.assertEqual(preserved_refusal.exception.reason_code, "session_path")
        self.assertIsNone(preserved_refusal.exception.prepare_stage_code)
        self.assertEqual(
            fixture_module._safe_failure_line("prepare", preserved_refusal.exception),
            "candidate-fixture: phase=prepare reason=session_path",
        )
        prepare_function = next(
            node
            for node in fixture_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "prepare"
        )
        role_loop = next(
            node
            for node in ast.walk(prepare_function)
            if isinstance(node, ast.For)
            and {target.id for target in ast.walk(node.target) if isinstance(target, ast.Name)}
            == {"index", "role"}
        )

        def direct_add_index(argument_matches: Callable[[ast.expr], bool]) -> int:
            for index, statement in enumerate(role_loop.body):
                for call in ast.walk(statement):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and isinstance(call.func.value, ast.Name)
                        and call.func.value.id == "session"
                        and call.func.attr == "add"
                        and call.args
                        and argument_matches(call.args[0])
                    ):
                        return index
            self.fail("candidate fixture insertion statement is missing")

        user_insert_index = next(
            index
            for index, statement in enumerate(role_loop.body)
            if any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "session"
                and call.func.attr == "execute"
                and any(
                    isinstance(nested, ast.Name)
                    and nested.id == "_candidate_user_insert_values"
                    for nested in ast.walk(call)
                )
                for call in ast.walk(statement)
            )
        )
        user_insert_call = next(
            call
            for call in ast.walk(role_loop.body[user_insert_index])
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "session"
            and call.func.attr == "execute"
        )
        self.assertEqual(len(user_insert_call.args), 1)
        values_call = user_insert_call.args[0]
        self.assertIsInstance(values_call, ast.Call)
        self.assertIsInstance(values_call.func, ast.Attribute)
        self.assertEqual(values_call.func.attr, "values")
        insert_call = values_call.func.value
        self.assertIsInstance(insert_call, ast.Call)
        self.assertIsInstance(insert_call.func, ast.Name)
        self.assertEqual(insert_call.func.id, "insert")
        self.assertEqual(ast.unparse(insert_call.args[0]), "User.__table__")
        # Candidate fixtures also run before the baseline database migrates.
        # Only the shared-column INSERT may create the profile in this loop.
        profile_inserts = [
            index
            for index, statement in enumerate(role_loop.body)
            if ast.unparse(statement) == (
                "await session.execute(_candidate_player_profile_insert("
                "user_id=user_id, display_name=display_name))"
            )
        ]
        self.assertEqual(len(profile_inserts), 1)
        self.assertGreater(profile_inserts[0], user_insert_index)
        self.assertNotIn("PlayerProfile", {
            node.id for node in ast.walk(role_loop) if isinstance(node, ast.Name)
        })
        for dependent_model in ("DeadlockProfile", "UserSession"):
            dependent_add_index = direct_add_index(
                lambda argument, model=dependent_model: isinstance(argument, ast.Call)
                and isinstance(argument.func, ast.Name)
                and argument.func.id == model
            )
            self.assertGreater(dependent_add_index, profile_inserts[0])
        prepare_stages = {
            node.args[0].value
            for node in ast.walk(prepare_function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_prepare_failure_stage"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        }
        self.assertEqual(
            prepare_stages,
            {
                "prepare_imports",
                "prepare_request_validation",
                "prepare_service_probe",
                "prepare_public_manifest",
                "prepare_receipt_write",
                "prepare_database_setup",
                "prepare_database_query_commit",
                "prepare_redis_seed",
                "prepare_session_receipt",
                "prepare_rollback",
                "prepare_engine_cleanup",
            },
        )
        fetch_url = fixture_module.PATCH_INDEX_URL

        def fake_response(
            body: bytes,
            content_type: str,
            *,
            include_length: bool = True,
        ) -> mock.MagicMock:
            response = mock.MagicMock()
            response.status = 200
            response.geturl.return_value = fetch_url
            response.headers.get_content_type.return_value = content_type
            response.headers.get.return_value = str(len(body)) if include_length else None
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        public_body = b'{"patches":[]}'
        self.assertEqual(fixture_module.PUBLIC_REQUEST_TIMEOUT_SECONDS, 15)
        response = fake_response(public_body, "application/json")
        response.read1.side_effect = [public_body, b""]
        public_opener = mock.Mock()
        public_opener.open.return_value = response
        with (
            mock.patch.object(fixture_module.urllib.request, "build_opener", return_value=public_opener),
            mock.patch.object(fixture_module, "_public_request_deadline"),
            mock.patch.object(fixture_module.time, "monotonic", side_effect=[100.0, 100.0]),
        ):
            fetched_body, fetched_type = fixture_module._fetch_public_bytes(
                fetch_url,
                stage_code="index",
                max_bytes=1024,
                expected_content_type="application/json",
            )
        self.assertEqual((fetched_body, fetched_type), (public_body, "application/json"))
        public_opener.open.assert_called_once_with(
            mock.ANY,
            timeout=fixture_module.PUBLIC_REQUEST_TIMEOUT_SECONDS,
        )
        public_request = public_opener.open.call_args.args[0]
        self.assertEqual(public_request.get_method(), "GET")
        self.assertEqual(public_request.get_header("Accept"), "application/json")
        self.assertEqual(public_request.get_header("User-agent"), "OldSparky-Candidate-QA/1")

        private_http_text = "private-server-error-detail"
        failed_opener = mock.Mock()
        failed_opener.open.side_effect = fixture_module.urllib.error.HTTPError(
            fetch_url,
            404,
            private_http_text,
            {},
            None,
        )
        with (
            mock.patch.object(fixture_module.urllib.request, "build_opener", return_value=failed_opener),
            mock.patch.object(fixture_module, "_public_request_deadline"),
        ):
            with self.assertRaises(fixture_module.FixtureError) as failed_fetch:
                fixture_module._fetch_public_bytes(
                    fetch_url,
                    stage_code="index",
                    max_bytes=1024,
                    expected_content_type="application/json",
                )
        self.assertEqual(failed_fetch.exception.stage_code, "index")
        self.assertEqual(failed_fetch.exception.reason_code, "http_404")
        safe_fetch_line = fixture_module._safe_failure_line("fetch-public", failed_fetch.exception)
        self.assertEqual(safe_fetch_line, "candidate-fixture: phase=fetch-public stage=index reason=http_404")
        self.assertNotIn(private_http_text, safe_fetch_line)

        def capture_fetch_failure(
            failed_response: mock.MagicMock,
            *,
            expected_content_type: str,
            max_bytes: int = 1024,
        ) -> fixture_module.FixtureError:
            failed_response_opener = mock.Mock()
            failed_response_opener.open.return_value = failed_response
            with (
                mock.patch.object(
                    fixture_module.urllib.request,
                    "build_opener",
                    return_value=failed_response_opener,
                ),
                mock.patch.object(fixture_module, "_public_request_deadline"),
            ):
                with self.assertRaises(fixture_module.FixtureError) as caught:
                    fixture_module._fetch_public_bytes(
                        fetch_url,
                        stage_code="index",
                        max_bytes=max_bytes,
                        expected_content_type=expected_content_type,
                    )
            return caught.exception

        content_type_error = capture_fetch_failure(
            fake_response(public_body, "text/html"),
            expected_content_type="application/json",
        )
        self.assertEqual(content_type_error.reason_code, "content_type")
        self.assertEqual(
            fixture_module._safe_failure_line("fetch-public", content_type_error),
            "candidate-fixture: phase=fetch-public stage=index reason=content_type",
        )
        redirect_handler_holder: list[object] = []
        redirect_opener = mock.Mock()

        def trigger_rejected_redirect(request: object, *, timeout: float) -> None:
            del timeout
            redirect_handler_holder[0].redirect_request(
                request,
                None,
                302,
                "private redirect text",
                {},
                "https://redirect.example/private-path",
            )

        redirect_opener.open.side_effect = trigger_rejected_redirect

        def capture_redirect_handler(*handlers: object) -> mock.Mock:
            redirect_handler_holder.extend(
                handler
                for handler in handlers
                if isinstance(handler, fixture_module.urllib.request.HTTPRedirectHandler)
            )
            return redirect_opener

        with (
            mock.patch.object(
                fixture_module.urllib.request,
                "build_opener",
                side_effect=capture_redirect_handler,
            ),
            mock.patch.object(fixture_module, "_public_request_deadline"),
        ):
            with self.assertRaises(fixture_module.FixtureError) as redirect_error:
                fixture_module._fetch_public_bytes(
                    fetch_url,
                    stage_code="index",
                    max_bytes=1024,
                    expected_content_type="application/json",
                )
        safe_redirect_line = fixture_module._safe_failure_line("fetch-public", redirect_error.exception)
        self.assertEqual(safe_redirect_line, "candidate-fixture: phase=fetch-public stage=index reason=redirect")
        self.assertNotIn("redirect.example", safe_redirect_line)
        self.assertNotIn("private redirect text", safe_redirect_line)

        oversized_response = fake_response(b"x", "application/json")
        oversized_response.headers.get.return_value = "1025"
        size_error = capture_fetch_failure(
            oversized_response,
            expected_content_type="application/json",
        )
        self.assertEqual(size_error.reason_code, "size")
        oversized_response.read1.assert_not_called()

        truncated_response = fake_response(b"x", "application/json")
        truncated_response.headers.get.return_value = "2"
        truncated_response.read1.side_effect = [b"x", b""]
        truncation_error = capture_fetch_failure(
            truncated_response,
            expected_content_type="application/json",
        )
        self.assertEqual(truncation_error.reason_code, "size")
        self.assertEqual(truncation_error.stage_code, "index")

        private_structure_text = "private malformed public payload"
        with self.assertRaises(fixture_module.FixtureError) as structure_error:
            with fixture_module._public_fetch_stage("index", "structure"):
                raise fixture_module.FixtureError(private_structure_text)
        safe_structure_line = fixture_module._safe_failure_line("fetch-public", structure_error.exception)
        self.assertEqual(safe_structure_line, "candidate-fixture: phase=fetch-public stage=index reason=structure")
        self.assertNotIn(private_structure_text, safe_structure_line)

        private_write_text = "private filesystem detail"
        with mock.patch.object(
            fixture_module,
            "_atomic_private_bytes",
            side_effect=OSError(private_write_text),
        ):
            with self.assertRaises(fixture_module.FixtureError) as write_error:
                fixture_module._write_public_fixture(Path("/unused/private-fixture.json"), b"private", stage_code="image")
        safe_write_line = fixture_module._safe_failure_line("fetch-public", write_error.exception)
        self.assertEqual(safe_write_line, "candidate-fixture: phase=fetch-public stage=image reason=write")
        self.assertNotIn(private_write_text, safe_write_line)

        private_manifest_text = "private manifest parser detail"
        with self.assertRaises(fixture_module.FixtureError) as manifest_error:
            with fixture_module._public_fetch_stage("manifest", "manifest"):
                raise fixture_module.FixtureError(private_manifest_text)
        safe_manifest_line = fixture_module._safe_failure_line("fetch-public", manifest_error.exception)
        self.assertEqual(safe_manifest_line, "candidate-fixture: phase=fetch-public stage=manifest reason=manifest")
        self.assertNotIn(private_manifest_text, safe_manifest_line)

        patch_ids = tuple(
            str(value)
            for value in (
                1848664643342973,
                1848664643342974,
                1848664643342975,
                1848664643342976,
            )
        )
        index_payload = {"patches": [{"id": patch_id} for patch_id in patch_ids]}
        synthetic_public_responses = {
            fixture_module.PATCH_INDEX_URL: (
                json.dumps(index_payload, separators=(",", ":")).encode(),
                "application/json",
            )
        }
        for patch_id in patch_ids:
            synthetic_public_responses[
                fixture_module.PATCH_DETAIL_URL.format(patch_id=patch_id)
            ] = (
                json.dumps(
                    {"id": patch_id, "sections": [{"title": "synthetic"}]},
                    separators=(",", ":"),
                ).encode(),
                "application/json",
            )
        synthetic_png = b"\x89PNG\r\n\x1a\nsynthetic-image"
        synthetic_public_responses.update(
            {url: (synthetic_png, "image/png") for url in fixture_module.IMAGE_PROBE_URLS}
        )
        fetched_urls: list[str] = []

        def fake_public_fetch(url: str, **_kwargs: object) -> tuple[bytes, str]:
            fetched_urls.append(url)
            return synthetic_public_responses[url]

        with tempfile.TemporaryDirectory(prefix="candidate-public-manifest-") as temporary:
            public_root = Path(temporary)
            public_fixture_dir = public_root / "fixture"
            public_manifest_path = public_fixture_dir / "manifest.json"
            with mock.patch.object(
                fixture_module,
                "_fetch_public_bytes",
                side_effect=fake_public_fetch,
            ) as public_fetch_mock, mock.patch.object(
                fixture_module.urllib.request,
                "build_opener",
                side_effect=AssertionError("synthetic fetch must not open a network connection"),
            ):
                fixture_module.fetch_public(
                    public_fixture_dir,
                    public_manifest_path,
                    "1ae24d0865d7a4209966ab1550d8fb95a383781b",
                    "47174699608-1",
                )
            self.assertEqual(len(fetched_urls), 7)
            self.assertEqual(fetched_urls[0], fixture_module.PATCH_INDEX_URL)
            self.assertEqual(fetched_urls[1:5], [
                fixture_module.PATCH_DETAIL_URL.format(patch_id=patch_id)
                for patch_id in patch_ids
            ])
            self.assertEqual(fetched_urls[5:], list(fixture_module.IMAGE_PROBE_URLS))
            self.assertEqual(public_fetch_mock.call_count, 7)
            manifest, manifest_sha256 = fixture_module.validate_public_manifest(
                public_manifest_path,
                public_fixture_dir,
            )
            self.assertEqual(
                manifest["expected_source_sha"],
                "1ae24d0865d7a4209966ab1550d8fb95a383781b",
            )
            self.assertEqual(manifest["run_id"], "47174699608-1")
            self.assertEqual(len(manifest["patch_details"]), 4)
            self.assertEqual(len(manifest["image_probes"]), 2)
            self.assertRegex(manifest_sha256, r"^[a-f0-9]{64}$")
            index_path = public_fixture_dir / "patch-index.json"
            index_path.write_bytes(index_path.read_bytes() + b" ")
            with self.assertRaises(fixture_module.FixtureError) as tampered_payload:
                fixture_module.validate_public_manifest(public_manifest_path, public_fixture_dir)
            self.assertEqual(tampered_payload.exception.reason_code, "fixture_error")

        timeout_response = fake_response(b"", "application/json", include_length=False)
        timeout_response.read1.side_effect = TimeoutError("private timeout detail")
        timeout_opener = mock.Mock()
        timeout_opener.open.return_value = timeout_response
        with (
            mock.patch.object(fixture_module.urllib.request, "build_opener", return_value=timeout_opener),
            mock.patch.object(fixture_module, "_public_request_deadline"),
            mock.patch.object(fixture_module.time, "monotonic", side_effect=[200.0, 200.0]),
        ):
            with self.assertRaises(fixture_module.FixtureError) as timeout_fetch:
                fixture_module._fetch_public_bytes(
                    fetch_url,
                    stage_code="detail",
                    max_bytes=1024,
                    expected_content_type="application/json",
                )
        self.assertEqual(timeout_fetch.exception.stage_code, "detail")
        self.assertEqual(timeout_fetch.exception.reason_code, "transport_timeout")
        safe_timeout_line = fixture_module._safe_failure_line("fetch-public", timeout_fetch.exception)
        self.assertEqual(safe_timeout_line, "candidate-fixture: phase=fetch-public stage=detail reason=transport_timeout")
        self.assertNotIn("private timeout detail", safe_timeout_line)

        deadline_response = fake_response(b"", "image/png", include_length=False)
        deadline_response.read1 = mock.Mock()
        deadline_opener = mock.Mock()
        deadline_opener.open.return_value = deadline_response
        with (
            mock.patch.object(fixture_module.urllib.request, "build_opener", return_value=deadline_opener),
            mock.patch.object(fixture_module, "_public_request_deadline"),
            mock.patch.object(fixture_module.time, "monotonic", side_effect=[300.0, 316.0]),
        ):
            with self.assertRaises(fixture_module.FixtureError) as deadline_fetch:
                fixture_module._fetch_public_bytes(
                    fetch_url,
                    stage_code="image",
                    max_bytes=1024,
                    expected_content_type="image/png",
                )
        self.assertEqual(deadline_fetch.exception.stage_code, "image")
        self.assertEqual(deadline_fetch.exception.reason_code, "request_deadline")
        deadline_response.read1.assert_not_called()
        self.assertEqual(
            fixture_module._safe_failure_line("fetch-public", deadline_fetch.exception),
            "candidate-fixture: phase=fetch-public stage=image reason=request_deadline",
        )

        alarm_handlers: list[object] = []
        previous_handler = object()

        def capture_alarm_handler(_signum: int, handler: object) -> None:
            alarm_handlers.append(handler)

        with (
            mock.patch.object(fixture_module.signal, "getitimer", return_value=(0.0, 0.0)),
            mock.patch.object(fixture_module.signal, "getsignal", return_value=previous_handler),
            mock.patch.object(fixture_module.signal, "signal", side_effect=capture_alarm_handler),
            mock.patch.object(fixture_module.signal, "setitimer", return_value=(0.0, 0.0)) as setitimer,
        ):
            with self.assertRaises(fixture_module.FixtureError) as absolute_deadline:
                with fixture_module._public_request_deadline("image"):
                    alarm_handlers[0](fixture_module.signal.SIGALRM, None)
        self.assertEqual(absolute_deadline.exception.stage_code, "image")
        self.assertEqual(absolute_deadline.exception.reason_code, "request_deadline")
        self.assertEqual(
            fixture_module._safe_failure_line("fetch-public", absolute_deadline.exception),
            "candidate-fixture: phase=fetch-public stage=image reason=request_deadline",
        )
        self.assertEqual(len(alarm_handlers), 2)
        self.assertIs(alarm_handlers[1], previous_handler)
        setitimer.assert_has_calls(
            [
                mock.call(fixture_module.signal.ITIMER_REAL, fixture_module.PUBLIC_REQUEST_TIMEOUT_SECONDS),
                mock.call(fixture_module.signal.ITIMER_REAL, 0),
            ]
        )
        for status, expected_reason in (
            (403, "http_403"),
            (404, "http_404"),
            (429, "http_429"),
            (503, "http_5xx"),
            (302, "http_other"),
        ):
            with self.subTest(http_status=status):
                self.assertEqual(fixture_module._http_failure_reason(status), expected_reason)
        self.assertEqual(
            fixture_module._transport_failure_reason(fixture_module.ssl.SSLError("private TLS text")),
            "transport_tls",
        )
        self.assertEqual(
            fixture_module._transport_failure_reason(
                fixture_module.urllib.error.URLError(TimeoutError("private timeout text"))
            ),
            "transport_timeout",
        )
        self.assertEqual(fixture_module._transport_failure_reason(OSError("private transport text")), "transport_other")
        verifier = next(
            node
            for node in fixture_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_verify_services"
        )
        endpoint_queries = [
            node.args[0].value
            for node in ast.walk(verifier)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "text"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "inet_server_addr" in node.args[0].value
        ]
        self.assertEqual(len(endpoint_queries), 1)
        self.assertIn("host(inet_server_addr())", endpoint_queries[0])
        self.assertNotIn("inet_server_addr()::text", endpoint_queries[0])
        identity_calls = [
            node
            for node in ast.walk(verifier)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_validate_postgres_identity"
        ]
        self.assertEqual(len(identity_calls), 1)
        expected_identity_call = ast.parse(
            "_validate_postgres_identity(pg['database'], pg['user'], pg['schema'])",
            mode="eval",
        ).body
        self.assertEqual(
            ast.dump(identity_calls[0], include_attributes=False),
            ast.dump(expected_identity_call, include_attributes=False),
        )
        endpoint_calls = [
            node
            for node in ast.walk(verifier)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_validate_postgres_server_endpoint"
        ]
        self.assertEqual(len(endpoint_calls), 1)
        expected_endpoint_call = ast.parse(
            "_validate_postgres_server_endpoint(pg['server_addr'], pg['server_port'])",
            mode="eval",
        ).body
        self.assertEqual(
            ast.dump(endpoint_calls[0], include_attributes=False),
            ast.dump(expected_endpoint_call, include_attributes=False),
        )
        runner_source = (
            REPOSITORY_ROOT / "platform/tools/platform_candidate_acceptance.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'fixture_env["PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR"] = postgres_server_address',
            runner_source,
        )
        self.assertNotIn(
            '"PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR": postgres_server_address',
            runner_source,
        )
        self.assertIn("platformdb_test", target)
        self.assertNotIn("platformdb_candidate", target + baseline)
        self.assertIn("--role baseline", baseline)
        self.assertIn("--role baseline", self.source)
        self.assertIn('platform_candidate_acceptance_handoff.py" wait', baseline)
        self.assertNotIn("needs.target-candidate-acceptance.result", baseline)

    def test_playwright_apt_scope_is_closed_signed_and_sandbox_traversable(self) -> None:
        source = b"""## Ubuntu archive sources on the hosted runner.
# This comment is ignored by apt's deb822 parser.
Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: noble noble-updates noble-backports
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg

# Separate security stanza.
Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: noble-security
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
"""
        mirrors = (
            b"http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n"
            b"https://archive.ubuntu.com/ubuntu/\tpriority:2\n"
            b"https://security.ubuntu.com/ubuntu/\tpriority:3\n"
        )
        self.assertEqual(playwright_apt_scope.validate_ubuntu_sources(source), source)
        self.assertEqual(playwright_apt_scope.validate_runner_mirror_list(mirrors), mirrors)
        for aws_region in ("us-east-1", "us-east-2", "us-west-2", "ap-southeast-1", "us-gov-west-1"):
            regional_mirrors = mirrors.replace(
                b"http://azure.archive.ubuntu.com/ubuntu/",
                f"http://{aws_region}.ec2.archive.ubuntu.com/ubuntu/".encode(),
            )
            self.assertEqual(
                playwright_apt_scope.validate_runner_mirror_list(regional_mirrors),
                regional_mirrors,
            )
        direct_source = source.replace(
            b"mirror+file:/etc/apt/apt-mirrors.txt",
            b"http://azure.archive.ubuntu.com/ubuntu",
        )
        self.assertEqual(playwright_apt_scope.validate_ubuntu_sources(direct_source), direct_source)
        regional_source = source.replace(
            b"mirror+file:/etc/apt/apt-mirrors.txt",
            b"http://us-west-2.ec2.archive.ubuntu.com/ubuntu",
        )
        self.assertEqual(
            playwright_apt_scope.validate_ubuntu_sources(regional_source),
            regional_source,
        )
        with self.assertRaises(playwright_apt_scope.AptScopeError):
            playwright_apt_scope.validate_ubuntu_sources(
                direct_source.replace(b"azure.archive.ubuntu.com", b"packages.microsoft.com")
            )
        for bad_source in (
            source.replace(b"/usr/share/keyrings/ubuntu-archive-keyring.gpg", b""),
            source + b"Trusted: yes\n",
            source.replace(b"noble-security", b"jammy-security"),
        ):
            with self.subTest(bad_source=bad_source[-96:]), self.assertRaises(
                playwright_apt_scope.AptScopeError
            ):
                playwright_apt_scope.validate_ubuntu_sources(bad_source)
        for bad_mirrors in (
            mirrors.replace(b"security.ubuntu.com", b"packages.microsoft.com"),
            mirrors.replace(b"priority:2", b"priority:1"),
            mirrors + b"https://example.com/ubuntu/\tpriority:3\n",
            mirrors.replace(
                b"azure.archive.ubuntu.com",
                b"us-west-2.ec2.archive.ubuntu.com.attacker.example",
            ),
            mirrors.replace(
                b"http://azure.archive.ubuntu.com/ubuntu/",
                b"http://user@us-west-2.ec2.archive.ubuntu.com:80/ubuntu/",
            ),
            mirrors.replace(
                b"http://azure.archive.ubuntu.com/ubuntu/",
                b"http://us-west-2.ec2.archive.ubuntu.com/other/",
            ),
            mirrors.replace(
                b"http://azure.archive.ubuntu.com/ubuntu/\tpriority:1",
                b"http://us-west-2.ec2.archive.ubuntu.com/ubuntu/\tpriority:2",
            ),
        ):
            with self.subTest(bad_mirrors=bad_mirrors[-100:]), self.assertRaises(
                playwright_apt_scope.AptScopeError
            ):
                playwright_apt_scope.validate_runner_mirror_list(bad_mirrors)

        self.assertEqual(
            playwright_apt_scope.validate_dependency_argv(
                ["--install-ubuntu-packages", "nginx-core", "openssl"]
            ),
            ("nginx-core", "openssl"),
        )
        self.assertEqual(
            playwright_apt_scope.validate_dependency_argv(
                ["--install-ubuntu-packages", "libnss3-tools"]
            ),
            ("libnss3-tools",),
        )
        with self.assertRaises(playwright_apt_scope.AptScopeError):
            playwright_apt_scope.validate_dependency_argv(
                ["--install-ubuntu-packages", "curl"]
            )
        with mock.patch.object(
            playwright_apt_scope.subprocess,
            "run",
            side_effect=(
                types.SimpleNamespace(returncode=0),
                types.SimpleNamespace(returncode=0),
            ),
        ) as apt_commands:
            self.assertEqual(
                playwright_apt_scope.run_apt_package_install(
                    ("nginx-core", "openssl"), env={}
                ),
                0,
            )
        self.assertEqual(
            [call.args[0] for call in apt_commands.call_args_list],
            [
                ["sudo", "apt-get", "update"],
                [
                    "sudo",
                    "apt-get",
                    "install",
                    "--yes",
                    "--no-install-recommends",
                    "nginx-core",
                    "openssl",
                ],
            ],
        )
        with mock.patch.object(
            playwright_apt_scope.subprocess,
            "run",
            return_value=types.SimpleNamespace(returncode=100),
        ) as apt_update_failure:
            self.assertEqual(
                playwright_apt_scope.run_apt_package_install(
                    ("libnss3-tools",), env={}
                ),
                100,
            )
        self.assertEqual(apt_update_failure.call_count, 1)
        with mock.patch.object(
            playwright_apt_scope.subprocess,
            "run",
            side_effect=(
                types.SimpleNamespace(returncode=0),
                types.SimpleNamespace(returncode=37),
            ),
        ) as apt_install_failure:
            self.assertEqual(
                playwright_apt_scope.run_apt_package_install(
                    ("libnss3-tools",), env={}
                ),
                37,
            )
        self.assertEqual(apt_install_failure.call_count, 2)

        root = Path("/tmp/oldsparky-playwright-apt-0123456789abcdef")
        scoped_source = playwright_apt_scope.render_scoped_sources(source, root)
        self.assertNotIn(b"/etc/apt/apt-mirrors.txt", scoped_source)
        self.assertEqual(
            scoped_source.count(
                b"mirror+file:/tmp/oldsparky-playwright-apt-0123456789abcdef/apt-mirrors.txt"
            ),
            2,
        )
        config = playwright_apt_scope.render_apt_config(root).decode("ascii")
        self.assertIn(f'Dir::Etc::sourcelist "{root}/ubuntu.sources";', config)
        self.assertIn(f'Dir::Etc::sourceparts "{root}/sources.list.d";', config)
        self.assertIn(f'Dir::State::lists "{root}/lists";', config)
        self.assertNotIn("APT_CONFIG", config)

        scope = playwright_apt_scope.AptScope(
            root=root,
            config=Path("/etc/apt/apt.conf.d/zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz.conf"),
            config_bytes=config.encode("ascii"),
            root_identity=(8, 10),
            config_identity=(8, 13),
            source_bytes=scoped_source,
        )
        effective = "\n".join(
            (
                f'Dir::Etc::sourcelist "{root}/ubuntu.sources";',
                f'Dir::Etc::sourceparts "{root}/sources.list.d";',
                f'Dir::State::lists "{root}/lists";',
            )
        )
        self.assertEqual(config, effective + '\nAcquire::Languages "none";\n')
        playwright_apt_scope.validate_effective_apt_config(effective, scope)
        with mock.patch.object(
            playwright_apt_scope.subprocess,
            "run",
            return_value=types.SimpleNamespace(returncode=0, stdout=effective),
        ) as sudo_dump:
            playwright_apt_scope.verify_effective_apt_config(scope)
        self.assertEqual(
            sudo_dump.call_args.args[0],
            ["sudo", "--", "env", "-u", "APT_CONFIG", "apt-config", "dump"],
        )
        for bad_effective in (
            effective.replace("/ubuntu.sources", "/host-sources.list"),
            effective + 'APT::Update::Error-Mode "any";\n',
        ):
            with self.assertRaises(playwright_apt_scope.AptScopeError):
                playwright_apt_scope.validate_effective_apt_config(bad_effective, scope)
        with mock.patch.object(
            playwright_apt_scope.subprocess,
            "run",
            return_value=types.SimpleNamespace(
                returncode=0,
                stdout=effective.replace("/lists", "/global-lists"),
            ),
        ):
            with self.assertRaises(playwright_apt_scope.AptScopeError):
                playwright_apt_scope.verify_effective_apt_config(scope)

        def metadata(kind: int, mode: int, uid: int, inode: int) -> types.SimpleNamespace:
            return types.SimpleNamespace(
                st_mode=kind | mode,
                st_uid=uid,
                st_dev=8,
                st_ino=inode,
            )

        playwright_apt_scope.validate_scope_metadata(
            metadata(stat.S_IFDIR, 0o755, 0, 10),
            metadata(stat.S_IFREG, 0o644, 0, 11),
            metadata(stat.S_IFDIR, 0o700, 123, 12),
            metadata(stat.S_IFREG, 0o644, 0, 13),
            apt_uid=123,
        )
        for unsafe in (
            (metadata(stat.S_IFDIR, 0o700, 0, 10), metadata(stat.S_IFREG, 0o644, 0, 11), metadata(stat.S_IFDIR, 0o700, 123, 12), metadata(stat.S_IFREG, 0o644, 0, 13)),
            (metadata(stat.S_IFDIR, 0o755, 0, 10), metadata(stat.S_IFREG, 0o600, 0, 11), metadata(stat.S_IFDIR, 0o700, 123, 12), metadata(stat.S_IFREG, 0o644, 0, 13)),
            (metadata(stat.S_IFDIR, 0o755, 0, 10), metadata(stat.S_IFREG, 0o644, 0, 11), metadata(stat.S_IFDIR, 0o700, 0, 12), metadata(stat.S_IFREG, 0o644, 0, 13)),
        ):
            with self.assertRaises(playwright_apt_scope.AptScopeError):
                playwright_apt_scope.validate_scope_metadata(*unsafe, apt_uid=123)

        playwright_apt_scope.validate_cleanup_identity(
            scope,
            metadata(stat.S_IFDIR, 0o755, 0, 10),
            metadata(stat.S_IFREG, 0o644, 0, 13),
            config.encode("ascii"),
        )
        with self.assertRaises(playwright_apt_scope.AptScopeError):
            playwright_apt_scope.validate_cleanup_identity(
                scope,
                metadata(stat.S_IFDIR, 0o755, 0, 10),
                metadata(stat.S_IFREG, 0o644, 0, 14),
                config.encode("ascii"),
            )
        with tempfile.TemporaryDirectory(prefix="apt-scope-partial-config-") as temporary:
            partial_config = Path(temporary) / "override.conf"
            partial_config.write_bytes(b"Dir::Etc::sourcelist \"partial")
            actual_info = partial_config.lstat()
            root_owned_info = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o644,
                st_uid=0,
                st_dev=actual_info.st_dev,
                st_ino=actual_info.st_ino,
            )
            remove_calls: list[list[str]] = []

            def remove_partial(argv: list[str], _input_bytes: bytes | None) -> None:
                remove_calls.append(argv)
                partial_config.unlink()

            playwright_apt_scope.remove_partial_override(
                partial_config,
                (actual_info.st_dev, actual_info.st_ino),
                sudo_runner=remove_partial,
                lstat=lambda _path: root_owned_info,
            )
            self.assertFalse(partial_config.exists())
            self.assertEqual(len(remove_calls), 1)
            partial_config.write_bytes(b"foreign file")
            foreign_info = partial_config.lstat()
            foreign_root_info = types.SimpleNamespace(
                st_mode=stat.S_IFREG | 0o644,
                st_uid=0,
                st_dev=foreign_info.st_dev,
                st_ino=foreign_info.st_ino,
            )
            playwright_apt_scope.remove_partial_override(
                partial_config,
                (foreign_info.st_dev, foreign_info.st_ino + 1),
                sudo_runner=remove_partial,
                lstat=lambda _path: foreign_root_info,
            )
            self.assertTrue(partial_config.exists())
            self.assertEqual(len(remove_calls), 1)

        helper_source = (REPOSITORY_ROOT / "platform/tools/platform_playwright_apt_scope.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('command_env.pop("APT_CONFIG", None)', helper_source)
        create_offset = helper_source.index('set -C; : > "$1"')
        identity_offset = helper_source.index("config_identity = (config_info.st_dev, config_info.st_ino)")
        write_offset = helper_source.index('sudo_runner(["tee", str(config)], config_bytes)')
        self.assertLess(create_offset, identity_offset)
        self.assertLess(identity_offset, write_offset)

    def test_original_baseline_artifact_is_authenticated_before_candidate_execution(self) -> None:
        # These are synthetic API shapes for the pure P1/P9 evidence validator.
        live_identity = self._p9_current_identity()
        p9_attestation.validate_live_identity(live_identity)
        p9_class = p9_attestation.classify_predecessor_identity(live_identity)
        self.assertEqual(p9_class, "p9")

        p1_identity = dict(
            live_identity,
            source_sha=p9_attestation.P1_SOURCE_SHA,
            release_slug=p9_attestation.P1_RELEASE_SLUG,
            release_json_sha256=p9_attestation.P1_RELEASE_JSON_SHA256,
        )
        self.assertEqual(p9_attestation.classify_predecessor_identity(p1_identity), "p1")
        ordinary_source = "a" * 40
        ordinary_identity = dict(
            live_identity,
            source_sha=ordinary_source,
            release_slug=f"gha-555555-1-{ordinary_source[:12]}",
            release_json_sha256="c" * 64,
        )
        self.assertEqual(p9_attestation.classify_predecessor_identity(ordinary_identity), "ordinary")
        with self.assertRaises(ValueError):
            p9_attestation.classify_predecessor_identity(
                dict(
                    p1_identity,
                    release_slug=f"gha-494090720651-1-{p9_attestation.P1_SOURCE_SHA[:12]}",
                )
            )
        with self.assertRaises(ValueError):
            p9_attestation.classify_predecessor_identity(
                dict(
                    live_identity,
                    release_slug=f"gha-{p9_attestation.P9_RUN_ID}-2-{p9_attestation.P9_SOURCE_SHA[:12]}",
                )
            )

        proof = p9_attestation.build_predecessor_proof(live_identity)
        proof_json = p9_attestation.canonical_json(proof)
        p9_attestation.validate_predecessor_proof(proof_json, live_identity)
        for key, wrong_value in (
            ("status", "deployment_succeeded"),
            ("release_json_sha256", "0" * 64),
            ("run_id", "49858464651"),
            ("run_attempt", "2"),
        ):
            with self.subTest(proof_field=key):
                changed_proof = json.loads(proof_json)
                changed_proof[key] = wrong_value
                with self.assertRaises(ValueError):
                    p9_attestation.validate_predecessor_proof(
                        p9_attestation.canonical_json(changed_proof), live_identity
                    )
        with self.assertRaises(ValueError):
            p9_attestation.validate_live_identity(dict(live_identity, pending_operation=True))
        with self.assertRaises(ValueError):
            p9_attestation.validate_predecessor_proof(
                proof_json, dict(live_identity, release_dev=live_identity["release_dev"] + 1)
            )

        run, workflow, jobs_payload, artifacts_payload = self._p9_producer_fixtures()
        p9_attestation.validate_github_producer(run, workflow, jobs_payload, artifacts_payload)
        ordinary_run = dict(
            run,
            id=555555,
            head_sha=ordinary_source,
        )
        with self.assertRaises(ValueError):
            p9_attestation.validate_github_producer(
                ordinary_run, workflow, jobs_payload, artifacts_payload
            )
        for field, wrong_value in (("id", int(p9_attestation.P9_RUN_ID) + 1), ("run_attempt", 2)):
            with self.subTest(run_field=field):
                changed_run = dict(run, **{field: wrong_value})
                with self.assertRaises(ValueError):
                    p9_attestation.validate_github_producer(
                        changed_run, workflow, jobs_payload, artifacts_payload
                    )
        changed_jobs = json.loads(json.dumps(jobs_payload))
        failed_deploy = next(
            job for job in changed_jobs["jobs"]
            if job["id"] == p9_attestation.P9_FAILED_DEPLOY_JOB_ID
        )
        failed_deploy["steps"].append(
            {"name": "Unexpected extra failure", "status": "completed", "conclusion": "failure"}
        )
        with self.assertRaises(ValueError):
            p9_attestation.validate_github_producer(
                run, workflow, changed_jobs, artifacts_payload
            )
        missing_job_payload = json.loads(json.dumps(jobs_payload))
        missing_job_payload["jobs"] = [
            job for job in missing_job_payload["jobs"]
            if job["id"] != next(iter(p9_attestation.P9_SUCCESSFUL_JOBS))
        ]
        missing_job_payload["total_count"] = len(missing_job_payload["jobs"])
        with self.assertRaises(ValueError):
            p9_attestation.validate_github_producer(
                run, workflow, missing_job_payload, artifacts_payload
            )
        for bad_status, bad_conclusion in (
            ("completed", "failure"),
            ("completed", "cancelled"),
            ("in_progress", None),
        ):
            with self.subTest(unexpected_job_status=(bad_status, bad_conclusion)):
                unexpected_job_payload = json.loads(json.dumps(jobs_payload))
                unexpected_job_payload["jobs"].append(
                    {
                        "id": 777777,
                        "name": "Unexpected extra job",
                        "run_id": int(p9_attestation.P9_RUN_ID),
                        "run_attempt": int(p9_attestation.P9_RUN_ATTEMPT),
                        "head_sha": p9_attestation.P9_SOURCE_SHA,
                        "head_branch": "dev",
                        "status": bad_status,
                        "conclusion": bad_conclusion,
                    }
                )
                unexpected_job_payload["total_count"] = len(unexpected_job_payload["jobs"])
                with self.assertRaises(ValueError):
                    p9_attestation.validate_github_producer(
                        run, workflow, unexpected_job_payload, artifacts_payload
                    )
        changed_artifacts = json.loads(json.dumps(artifacts_payload))
        artifact = next(
            item for item in changed_artifacts["artifacts"]
            if item["name"] == "platform-release-artifact-49858464650-1"
        )
        artifact["digest"] = "sha256:" + "0" * 64
        with self.assertRaises(ValueError):
            p9_attestation.validate_github_producer(
                run, workflow, jobs_payload, changed_artifacts
            )
        succeeded_run = dict(run, conclusion="success")
        with self.assertRaises(ValueError):
            p9_attestation.validate_github_producer(
                succeeded_run, workflow, jobs_payload, artifacts_payload
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            fake_candidate = Path(temp_dir) / "candidate.zip"
            fake_baseline = Path(temp_dir) / "baseline.zip"
            fake_candidate.write_bytes(b"synthetic wrong candidate receipt archive")
            fake_baseline.write_bytes(b"synthetic wrong baseline receipt archive")
            with self.assertRaises(ValueError):
                p9_attestation.validate_receipt_artifact_archives(fake_candidate, fake_baseline)

        target = _job_block(self.source, "target-candidate-acceptance")
        sealer = _job_block(self.source, "seal-candidate-acceptance-inputs")
        production = _job_block(self.source, "production")
        production_deploy_step = _named_step_block(
            production, "Run production preflight or deployment"
        )
        deploy_ssh_commands = [
            line for line in production_deploy_step.splitlines()
            if "timeout --foreground 2100s ssh" in line
        ]
        self.assertEqual(len(deploy_ssh_commands), 1)
        self.assertIn(
            '-o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=12 -F "$SSH_DIR/config"',
            deploy_ssh_commands[0],
        )
        self.assertEqual(production_deploy_step.count("production-deploy < \"$input_path\""), 1)
        self.assertNotIn("for production_try", production_deploy_step)
        ssh_binary = shutil.which("ssh")
        self.assertIsNotNone(ssh_binary, "OpenSSH client is required for the local ssh -G contract")
        with tempfile.TemporaryDirectory() as ssh_temp:
            ssh_config = Path(ssh_temp) / "ssh_config"
            ssh_config.write_text(
                "Host *\n  ConnectTimeout 60\n  ServerAliveInterval 2\n  ServerAliveCountMax 1\n",
                encoding="ascii",
            )
            resolved = subprocess.run(
                [
                    ssh_binary, "-G", "-o", "ConnectTimeout=10",
                    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=12",
                    "-F", str(ssh_config), "deploy-test@127.0.0.1",
                ],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=5,
            )
            resolved_options = dict(
                line.split(maxsplit=1) for line in resolved.stdout.splitlines()
                if len(line.split(maxsplit=1)) == 2
            )
            self.assertEqual(resolved_options["connecttimeout"], "10")
            self.assertEqual(resolved_options["serveraliveinterval"], "15")
            self.assertEqual(resolved_options["serveralivecountmax"], "12")
        self.assertIn("needs.host-capability-preflight.result == 'success'", target)
        self.assertNotIn("ACTIVE_BASELINE_JSON", target)
        self.assertIn("ACTIVE_BASELINE_JSON", sealer)
        self.assertIn("Authenticate sealed inputs independently for target acceptance", target)
        self.assertIn(
            "BASELINE_PREDECESSOR_PROOF_JSON: ${{ needs.host-capability-preflight.outputs.predecessor_proof_json }}",
            sealer,
        )
        self.assertIn(
            "P12_PREDECESSOR_RECOVERY_BINDING_JSON: ${{ needs.host-capability-preflight.outputs.p12_recovery_binding_json }}",
            sealer,
        )
        materializer_shell = (
            REPOSITORY_ROOT / "platform/tools/platform_candidate_baseline_materializer.sh"
        ).read_text(encoding="utf-8")
        materializer_source = (
            REPOSITORY_ROOT / "platform/tools/platform_candidate_baseline_materializer.py"
        ).read_text(encoding="utf-8")
        materializer_contract = materializer_shell + "\n" + materializer_source
        self.assertIn("/actions/runs/${baseline_run_id}/attempts/${baseline_attempt}", materializer_shell)
        self.assertIn('elif run.get("conclusion") == "success":', materializer_shell)
        self.assertIn('elif incident and run.get("conclusion") == "failure":', materializer_shell)
        self.assertIn("/actions/runs/${baseline_run_id}/artifacts?per_page=100", materializer_shell)
        self.assertIn("original active baseline release artifact is missing or ambiguous", materializer_shell)
        self.assertIn('payload.get("expired") is not False', sealer)
        self.assertIn('type(item.get("expired")) is not bool', materializer_shell)
        self.assertIn('if item.get("expired") is True:', materializer_shell)
        self.assertIn('if value.get("expired") is True:', materializer_shell)
        self.assertIn('elif value.get("expired") is False:', materializer_shell)
        self.assertIn('if not matches and (run_id, attempt, source, slug) == (', materializer_shell)
        self.assertIn('"46333083805", "1", "e587696c3e320ae32484d5b3ba826b94745af5ec"', materializer_shell)
        self.assertIn('--active-json "$ACTIVE_BASELINE_JSON"', materializer_shell)
        self.assertIn("payload.get(\"digest\") != f\"sha256:{digest}\"", sealer)
        self.assertIn("original baseline RELEASE.json differs from the live host identity", materializer_shell)
        self.assertIn("candidate-acceptance-inputs-${{ github.run_id }}-${{ github.run_attempt }}", sealer)
        for incident_binding in (
            "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c",
            "gha-49409072065-1-1b3b150bd0b6",
            "97939583340f031fcc605df8a52da46d628880967f703bfd9546040ec0d7012c",
            "9d6a544832c716ab78d6dd9b9f11fd8abff6eec68cb207f14904608674cd859a",
            "16818251297",
            "sha256:ecbe8c39a84ead0b97473e00aac4d8c9e33959ca236792be985f58a603476276",
            "c354b79db74d171b7abe107176c8fea2ab0c857095f1c8738eb7aecea6f0bd78",
            "4bb20215b1e4cadc866e2e80763518ea024ee3b881e33be7e8cfb6e8f7ff9aa7",
            "4539c44c2dc1ea6ba68d979828d352f043d30a9cdffbb38adb036913a5c2cf9d",
            "06302a43bb0248affe01d538c2faa13c470065c03b463dc193cd377f7423c965",
            "60340eaf8b124be7e071251bc54b2b97955db1a5cb55dbba7d96a5dc937b6299",
            "d9f28bafd37c4a5abbf8e74fdb4aa00159a41c072450cb8f86f88c3eeb4b1c69",
            "stable-config-v2",
            "968017b49ddbd8b7acef64ab3cb6a94fc18b2c98",
            "Run production preflight or deployment",
            "historical_closed_receipt_preimage_available",
            "deploy_workflow_conclusion_attested",
        ):
            self.assertIn(incident_binding, materializer_contract)
        for materializer_binding in (
            "152090067910",
            "original P artifact does not match the host-predecessor proof",
            "original P archive does not match the host-predecessor proof",
        ):
            self.assertIn(materializer_binding, materializer_shell)
        host_capability = _job_block(self.source, "host-capability-preflight")
        self.assertIn(
            "predecessor_proof_json: ${{ steps.predecessor-proof.outputs.proof_json || steps.p9-predecessor-proof.outputs.proof_json || steps.p12-predecessor-proof.outputs.proof_json }}",
            host_capability,
        )
        self.assertIn("Bind exact C17 P9 proof to current C19 baseline", host_capability)
        self.assertIn("from tools.platform_p9_predecessor_attestation import (", host_capability)
        self.assertIn("Read exact committed P host-predecessor proof", host_capability)
        self.assertIn("host-active-predecessor-proof", host_capability)
        self.assertIn("raw.count(b\"\\n\") != 1", host_capability)
        self.assertIn("immutable host predecessor proof does not match the fixed P tuple", host_capability)
        self.assertIn("host-predecessor proof is not allowed for an ordinary baseline", materializer_source)

        incident_host_check = _named_step_block(
            host_capability, "Verify exact incident deployment on the live host"
        )
        incident_proof_create = _named_step_block(
            host_capability, "Create exact incident baseline input proof"
        )
        incident_proof_upload = _named_step_block(
            host_capability, "Publish exact incident baseline input proof"
        )
        incident_proof_verify = _named_step_block(
            sealer, "Authenticate exact incident baseline input proof"
        )
        baseline_artifact = _named_step_block(
            sealer, "Authenticate and materialize the original active baseline artifact"
        )
        sealer_source_guard = _named_step_block(
            sealer, "Verify trusted sealer source before executing tools"
        )
        self.assertIn("EXPECTED_WORKFLOW_SHA: ${{ github.workflow_sha }}", sealer_source_guard)
        sealer_checkout = _named_step_block(
            sealer, "Check out exact candidate source for the trusted sealer"
        )
        self.assertIn("ref: ${{ github.sha }}", sealer_checkout)
        self.assertIn("path: target-source", sealer_checkout)
        self.assertIn("persist-credentials: false", sealer_checkout)
        for expected in (
            'test "$GITHUB_REF" = "refs/heads/dev"',
            'test "$GITHUB_SHA" = "$TARGET_SHA"',
            'test "$EXPECTED_WORKFLOW_SHA" = "$TARGET_SHA"',
            'git -C "$target_source" rev-parse HEAD',
            'git -C "$target_source" status --porcelain=v1 --untracked-files=all',
            'git -C "$target_source" hash-object -- "$helper"',
        ):
            self.assertIn(expected, sealer_source_guard)
        for path in (
            "platform/tools/platform_candidate_baseline_materializer.py",
            "platform/tools/platform_candidate_baseline_materializer.sh",
            "platform/tools/platform_baseline_artifact_expiry_fallback.py",
            "platform/tools/platform_incident_deploy_baseline.py",
            "platform/tools/platform_candidate_acceptance_handoff.py",
            "platform/tools/platform_candidate_acceptance.py",
            "platform/tools/platform_candidate_baseline.py",
            "platform/tools/platform_playwright_apt_scope.py",
        ):
            self.assertIn(path, sealer_source_guard)
        self.assertIn("exec /usr/bin/env -u BASH_ENV -u ENV /usr/bin/bash --noprofile --norc -euo pipefail", baseline_artifact)
        self.assertIn("materializer=platform/tools/platform_candidate_baseline_materializer.sh", baseline_artifact)
        materializer_guard = baseline_artifact.split('for relative in "$materializer"', 1)[1].split("done", 1)[0]
        self.assertIn('[[ -f "$helper" && ! -L "$helper" ]]', materializer_guard)
        self.assertIn('rev-parse "$TARGET_SHA:$relative"', materializer_guard)
        self.assertIn('hash-object -- "$helper"', materializer_guard)
        self.assertIn('[[ "$actual_blob" = "$expected_blob" ]]', materializer_guard)
        self.assertIn('pipefail "$trusted_source/$materializer"', baseline_artifact)
        self.assertNotIn("<<'PY'", baseline_artifact)
        python_commands = [
            line for line in materializer_shell.splitlines()
            if "/usr/bin/python3 " in line
        ]
        self.assertGreater(len(python_commands), 0)
        self.assertTrue(
            all("/usr/bin/python3 -I -B " in line for line in python_commands),
            python_commands,
        )
        self.assertIn(
            'sys.path.insert(0, str(Path.cwd() / "target-source/platform"))',
            materializer_source,
        )
        self.assertIn(
            '/usr/bin/python3 -I -B "$GITHUB_WORKSPACE/target-source/platform/tools/platform_candidate_baseline_materializer.py"',
            materializer_shell,
        )
        self.assertNotIn("PROD_SSH_", materializer_shell)
        self.assertNotIn("PROD_SSH_", materializer_source)
        self.assertNotIn("PROD_SSH_", sealer)
        self.assertNotIn("environment: production", sealer)
        self.assertIn("actions: read", sealer)
        self.assertIn("contents: read", sealer)
        self.assertLess(len(baseline_artifact), 4_000)
        for expected in (
            "inputs.mode == 'deploy'",
            "github.actor == 'github-actions[bot]'",
            "steps.active-baseline.outputs.source_sha == '3d318f1f52e6f8b8bc0134d33690259881d620fe'",
            "steps.active-baseline.outputs.release_slug == 'gha-50394990144-1-3d318f1f52e6'",
        ):
            self.assertIn(expected, incident_host_check)
        self.assertIn("sudo -n /usr/bin/python3.12 -I -B", incident_host_check)
        self.assertIn(
            "/opt/oldsparky/platform/shared/host-tools/${HOST_TOOLS_SHA}/platform_candidate_acceptance_receipt.py",
            incident_host_check,
        )
        self.assertIn("--expected-source-sha 3d318f1f52e6f8b8bc0134d33690259881d620fe", incident_host_check)
        self.assertIn("--expected-release-slug gha-50394990144-1-3d318f1f52e6", incident_host_check)
        self.assertIn("--expected-run-id 50394990144 --expected-run-attempt 1", incident_host_check)
        self.assertIn("ulimit -f 64", incident_host_check)
        self.assertIn("timeout --signal=TERM --kill-after=2s 45s", incident_host_check)
        self.assertIn('>"$host_proof" 2>/dev/null', incident_host_check)
        self.assertNotIn("GH_TOKEN", incident_host_check)
        self.assertNotIn("GITHUB_OUTPUT", incident_host_check)
        self.assertIn("GH_TOKEN: ${{ github.token }}", incident_proof_create)
        self.assertNotIn("PROD_SSH_KEY", incident_proof_create)
        self.assertIn("AUTODEPLOY_RUN_ID: ${{ inputs.autodeploy_run_id }}", incident_proof_create)
        self.assertIn("AUTODEPLOY_RUN_ATTEMPT: ${{ inputs.autodeploy_run_attempt }}", incident_proof_create)
        for argument in (
            "--host-proof-path", "--output", "--consumer-target-sha",
            "--consumer-run-id", "--consumer-run-attempt",
            "--consumer-security-run-id", "--consumer-security-run-attempt",
            "--consumer-autodeploy-run-id", "--consumer-autodeploy-run-attempt",
            "--host-tools-sha",
        ):
            self.assertIn(argument, incident_proof_create)
        self.assertIn("WORKFLOW_MODE: ${{ inputs.mode }}", incident_proof_create)
        self.assertIn("inputs.mode == 'deploy'", host_capability)
        self.assertIn("steps.verify_incident_deployment_on_host.outcome == 'success'", incident_proof_create)
        self.assertIn("platform-incident-active-baseline-${{ github.run_id }}-${{ github.run_attempt }}", incident_proof_upload)
        self.assertIn("incident-baseline-input.json", incident_proof_upload)
        self.assertIn("retention-days: 1", incident_proof_upload)
        self.assertIn(
            "incident_baseline_proof_artifact_id: ${{ steps.publish_incident_baseline_proof.outputs.artifact-id }}",
            host_capability,
        )
        self.assertIn(
            "incident_baseline_proof_artifact_digest: ${{ steps.publish_incident_baseline_proof.outputs.artifact-digest }}",
            host_capability,
        )
        for expected in (
            "inputs.mode == 'deploy'", "github.actor == 'github-actions[bot]'",
            "needs.host-capability-preflight.outputs.baseline_source_sha == '3d318f1f52e6f8b8bc0134d33690259881d620fe'",
            "needs.host-capability-preflight.outputs.baseline_release_slug == 'gha-50394990144-1-3d318f1f52e6'",
            "needs.host-capability-preflight.outputs.incident_baseline_proof_artifact_id",
            "needs.host-capability-preflight.outputs.incident_baseline_proof_artifact_digest",
        ):
            self.assertIn(expected, incident_proof_verify)
        self.assertLess(
            sealer.index("Authenticate exact incident baseline input proof"),
            sealer.index("Authenticate and materialize the original active baseline artifact"),
        )
        self.assertIn("verify-proof-artifact", incident_proof_verify)
        self.assertIn("--artifact-digest \"$INCIDENT_PROOF_ARTIFACT_DIGEST\"", incident_proof_verify)
        self.assertIn("INCIDENT_BASELINE_PROOF_AUTHENTICATED: ${{ steps.verify_incident_baseline_proof.outputs.authenticated }}", baseline_artifact)
        self.assertIn("INCIDENT_BASELINE_PROOF_SHA256: ${{ steps.verify_incident_baseline_proof.outputs.proof_sha256 }}", baseline_artifact)
        for expected in (
            "workflow_mode != \"deploy\"",
            "value[\"source_sha\"] != deploy_incident_source",
            "value[\"release_slug\"] != deploy_incident_slug",
            "incident_proof_authenticated != \"true\"",
            "exact 3d incident baseline proof is missing or out of scope",
            "deploy_incident_predecessor",
            "incident.get(\"failed_step\") != \"Validate actual-deployment handoff outputs\"",
        ):
            self.assertIn(expected, materializer_source)
        deploy_incident_branch = materializer_shell.split(
            'if [[ "$baseline_deploy_incident" == true ]]; then', 1
        )[1].split('elif [[ "$baseline_p12" == true ]]; then', 1)[0]
        for expected in (
            "jobs?per_page=100&page=1", "Deploy production",
            "Validate actual-deployment handoff outputs",
            "Create exact actual-deployment mode receipt",
            "Upload exact actual-deployment mode receipt",
            "Mark production deployment failed",
            "Mark production deployment successful",
            "Dispatch automatic post-deploy live QA",
            "conclusion"):
            self.assertIn(expected, deploy_incident_branch)
        self.assertNotIn("expired-E-fallback", deploy_incident_branch)
        self.assertIn("run.get(\"conclusion\") != \"failure\"", deploy_incident_branch)
        self.assertIn("required_order = [", deploy_incident_branch)
        self.assertIn("positions != sorted(positions)", deploy_incident_branch)
        self.assertIn("exact 3d incident unexpectedly has post-deploy QA credit", deploy_incident_branch)
        self.assertIn("value.get(\"expired\") is not False", materializer_shell)
        self.assertIn("Exact attested predecessor baseline artifact metadata became unavailable.", materializer_shell)
        self.assertIn("original active baseline artifact API identity is invalid", materializer_shell)
        self.assertIn("3d incident baseline artifact differs from its authenticated proof", materializer_shell)
        self.assertIn("3d incident baseline archive differs from its authenticated proof", materializer_shell)
        self.assertIn("3d incident baseline RELEASE.json differs from its authenticated proof", materializer_shell)
        self.assertIn("failing_jobs != [job]", deploy_incident_branch)
        self.assertIn(
            'step.get("conclusion") in {"cancelled", "timed_out", "action_required"}',
            deploy_incident_branch,
        )
        self.assertIn("exact 3d incident deployment has an unexpected terminal step", deploy_incident_branch)
        self.assertIn("host-capability-preflight.result == 'success'", sealer)
        self.assertIn("needs.candidate-acceptance.result == 'success'", production)

        f39_host_check = _named_step_block(
            host_capability, "Verify exact recovered f39 baseline on the live host"
        )
        f39_proof_create = _named_step_block(
            host_capability, "Create exact f39 baseline input proof"
        )
        f39_proof_upload = _named_step_block(
            host_capability, "Publish exact f39 baseline input proof"
        )
        f39_proof_verify = _named_step_block(
            sealer, "Authenticate exact f39 baseline input proof"
        )
        for expected in (
            "inputs.mode == 'deploy'",
            "github.actor == 'github-actions[bot]'",
            "steps.active-baseline.outputs.source_sha == 'f39fc992c2b7279b4debf162111f9e2db16dad27'",
            "steps.active-baseline.outputs.release_slug == 'gha-50444038280-1-f39fc992c2b7",
        ):
            self.assertIn(expected, f39_host_check)
        self.assertIn("sudo -n /usr/bin/python3.12 -I -B", f39_host_check)
        self.assertIn("--expected-source-sha f39fc992c2b7279b4debf162111f9e2db16dad27", f39_host_check)
        self.assertIn("--expected-release-slug gha-50444038280-1-f39fc992c2b7", f39_host_check)
        self.assertIn("--expected-run-id 50444038280 --expected-run-attempt 1", f39_host_check)
        self.assertIn("ulimit -f 64", f39_host_check)
        self.assertIn("timeout --signal=TERM --kill-after=2s 45s", f39_host_check)
        self.assertNotIn("GH_TOKEN", f39_host_check)
        self.assertNotIn("GITHUB_OUTPUT", f39_host_check)
        self.assertNotIn("PROD_SSH_KEY", f39_proof_create)
        self.assertIn("GH_TOKEN: ${{ github.token }}", f39_proof_create)
        self.assertIn("GITHUB_ACTOR: ${{ github.actor }}", f39_proof_create)
        self.assertIn("steps.verify_f39_active_baseline_on_host.outcome == 'success'", f39_proof_create)
        self.assertIn("create-f39-proof", f39_proof_create)
        self.assertIn("platform-incident-active-baseline-f39-${{ github.run_id }}-${{ github.run_attempt }}", f39_proof_upload)
        self.assertIn("f39-baseline-input.json", f39_proof_upload)
        self.assertIn("retention-days: 1", f39_proof_upload)
        self.assertIn(
            "f39_baseline_proof_artifact_id: ${{ steps.publish_f39_baseline_proof.outputs.artifact-id }}",
            host_capability,
        )
        self.assertIn(
            "f39_baseline_proof_artifact_digest: ${{ format('sha256:{0}', steps.publish_f39_baseline_proof.outputs.artifact-digest) }}",
            host_capability,
        )
        for expected in (
            "inputs.mode == 'deploy'", "github.actor == 'github-actions[bot]'",
            "needs.host-capability-preflight.outputs.baseline_source_sha == 'f39fc992c2b7279b4debf162111f9e2db16dad27'",
            "needs.host-capability-preflight.outputs.baseline_release_slug == 'gha-50444038280-1-f39fc992c2b7'",
            "needs.host-capability-preflight.outputs.f39_baseline_proof_artifact_id",
            "needs.host-capability-preflight.outputs.f39_baseline_proof_artifact_digest",
        ):
            self.assertIn(expected, f39_proof_verify)
        self.assertIn("verify-f39-proof-artifact", f39_proof_verify)
        self.assertIn("--artifact-digest \"$F39_BASELINE_PROOF_ARTIFACT_DIGEST\"", f39_proof_verify)
        self.assertIn(
            "F39_BASELINE_PROOF_ARTIFACT_ID: ${{ needs.host-capability-preflight.outputs.f39_baseline_proof_artifact_id }}",
            f39_proof_verify,
        )
        self.assertIn(
            "F39_BASELINE_PROOF_ARTIFACT_DIGEST: ${{ needs.host-capability-preflight.outputs.f39_baseline_proof_artifact_digest }}",
            f39_proof_verify,
        )
        self.assertNotIn("PROD_SSH_KEY", f39_proof_verify)
        self.assertLess(
            sealer.index("Authenticate exact f39 baseline input proof"),
            sealer.index("Authenticate and materialize the original active baseline artifact"),
        )
        self.assertIn(
            "F39_BASELINE_PROOF_AUTHENTICATED: ${{ steps.verify_f39_baseline_proof.outputs.authenticated }}",
            baseline_artifact,
        )
        self.assertIn(
            "F39_BASELINE_PROOF_SHA256: ${{ steps.verify_f39_baseline_proof.outputs.proof_sha256 }}",
            baseline_artifact,
        )
        self.assertIn('incident.get("actual_deployment_receipt_absent") != "true"', materializer_source)
        self.assertIn("f39_predecessor", materializer_source)
        self.assertIn("f39 incident baseline artifact differs from its authenticated proof", materializer_shell)
        self.assertIn("f39 incident baseline archive differs from its authenticated proof", materializer_shell)
        self.assertIn("f39 incident baseline RELEASE.json differs from its authenticated proof", materializer_shell)
        f39_materialization_branch = materializer_shell.split(
            'elif [[ "$baseline_f39" == true ]]; then', 1
        )[1].split('elif [[ "$baseline_p12" == true ]]; then', 1)[0]
        self.assertIn('run.get("conclusion") != "failure"', f39_materialization_branch)
        self.assertIn('"50444038280", "1", "f39fc992c2b7279b4debf162111f9e2db16dad27"', f39_materialization_branch)
        self.assertIn('"gha-50444038280-1-f39fc992c2b7"', f39_materialization_branch)
        self.assertNotIn("expired-E-fallback", f39_materialization_branch)
        self.assertIn('if [[ "$baseline_p9" == true || "$baseline_deploy_incident" == true || "$baseline_f39" == true || "$baseline_e61" == true || "$baseline_r4ed" == true || "$baseline_rc7" == true || "$baseline_ra8b" == true ]]', materializer_shell)
        self.assertIn("platform-incident-active-baseline-f39", host_capability)
        self.assertIn("platform-incident-active-baseline-f39", sealer)

        ra8b_host = _named_step_block(host_capability, "Verify exact active a8b baseline on the live host")
        ra8b_create = _named_step_block(host_capability, "Create exact a8b predecessor baseline proof")
        ra8b_verify = _named_step_block(sealer, "Authenticate exact a8b predecessor baseline proof")
        for step in (ra8b_host, ra8b_verify):
            self.assertIn("inputs.mode == 'deploy'", step)
            self.assertIn("github.actor == 'github-actions[bot]'", step)
            self.assertIn("a8b599d7ce5c342b7433d5d9e35b3835e6631f9f", step)
            self.assertIn("gha-52417854640-1-a8b599d7ce5c", step)
        self.assertIn("verify-active-release-from-receipts", ra8b_host)
        self.assertIn("--expected-run-id 52417854640 --expected-run-attempt 1", ra8b_host)
        self.assertIn("06f091310f276bcd1cea6a430a3bfad72b49ad74", ra8b_host)
        self.assertNotIn("GH_TOKEN", ra8b_host)
        for step in (ra8b_create, ra8b_verify):
            self.assertNotIn("PROD_SSH_KEY", step)
            self.assertIn("--incident-source-sha a8b599d7ce5c342b7433d5d9e35b3835e6631f9f", step)
            self.assertIn("--consumer-security-run-id", step)
            self.assertIn("--consumer-autodeploy-run-id", step)
        self.assertIn("create-ra8b-proof", ra8b_create)
        self.assertIn("verify-ra8b-proof-artifact", ra8b_verify)
        self.assertIn("18100544651", materializer_shell)
        self.assertIn("RA8B_HOST_DIGESTS", materializer_shell)

        # The host, create and sealer scripts select only exact pairs.
        # c7 and 4ed still require their own host verifier generations.
        shared_host = (incident_baseline.RA8B_PROFILE, incident_baseline.R2A9_PROFILE,
                       incident_baseline.R893_PROFILE)
        shared_proof = (*shared_host, incident_baseline.RC7_PROFILE, incident_baseline.R4ED_PROFILE)
        for anchor, original, profiles in (
            ("recovered_host", ra8b_host, shared_host),
            ("recovered_create", ra8b_create, shared_proof),
            ("recovered_seal", ra8b_verify, shared_proof),
        ):
            self.assertIn(f"run: &{anchor} |", original)
            if anchor != "recovered_seal":
                self.assertIn(f"env: &{anchor}_env", original)
            selector = original.split('case "$ACTIVE_PAIR" in', 1)[1].split("esac", 1)[0]
            self.assertEqual(selector.count(";;"), len(profiles) + 1)
            self.assertIn("*) exit 1 ;;", selector)
            self.assertCountEqual(
                [branch.strip().split(")", 1)[0] for branch in selector.split(";;") if branch.strip()],
                [f"{profile.source_sha}:{profile.release_slug}" for profile in profiles] + ["*"],
            )
            for profile in profiles:
                branch = selector.split(f"{profile.source_sha}:{profile.release_slug})", 1)[1].split(";;", 1)[0]
                self.assertIn(f"profile={profile.name}", branch)
                if anchor == "recovered_host":
                    self.assertIn(f"--expected-source-sha {profile.source_sha}", branch)
                    self.assertIn(f"--expected-release-slug {profile.release_slug}", branch)
                    self.assertIn(f"--expected-run-id {profile.deploy_run_id} --expected-run-attempt 1", branch)
                else:
                    self.assertIn(f"--incident-source-sha {profile.source_sha}", branch)
                    self.assertIn('platform_incident_deploy_baseline.py" "$@"', original)
                    if anchor == "recovered_create":
                        self.assertIn(f"set -- create-{profile.name}-proof ", branch)
                    else:
                        self.assertIn(f"set -- verify-{profile.name}-proof-artifact ", branch)
                        self.assertIn(f"id=${profile.name.upper()}_BASELINE_PROOF_ARTIFACT_ID", branch)
                        self.assertIn(f"digest=${profile.name.upper()}_BASELINE_PROOF_ARTIFACT_DIGEST", branch)

        for profile in shared_proof:
            label = profile.name
            title = label.removeprefix("r")
            host, create, publish = (_named_step_block(host_capability, step) for step in profile.proof_steps)
            verify = _named_step_block(sealer, f"Authenticate exact {title} predecessor baseline proof")
            for step in (host, verify):
                self.assertIn("inputs.mode == 'deploy'", step)
                self.assertIn("github.actor == 'github-actions[bot]'", step)
                self.assertIn(profile.source_sha, step)
                self.assertIn(profile.release_slug, step)
            self.assertNotIn("GH_TOKEN", host)
            self.assertNotIn("PROD_SSH_KEY", create)
            self.assertNotIn("PROD_SSH_KEY", verify)
            if profile is not incident_baseline.RA8B_PROFILE:
                if profile in shared_host:
                    self.assertIn("env: *recovered_host_env", host)
                    self.assertIn("run: *recovered_host", host)
                self.assertIn("env: *recovered_create_env", create)
                self.assertIn("run: *recovered_create", create)
                self.assertIn("run: *recovered_seal", verify)
            self.assertIn("ACTIVE_PAIR: ${{ needs.host-capability-preflight.outputs.baseline_source_sha }}:"
                          "${{ needs.host-capability-preflight.outputs.baseline_release_slug }}", verify)
            self.assertIn(f"steps.verify_{label}_active_baseline_on_host.outcome == 'success'", create)
            self.assertIn(f"steps.create_{label}_baseline_proof.outcome == 'success'", publish)
            self.assertIn(profile.proof_artifact_prefix + "${{ github.run_id }}-${{ github.run_attempt }}", publish)
            self.assertIn(profile.proof_member, publish)
            self.assertIn("retention-days: 1", publish)
            self.assertIn("if-no-files-found: error", publish)
            for field in ("artifact_id", "artifact_digest"):
                self.assertIn(f"needs.host-capability-preflight.outputs.{label}_baseline_proof_{field}", verify)
            for field in ("authenticated", "proof_sha256"):
                self.assertIn(f"steps.verify_{label}_baseline_proof.outputs.{field}", baseline_artifact)
            self.assertNotIn(f"{label.upper()}_BASELINE_PROOF", production)
            self.assertIn(
                f'export {label.upper()}_BASELINE_PROOF_PATH="$RUNNER_TEMP/platform-incident-active-baseline-{label}/'
                f'sealed-{label}-baseline-input.json"', materializer_shell,
            )
            self.assertIn(f"load_{label}_predecessor", materializer_source)
            self.assertIn(f"{label}_first_parent_invalid", materializer_source)
            self.assertIn(f"{title} predecessor baseline artifact differs from its authenticated proof", materializer_shell)
            self.assertIn(f"{title} predecessor baseline archive differs from its authenticated proof", materializer_shell)

        missing = materializer_shell.split('if ! gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/', 1)[1]
        for label, artifact_id in (("r2a9", 18231683674), ("r893", 18399521966)):
            self.assertIn(f'"${label}_release_artifact_id" == {artifact_id}', materializer_shell)
            self.assertIn(f'artifact_id="${label}_release_artifact_id"', materializer_shell)
            refusal = missing.split(f'if [[ "$baseline_{label}" == true ]]; then', 1)[1].split("fi\n", 1)[0]
            self.assertIn("exit 1", refusal)
            self.assertNotIn("fallback", refusal)
            guard = f'if {label}_text == "true":'
            self.assertLess(materializer_shell.index(guard), materializer_shell.index('if value.get("expired") is True:'))
            metadata = materializer_shell.split(guard, 1)[1].split("\nif ", 1)[0]
            self.assertIn(f"pin = {label.upper()}_PROFILE.release_artifact", metadata)
            self.assertIn('value.get("expired") is not False', metadata)
            self.assertIn(f'archive_sha != {label.upper()}_HOST_DIGESTS["archive_sha256"]', materializer_shell)
            self.assertIn(f'release_json_sha != {label.upper()}_HOST_DIGESTS["release_json_sha256"]', materializer_shell)

        for title, source, deploy, verifier in (
            ("c7", "c7ecad385add59c2fcad73e4f60d3a9904c072d7", "52040346712",
             "4114b9641dc9dc285d496c1b00e916a42cb1805e"),
            ("4ed", "4ed8305f2ac9cbb49a105ba18439971bf7450a9c", "50900925906",
             "b8d95133aa44eb9764ffe5cfd792ac25a47e5d9b"),
        ):
            host = _named_step_block(host_capability, f"Verify exact active {title} baseline on the live host")
            verify = _named_step_block(sealer, f"Authenticate exact {title} predecessor baseline proof")
            for step in (host, verify):
                self.assertIn(source, step)
                self.assertIn(f"gha-{deploy}-1-{source[:12]}", step)
            self.assertIn("verify-active-release-from-receipts", host)
            self.assertIn(f"--expected-run-id {deploy} --expected-run-attempt 1", host)
            self.assertIn(verifier, host)
        self.assertIn("original active baseline deployment run is not an allowed producer", materializer_shell)

        e61_host_check = _named_step_block(
            host_capability, "Verify exact active 1e61 baseline on the live host"
        )
        e61_proof_create = _named_step_block(
            host_capability, "Create exact 1e61 predecessor baseline proof"
        )
        e61_proof_upload = _named_step_block(
            host_capability, "Publish exact 1e61 predecessor baseline proof"
        )
        e61_proof_verify = _named_step_block(
            sealer, "Authenticate exact 1e61 predecessor baseline proof"
        )
        sealer_source_guard_position = sealer.index(
            "      - name: Verify trusted sealer source before executing tools\n"
        )
        for executable_step_name in (
            "Authenticate exact incident baseline input proof",
            "Authenticate exact f39 baseline input proof",
            "Authenticate exact 1e61 predecessor baseline proof",
            "Authenticate exact a8b predecessor baseline proof",
            "Authenticate exact 2a9 predecessor baseline proof",
            "Authenticate exact 893 predecessor baseline proof",
            "Authenticate exact c7 predecessor baseline proof",
            "Authenticate exact 4ed predecessor baseline proof",
            "Authenticate and materialize the original active baseline artifact",
        ):
            self.assertLess(
                sealer_source_guard_position,
                sealer.index(f"      - name: {executable_step_name}\n"),
            )
        self.assertIn("verify-proof-artifact", incident_proof_verify)
        self.assertIn("verify-f39-proof-artifact", f39_proof_verify)
        self.assertIn("verify-e61-proof-artifact", e61_proof_verify)
        self.assertIn("exec /usr/bin/env -u BASH_ENV -u ENV /usr/bin/bash --noprofile --norc -euo pipefail", baseline_artifact)
        p_paths = [
            "platform/tools/platform_incident_deploy_baseline.py",
            "platform/tools/platform_candidate_baseline_materializer.py",
            "platform/tools/platform_candidate_baseline_materializer.sh",
            "platform/tools/platform_verify_contract.py",
            "platform/tests/test_platform_verification_contract.py",
            ".github/workflows/platform-production-deploy.yml",
            "platform/tests/test_platform_candidate_workflow_contract.py",
        ]
        p_route = ci_classifier.classify(
            p_paths,
            event="push",
            target_sha="4" * 40,
            branch="dev",
        )
        self.assertEqual(p_route["class"], "full")
        self.assertTrue(p_route["deployable"])
        self.assertFalse(p_route["fallback"])
        recovered_paths = [
            ".github/workflows/platform-production-deploy.yml",
            "platform/docs/deployment-runbook.md",
            "platform/docs/production-architecture.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_candidate_workflow_contract.py",
            "platform/tests/test_platform_incident_deploy_baseline.py",
            "platform/tools/platform_candidate_baseline_materializer.py",
            "platform/tools/platform_candidate_baseline_materializer.sh",
            "platform/tools/platform_incident_deploy_baseline.py",
        ]
        for route in (
            ci_classifier.classify(recovered_paths, event="push", target_sha="5" * 40, branch="dev"),
            ci_classifier.classify_cumulative_baseline_paths(recovered_paths, target_sha="5" * 40),
        ):
            self.assertEqual(route["class"], "full")
            self.assertTrue(route["deployable"])
            self.assertFalse(route["fallback"])
        p2_paths = [
            ".github/workflows/platform-production-deploy.yml",
            "platform/tools/platform_candidate_baseline_materializer.py",
            "platform/tools/platform_candidate_baseline_materializer.sh",
            "platform/tests/test_platform_candidate_workflow_contract.py",
            "platform/tools/platform_verify_contract.py",
            "platform/tests/test_platform_verification_contract.py",
            "platform/tools/platform_test_catalog.py",
            "platform/docs/test-suite-governance.md",
        ]
        p2_route = ci_classifier.classify(
            p2_paths,
            event="push",
            target_sha="5" * 40,
            branch="dev",
        )
        self.assertEqual(p2_route["class"], "full")
        self.assertTrue(p2_route["deployable"])
        self.assertFalse(p2_route["fallback"])
        self.assertIn(
            "host_tools_sha: ${{ needs.build-host-tools.outputs.host_tools_sha }}",
            host_capability,
        )
        self.assertIn(
            "HOST_TOOLS_SHA: ${{ needs.build-host-tools.outputs.host_tools_sha }}",
            host_capability,
        )
        for expected in (
            "inputs.mode == 'deploy'",
            "github.actor == 'github-actions[bot]'",
            "steps.active-baseline.outputs.source_sha == '1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8'",
            "steps.active-baseline.outputs.release_slug == 'gha-50467095394-1-1e61fea42e5d",
        ):
            self.assertIn(expected, e61_host_check)
        self.assertIn("HOST_TOOLS_SHA: ${{ env.HOST_TOOLS_SHA }}", e61_host_check)
        self.assertIn("sudo -n /usr/bin/python3.12 -I -B", e61_host_check)
        self.assertIn(
            "/opt/oldsparky/platform/shared/host-tools/${HOST_TOOLS_SHA}/platform_candidate_acceptance_receipt.py",
            e61_host_check,
        )
        self.assertIn("--expected-source-sha 1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8", e61_host_check)
        self.assertIn("--expected-release-slug gha-50467095394-1-1e61fea42e5d", e61_host_check)
        self.assertIn("--expected-run-id 50467095394 --expected-run-attempt 1", e61_host_check)
        self.assertIn("timeout --signal=TERM --kill-after=2s 45s", e61_host_check)
        self.assertNotIn("GH_TOKEN", e61_host_check)
        self.assertNotIn("GITHUB_OUTPUT", e61_host_check)
        self.assertNotIn("baseline-reconcile", e61_host_check)
        self.assertNotIn("recovery-deploy", e61_host_check)
        self.assertNotIn("PROD_SSH_KEY", e61_proof_create)
        self.assertIn("GH_TOKEN: ${{ github.token }}", e61_proof_create)
        self.assertIn("create-e61-proof", e61_proof_create)
        self.assertIn("--incident-source-sha 1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8", e61_proof_create)
        self.assertIn("--host-tools-sha \"$HOST_TOOLS_SHA\"", e61_proof_create)
        self.assertIn(
            "steps.verify_e61_active_baseline_on_host.outcome == 'success'",
            e61_proof_create,
        )
        self.assertIn("platform-incident-active-baseline-e61-${{ github.run_id }}-${{ github.run_attempt }}", e61_proof_upload)
        self.assertIn("e61-baseline-input.json", e61_proof_upload)
        self.assertIn(
            "path: ${{ runner.temp }}/platform-incident-active-baseline-e61/e61-baseline-input.json",
            e61_proof_upload,
        )
        self.assertIn(
            "steps.create_e61_baseline_proof.outcome == 'success'",
            e61_proof_upload,
        )
        self.assertIn("retention-days: 1", e61_proof_upload)
        self.assertIn(
            "e61_baseline_proof_artifact_id: ${{ steps.publish_e61_baseline_proof.outputs.artifact-id }}",
            host_capability,
        )
        self.assertIn(
            "e61_baseline_proof_artifact_digest: ${{ format('sha256:{0}', steps.publish_e61_baseline_proof.outputs.artifact-digest) }}",
            host_capability,
        )
        for expected in (
            "inputs.mode == 'deploy'",
            "github.actor == 'github-actions[bot]'",
            "needs.host-capability-preflight.outputs.baseline_source_sha == '1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8'",
            "needs.host-capability-preflight.outputs.baseline_release_slug == 'gha-50467095394-1-1e61fea42e5d'",
            "needs.host-capability-preflight.outputs.e61_baseline_proof_artifact_id",
            "needs.host-capability-preflight.outputs.e61_baseline_proof_artifact_digest",
        ):
            self.assertIn(expected, e61_proof_verify)
        self.assertIn("verify-e61-proof-artifact", e61_proof_verify)
        self.assertIn("--incident-source-sha 1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8", e61_proof_verify)
        self.assertIn("--artifact-digest \"$E61_BASELINE_PROOF_ARTIFACT_DIGEST\"", e61_proof_verify)
        self.assertIn("--host-tools-sha \"$HOST_TOOLS_SHA\"", e61_proof_verify)
        self.assertIn("- host-capability-preflight", sealer)
        self.assertIn(
            "HOST_TOOLS_SHA: ${{ needs.host-capability-preflight.outputs.host_tools_sha }}",
            e61_proof_verify,
        )
        self.assertIn(
            "E61_BASELINE_PROOF_ARTIFACT_ID: ${{ needs.host-capability-preflight.outputs.e61_baseline_proof_artifact_id }}",
            e61_proof_verify,
        )
        self.assertIn(
            "E61_BASELINE_PROOF_ARTIFACT_DIGEST: ${{ needs.host-capability-preflight.outputs.e61_baseline_proof_artifact_digest }}",
            e61_proof_verify,
        )
        self.assertNotIn("PROD_SSH_KEY", e61_proof_verify)
        self.assertNotIn("baseline-reconcile", e61_proof_verify)
        self.assertNotIn("recovery-deploy", e61_proof_verify)
        self.assertLess(
            sealer.index("Authenticate exact 1e61 predecessor baseline proof"),
            sealer.index("Authenticate and materialize the original active baseline artifact"),
        )
        active_baseline_validator = _job_block(self.source, "validate-active-baseline")
        self.assertNotIn("E61_BASELINE_PROOF", active_baseline_validator)
        self.assertNotIn("e61_predecessor", active_baseline_validator)
        self.assertNotIn("E61_BASELINE_PROOF", production)
        host_cleanup = _named_step_block(
            host_capability, "Remove host capability verifier material"
        )
        sealer_cleanup = _named_step_block(
            sealer, "Remove temporary candidate sealer material"
        )
        self.assertNotIn("RA8B_BASELINE_PROOF", active_baseline_validator)
        self.assertNotIn("R2A9_BASELINE_PROOF", active_baseline_validator)
        self.assertNotIn("R893_BASELINE_PROOF", active_baseline_validator)
        for cleanup in (host_cleanup, sealer_cleanup):
            self.assertIn("for profile in ra8b r2a9 r893 rc7 r4ed e61; do", cleanup)
            self.assertIn('proof_dir="$RUNNER_TEMP/platform-incident-active-baseline-$profile"', cleanup)
            self.assertIn("sealed-$profile-baseline-input.json", cleanup)
            self.assertIn('test -d "$proof_dir" && test ! -L "$proof_dir"', cleanup)
            self.assertIn('rmdir -- "$proof_dir"', cleanup)
            self.assertIn('test ! -e "$proof_dir" && test ! -L "$proof_dir"', cleanup)
        self.assertIn('host-readonly-proof.json "$profile-baseline-input.json"', host_cleanup)
        self.assertIn(
            "E61_BASELINE_PROOF_AUTHENTICATED: ${{ steps.verify_e61_baseline_proof.outputs.authenticated }}",
            baseline_artifact,
        )
        self.assertIn(
            "E61_BASELINE_PROOF_SHA256: ${{ steps.verify_e61_baseline_proof.outputs.proof_sha256 }}",
            baseline_artifact,
        )
        self.assertIn("E61_INCIDENT_KEYS", materializer_source)
        self.assertIn("verifier_host_tools_sha\") != host_tools_sha", materializer_source)
        self.assertIn('incident.get("host_tools_sha") != "5bb288d96229b04415ebce99ecc2f91b137e5fb8"', materializer_source)
        self.assertIn(
            'is_e61 = value["source_sha"] == e61_source or value["release_slug"] == e61_slug',
            materializer_source,
        )
        self.assertIn("e61 predecessor baseline artifact differs from its authenticated proof", materializer_shell)
        self.assertIn("1e61 predecessor baseline archive differs from its authenticated proof", materializer_shell)
        self.assertIn("1e61 predecessor baseline RELEASE.json differs from its authenticated proof", materializer_shell)
        self.assertIn('value.get("digest") != expected_e61_digest', materializer_shell)
        self.assertIn('value.get("expired") is not False', materializer_shell)
        self.assertIn('if f39_text == "true" or e61_text == "true":', materializer_shell)
        self.assertIn('raise SystemExit("attested predecessor baseline artifact is expired")', materializer_shell)
        e61_materialization_branch = materializer_shell.split(
            'elif [[ "$baseline_e61" == true ]]; then', 1
        )[1].split('elif [[ "$baseline_p12" == true ]]; then', 1)[0]
        self.assertIn('run.get("conclusion") != "failure"', e61_materialization_branch)
        self.assertIn('"50467095394", "1", "1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8"', e61_materialization_branch)
        self.assertIn('"gha-50467095394-1-1e61fea42e5d", "17301317550"', e61_materialization_branch)
        self.assertNotIn("expired-E-fallback", e61_materialization_branch)

        deployment_runbook = (REPOSITORY_ROOT / "platform/docs/deployment-runbook.md").read_text(
            encoding="utf-8"
        )
        for expected in (
            "### Exact f39 recovered-deploy baseline attribution",
            "50444038280/1",
            "Run production preflight or deployment",
            "actual-deployment receipt",
            "no deploy-success or QA credit",
            "never manually dispatch production",
        ):
            self.assertIn(expected, deployment_runbook)

        materializer_ast = ast.parse(materializer_source)
        f39_branch_ast = next(
            node for node in materializer_ast.body
            if isinstance(node, ast.If)
            and any(isinstance(child, ast.Name) and child.id == "is_f39"
                    for child in ast.walk(node.test))
        )
        f39_key_assignment = next(
            node for node in f39_branch_ast.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "incident_keys"
                    for target in node.targets)
        )
        self.assertEqual(ast.literal_eval(f39_key_assignment.value), incident_baseline.F39_INCIDENT_KEYS)
        self.assertEqual(len(incident_baseline.F39_INCIDENT_KEYS), 51)
        incident_keys = {
            "source_sha", "release_slug", "deploy_run_id", "deploy_run_attempt",
            "failed_job_id", "failed_step", "security_run_id", "security_run_attempt",
            "classifier_manifest_digest", "backup_run_id", "backup_run_attempt",
            "backup_artifact_id", "backup_artifact_digest", "backup_receipt_sha256",
            "autodeploy_run_id", "autodeploy_run_attempt", "release_artifact_id",
            "release_artifact_digest", "release_archive_sha256", "release_json_sha256",
            "actual_receipt_artifact_id", "actual_receipt_artifact_digest",
            "actual_receipt_sha256", "host_tools_sha", "host_tools_handoff_artifact_id",
            "host_tools_handoff_artifact_digest", "host_readonly_output_sha256",
        }
        incident_identity = {key: "1" for key in incident_keys}
        incident_identity.update({
            "source_sha": "3d318f1f52e6f8b8bc0134d33690259881d620fe",
            "release_slug": "gha-50394990144-1-3d318f1f52e6",
            "deploy_run_id": "50394990144",
            "deploy_run_attempt": "1",
            "failed_job_id": "155487104352",
            "failed_step": "Validate actual-deployment handoff outputs",
            "security_run_id": "50392475877",
            "security_run_attempt": "1",
            "classifier_manifest_digest": "a" * 64,
            "backup_run_id": "50394432119",
            "backup_run_attempt": "1",
            "backup_artifact_id": "17270630933",
            "backup_artifact_digest": "sha256:" + "b" * 64,
            "backup_receipt_sha256": "c" * 64,
            "autodeploy_run_id": "50394378082",
            "autodeploy_run_attempt": "1",
            "release_artifact_id": "17269113588",
            "release_artifact_digest": "sha256:9a27caf9d4f90e19ab2591764bf5eaee439278cd3932030eedf9210213b31f1b",
            "release_archive_sha256": "d" * 64,
            "release_json_sha256": "e" * 64,
            "actual_receipt_artifact_id": "17271470680",
            "actual_receipt_artifact_digest": "sha256:8f40fa5ff1c8a9f0947c254e81cbbb727312a40ea67f3cbe1126e7eac0f005ee",
            "actual_receipt_sha256": "f" * 64,
            "host_tools_sha": "5bb288d96229b04415ebce99ecc2f91b137e5fb8",
            "host_tools_handoff_artifact_id": "17270687205",
            "host_tools_handoff_artifact_digest": "sha256:" + "1" * 64,
            "host_readonly_output_sha256": "2" * 64,
        })
        target_sha = "4" * 40
        consumer = {
            "target_sha": target_sha,
            "deploy_run_id": "900001",
            "deploy_run_attempt": "1",
            "security_run_id": "900002",
            "security_run_attempt": "1",
            "autodeploy_run_id": "900003",
            "autodeploy_run_attempt": "1",
        }
        active_identity = {
            "schema": 1,
            "source_sha": incident_identity["source_sha"],
            "release_slug": incident_identity["release_slug"],
            "release_json_sha256": incident_identity["release_json_sha256"],
            "current_link_dev": 1,
            "current_link_ino": 2,
            "release_dev": 1,
            "release_ino": 3,
            "pending_operation": False,
        }
        canonical_proof = (
            json.dumps(
                {
                    "schema": 1,
                    "kind": "platform-incident-active-baseline-input",
                    "purpose": "baseline_artifact_authentication_only",
                    "consumer": consumer,
                    "incident": incident_identity,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("ascii")
        f39_incident_keys = set(incident_baseline.F39_INCIDENT_KEYS)
        f39_identity = {key: "1" for key in f39_incident_keys}
        f39_identity.update({
            "source_sha": "f39fc992c2b7279b4debf162111f9e2db16dad27",
            "release_slug": "gha-50444038280-1-f39fc992c2b7",
            "deploy_run_id": "50444038280",
            "deploy_run_attempt": "1",
            "failed_job_id": "155649688829",
            "failed_step": "Run production preflight or deployment",
            "security_run_id": "50442532009",
            "security_run_attempt": "1",
            "classifier_manifest_digest": "a" * 64,
            "backup_run_id": "50443646828",
            "backup_run_attempt": "1",
            "backup_artifact_id": "17291343438",
            "backup_artifact_digest": "sha256:e09f26d9c7d39fdef81f88c8d9846b440b5e2b8ea34d28474f4216d6c81dffd5",
            "backup_receipt_sha256": "b" * 64,
            "autodeploy_run_id": "50443609126",
            "autodeploy_run_attempt": "1",
            "release_artifact_id": "17292002078",
            "release_artifact_digest": "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f",
            "release_archive_sha256": "c" * 64,
            "release_json_sha256": "e" * 64,
            "target_acceptance_artifact_id": "17291794008",
            "target_acceptance_artifact_digest": "sha256:1cd22bdf5802ad46f11943e361f54794e1df8a4eb2bfc566d32a1df813d2038f",
            "baseline_acceptance_artifact_id": "17292097744",
            "baseline_acceptance_artifact_digest": "sha256:2a174116ee8afa3e32409cc0b12881c08ce9476f8b63f5c911567a3bd56107ae",
            "candidate_handoff_artifact_id": "17291638634",
            "candidate_handoff_artifact_digest": "sha256:5fc47ce4ed4549ce710457e707f253334fa709afc118d750ed3f48d61a534100",
            "actual_deployment_receipt_absent": "true",
            "host_tools_sha": incident_baseline.F39_PROFILE.incident_host_tools_sha,
            "host_tools_handoff_artifact_id": "17292250779",
            "host_tools_handoff_artifact_digest": "sha256:766f80e6afb4c611df831a1d4754068f32ec4a27bc296af7dbffe456b55a34ff",
            "previous_source_sha": "9ba1ff0dd89f4bcd3dc12f8899d7b6b56f55bc25",
            "previous_release_slug": "gha-50434620524-1-9ba1ff0dd89f",
            "host_readonly_output_sha256": "f" * 64,
        })
        f39_canonical_proof = (
            json.dumps(
                {
                    "schema": 1,
                    "kind": "platform-incident-active-baseline-f39-input",
                    "purpose": "baseline_artifact_authentication_only",
                    "consumer": consumer,
                    "incident": f39_identity,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("ascii")
        f39_active_identity = {
            "schema": 1,
            "source_sha": f39_identity["source_sha"],
            "release_slug": f39_identity["release_slug"],
            "release_json_sha256": f39_identity["release_json_sha256"],
            "current_link_dev": 1,
            "current_link_ino": 22,
            "release_dev": 1,
            "release_ino": 33,
            "pending_operation": False,
        }
        e61_identity = {key: "1" for key in incident_baseline.E61_INCIDENT_KEYS}
        e61_release_json_sha256 = "e" * 64
        e61_identity.update({
            "source_sha": "1e61fea42e5dc92bae6f8b101ec3bfa0eef654a8",
            "release_slug": "gha-50467095394-1-1e61fea42e5d",
            "deploy_run_id": "50467095394",
            "deploy_run_attempt": "1",
            "failed_job_id": "155721663778",
            "failed_step": "Run production preflight or deployment",
            "security_run_id": "50465751540",
            "security_run_attempt": "1",
            "autodeploy_run_id": "50466921065",
            "autodeploy_run_attempt": "1",
            "backup_run_id": "50466948046",
            "backup_run_attempt": "1",
            "backup_artifact_id": "17301895087",
            "backup_artifact_digest": "sha256:ef21d7d85f9f99cd88371cfbf1b3716e0a603987e0f8fc1309ebac9de1565ac1",
            "release_artifact_id": "17301317550",
            "release_artifact_digest": "sha256:7c910014aef08291569a91c51a0aaa9390bd2a75c68d8c8f458f052b70887623",
            "release_archive_sha256": "d" * 64,
            "release_json_sha256": e61_release_json_sha256,
            "actual_deployment_receipt_absent": "true",
            "host_tools_sha": "5bb288d96229b04415ebce99ecc2f91b137e5fb8",
            "verifier_host_tools_sha": "c" * 40,
            "f39_baseline_proof_artifact_id": "17301352546",
            "f39_baseline_proof_artifact_digest": "sha256:67db72c6a06c384ddb7dd361764c764fda748f4d0dae71da30a50f778b15de29",
            "previous_source_sha": "f39fc992c2b7279b4debf162111f9e2db16dad27",
            "previous_release_slug": "gha-50444038280-1-f39fc992c2b7",
            "previous_release_artifact_id": "17292002078",
            "previous_release_artifact_digest": "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f",
            "host_readonly_output_sha256": "f" * 64,
        })
        e61_canonical_proof = (
            json.dumps(
                {
                    "schema": 1,
                    "kind": "platform-incident-active-baseline-e61-input",
                    "purpose": "baseline_artifact_authentication_only",
                    "consumer": consumer,
                    "incident": e61_identity,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("ascii")
        e61_active_identity = {
            "schema": 1,
            "source_sha": e61_identity["source_sha"],
            "release_slug": e61_identity["release_slug"],
            "release_json_sha256": e61_release_json_sha256,
            "current_link_dev": 1,
            "current_link_ino": 44,
            "release_dev": 1,
            "release_ino": 55,
            "pending_operation": False,
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            work = Path(temp_dir)
            source_root = work / "target-source"
            source_root.mkdir()
            (source_root / "platform").symlink_to(
                REPOSITORY_ROOT / "platform", target_is_directory=True
            )
            proof_path = work / "proof.json"
            proof_path.write_bytes(canonical_proof)
            proof_path.chmod(0o600)
            f39_proof_path = work / "f39-proof.json"
            e61_proof_path = work / "e61-proof.json"
            output_path = work / "github-output"
            output_path.touch(mode=0o600)

            def run_materializer(
                *,
                mode: str = "deploy",
                authenticated: str = "true",
                supplied_target: str = target_sha,
                proof_sha: str | None = None,
                active: dict[str, object] | None = None,
                proof_bytes: bytes = canonical_proof,
                f39_authenticated: str = "",
                f39_proof_sha: str | None = None,
                f39_proof_bytes: bytes | None = None,
                e61_authenticated: str = "",
                e61_proof_sha: str | None = None,
                e61_proof_bytes: bytes | None = None,
                current_host_tools_sha: str | None = None,
            ) -> subprocess.CompletedProcess[str]:
                proof_path.write_bytes(proof_bytes)
                proof_path.chmod(0o600)
                if f39_proof_bytes is None:
                    f39_proof_path.unlink(missing_ok=True)
                else:
                    f39_proof_path.write_bytes(f39_proof_bytes)
                    f39_proof_path.chmod(0o600)
                if e61_proof_bytes is None:
                    e61_proof_path.unlink(missing_ok=True)
                else:
                    e61_proof_path.write_bytes(e61_proof_bytes)
                    e61_proof_path.chmod(0o600)
                output_path.write_text("", encoding="utf-8")
                current_active = active if active is not None else active_identity
                args = [
                    "/usr/bin/python3",
                    "-I",
                    "-B",
                    str(source_root / "platform/tools/platform_candidate_baseline_materializer.py"),
                    json.dumps(current_active, sort_keys=True, separators=(",", ":")),
                    str(output_path),
                    mode,
                    str(proof_path),
                    authenticated,
                    proof_sha or hashlib.sha256(canonical_proof).hexdigest(),
                    supplied_target,
                    consumer["deploy_run_id"],
                    consumer["deploy_run_attempt"],
                    consumer["security_run_id"],
                    consumer["security_run_attempt"],
                    consumer["autodeploy_run_id"],
                    consumer["autodeploy_run_attempt"],
                    current_host_tools_sha or incident_identity["host_tools_sha"],
                    str(f39_proof_path),
                    f39_authenticated,
                    f39_proof_sha or (
                        hashlib.sha256(f39_canonical_proof).hexdigest()
                        if f39_proof_bytes is not None else ""
                    ),
                    str(e61_proof_path),
                    e61_authenticated,
                    e61_proof_sha or (
                        hashlib.sha256(e61_canonical_proof).hexdigest()
                        if e61_proof_bytes is not None else ""
                    ),
                ]
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "BASELINE_PREDECESSOR_PROOF_JSON": "",
                    "P12_PREDECESSOR_RECOVERY_BINDING_JSON": "",
                    "PYTHONDONTWRITEBYTECODE": "1",
                }
                return subprocess.run(
                    args,
                    cwd=work,
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )

            accepted = run_materializer()
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            selected_outputs = dict(
                line.split("=", 1) for line in output_path.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(selected_outputs["deploy_incident_predecessor"], "true")
            self.assertEqual(selected_outputs["f39_predecessor"], "false")
            self.assertEqual(selected_outputs["incident_release_artifact_id"], "17269113588")
            self.assertEqual(selected_outputs["incident_failed_step"], "Validate actual-deployment handoff outputs")
            self.assertNotIn("host_readonly_output_sha256", selected_outputs)
            self.assertNotIn(canonical_proof.decode("ascii"), output_path.read_text(encoding="utf-8"))
            invalid_active = dict(active_identity, release_slug="gha-50394990145-1-3d318f1f52e6")
            for label, kwargs in (
                ("wrong mode", {"mode": "baseline-reconcile"}),
                ("missing authentication", {"authenticated": "false"}),
                ("wrong target binding", {"supplied_target": "5" * 40}),
                ("wrong proof digest", {"proof_sha": "0" * 64}),
                ("partial incident identity", {"active": invalid_active}),
                ("changed authenticated proof", {"proof_bytes": canonical_proof + b" "}),
            ):
                with self.subTest(incident_materializer=label):
                    refused = run_materializer(**kwargs)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertEqual(output_path.read_text(encoding="utf-8"), "")

            f39_accepted = run_materializer(
                active=f39_active_identity,
                f39_authenticated="true",
                f39_proof_bytes=f39_canonical_proof,
                current_host_tools_sha=HOST_TOOLS_SOURCE_SHA,
            )
            self.assertEqual(f39_accepted.returncode, 0, f39_accepted.stderr)
            f39_outputs = dict(
                line.split("=", 1) for line in output_path.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(f39_outputs["f39_predecessor"], "true")
            self.assertEqual(f39_outputs["f39_release_artifact_id"], "17292002078")
            self.assertEqual(
                f39_outputs["f39_release_artifact_digest"],
                "sha256:4513a2bef1959d442c10dfa91c7d87107adfd9f9cfbe310bbcba97309db1fb5f",
            )
            self.assertNotIn("operation_id", output_path.read_text(encoding="utf-8"))
            f39_partial_active = dict(
                f39_active_identity,
                source_sha="f39fc992c2b7279b4debf162111f9e2db16dad20",
            )
            for label, kwargs in (
                ("wrong mode", {"mode": "baseline-reconcile"}),
                ("missing authentication", {"f39_authenticated": "false"}),
                ("wrong target binding", {"supplied_target": "5" * 40}),
                ("wrong proof digest", {"f39_proof_sha": "0" * 64}),
                ("partial incident identity", {"active": f39_partial_active}),
                ("changed authenticated proof", {"f39_proof_bytes": f39_canonical_proof + b" "}),
            ):
                with self.subTest(f39_materializer=label):
                    invalid_f39 = {
                        "active": f39_active_identity,
                        "f39_authenticated": "true",
                        "f39_proof_bytes": f39_canonical_proof,
                        "current_host_tools_sha": HOST_TOOLS_SOURCE_SHA,
                    }
                    invalid_f39.update(kwargs)
                    refused = run_materializer(**invalid_f39)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertEqual(output_path.read_text(encoding="utf-8"), "")

            e61_accepted = run_materializer(
                active=e61_active_identity,
                e61_authenticated="true",
                e61_proof_bytes=e61_canonical_proof,
                current_host_tools_sha="c" * 40,
            )
            self.assertEqual(e61_accepted.returncode, 0, e61_accepted.stderr)
            e61_outputs = dict(
                line.split("=", 1) for line in output_path.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(e61_outputs["e61_predecessor"], "true")
            self.assertEqual(e61_outputs["e61_release_artifact_id"], "17301317550")
            self.assertEqual(
                e61_outputs["e61_release_artifact_digest"],
                "sha256:7c910014aef08291569a91c51a0aaa9390bd2a75c68d8c8f458f052b70887623",
            )
            self.assertEqual(e61_outputs["e61_release_archive_sha256"], "d" * 64)
            self.assertEqual(e61_outputs["e61_release_json_sha256"], e61_release_json_sha256)
            self.assertNotIn("host_tools_sha", e61_outputs)
            self.assertNotIn("workflow_conclusion_attested", e61_outputs)
            self.assertNotIn("qa", " ".join(e61_outputs).lower())
            self.assertNotIn("operation_id", output_path.read_text(encoding="utf-8"))

            e61_partial_active = dict(
                e61_active_identity,
                release_slug="gha-50467095394-2-1e61fea42e5d",
            )
            wrong_verifier_identity = dict(e61_identity, verifier_host_tools_sha="5bb288d96229b04415ebce99ecc2f91b137e5fb8")
            wrong_verifier_proof = (
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "platform-incident-active-baseline-e61-input",
                        "purpose": "baseline_artifact_authentication_only",
                        "consumer": consumer,
                        "incident": wrong_verifier_identity,
                    },
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("ascii")
            wrong_release_identity = dict(e61_identity, release_artifact_id="17301317551")
            wrong_release_proof = (
                json.dumps(
                    {
                        "schema": 1,
                        "kind": "platform-incident-active-baseline-e61-input",
                        "purpose": "baseline_artifact_authentication_only",
                        "consumer": consumer,
                        "incident": wrong_release_identity,
                    },
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("ascii")
            for label, kwargs in (
                ("wrong mode", {"mode": "baseline-reconcile"}),
                ("recovery mode", {"mode": "recovery-deploy"}),
                ("missing authentication", {"e61_authenticated": "false"}),
                ("wrong target binding", {"supplied_target": "5" * 40}),
                ("wrong proof digest", {"e61_proof_sha": "0" * 64}),
                ("partial source-slug tuple", {"active": e61_partial_active}),
                (
                    "wrong installed C verifier pin",
                    {
                        "e61_proof_bytes": wrong_verifier_proof,
                        "e61_proof_sha": hashlib.sha256(wrong_verifier_proof).hexdigest(),
                        "e61_authenticated": "true",
                    },
                ),
                (
                    "wrong release artifact identity",
                    {
                        "e61_proof_bytes": wrong_release_proof,
                        "e61_proof_sha": hashlib.sha256(wrong_release_proof).hexdigest(),
                        "e61_authenticated": "true",
                    },
                ),
                ("changed authenticated proof", {"e61_proof_bytes": e61_canonical_proof + b" "}),
            ):
                with self.subTest(e61_materializer=label):
                    invalid_e61 = {
                        "active": e61_active_identity,
                        "e61_authenticated": "true",
                        "e61_proof_bytes": e61_canonical_proof,
                        "current_host_tools_sha": "c" * 40,
                    }
                    invalid_e61.update(kwargs)
                    refused = run_materializer(**invalid_e61)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertEqual(output_path.read_text(encoding="utf-8"), "")

        producer_source = (
            REPOSITORY_ROOT / "platform/tools/platform_candidate_acceptance.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "archive_copy, checksum = _acceptance_staging_paths(root, args.release_slug)",
            producer_source,
        )
        self.assertIn("_validate_staged_release_artifact(", producer_source)
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "candidate-acceptance-work"
            root.mkdir(mode=0o700)
            archive_copy, checksum = candidate_acceptance._acceptance_staging_paths(
                root, "gha-47127117439-1-c6ed5725c40f"
            )
            app = root / "app"
            app.mkdir(mode=0o700)
            archive_copy.write_bytes(b"candidate release archive")
            checksum.write_text(f"{'0' * 64}  {archive_copy.name}\n", encoding="ascii")
            self.assertEqual(
                checksum,
                archive_copy.with_name(f"{archive_copy.name}.sha256"),
            )
            self.assertTrue(archive_copy.is_file())
            self.assertTrue(checksum.is_file())
            self.assertEqual(
                checksum.read_text(encoding="ascii"),
                f"{'0' * 64}  {archive_copy.name}\n",
            )

            for failed_phase in ("verify", "extract"):
                with self.subTest(failed_phase=failed_phase):
                    calls: list[list[str]] = []

                    def run(command: list[str], **_kwargs: object) -> None:
                        calls.append(command)
                        is_validator = command[:4] == ["sudo", "-n", "/usr/bin/python3", "-I"]
                        is_extract = "--extract-to" in command
                        if is_validator and (
                            (failed_phase == "verify" and not is_extract)
                            or (failed_phase == "extract" and is_extract)
                        ):
                            raise candidate_acceptance.subprocess.CalledProcessError(
                                1, command
                            )

                    with mock.patch.object(
                        candidate_acceptance.subprocess, "run", side_effect=run
                    ):
                        with self.assertRaises(
                            candidate_acceptance.subprocess.CalledProcessError
                        ):
                            candidate_acceptance._validate_staged_release_artifact(
                                root=root,
                                archive_copy=archive_copy,
                                checksum=checksum,
                                app=app,
                                validator=Path(
                                    "/tools/platform_validate_release_artifact.py"
                                ),
                                release_slug="gha-47127117439-1-c6ed5725c40f",
                                expected_source_sha=(
                                    "c6ed5725c40f997b8aadf3af9303dddb6f2813b2"
                                ),
                                owner=1234,
                                group=1234,
                            )

                    self.assertEqual(calls[0][:4], ["sudo", "-n", "chown", "root:root"])
                    self.assertEqual(
                        calls[0][4:],
                        [str(root), str(archive_copy), str(checksum), str(app)],
                    )
                    validator_calls = [
                        command
                        for command in calls
                        if command[:4] == ["sudo", "-n", "/usr/bin/python3", "-I"]
                    ]
                    self.assertEqual(len(validator_calls), 1 if failed_phase == "verify" else 2)
                    for command in validator_calls:
                        self.assertEqual(command[command.index("--artifact") + 1], str(archive_copy))
                        self.assertEqual(command[command.index("--checksum") + 1], str(checksum))
                    self.assertEqual(calls[-2], ["sudo", "-n", "chown", "1234:1234", str(root)])
                    self.assertEqual(calls[-1], ["sudo", "-n", "chown", "-R", "1234:1234", str(app)])

        # P12 was a failed deploy attempt. Its predecessor eligibility comes
        # only from exact failed-attempt artifacts plus the signed retirement
        # receipt and three-member evidence copy.
        p12 = p12_attestation
        active = dict(
            live_identity,
            source_sha=p12.P12_SOURCE_SHA,
            release_slug=p12.P12_RELEASE_SLUG,
            release_json_sha256=p12.P12_RELEASE_JSON_SHA256,
            release_dev=p12.P12_RELEASE_DIR_DEV,
            release_ino=p12.P12_RELEASE_DIR_INO,
        )
        self.assertEqual(p12.classify_predecessor_identity(active), "p12")
        p12.validate_live_identity(active)
        partial = dict(active, release_slug=p12.P12_RELEASE_SLUG + "x")
        with self.assertRaises(ValueError):
            p12.classify_predecessor_identity(partial)

        workflow = {"id": p12.P12_DEPLOY_WORKFLOW_ID, "name": "Platform production deploy",
                    "path": ".github/workflows/platform-production-deploy.yml"}
        run = {
            "id": int(p12.P12_RUN_ID), "run_attempt": int(p12.P12_RUN_ATTEMPT),
            "workflow_id": p12.P12_DEPLOY_WORKFLOW_ID, "path": workflow["path"],
            "name": "Platform production deploy", "display_title": "Platform production deploy",
            "head_sha": p12.P12_SOURCE_SHA, "head_branch": "dev", "event": "workflow_dispatch",
            "status": "completed", "conclusion": "failure",
            "html_url": f"https://github.com/StrayForest/old_sparky/actions/runs/{p12.P12_RUN_ID}",
            "repository": {"full_name": "StrayForest/old_sparky", "name": "old_sparky",
                           "owner": {"login": "StrayForest"}},
        }
        jobs = []
        for job_id, (job_name, conclusion) in p12.P12_DEPLOY_JOBS.items():
            row = {"id": job_id, "name": job_name, "run_id": int(p12.P12_RUN_ID),
                   "run_attempt": int(p12.P12_RUN_ATTEMPT), "head_sha": p12.P12_SOURCE_SHA,
                   "status": "completed", "conclusion": conclusion}
            if job_id == p12.P12_FAILED_DEPLOY_JOB_ID:
                row["steps"] = [{"name": p12.P12_FAILED_DEPLOY_STEP, "status": "completed", "conclusion": "failure"}]
            jobs.append(row)
        jobs_payload = {"total_count": len(jobs), "jobs": jobs}
        attempt_url = f"https://github.com/StrayForest/old_sparky/actions/runs/{p12.P12_RUN_ID}/attempts/1"
        statuses = [{
            "context": "platform-production-deploy", "state": "failure", "target_url": attempt_url,
            "description": "Production deployment failed",
            "created_at": "2026-12-17T02:12:00Z", "updated_at": "2026-12-17T02:12:00Z",
            "creator": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
        }]
        artifacts = [{
            "id": spec["id"], "name": name, "digest": spec["digest"],
            "size_in_bytes": spec["size"], "expired": False,
            "workflow_run": {"id": int(p12.P12_RUN_ID), "head_sha": p12.P12_SOURCE_SHA,
                             "head_branch": "dev", "run_attempt": 1},
        } for name, spec in p12.P12_ARTIFACTS.items()]
        artifacts_payload = {"total_count": len(artifacts), "artifacts": artifacts}
        producer = p12.validate_p12_deployment_producer(
            workflow, run, jobs_payload, statuses, artifacts_payload
        )
        self.assertEqual(producer["status"], "failure")
        self.assertIs(producer["workflow_conclusion_attested"], False)
        for bad in (
            dict(run, conclusion="success"),
            dict(run, run_attempt=2),
        ):
            with self.assertRaises(ValueError):
                p12.validate_p12_deployment_producer(workflow, bad, jobs_payload, statuses, artifacts_payload)
        bad_jobs = json.loads(json.dumps(jobs_payload))
        next(job for job in bad_jobs["jobs"] if job["id"] == p12.P12_FAILED_DEPLOY_JOB_ID)["steps"].append(
            {"name": "unexpected failure", "status": "completed", "conclusion": "failure"}
        )
        with self.assertRaises(ValueError):
            p12.validate_p12_deployment_producer(workflow, run, bad_jobs, statuses, artifacts_payload)
        bad_artifacts = json.loads(json.dumps(artifacts_payload))
        bad_artifacts["artifacts"][0]["digest"] = "sha256:" + "0" * 64
        with self.assertRaises(ValueError):
            p12.validate_p12_deployment_producer(workflow, run, jobs_payload, statuses, bad_artifacts)
        actual_deployment = json.loads(json.dumps(artifacts_payload))
        actual_deployment["artifacts"].append({
            "id": 99009, "name": f"platform-actual-deployment-{p12.P12_RUN_ID}-{p12.P12_RUN_ATTEMPT}",
            "digest": "sha256:" + "9" * 64, "size_in_bytes": 1, "expired": False,
            "workflow_run": {"id": int(p12.P12_RUN_ID), "head_sha": p12.P12_SOURCE_SHA,
                             "head_branch": "dev", "run_attempt": 1},
        })
        actual_deployment["total_count"] = len(actual_deployment["artifacts"])
        with self.assertRaises(ValueError):
            p12.validate_p12_deployment_producer(workflow, run, jobs_payload, statuses, actual_deployment)

        def zip_members(values: dict[str, bytes]) -> bytes:
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
                for name, payload in values.items():
                    info = zipfile.ZipInfo(name)
                    info.create_system = 3
                    info.external_attr = (stat.S_IFREG | 0o600) << 16
                    archive.writestr(info, payload)
            return output.getvalue()

        manifest_raw = json.dumps({
            "source_git_commit": p12.P12_SOURCE_SHA,
            "release_slug": p12.P12_RELEASE_SLUG,
        }, sort_keys=True, separators=(",", ":")).encode("ascii")
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        tar_buffer = io.BytesIO()
        with tarfile.open(fileobj=tar_buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo(f"{p12.P12_RELEASE_SLUG}/RELEASE.json")
            info.size = len(manifest_raw)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(manifest_raw))
        release_tar = tar_buffer.getvalue()
        release_sha = hashlib.sha256(release_tar).hexdigest()
        archive_name = f"{p12.P12_RELEASE_SLUG}.tar.gz"
        release_artifact = zip_members({
            archive_name: release_tar,
            f"{archive_name}.sha256": f"{release_sha}  {archive_name}\n".encode("ascii"),
            "RELEASE.provenance.json": json.dumps({
                "schema": 1, "artifact_file": archive_name,
                "artifact_sha256": release_sha, "source_git_commit": p12.P12_SOURCE_SHA,
            }, sort_keys=True, separators=(",", ":")).encode("ascii"),
        })
        candidate_gate = b"synthetic candidate receipt"
        baseline_gate = b"synthetic baseline receipt"
        compatibility = b"synthetic compatibility receipt"
        candidate_artifact = zip_members({"gate-receipt.json": candidate_gate})
        baseline_artifact = zip_members({
            "gate-receipt.json": baseline_gate,
            "compatibility-receipt.json": compatibility,
        })
        source_zips = {
            f"platform-release-artifact-{p12.P12_RUN_ID}-{p12.P12_RUN_ATTEMPT}.zip": release_artifact,
            f"platform-candidate-acceptance-{p12.P12_RUN_ID}-{p12.P12_RUN_ATTEMPT}.zip": candidate_artifact,
            f"platform-baseline-candidate-acceptance-{p12.P12_RUN_ID}-{p12.P12_RUN_ATTEMPT}.zip": baseline_artifact,
        }
        patched_artifacts = {
            name.removesuffix(".zip"): {
                "id": index + 9000,
                "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
            }
            for index, (name, payload) in enumerate(source_zips.items())
        }
        with (
            mock.patch.object(p12, "P12_ARTIFACTS", patched_artifacts),
            mock.patch.object(p12, "P12_ARCHIVE_SHA256", release_sha),
            mock.patch.object(p12, "P12_RELEASE_JSON_SHA256", manifest_sha),
            mock.patch.object(p12, "P12_CANDIDATE_RECEIPT_SHA256", hashlib.sha256(candidate_gate).hexdigest()),
            mock.patch.object(p12, "P12_BASELINE_RECEIPT_SHA256", hashlib.sha256(baseline_gate).hexdigest()),
            mock.patch.object(p12, "P12_COMPATIBILITY_RECEIPT_SHA256", hashlib.sha256(compatibility).hexdigest()),
        ):
            evidence_zip = zip_members(source_zips)
            with tempfile.TemporaryDirectory() as temp_dir:
                evidence_path = Path(temp_dir) / "evidence.zip"
                evidence_path.write_bytes(evidence_zip)
                unpacked = p12.validate_p12_evidence_archive(evidence_path)
                self.assertEqual(unpacked, source_zips)
                evidence_archive_sha = hashlib.sha256(evidence_zip).hexdigest()
                with self.assertRaises(ValueError):
                    p12.validate_p12_evidence_archive(
                        evidence_path.with_name("missing.zip")
                    )
                bad_path = evidence_path.with_name("extra.zip")
                bad_path.write_bytes(zip_members({**source_zips, "unexpected.zip": b"extra"}))
                with self.assertRaises(ValueError):
                    p12.validate_p12_evidence_archive(bad_path)

        # A failed deployment's receipt artifact and status cannot substitute
        # for the separate signed retirement attempt and its exact evidence copy.
        recovery_id, recovery_attempt = "700100", "2"
        evidence_name = f"platform-p12-baseline-evidence-{recovery_id}-{recovery_attempt}"
        receipt_provenance = {
            key: "1" for key in p12_disposition.FIELDS
            if key not in set(p12_disposition.P12) | {
                "schema", "kind", "status", "write_performed", "reason", "action", "disposition_sha256"
            }
        }
        receipt_provenance.update(
            recovery_source_sha="c" * 40, recovery_run_id=recovery_id,
            recovery_run_attempt=recovery_attempt, action=p12.P12_DISPOSITION_ACTION,
            confirmation="RETIRE-P12-COMMITTED-SYSTEMD-SIDECAR", workflow_conclusion_attested="false",
            publisher_bundle_artifact_sha256="d" * 64, bundle_artifact_sha256="e" * 64,
            bundle_name=f"platform-recovery-bootstrap-{'c' * 40}-1-1-1-1.zip",
            baseline_evidence_artifact_id="7008", baseline_evidence_artifact_sha256=evidence_archive_sha,
            baseline_evidence_artifact_name=evidence_name,
        )
        marker = (
            "RELEASE_SYSTEMD_SIDECAR schema=1 status=archived write_performed=true reason=committed_p12_resume "
            f"source_sha={p12.P12_SOURCE_SHA} run_id={p12.P12_RUN_ID} run_attempt={p12.P12_RUN_ATTEMPT} "
            f"release_slug={p12.P12_RELEASE_SLUG} recovery_run_id={recovery_id} recovery_run_attempt={recovery_attempt} "
            f"install_operation_id={p12_disposition.P12['install_operation_id']} gate_operation_id={p12_disposition.P12['gate_operation_id']} "
            f"observed_pre_resume_transaction_sha256={p12_disposition.P12['observed_pre_resume_transaction_sha256']} "
            f"sidecar_sha256={p12_disposition.P12['sidecar_sha256']} disposition_sha256={'a' * 64}\n"
        )
        receipt = p12_disposition.build_receipt(marker, receipt_provenance)
        receipt_raw = (p12.canonical_json(receipt) + "\n").encode("ascii")
        validated_receipt = p12.validate_p12_disposition_receipt(
            receipt_raw, active, expected_recovery_run_id=recovery_id,
            expected_recovery_attempt=recovery_attempt,
        )
        receipt_buffer = io.BytesIO()
        with zipfile.ZipFile(receipt_buffer, "w", compression=zipfile.ZIP_STORED) as archive:
            info = zipfile.ZipInfo("public-open-receipt.json")
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, receipt_raw)
        disposition_zip = receipt_buffer.getvalue()
        disposition_zip_sha = __import__("hashlib").sha256(disposition_zip).hexdigest()
        disposition_metadata = {"id": 8008, "digest": "sha256:" + disposition_zip_sha,
                                "size_in_bytes": len(disposition_zip)}
        evidence_metadata = {"id": 7008, "digest": "sha256:" + evidence_archive_sha,
                             "size_in_bytes": len(evidence_zip)}
        recovery_workflow = {"id": 99001, "name": p12.P12_DISPOSITION_WORKFLOW_NAME,
                             "path": p12.P12_DISPOSITION_WORKFLOW_PATH}
        recovery_run = {
            "id": int(recovery_id), "run_attempt": int(recovery_attempt), "workflow_id": 99001,
            "path": p12.P12_DISPOSITION_WORKFLOW_PATH, "name": p12.P12_DISPOSITION_WORKFLOW_NAME,
            "head_sha": "c" * 40, "head_branch": "dev", "event": "workflow_dispatch",
            "status": "completed", "conclusion": "success",
            "html_url": f"https://github.com/StrayForest/old_sparky/actions/runs/{recovery_id}",
            "repository": {"full_name": "StrayForest/old_sparky", "name": "old_sparky",
                           "owner": {"login": "StrayForest"}},
        }
        recovery_steps = [{"name": step, "status": "completed", "conclusion": "success"} for step in (
            p12.P12_DISPOSITION_PROVENANCE_STEP, p12.P12_EVIDENCE_STEP,
            p12.P12_DISPOSITION_ACTION_STEP, p12.P12_DISPOSITION_RECEIPT_STEP,
        )]
        action_step = next(step for step in recovery_steps if step["name"] == p12.P12_DISPOSITION_ACTION_STEP)
        action_step.update({"started_at": "2026-12-17T02:10:00Z", "completed_at": "2026-12-17T02:11:00Z"})
        recovery_job = {"id": 99002, "name": p12.P12_DISPOSITION_JOB_NAME,
                        "run_id": int(recovery_id), "run_attempt": int(recovery_attempt),
                        "head_sha": "c" * 40, "status": "completed", "conclusion": "success",
                        "steps": recovery_steps}
        evidence_artifact_name = evidence_name
        disposition_artifact_name = f"platform-p12-sidecar-disposition-{recovery_id}-{recovery_attempt}"
        artifact_rows = [
            {"id": evidence_metadata["id"], "name": evidence_artifact_name,
             "digest": evidence_metadata["digest"], "size_in_bytes": evidence_metadata["size_in_bytes"],
             "expired": False, "workflow_run": {"id": int(recovery_id), "head_sha": "c" * 40,
                                                   "head_branch": "dev", "run_attempt": int(recovery_attempt)}},
            {"id": disposition_metadata["id"], "name": disposition_artifact_name,
             "digest": disposition_metadata["digest"], "size_in_bytes": disposition_metadata["size_in_bytes"],
             "expired": False, "workflow_run": {"id": int(recovery_id), "head_sha": "c" * 40,
                                                   "head_branch": "dev", "run_attempt": int(recovery_attempt)}},
        ]
        recovery_binding = p12.validate_recovery_attempt(
            validated_receipt, recovery_workflow, recovery_run,
            {"total_count": 1, "jobs": [recovery_job]},
            {"total_count": len(artifact_rows), "artifacts": artifact_rows},
            disposition_metadata, disposition_zip, evidence_metadata, evidence_zip,
        )
        self.assertEqual(recovery_binding["run_attempt"], recovery_attempt)
        self.assertEqual(recovery_binding["host_evidence_scope"], p12.P12_HOST_EVIDENCE_SCOPE)
        self.assertEqual(recovery_binding["host_evidence_passes"], 2)
        self.assertEqual(recovery_binding["host_evidence_started_at"], "2026-12-17T02:10:00Z")
        self.assertEqual(recovery_binding["host_evidence_completed_at"], "2026-12-17T02:11:00Z")
        target_sha = "d" * 40
        first_parent_shas = [target_sha, "e" * 40, p12.P12_SOURCE_SHA, "c" * 40]
        proof = p12.build_predecessor_proof(
            active, receipt, evidence_archive_sha,
            current_dev_sha=target_sha, first_parent_shas=first_parent_shas,
            deployment_producer=producer, recovery_binding=recovery_binding,
        )
        proof_raw = p12.canonical_json(proof)
        p12.validate_predecessor_proof(
            proof_raw, active, target_sha=target_sha, first_parent_shas=first_parent_shas,
            expected_recovery_binding=recovery_binding,
        )
        altered_binding = json.loads(proof_raw)
        altered_binding["recovery_binding"]["disposition_artifact_id"] = "999999"
        with self.assertRaises(ValueError):
            p12.validate_predecessor_proof(
                p12.canonical_json(altered_binding), active,
                target_sha=target_sha, first_parent_shas=first_parent_shas,
                expected_recovery_binding=recovery_binding,
            )
        omitted_binding = json.loads(proof_raw)
        del omitted_binding["recovery_binding"]["disposition_artifact_sha256"]
        with self.assertRaises(ValueError):
            p12.validate_predecessor_proof(
                p12.canonical_json(omitted_binding), active,
                target_sha=target_sha, first_parent_shas=first_parent_shas,
                expected_recovery_binding=recovery_binding,
            )
        with self.assertRaises(ValueError):
            p12.validate_predecessor_proof(
                proof_raw, active, target_sha=target_sha, first_parent_shas=[target_sha, "e" * 40],
                expected_recovery_binding=recovery_binding,
            )
        bad_recovery_job = dict(recovery_job, conclusion="failure")
        with self.assertRaises(ValueError):
            p12.validate_recovery_attempt(
                validated_receipt, recovery_workflow, recovery_run,
                {"total_count": 1, "jobs": [bad_recovery_job]},
                {"total_count": len(artifact_rows), "artifacts": artifact_rows},
                disposition_metadata, disposition_zip, evidence_metadata, evidence_zip,
            )
        bad_host_interval_job = json.loads(json.dumps(recovery_job))
        bad_action_step = next(
            step for step in bad_host_interval_job["steps"]
            if step["name"] == p12.P12_DISPOSITION_ACTION_STEP
        )
        bad_action_step["completed_at"] = "2026-12-17T02:09:59Z"
        with self.assertRaises(ValueError):
            p12.validate_recovery_attempt(
                validated_receipt, recovery_workflow, recovery_run,
                {"total_count": 1, "jobs": [bad_host_interval_job]},
                {"total_count": len(artifact_rows), "artifacts": artifact_rows},
                disposition_metadata, disposition_zip, evidence_metadata, evidence_zip,
            )
        bad_recovery_rows = json.loads(json.dumps(artifact_rows))
        bad_recovery_rows[0]["workflow_run"]["id"] += 1
        with self.assertRaises(ValueError):
            p12.validate_recovery_attempt(
                validated_receipt, recovery_workflow, recovery_run,
                {"total_count": 1, "jobs": [recovery_job]},
                {"total_count": len(bad_recovery_rows), "artifacts": bad_recovery_rows},
                disposition_metadata, disposition_zip, evidence_metadata, evidence_zip,
            )
        unexpected_recovery_artifacts = json.loads(json.dumps(artifact_rows))
        unexpected_recovery_artifacts.append({
            "id": 99010, "name": "unexpected-p12-recovery-upload", "digest": "sha256:" + "8" * 64,
            "size_in_bytes": 1, "expired": False,
            "workflow_run": {"id": int(recovery_id), "head_sha": "c" * 40,
                             "head_branch": "dev", "run_attempt": int(recovery_attempt)},
        })
        with self.assertRaises(ValueError):
            p12.validate_recovery_attempt(
                validated_receipt, recovery_workflow, recovery_run,
                {"total_count": 1, "jobs": [recovery_job]},
                {"total_count": len(unexpected_recovery_artifacts), "artifacts": unexpected_recovery_artifacts},
                disposition_metadata, disposition_zip, evidence_metadata, evidence_zip,
            )
        tampered_evidence_zip = evidence_zip[:-1] + bytes([evidence_zip[-1] ^ 1])
        with self.assertRaises(ValueError):
            p12.validate_recovery_attempt(
                validated_receipt, recovery_workflow, recovery_run,
                {"total_count": 1, "jobs": [recovery_job]},
                {"total_count": len(artifact_rows), "artifacts": artifact_rows},
                disposition_metadata, disposition_zip, evidence_metadata, tampered_evidence_zip,
            )

    def test_baseline_schema_compatibility_runs_e_then_p_then_e_on_one_database(self) -> None:
        baseline = _job_block(self.source, "baseline-candidate-acceptance")
        self.assertIn("timeout-minutes: 350", baseline)  # 210 minutes plus bounded sealer wait
        self.assertIn("PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID: ${{ job.services.postgres.id }}", baseline)
        self.assertIn(
            "PLATFORM_CANDIDATE_REDIS_BASELINE_SERVICE_ID: ${{ job.services.redis_baseline.id }}",
            baseline,
        )
        self.assertIn(
            "PLATFORM_CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID: ${{ job.services.redis_post_migration.id }}",
            baseline,
        )
        self.assertIn("--compatibility-candidate-archive", baseline)
        self.assertIn("--runtime-proof-output", baseline)
        self.assertIn("--baseline-gate-receipt", baseline)
        self.assertIn("--runtime-proof-file", baseline)
        self.assertIn("compatibility-receipt.json", baseline)

        runner_source = Path(candidate_acceptance.__file__).read_text(encoding="utf-8")
        runtime = runner_source.split("def run_baseline_runtime_compatibility", 1)[1].split("\ndef main", 1)[0]
        first_e = runtime.index("first = run_acceptance(")
        migrate_p = runtime.index('[str(candidate_venv / "bin" / "python"), "-m", "alembic", "upgrade", "head"]')
        first_call_end = runtime.index("\n        baseline_head = first", first_e)
        first_call = runtime[first_e:first_call_end]
        second_e = runtime.index("second = run_acceptance(", first_call_end)
        second_call_end = runtime.index("\n        if (", second_e)
        second_call = runtime[second_e:second_call_end]
        self.assertLess(first_e, migrate_p)
        self.assertLess(migrate_p, second_e)
        self.assertIn("redis_port=6379", first_call)
        self.assertIn("redis_port=6380", second_call)
        self.assertIn('migration_mode="preserve"', runtime)
        self.assertIn("_database_state_binding(pre_migration_state, binding_context)", runtime)
        self.assertIn("_database_state_binding(post_migration_state, binding_context)", runtime)
        self.assertIn("_write_private_json(args.runtime_proof_output, runtime_proof)", runtime)

        acceptance = runner_source.split("def run_acceptance", 1)[1].split(
            "\ndef run_baseline_runtime_compatibility", 1
        )[0]
        self.assertLess(
            acceptance.index("if all_candidate_processes_empty and fixture_state_closed:"),
            acceptance.rindex("_remove_candidate_workspace(root, expected_identity=root_identity)"),
        )
        self.assertIn('getattr(shutil.rmtree, "avoids_symlink_attacks", False)', runner_source)
        self.assertIn("os.fchmod(descriptor, mode | stat.S_IWUSR)", runner_source)
        self.assertIn('relative_parent not in {Path("."), Path("candidate")}', runner_source)
        self.assertIn('SLUG_RE.fullmatch(name[:-len(suffix)])', runner_source)
        self.assertNotIn("shutil.rmtree(root, ignore_errors=True)", acceptance)
        self.assertLess(
            runtime.index("second = run_acceptance("),
            runtime.rindex("_remove_candidate_workspace(runtime_root, expected_identity=runtime_root_identity)"),
        )

    def test_baseline_compatibility_and_acceptance_share_one_verified_artifact(self) -> None:
        baseline = _job_block(self.source, "baseline-candidate-acceptance")
        self.assertIn("platform_candidate_baseline.py", baseline)
        self.assertIn("single-head Alembic inventory compatibility", baseline)
        self.assertIn("compatibility-receipt.json", baseline)
        self.assertIn("gate-receipt.json", baseline)
        self.assertIn("platform-baseline-candidate-acceptance-${{ github.run_id }}-${{ github.run_attempt }}", baseline)
        self.assertIn("target and baseline job archive origins disagree", self.source)
        self.assertIn("--baseline-runtime-proof-digest", baseline)

        runner_source = Path(candidate_acceptance.__file__).read_text(encoding="utf-8")
        self.assertIn("self.server.archive_sha256", runner_source)
        self.assertIn("candidate, 8010, 3000, args.archive_sha256", runner_source)
        self.assertNotIn('os.environ["PLATFORM_CANDIDATE_ARCHIVE_SHA256"]', runner_source)

        archive_sha = "e" * 64
        ambient_target_sha = "a" * 64
        with tempfile.TemporaryDirectory(prefix="candidate-gateway-identity-") as temp_dir:
            candidate_root = Path(temp_dir)
            (candidate_root / "RELEASE.json").write_text(
                json.dumps({
                    "source_git_commit": "f" * 40,
                    "release_slug": "gha-123456-1-ffffffffffff",
                }),
                encoding="ascii",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("PLATFORM_CANDIDATE_ARCHIVE_SHA256", None)
                without_ambient_digest = json.loads(
                    candidate_acceptance._candidate_identity_payload(candidate_root, archive_sha)
                )
            with mock.patch.dict(
                os.environ, {"PLATFORM_CANDIDATE_ARCHIVE_SHA256": ambient_target_sha}, clear=False
            ):
                with_ambient_target_digest = json.loads(
                    candidate_acceptance._candidate_identity_payload(candidate_root, archive_sha)
                )
            self.assertEqual(without_ambient_digest["artifact_digest"], archive_sha)
            self.assertEqual(with_ambient_target_digest["artifact_digest"], archive_sha)
            for malformed_digest in (
                "sha256:" + archive_sha,
                archive_sha.upper(),
                "e" * 63,
                "g" * 64,
            ):
                with self.subTest(malformed_digest=malformed_digest):
                    with self.assertRaises(candidate_acceptance.CandidateError):
                        candidate_acceptance._candidate_identity_payload(
                            candidate_root, malformed_digest
                        )

    def test_candidate_outer_digest_is_canonical_for_receipt_and_baseline_handoff(self) -> None:
        sealer = _job_block(self.source, "seal-candidate-acceptance-inputs")
        target = _job_block(self.source, "target-candidate-acceptance")
        artifact = _named_step_block(
            sealer,
            "Verify and safely materialize the exact release artifact",
        )
        normalizer_lines = [
            line.strip()
            for line in artifact.splitlines()
            if line.strip() in {
                'outer_digest="${CANDIDATE_ARTIFACT_DIGEST#sha256:}"',
                '[[ "$outer_digest" =~ ^[0-9a-f]{64}$ ]]',
                "printf 'outer_artifact_digest=sha256:%s\\n' \"$outer_digest\" >> \"$GITHUB_OUTPUT\"",
            }
        ]
        self.assertEqual(len(normalizer_lines), 3)
        candidate_gate = _named_step_block(
            target,
            "Run full journeys against the immutable candidate artifact",
        )
        self.assertIn(
            "PLATFORM_CANDIDATE_ARTIFACT_DIGEST: ${{ steps.sealed_handoff.outputs.candidate_outer_artifact_digest }}",
            candidate_gate,
        )
        seal = _named_step_block(
            sealer,
            "Seal exact target and baseline archives for parallel acceptance",
        )
        self.assertIn(
            "TARGET_ARTIFACT_DIGEST: ${{ steps.candidate_artifact.outputs.outer_artifact_digest }}",
            seal,
        )
        self.assertIn(
            "steps.authority.outputs.candidate_artifact_id",
            target,
        )
        self.assertIn(
            "steps.authority.outputs.candidate_artifact_digest",
            target,
        )
        self.assertNotIn("Verify and safely materialize the exact release artifact", target)

        for supplied in ("a" * 64, "sha256:" + "a" * 64):
            with tempfile.TemporaryDirectory() as temp_dir:
                output = Path(temp_dir) / "github-output"
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", "\n".join(normalizer_lines)],
                    check=False,
                    capture_output=True,
                    text=True,
                    env={
                        **os.environ,
                        "CANDIDATE_ARTIFACT_DIGEST": supplied,
                        "GITHUB_OUTPUT": str(output),
                    },
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    output.read_text(encoding="utf-8"),
                    "outer_artifact_digest=sha256:" + "a" * 64 + "\n",
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "github-output"
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", "\n".join(normalizer_lines)],
                check=False,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "CANDIDATE_ARTIFACT_DIGEST": "sha256:" + "A" * 64,
                    "GITHUB_OUTPUT": str(output),
                },
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())

        production = _job_block(self.source, "production")
        receipt_step = _named_step_block(
            production,
            "Download and verify exact prepublication candidate receipt",
        )
        self.assertIn(
            "expected_release_digest = canonical_release_artifact_digest(release_digest_input)",
            receipt_step,
        )
        self.assertIn(
            'require_release_artifact_digest(value.get("outer_artifact_digest"), expected_release_digest)',
            receipt_step,
        )
        self.assertIn(
            "CANDIDATE_GATE_RECEIPT_FAILURE role=P reason=release_artifact_digest_invalid",
            receipt_step,
        )
        self.assertIn(
            "CANDIDATE_GATE_RECEIPT_FAILURE role=P reason=release_artifact_digest_mismatch",
            receipt_step,
        )
        helper_start = receipt_step.index("          def canonical_release_artifact_digest(")
        helper_end = receipt_step.index("          zip_path, output_path, receipt_digest", helper_start)
        helper_source = textwrap.dedent(receipt_step[helper_start:helper_end])
        helper_namespace: dict[str, object] = {"re": re}
        exec(helper_source, helper_namespace)
        canonicalize = helper_namespace["canonical_release_artifact_digest"]
        require_match = helper_namespace["require_release_artifact_digest"]
        release_digest = "a" * 64
        canonical_digest = "sha256:" + release_digest
        for supplied in (release_digest, canonical_digest):
            with self.subTest(release_digest_input=supplied[:8]):
                self.assertEqual(canonicalize(supplied), canonical_digest)
        for malformed in (
            None,
            "sha256:sha256:" + release_digest,
            release_digest.upper(),
            "a" * 63,
            "g" * 64,
        ):
            with self.subTest(malformed_release_digest=malformed):
                with self.assertRaises(SystemExit) as failure:
                    canonicalize(malformed)
                self.assertEqual(
                    failure.exception.code,
                    "CANDIDATE_GATE_RECEIPT_FAILURE role=P reason=release_artifact_digest_invalid",
                )
        require_match(canonical_digest, canonical_digest)
        for receipt_digest in (release_digest, "sha256:" + "b" * 64):
            with self.subTest(receipt_digest=receipt_digest[:8]):
                with self.assertRaises(SystemExit) as failure:
                    require_match(receipt_digest, canonical_digest)
                self.assertEqual(
                    failure.exception.code,
                    "CANDIDATE_GATE_RECEIPT_FAILURE role=P reason=release_artifact_digest_mismatch",
                )

    def test_baseline_identity_diagnostics_and_handoff_cleanup_are_closed(self) -> None:
        baseline = _job_block(self.source, "baseline-candidate-acceptance")
        identity = _named_step_block(
            baseline,
            "Revalidate original GitHub release artifact identities",
        )
        self.assertIn("ARTIFACT_IDENTITY_FAILURE role={role} reason={reason}", identity)
        self.assertIn("ARTIFACT_IDENTITY_FAILURE role=E reason={reason}", identity)
        self.assertIn("ARTIFACT_IDENTITY_FAILURE role=P reason={reason}", identity)
        self.assertIn('role_code = "E" if role == "baseline" else "P"', identity)
        self.assertIn('run.get("run_attempt") is not None', identity)
        self.assertIn('if role == "baseline" and value.get("expired") is True:', identity)
        self.assertIn('verify_pinned_expiry_chain(role_code, sys.argv[1])', identity)
        self.assertIn('if value.get("digest") != item.get("outer_artifact_digest"):', identity)
        self.assertIn('if value.get("name") != f"platform-release-artifact-{run_id}-{attempt}":', identity)
        self.assertIn('if run.get("id") != run_id:', identity)
        self.assertIn('if run.get("head_sha") != item.get("source_sha"):', identity)
        self.assertIn('if run.get("run_attempt") is not None and run.get("run_attempt") != attempt:', identity)
        self.assertLess(identity.index('if role == "baseline" and value.get("expired") is True:'),
                        identity.index('if value.get("digest") != item.get("outer_artifact_digest"):'))
        reason_codes = set(re.findall(
            r'fail(?:_both)?\([^\n]*"([a-z_]+)"\)',
            identity,
        ))
        self.assertEqual(reason_codes, {
            "artifact_digest_mismatch",
            "artifact_expired_or_unknown",
            "artifact_id_mismatch",
            "artifact_name_mismatch",
            "handoff_identity_invalid",
            "handoff_identity_missing",
            "handoff_origins_invalid",
            "metadata_json_invalid",
            "metadata_request_failed",
            "metadata_request_timeout",
            "metadata_shape_invalid",
            "metadata_transport_failed",
            "pinned_expiry_chain_invalid",
            "pinned_expiry_chain_unavailable",
            "source_branch_mismatch",
            "source_sha_mismatch",
            "validator_arguments_invalid",
            "validator_inputs_invalid",
            "workflow_run_attempt_mismatch",
            "workflow_run_id_mismatch",
            "workflow_run_missing",
        })

        cleanup = _named_step_block(baseline, "Remove baseline acceptance data")
        self.assertIn('if [[ -f "$root/origins.json" && ! -L "$root/origins.json" ]]', cleanup)
        self.assertIn('for role in ("baseline", "candidate"):', cleanup)
        self.assertIn('names.append(f"{slug}.tar.gz")', cleanup)
        self.assertIn('for archive in "${handoff_archives[@]}"', cleanup)
        self.assertIn('rm -f -- "$root/$archive"', cleanup)
        self.assertIn('rm -f -- "$root/origins.json"', cleanup)
        fixed_root_outputs = {
            "handoff-metadata.json",
            "handoff.zip",
            "session-state.json",
            "fixture-cleanup.json",
            "journeys.json",
            "gate-receipt.json",
            "compatibility-receipt.json",
            "runtime-compatibility.json",
        }
        self.assertTrue(all(name in baseline for name in fixed_root_outputs))
        self.assertEqual(
            set(re.findall(r'"\$root/([^"$]+)"', cleanup)),
            fixed_root_outputs | {"origins.json"},
        )
        self.assertIn('rmdir -- "$root"', cleanup)
        self.assertIn('test ! -e "$root" && test ! -L "$root"', cleanup)
        self.assertNotIn('rm -rf -- "$root/"*', cleanup)

    def test_expired_E_fallback_keeps_current_P_bound_to_current_GH_artifact(self) -> None:
        baseline = _job_block(self.source, "baseline-candidate-acceptance")
        identity = _named_step_block(
            baseline,
            "Revalidate original GitHub release artifact identities",
        )
        marker = '          /usr/bin/python3 - "$ARCHIVE_ORIGINS" "$GITHUB_REPOSITORY" <<\'PY\'\n'
        start = identity.index(marker) + len(marker)
        end = identity.index("          PY\n", start)
        script = textwrap.dedent(identity[start:end])
        candidate_sha = "ef0fdce0decc0bbcda14525dc77384a5ae177b32"
        origins = {
            "schema_version": 1,
            "baseline": {
                "source_sha": "e587696c3e320ae32484d5b3ba826b94745af5ec",
                "release_slug": "gha-46333083805-1-e587696c3e32",
                "artifact_sha256": "8f79ea09cd5fdda5cae0f812fa7ded6a5ede7d03893037dc1b6112a63e0610c2",
                "release_json_sha256": "631afaec8fbd33a0908597dab1f6b345f325c89fe54b0fac589f3ca40dfb72b5",
                "outer_artifact_id": "15339066072",
                "outer_artifact_digest": "sha256:1697e2cb258359a1b500a819a4f97382f15dc40bd3ddf09c07a5aee8b1d13388",
                "run_id": "46333083805", "run_attempt": "1",
            },
            "candidate": {
                "source_sha": candidate_sha,
                "release_slug": "gha-49199936833-1-ef0fdce0decc",
                "artifact_sha256": "db98698c18c506ba1446c3e42fe50665c9b7230ee9ac97617b58662d153ae5ff",
                "release_json_sha256": "909f44c5efc2d5c758309906fd266616814bac452a66584021fac59e89aa572e",
                "outer_artifact_id": "16711623194",
                "outer_artifact_digest": "sha256:5e174a1cf9a351485e647fbf4032d5a69d91c8cf5fda4239d916836bad5a179e",
                "run_id": "49199936833", "run_attempt": "1",
            },
        }

        def fake_run(command, **_kwargs):
            if command[0] == "/usr/bin/python3":
                return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            artifact_id = int(command[-1].rsplit("/", 1)[-1])
            if artifact_id == 15339066072:
                return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
            candidate = origins["candidate"]
            metadata = {
                "id": int(candidate["outer_artifact_id"]),
                "name": f"platform-release-artifact-{candidate['run_id']}-{candidate['run_attempt']}",
                "expired": False,
                "digest": candidate["outer_artifact_digest"],
                "workflow_run": {"id": int(candidate["run_id"]), "head_sha": candidate_sha,
                                 "head_branch": "dev", "run_attempt": int(candidate["run_attempt"])},
            }
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(metadata).encode(), stderr=b"")

        code = compile(script, "production_identity_step.py", "exec")
        with mock.patch.object(sys, "argv", ["identity-step", json.dumps(origins), "StrayForest/old_sparky"]), \
             mock.patch("subprocess.run", side_effect=fake_run), mock.patch.object(sys, "stderr"), \
             mock.patch.dict(os.environ, {"RUNNER_TEMP": "/tmp", "BASELINE_ARCHIVE": "/tmp/e.tar.gz"}):
            exec(code, {})

        substituted = json.loads(json.dumps(origins))
        substituted["candidate"]["source_sha"] = "80faa7b07a3ee2dce2fec6ea6185b57d2eb0e491"
        with mock.patch.object(sys, "argv", ["identity-step", json.dumps(substituted), "StrayForest/old_sparky"]), \
             mock.patch("subprocess.run", side_effect=fake_run), mock.patch.object(sys, "stderr"), \
             mock.patch.dict(os.environ, {"RUNNER_TEMP": "/tmp", "BASELINE_ARCHIVE": "/tmp/e.tar.gz"}):
            with self.assertRaises(SystemExit) as failure:
                exec(code, {})
        self.assertEqual(failure.exception.code, 1)

    def test_aggregate_is_mandatory_before_host_deployment_and_schemas_are_closed(self) -> None:
        target = _job_block(self.source, "target-candidate-acceptance")
        baseline = _job_block(self.source, "baseline-candidate-acceptance")
        aggregate = _job_block(self.source, "candidate-acceptance")
        production = _job_block(self.source, "production")
        security_provenance = _job_block(self.source, "validate-security-provenance")
        sealer = _job_block(self.source, "seal-candidate-acceptance-inputs")
        handoff = self.source[self.source.index("base = json.loads(Path(input_path)") :]
        target_if = _job_if_expression(target)
        baseline_if = _job_if_expression(baseline)
        aggregate_if = _job_if_expression(aggregate)
        production_if = _job_if_expression(production)
        security_provenance_if = _job_if_expression(security_provenance)
        sealer_if = _job_if_expression(sealer)
        common_values: dict[str, object] = {
            "github.actor": "github-actions[bot]",
            "needs.maintenance.result": "success",
            "needs.maintenance.outputs.ready": "true",
            "inputs.mode": "baseline-reconcile",
            "inputs.no_backup_noop_only": False,
            "github.event_name": "workflow_dispatch",
            "needs.seal-candidate-acceptance-inputs.result": "success",
            "needs.validate-dispatch.result": "success",
            "needs.validate-classifier.result": "success",
            "needs.build-deploy-release.result": "skipped",
            "needs.build-release.result": "success",
            "needs.validate-security-provenance.result": "success",
            "needs.validate-recovery-baseline.result": "success",
            "needs.validate-recovery-baseline.outputs.cumulative_no_op": "true",
            "needs.validate-recovery-baseline.outputs.runtime_required": "true",
            "needs.validate-active-baseline.result": "success",
            "needs.validate-active-baseline.outputs.cumulative_no_op": "false",
            "needs.validate-active-baseline.outputs.runtime_required": "false",
            "needs.host-capability-preflight.result": "success",
            "needs.validate-baseline-runtime-proof.result": "skipped",
        }
        cases = (
            (False, False, "skipped", True),
            (False, True, "success", True),
            (False, True, "failure", False),
            (True, False, "skipped", False),
            (True, True, "success", False),
        )
        for cumulative_no_op, expected in ((False, True), (True, False)):
            values = {
                **common_values,
                "needs.validate-active-baseline.outputs.cumulative_no_op": (
                    "true" if cumulative_no_op else "false"
                ),
            }
            self.assertEqual(expected, _evaluate_workflow_if(security_provenance_if, values))

        for cumulative_no_op, runtime_required, proof_result, expected in cases:
            with self.subTest(
                cumulative_no_op=cumulative_no_op,
                runtime_required=runtime_required,
                proof_result=proof_result,
            ):
                values = {
                    **common_values,
                    "needs.validate-active-baseline.outputs.cumulative_no_op": (
                        "true" if cumulative_no_op else "false"
                    ),
                    "needs.validate-active-baseline.outputs.runtime_required": (
                        "true" if runtime_required else "false"
                    ),
                    "needs.validate-baseline-runtime-proof.result": proof_result,
                    "needs.target-candidate-acceptance.result": "skipped",
                    "needs.baseline-candidate-acceptance.result": "skipped",
                    "needs.candidate-acceptance.result": "skipped",
                }
                target_runs = _evaluate_workflow_if(target_if, values)
                values["needs.target-candidate-acceptance.result"] = (
                    "success" if target_runs else "skipped"
                )
                baseline_runs = _evaluate_workflow_if(baseline_if, values)
                values["needs.baseline-candidate-acceptance.result"] = (
                    "success" if baseline_runs else "skipped"
                )
                aggregate_runs = _evaluate_workflow_if(aggregate_if, values)
                values["needs.candidate-acceptance.result"] = (
                    "success" if aggregate_runs else "skipped"
                )
                production_runs = _evaluate_workflow_if(production_if, values)
                sealer_runs = _evaluate_workflow_if(sealer_if, values)
                self.assertEqual(expected, target_runs)
                self.assertEqual(expected, baseline_runs)
                self.assertEqual(expected, aggregate_runs)
                self.assertEqual(expected, production_runs)
                for result, ready in (("skipped", ""), ("failure", "true"), ("success", "")):
                    for mode in ("deploy", "baseline-reconcile"):
                        guarded = {
                            **values, "inputs.mode": mode, "needs.build-deploy-release.result": "success",
                            "needs.maintenance.result": result, "needs.maintenance.outputs.ready": ready,
                        }
                        self.assertFalse(_evaluate_workflow_if(production_if, guarded))
                self.assertEqual(expected, sealer_runs)

        sealer_mode_cases = (
            ("preflight", {"inputs.mode": "preflight"}, False),
            (
                "deploy",
                {
                    "inputs.mode": "deploy",
                    "needs.build-deploy-release.result": "success",
                },
                True,
            ),
            (
                "deploy without exact artifact",
                {
                    "inputs.mode": "deploy",
                    "needs.build-deploy-release.result": "skipped",
                },
                False,
            ),
            (
                "exact recovery",
                {
                    "inputs.mode": "recovery-deploy",
                    "needs.validate-recovery-baseline.outputs.cumulative_no_op": "true",
                    "needs.validate-recovery-baseline.outputs.runtime_required": "true",
                },
                True,
            ),
            (
                "recovery with app changes",
                {
                    "inputs.mode": "recovery-deploy",
                    "needs.validate-recovery-baseline.outputs.cumulative_no_op": "false",
                    "needs.validate-recovery-baseline.outputs.runtime_required": "true",
                },
                False,
            ),
            (
                "recovery without required runtime proof",
                {
                    "inputs.mode": "recovery-deploy",
                    "needs.validate-recovery-baseline.outputs.cumulative_no_op": "true",
                    "needs.validate-recovery-baseline.outputs.runtime_required": "false",
                },
                False,
            ),
            (
                "app-bearing baseline reconcile",
                {
                    "inputs.mode": "baseline-reconcile",
                    "inputs.no_backup_noop_only": False,
                    "needs.validate-active-baseline.outputs.cumulative_no_op": "false",
                    "needs.validate-active-baseline.outputs.runtime_required": "false",
                },
                True,
            ),
            (
                "baseline no-backup no-op route",
                {
                    "inputs.mode": "baseline-reconcile",
                    "inputs.no_backup_noop_only": True,
                    "needs.validate-active-baseline.outputs.cumulative_no_op": "false",
                    "needs.validate-active-baseline.outputs.runtime_required": "false",
                },
                False,
            ),
            (
                "cumulative baseline no-op",
                {
                    "inputs.mode": "baseline-reconcile",
                    "inputs.no_backup_noop_only": False,
                    "needs.validate-active-baseline.outputs.cumulative_no_op": "true",
                    "needs.validate-active-baseline.outputs.runtime_required": "false",
                },
                False,
            ),
            (
                "runtime proof failure",
                {
                    "inputs.mode": "baseline-reconcile",
                    "inputs.no_backup_noop_only": False,
                    "needs.validate-active-baseline.outputs.cumulative_no_op": "false",
                    "needs.validate-active-baseline.outputs.runtime_required": "true",
                    "needs.validate-baseline-runtime-proof.result": "failure",
                },
                False,
            ),
            (
                "wrong dispatch event",
                {
                    "inputs.mode": "deploy",
                    "github.event_name": "push",
                    "needs.build-deploy-release.result": "success",
                },
                False,
            ),
            (
                "failed host-capability gate",
                {
                    "inputs.mode": "deploy",
                    "needs.host-capability-preflight.result": "failure",
                    "needs.build-deploy-release.result": "success",
                },
                False,
            ),
            (
                "failed dispatch validation",
                {
                    "inputs.mode": "deploy",
                    "needs.validate-dispatch.result": "failure",
                    "needs.build-deploy-release.result": "success",
                },
                False,
            ),
            (
                "failed classifier validation",
                {
                    "inputs.mode": "deploy",
                    "needs.validate-classifier.result": "failure",
                    "needs.build-deploy-release.result": "success",
                },
                False,
            ),
            (
                "failed security provenance",
                {
                    "inputs.mode": "deploy",
                    "needs.validate-security-provenance.result": "failure",
                    "needs.build-deploy-release.result": "success",
                },
                False,
            ),
        )
        for label, overrides, expected in sealer_mode_cases:
            with self.subTest(sealer_mode=label):
                values = {**common_values, **overrides}
                self.assertEqual(
                    expected,
                    _evaluate_workflow_if(sealer_if, values),
                )
                # The build and provenance result are intentionally unknown at setup time.
                setup = expected or label in ("deploy without exact artifact", "failed security provenance")
                self.assertEqual(setup, _evaluate_workflow_if(target_if, values))
                self.assertEqual(setup, _evaluate_workflow_if(baseline_if, values))

        for provenance_result in ("failure", "skipped"):
            security_failure_values = {
                **common_values,
                "needs.validate-active-baseline.outputs.cumulative_no_op": "false",
                "needs.validate-active-baseline.outputs.runtime_required": "false",
                "needs.validate-baseline-runtime-proof.result": "skipped",
                "needs.validate-security-provenance.result": provenance_result,
                "needs.target-candidate-acceptance.result": "success",
                "needs.baseline-candidate-acceptance.result": "success",
                "needs.candidate-acceptance.result": "skipped",
            }
            with self.subTest(security_provenance_result=provenance_result):
                self.assertTrue(_evaluate_workflow_if(target_if, security_failure_values))
                self.assertTrue(_evaluate_workflow_if(baseline_if, security_failure_values))
                self.assertFalse(_evaluate_workflow_if(sealer_if, security_failure_values))
                self.assertFalse(_evaluate_workflow_if(aggregate_if, security_failure_values))
                self.assertFalse(_evaluate_workflow_if(production_if, security_failure_values))

        for sealer_result in ("failure", "skipped"):
            sealer_failure_values = {
                **common_values,
                "needs.seal-candidate-acceptance-inputs.result": sealer_result,
                "needs.validate-active-baseline.outputs.cumulative_no_op": "false",
                "needs.validate-active-baseline.outputs.runtime_required": "false",
                "needs.validate-baseline-runtime-proof.result": "skipped",
                "needs.target-candidate-acceptance.result": "success",
                "needs.baseline-candidate-acceptance.result": "success",
                "needs.candidate-acceptance.result": "skipped",
            }
            with self.subTest(sealer_result=sealer_result):
                self.assertTrue(_evaluate_workflow_if(target_if, sealer_failure_values))
                self.assertTrue(_evaluate_workflow_if(baseline_if, sealer_failure_values))
                self.assertFalse(_evaluate_workflow_if(aggregate_if, sealer_failure_values))
                self.assertFalse(_evaluate_workflow_if(production_if, sealer_failure_values))

        security_provenance_cases = (
            ("baseline-reconcile", "", False),
            ("baseline-reconcile", "none", False),
            ("baseline-reconcile", "sha256:invalid", False),
            ("baseline-reconcile", "d" * 64, True),
            ("baseline-reconcile", "sha256:" + "d" * 64, True),
            ("deploy", "", False),
            ("recovery-deploy", "", False),
        )
        for mode, digest, accepted in security_provenance_cases:
            with self.subTest(workflow_mode=mode, security_digest=digest[:12]):
                if accepted:
                    candidate_acceptance._validate_security_provenance_requirement(mode, digest)
                else:
                    with self.assertRaises(candidate_acceptance.CandidateError):
                        candidate_acceptance._validate_security_provenance_requirement(mode, digest)

        proof_policy_cases = (
            ("baseline-reconcile", "", None, False),
            ("baseline-reconcile", "", "true", False),
            ("baseline-reconcile", "", "false", True),
            ("baseline-reconcile", "d" * 64, None, True),
            ("baseline-reconcile", "d" * 64, "true", True),
            ("baseline-reconcile", "d" * 64, "maybe", False),
            ("baseline-reconcile", "sha256:invalid", "false", False),
            ("deploy", "", None, True),
            ("recovery-deploy", "", None, True),
            ("deploy", "invalid", None, False),
            ("recovery-deploy", "invalid", None, False),
        )
        for mode, proof_digest, proof_required, accepted in proof_policy_cases:
            with self.subTest(
                workflow_mode=mode,
                proof_digest=proof_digest,
                proof_required=proof_required,
            ):
                if accepted:
                    candidate_acceptance._validate_baseline_runtime_proof_policy(
                        mode,
                        proof_digest,
                        proof_required,
                    )
                else:
                    with self.assertRaises(candidate_acceptance.CandidateError):
                        candidate_acceptance._validate_baseline_runtime_proof_policy(
                            mode,
                            proof_digest,
                            proof_required,
                        )

        for block in (target, baseline):
            self.assertIn(
                "BASELINE_RUNTIME_REQUIRED: ${{ needs.validate-active-baseline.outputs.runtime_required }}",
                block,
            )
            self.assertIn('if [[ "$WORKFLOW_MODE" == "baseline-reconcile" ]]; then', block)
            self.assertIn('case "${BASELINE_RUNTIME_REQUIRED:-}" in', block)
            self.assertIn(
                'true|false) baseline_runtime_proof_args=(--baseline-runtime-proof-required "$BASELINE_RUNTIME_REQUIRED")',
                block,
            )
            self.assertIn(
                '*) echo "Validated baseline runtime proof requirement is missing or invalid" >&2; exit 1 ;;',
                block,
            )
            self.assertIn('"${baseline_runtime_proof_args[@]}"', block)
        workflow_dispatch = self.source.split("\njobs:\n", 1)[0]
        self.assertNotIn("baseline_runtime_proof_required", workflow_dispatch)
        producer_source = (
            REPOSITORY_ROOT / "platform/tools/platform_candidate_acceptance.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'parser.add_argument("--baseline-runtime-proof-required", choices=("true", "false"), default=None)',
            producer_source,
        )
        self.assertIn("_validate_baseline_runtime_proof_policy(", producer_source)

        for block in (target, baseline, aggregate, production):
            self.assertIn("needs.validate-active-baseline.outputs.cumulative_no_op == 'false'", block)
        self.assertIn("CANDIDATE_GATE_REQUIRED: ${{", production)
        self.assertIn(
            "inputs.mode == 'baseline-reconcile' && inputs.no_backup_noop_only != true && needs.validate-active-baseline.outputs.cumulative_no_op == 'false'",
            production,
        )
        self.assertEqual(
            production.count("if: ${{ env.CANDIDATE_GATE_REQUIRED == 'true' }}"),
            2,
        )
        self.assertIn("Download and verify exact prepublication candidate receipt", production)
        self.assertIn("Download and verify baseline journey plus compatibility artifact", production)
        self.assertIn('if candidate_required == "true":', production)
        self.assertIn('os.environ.get("CANDIDATE_GATE_REQUIRED") == "true"', handoff)
        self.assertIn("target and baseline jobs disagree on archive origins", handoff)
        self.assertIn("always() && !cancelled()", aggregate)
        self.assertIn("needs.target-candidate-acceptance.result == 'success'", aggregate)
        self.assertIn("needs.baseline-candidate-acceptance.result == 'success'", aggregate)
        self.assertIn("- candidate-acceptance", production)
        self.assertIn("needs.candidate-acceptance.result == 'success'", production)
        self.assertIn('base["schema"] = "7" if os.environ.get("BASELINE_RECONCILE_MODE") == "true" else "6"', handoff)
        self.assertIn('base["schema"] = "3"', handoff)
        self.assertIn('base["schema"] = "2"', handoff)
        self.assertIn('base["baseline_candidate_gate"]', handoff)
        self.assertIn('base["baseline_compatibility_receipt"]', handoff)
        self.assertIn('trusted_guard = Path(trusted_tools_root) / "platform/tools/platform_workflow_input_guard.py"', handoff)
        self.assertIn('validate_deployment_payload', handoff)
        self.assertNotIn('compatibility.get("schema_version") != 1', handoff)
        self.assertNotIn('"exact_revision_inventory": "passed"', handoff)
        self.assertIn('base["security_provenance_digest"]', handoff)
        self.assertIn('base["baseline_runtime_proof_digest"]', handoff)
        self.assertIn(
            'value.get("baseline_runtime_proof_digest") != (baseline_digest or None)',
            production,
        )
        self.assertIn(
            'if not baseline_digest and value.get("baseline_runtime_proof_digest") is not None:',
            production,
        )

    def test_candidate_acceptance_precedes_separate_postdeploy_qa(self) -> None:
        production = _job_block(self.source, "production")
        handoff = _job_block(self.source, "postdeploy-handoff")

        # Candidate acceptance remains a prerequisite for production, while
        # post-deploy QA runs afterward and cannot authorize publication.
        self.assertIn("needs.candidate-acceptance.result == 'success'", production)
        self.assertNotIn("postdeploy-handoff", production)
        self.assertIn("needs:\n      - production", handoff)

        # Preserve the job's headroom. Only the archive gets the longer deadline.
        self.assertIn("\n    timeout-minutes: 80\n", production.split("\n    steps:", 1)[0])
        upload_step = _named_step_block(production, "Upload verified CI artifact")
        self.assertNotIn("timeout-minutes:", upload_step)
        upload = textwrap.dedent(upload_step.split("        run: |\n", 1)[1])
        self.assertTrue(upload.startswith("set -euo pipefail\n"))
        ssh_options = (
            '-o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=10 '
            '-o ServerAliveInterval=15 -o ServerAliveCountMax=3 -F "$SSH_DIR/config" -i "$SSH_DIR/id_ed25519"'
        )
        destination = '"$PROD_SSH_USER@$PROD_SSH_HOST:$ARTIFACT_REMOTE_DIR/"'
        self.assertEqual(upload.count(" scp "), 3)
        self.assertEqual(
            upload.split("\nrequire_current_dev_head\n", 1)[1].rstrip().splitlines(),
            [
                f'timeout --foreground 300s ssh {ssh_options} "$PROD_SSH_USER@$PROD_SSH_HOST" \\',
                '  /usr/bin/python3.12 -I -B "$HOST_TOOLS_DISPATCHER" production-prepare-artifact < "$input_path"',
                f'timeout --foreground 1200s scp {ssh_options} "$RELEASE_ARTIFACT" {destination}',
                f'timeout --foreground 300s scp {ssh_options} "$RELEASE_PROVENANCE" {destination}',
                f'timeout --foreground 300s scp {ssh_options} "$RELEASE_CHECKSUM" {destination}',
            ],
        )

        output_fields = {
            "actual_deployment_receipt_artifact_id": "artifact_id",
            "actual_deployment_receipt_artifact_digest": "artifact_digest",
            "actual_deployment_receipt_sha256": "receipt_sha256",
            "actual_deployment_receipt_mode": "mode",
        }
        for job_output, step_output in output_fields.items():
            self.assertIn(
                f"      {job_output}: ${{{{ steps.actual_deployment_handoff.outputs.{step_output} }}}}",
                production,
            )
            self.assertIn(
                f"      {job_output}: ${{{{ needs.production.outputs.{job_output} }}}}",
                handoff,
            )
        for field in ("source_sha", "release_slug"):
            self.assertNotIn(f"actual_deployment_receipt_{field}:", production)
            self.assertNotIn(f"needs.production.outputs.actual_deployment_receipt_{field}", handoff)
        self.assertIn("actual_deployment_receipt_source_sha: ${{ github.sha }}", handoff)
        self.assertIn(
            'export actual_deployment_receipt_release_slug="gha-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}-${GITHUB_SHA:0:12}"\n'
            '          /usr/bin/python3 -I -B platform/tools/platform_live_qa_sequence.py dispatch-handoff',
            handoff,
        )
        condition = _job_if_expression(handoff).removeprefix("${{").removesuffix("}}")
        for mode in ("deploy", "baseline-reconcile"):
            outputs = {f"needs.production.outputs.{field}": mode for field in output_fields}
            values = {"needs.production.result": "success", "inputs.mode": mode, **outputs}
            self.assertTrue(_evaluate_workflow_if(condition, values))
            for field in outputs:
                self.assertFalse(_evaluate_workflow_if(condition, {**values, field: ""}))

        receipt_upload = _named_step_block(
            production, "Upload exact actual-deployment mode receipt"
        )
        self.assertIn(
            "uses: actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f",
            receipt_upload,
        )
        receipt_validation = _named_step_block(
            production, "Validate actual-deployment handoff outputs"
        )
        self.assertIn("inputs.mode == 'deploy'", receipt_validation)
        self.assertIn("inputs.mode == 'baseline-reconcile'", receipt_validation)
        self.assertIn(
            "steps.production_deploy.outputs.deployed_source_sha != ''",
            receipt_validation,
        )
        self.assertNotIn("inputs.mode == 'recovery-deploy'", receipt_validation)
        self.assertIn(
            "ARTIFACT_DIGEST: ${{ steps.actual_deploy_receipt_upload.outputs.artifact-digest }}",
            receipt_validation,
        )
        run_match = re.search(
            r"(?ms)^        run: \|\n(?P<body>.*)\Z", receipt_validation
        )
        self.assertIsNotNone(run_match)
        run_source = textwrap.dedent(run_match.group("body"))
        python_match = re.search(
            r"(?ms)^/usr/bin/python3 -I -B - <<'PY'\n(?P<body>.*?)\nPY\s*\Z",
            run_source,
        )
        self.assertIsNotNone(python_match)
        self.assertIn("artifact_digest_hex.removeprefix(\"sha256:\")", python_match.group("body"))

        source_sha = "a" * 40
        artifact_digest_hex = "b" * 64
        release_slug = f"gha-12-2-{source_sha[:12]}"

        def run_handoff_validation(
            artifact_digest: str, root: Path, mode: str = "deploy", slug: str = release_slug,
        ) -> subprocess.CompletedProcess[str]:
            receipt = {
                "schema": 1,
                "kind": "platform-actual-deployment-mode",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-deploy.yml",
                "run_id": "12",
                "run_attempt": "2",
                "runner_sha": source_sha,
                "mode": mode,
                "source_sha": source_sha,
                "release_slug": slug,
            }
            receipt_bytes = (
                json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("ascii")
                + b"\n"
            )
            receipt_sha = hashlib.sha256(receipt_bytes).hexdigest()
            receipt_path = root / "actual-deployment-receipt.json"
            receipt_path.write_bytes(receipt_bytes)
            receipt_path.chmod(0o600)
            output_path = root / "github-output"
            env = {
                "PATH": "/usr/bin:/bin",
                "ACTUAL_RECEIPT_PATH": str(receipt_path),
                "ARTIFACT_ID": "81",
                "ARTIFACT_DIGEST": artifact_digest,
                "RECEIPT_SHA256": receipt_sha,
                "RECEIPT_MODE": mode,
                "RECEIPT_SOURCE_SHA": source_sha,
                "RECEIPT_RELEASE_SLUG": slug,
                "EXPECTED_SOURCE_SHA": source_sha,
                "EXPECTED_MODE": mode,
                "GITHUB_RUN_ID": "12",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_OUTPUT": str(output_path),
            }
            return subprocess.run(
                ["bash", "-euo", "pipefail", "-c", run_source],
                check=False,
                capture_output=True,
                text=True,
                env=env,
            )

        for mode in ("deploy", "baseline-reconcile"):
            for supplied_digest in (artifact_digest_hex, f"sha256:{artifact_digest_hex}"):
                with (
                    self.subTest(mode=mode, digest_format="raw_or_prefixed"),
                    tempfile.TemporaryDirectory() as temp_dir,
                ):
                    root = Path(temp_dir)
                    result = run_handoff_validation(supplied_digest, root, mode)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    output_lines = (root / "github-output").read_text(encoding="utf-8").splitlines()
                    self.assertEqual(output_lines[0], "artifact_id=81")
                    self.assertEqual(output_lines[1], f"artifact_digest=sha256:{artifact_digest_hex}")
                    self.assertEqual(output_lines[3], f"mode={mode}")
                    self.assertEqual(output_lines[4], f"source_sha={source_sha}")
                    self.assertEqual(output_lines[5], f"release_slug={release_slug}")
                    self.assertTrue(re.fullmatch(r"receipt_sha256=[0-9a-f]{64}", output_lines[2]))

        for slug in (f"gha-13-2-{source_sha[:12]}", f"gha-12-3-{source_sha[:12]}"):
            with self.subTest(slug=slug), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                result = run_handoff_validation(artifact_digest_hex, root, slug=slug)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((root / "github-output").exists())

        for supplied_digest in (
            "",
            "A" * 64,
            f"sha256:sha256:{artifact_digest_hex}",
        ):
            with self.subTest(artifact_digest="malformed"), tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                result = run_handoff_validation(supplied_digest, root)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(
                    "actual deployment output identity is empty or malformed", result.stderr
                )
                self.assertFalse((root / "github-output").exists())


if __name__ == "__main__":
    unittest.main()
