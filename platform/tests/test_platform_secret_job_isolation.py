from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_ROOT = REPO_ROOT / ".github" / "workflows"
DISPATCHER = REPO_ROOT / "platform" / "tools" / "platform_workflow_remote_dispatch.py"


def _job_blocks(source: str) -> dict[str, str]:
    """Return top-level job bodies without requiring a YAML dependency."""

    matches = list(
        re.finditer(
            r"^  (?P<name>[A-Za-z0-9_-]+):\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            source,
            re.MULTILINE | re.DOTALL,
        )
    )
    return {match.group("name"): match.group("body") for match in matches}


def _workflow(name: str) -> str:
    return (WORKFLOW_ROOT / name).read_text(encoding="utf-8")


def _maintenance_sources() -> dict[str, str]:
    tools = REPO_ROOT / "platform" / "tools"
    return {
        "deploy": _workflow("platform-production-deploy.yml"),
        "qa": _workflow("platform-postdeploy-live-qa.yml"),
        "callee": _workflow("platform-maintenance.yml"),
        "controller": (tools / "platform_maintenance.py").read_bytes().decode("utf-8"),
        "transport": (tools / "platform_host_tools_installed_check.py").read_bytes().decode("utf-8"),
    }


def _assert_maintenance_boundary(case: unittest.TestCase, sources: dict[str, str]) -> None:
    """Bind the non-executable local calls to the sole reviewed credential consumer."""
    calls = (
        ("deploy", "maintenance", "activate", """    name: Cover production
    needs: candidate-acceptance
    if: >-
      !cancelled() && needs.candidate-acceptance.result == 'success' &&
      github.actor == 'github-actions[bot]' && (inputs.mode == 'deploy' || inputs.mode == 'baseline-reconcile')
    permissions:
      contents: read
      actions: read"""),
        ("qa", "maintenance", "confirm", """    name: Confirm maintenance at handoff
    if: github.actor == 'github-actions[bot]'
    permissions:
      actions: read
      contents: read"""),
        ("qa", "release", "release", """    name: Reopen after verified cleanup
    needs: sequence
    if: success() && needs.sequence.result == 'success'
    permissions:
      actions: read
      contents: read"""),
    )
    ssh = ("PROD_SSH_HOST", "PROD_SSH_USER", "PROD_SSH_KEY")
    for caller, job, phase, header in calls:
        source = sources[caller]
        case.assertEqual(source.count(f"\n  {job}:\n"), 1)
        body = re.sub(r"^  #.*$", "", _job_blocks(source)[job], flags=re.MULTILINE).rstrip()
        names = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID") + (ssh if phase == "activate" else ())
        expected = [
            header, "    uses: ./.github/workflows/platform-maintenance.yml",
            "    with:", "      phase: " + phase, "    secrets:",
            *(f"      {name}: " + "${{ secrets." + name + " }}" for name in names),
        ]
        case.assertEqual(body, "\n".join(expected))

    callee = sources["callee"]
    controller = sources["controller"]
    transport = sources["transport"]
    case.assertIn("on:\n  workflow_call:", callee)
    case.assertIn("group: platform-maintenance-route", callee)
    case.assertIn("    environment: production", callee)
    case.assertIn("permissions:\n  contents: read\n  actions: read\n", callee)
    case.assertLessEqual(len(controller.encode()), 65536)
    case.assertNotIn("actions/checkout", callee)
    case.assertNotIn("secrets: inherit", callee)
    for name in ssh:
        case.assertIn(name + ": ${{ inputs.phase == 'activate' && secrets." + name + " || '' }}", callee)
    # Pin bootstrap, permissions, inputs and handler as a unit. The controller
    # independently checks its source inputs and transport before execution.
    case.assertEqual(hashlib.sha256(callee.encode()).hexdigest(),
                     "d4bce3e81978d6248f69dcf4872df4ccedf5ba5669fe2633ad821a6d16ee7c8b")
    case.assertIn('expected = "' + hashlib.sha256(controller.encode()).hexdigest() + '"', callee)
    case.assertIn('digest(raw) == "' + hashlib.sha256(transport.encode()).hexdigest() + '"', controller)
    for guard in (
        "with tempfile.TemporaryDirectory(", "transport[\"_safe_host_ssh\"]",
        'os.environ.update({"PATH": "/usr/bin:/bin", "LC_ALL": "C"})',
        "for version in (4, 6):", "--clear-groups --no-new-privs",
        "/usr/bin/env -i /usr/bin/curl -q -{version}", "--noproxy '*'",
        "--max-redirs 0", "https://old-sparky.com/cdn-cgi/trace",
    ):
        case.assertIn(guard, controller)


class ProductionSecretJobIsolationTests(unittest.TestCase):
    def test_deploy_dag_places_build_and_production_consumers_on_distinct_jobs(self) -> None:
        source = _workflow("platform-production-deploy.yml")
        jobs = _job_blocks(source)
        self.assertIn("if: ${{ always() }}", jobs["validate-dispatch"])
        self.assertIn("      - validate-dispatch\n", jobs["build-release"])
        self.assertIn("      - validate-classifier\n", jobs["build-release"])
        self.assertIn("actions/checkout@", jobs["build-release"])
        builder_action = REPO_ROOT / ".github/actions/platform-release-build"
        action_source = (builder_action / "action.yml").read_text(encoding="utf-8")
        build_source = (builder_action / "build.sh").read_text(encoding="utf-8")
        self.assertIn('"$ci_build_root/platform/tools/platform_build_release.sh"', build_source)
        self.assertIn("actions/upload-artifact@", action_source)
        self.assertIn("value: ${{ steps.publish.outputs.artifact-id }}", action_source)
        self.assertNotIn("actions/attest", action_source)
        for producer_name in ("build-release", "build-deploy-release"):
            producer = jobs[producer_name]
            self.assertIn(
                "uses: ./trusted-release-builder/.github/actions/platform-release-build",
                producer,
            )
            self.assertIn("artifact_id:", producer)
            self.assertIn("actions: read", producer)
            self.assertIn("contents: read", producer)
            self.assertNotIn("id-token: write", producer)
            self.assertNotIn("attestations: write", producer)
            self.assertNotRegex(producer, r"secrets\.PROD_SSH_")
            self.assertNotIn("environment: production", producer)
        self.assertIn("needs.host-capability-preflight.result == 'success'", jobs["preflight"])
        self.assertIn('/usr/bin/python3.12 -I -B "$HOST_TOOLS_DISPATCHER"', jobs["preflight"])
        self.assertNotIn("current/tools/platform_workflow_remote_dispatch.py", jobs["preflight"])
        host_preflight = jobs["host-capability-preflight"]
        self.assertIn("Rebind outer artifact and verify source-bound inner bundle before extraction", host_preflight)
        self.assertIn('actions/artifacts/${HOST_TOOLS_ARTIFACT_ID}', host_preflight)
        self.assertIn('actions/artifacts/${HOST_TOOLS_ARTIFACT_ID}/zip', host_preflight)
        self.assertIn('workflow_run.get("head_sha") != source_sha', host_preflight)
        self.assertIn('--expected-source-sha "$HOST_TOOLS_SHA"', host_preflight)
        self.assertIn('--source-root "$GITHUB_WORKSPACE/host-tools-source"', host_preflight)
        self.assertIn("inputs.mode == 'deploy' || inputs.mode == 'preflight'", jobs["build-host-tools"])
        self.assertIn("inputs.mode == 'deploy' || inputs.mode == 'preflight'", jobs["host-capability-preflight"])
        self.assertIn("needs:\n      - validate-dispatch\n      - build-release", source)
        self.assertIn("needs.build-release.result == 'success'", jobs["production"])
        self.assertIn("needs.build-deploy-release.result == 'success'", jobs["production"])
        self.assertIn("path: trusted-classifier", jobs["production"])
        self.assertNotIn("ref: ${{ env.TARGET_SHA }}", jobs["production"])
        self.assertIn("actions/download-artifact@", jobs["production"])
        self.assertIn("PUBLISHED_ARTIFACT_ID", jobs["production"])
        self.assertNotIn("id-token: write", jobs["production"])

        production = jobs["production"]
        host_source_checkout = production.index(
            "Checkout exact pinned host-tools source for production verifier"
        )
        host_tools_revalidation = production.index(
            "Revalidate host-tools contract before production side effects"
        )
        self.assertLess(host_source_checkout, host_tools_revalidation)
        self.assertLess(
            host_source_checkout,
            production.index("Validate deployment secrets"),
        )
        self.assertIn("ref: ${{ env.HOST_TOOLS_SHA }}", production)
        self.assertIn("path: host-tools-source", production)
        self.assertIn("fetch-depth: 1", production)
        self.assertIn("persist-credentials: false", production)
        host_contract = production[
            host_tools_revalidation : production.index(
                "Upload verified CI artifact", host_tools_revalidation
            )
        ]
        self.assertIn('git -C "$host_tools_source" rev-parse HEAD', host_contract)
        self.assertIn(
            'git -C "$host_tools_source" status --porcelain=v1 --untracked-files=all -- platform/tools',
            host_contract,
        )
        self.assertLess(
            host_tools_revalidation,
            production.index("Remove exact pinned host-tools source"),
        )
        self.assertIn(
            'test ! -e "$host_tools_source" && test ! -L "$host_tools_source"',
            production,
        )

    def test_external_load_dag_propagates_setup_and_cleanup_barriers(self) -> None:
        source = _workflow("platform-production-external-load.yml")
        jobs = _job_blocks(source)
        self.assertIn("if: ${{ always() }}", jobs["validate-external-inputs"])
        self.assertIn(
            "needs:\n      - validate-external-inputs\n      - resolve-host-tools-pin\n    if:",
            jobs["fixture-setup"],
        )
        self.assertIn("environment: production", jobs["fixture-setup"])
        self.assertIn("manifest_ready:", jobs["fixture-setup"])
        derive = jobs["derive-diagnostic-source-binding"]
        self.assertIn("needs.validate-external-inputs.result == 'success'", derive)
        self.assertIn("needs.fixture-setup.outputs.manifest_ready == '1'", derive)
        self.assertNotIn("load-client", derive)
        self.assertNotIn("environment: production", derive)
        self.assertNotRegex(derive, r"secrets\.PROD_SSH_")
        self.assertIn("actions: read", derive)
        self.assertIn("contents: read", derive)
        self.assertIn("ref: ${{ env.SOURCE_GIT_SHA }}", derive)
        self.assertIn("persist-credentials: false", derive)
        self.assertIn("      - derive-diagnostic-source-binding\n", jobs["cpu-diagnostic-pair"])
        self.assertIn(
            "needs.derive-diagnostic-source-binding.result == 'success'",
            jobs["cpu-diagnostic-pair"],
        )
        self.assertNotIn("platform_load.py", jobs["cpu-diagnostic-pair"])
        self.assertIn("needs:\n      - validate-external-inputs\n      - fixture-setup", jobs["load-client"])
        self.assertIn("actions/checkout@", jobs["load-client"])
        self.assertNotRegex(jobs["load-client"], r"secrets\.PROD_SSH_")
        self.assertIn("needs:\n      - validate-external-inputs\n      - resolve-host-tools-pin\n      - fixture-setup\n      - load-client", jobs["fixture-finalize"])
        self.assertIn("if: ${{ always()", jobs["fixture-finalize"])
        self.assertIn("if: ${{ always()", jobs["evaluate-load"])
        self.assertIn("needs.fixture-finalize.outputs.cleanup_status", jobs["evaluate-load"])
        self.assertIn("steps.cleanup.outputs.cleanup_status", jobs["fixture-finalize"])
        self.assertIn("Remove fixture-setup SSH material", jobs["fixture-setup"])
        self.assertIn("Remove finalizer SSH material", jobs["fixture-finalize"])

        fixture_setup = jobs["fixture-setup"]
        finalizer = jobs["fixture-finalize"]
        self.assertIn("supervisor_exit_status:", fixture_setup)
        self.assertIn("pre_candidate_cleanup_allowed:", fixture_setup)
        self.assertIn("rb\"(?:0|[1-9][0-9]{0,2})\\n\"", fixture_setup)
        self.assertIn("if value > 255", fixture_setup)
        self.assertIn("needs.load-client.result == 'skipped'", finalizer)
        self.assertIn("needs['cpu-diagnostic-pair'].result == 'skipped'", finalizer)
        self.assertIn("needs.fixture-setup.outputs.pre_candidate_cleanup_allowed == '1'", finalizer)
        self.assertIn("needs.fixture-setup.outputs.manifest_ready != '1'", finalizer)
        self.assertIn("needs.fixture-setup.outputs.manifest_ready == '1'", finalizer)
        self.assertIn("needs.namespace-containment-barrier.outputs.namespace_closed_status == '0'", finalizer)
        self.assertIn("manual_required=1", jobs["namespace-containment-manual-barrier"])
        self.assertIn("external-cleanup-exports < \"$input_path\"", finalizer)
        self.assertIn("supervisor_status", fixture_setup)

        cleanup_conditions: list[str] = []
        finalizer_lines = finalizer.splitlines()
        for index, line in enumerate(finalizer_lines):
            if line.strip() != "if: >-":
                continue
            condition_lines: list[str] = []
            for following in finalizer_lines[index + 1:]:
                if not following.startswith("          "):
                    break
                condition_lines.append(following.strip())
            if condition_lines and condition_lines[0].startswith("always() &&"):
                cleanup_conditions.append(" ".join(condition_lines))
        self.assertEqual(len(cleanup_conditions), 5)
        self.assertEqual(cleanup_conditions[1], cleanup_conditions[4])
        ssh_condition = cleanup_conditions[2]
        identity_gate = "steps.revalidate-finalizer.outputs.cleanup_identity_status == '0'"
        self.assertEqual(ssh_condition, f"{cleanup_conditions[1]} && {identity_gate}")
        self.assertIn("needs.fixture-setup.outputs.pre_candidate_cleanup_allowed == '1'", cleanup_conditions[0])
        condition = cleanup_conditions[1]
        signal_condition = cleanup_conditions[3]
        skipped_expression = re.search(
            r"LIFECYCLE_CLIENT_SKIPPED: >-\s+\$\{\{ (.*?) \}\}", finalizer, re.S,
        )
        self.assertIsNotNone(skipped_expression)
        condition = condition.replace(
            "env.LIFECYCLE_CLIENT_SKIPPED == 'true'",
            "(" + " ".join(skipped_expression.group(1).split()) + ")",
        )
        substitutions = {
            "steps.private-recovery.outputs.mode == 'partial'": "private_partial",
            "steps.private-recovery.outputs.mode == 'ready'": "private_ready",
            "inputs.profile_id == 'tournament-lifecycle-10k-v1'": "lifecycle",
            "needs['cpu-diagnostic-pair'].result == 'skipped'": "pair_skipped",
            "needs.namespace-containment-barrier.outputs.namespace_closed_status == '0'": "namespace_closed",
            "needs.namespace-containment-manual-barrier.outputs.manual_required == '0'": "manual_clear",
            "needs.fixture-setup.outputs.pre_candidate_cleanup_allowed == '1'": "cleanup_flag",
            "needs.fixture-setup.outputs.manifest_ready != '1'": "manifest_missing",
            "needs.fixture-setup.outputs.setup_status == '0'": "setup_success",
            "needs.fixture-setup.outputs.manifest_ready == '1'": "manifest_ready",
            "needs.load-client.result == 'skipped'": "load_skipped",
            "inputs.cpu_diagnostic_only == true": "cpu_only",
            "inputs.ssr_capacity_diagnostic_only == true": "ssr_only",
            "always()": "always_true",
        }
        for original, replacement in substitutions.items():
            condition = condition.replace(original, replacement)
            signal_condition = signal_condition.replace(original, replacement)
        condition = condition.replace("&&", " and ").replace("||", " or ")
        signal_condition = signal_condition.replace("&&", " and ").replace("||", " or ")

        def allows_cleanup(*, signal: bool = False, **overrides: bool) -> bool:
            values = {
                "private_partial": False,
                "private_ready": False,
                "lifecycle": False,
                "always_true": True,
                "namespace_closed": False,
                "manual_clear": False,
                "cpu_only": True,
                "ssr_only": False,
                "cleanup_flag": True,
                "manifest_missing": True,
                "setup_success": False,
                "manifest_ready": False,
                "load_skipped": True,
                "pair_skipped": True,
                **overrides,
            }
            return bool(eval(signal_condition if signal else condition, {"__builtins__": {}}, values))

        self.assertTrue(allows_cleanup())
        self.assertTrue(allows_cleanup(
            cleanup_flag=False, manifest_missing=False,
            setup_success=True, manifest_ready=True,
        ))
        self.assertTrue(allows_cleanup(namespace_closed=True, manual_clear=True, cleanup_flag=False))
        classifier = finalizer.split("id: private-recovery\n", 1)[1].split("\n      - name:", 1)[0]
        self.assertIn("LOAD_RESULT: ${{ needs.load-client.result }}", classifier)
        self.assertIn("PAIR_RESULT: ${{ needs['cpu-diagnostic-pair'].result }}", classifier)
        self.assertIn("NORMAL_CONFIRMATION: ${{ inputs.confirmation == 'RUN-PRODUCTION-EXTERNAL-LOAD' }}", classifier)
        classify = textwrap.dedent(classifier.split("run: |\n", 1)[1])
        initial = dict(
            GITHUB_RUN_ATTEMPT="1", VALIDATION_RESULT="success", NORMAL_CONFIRMATION="true",
            LOAD_RESULT="skipped", PAIR_RESULT="skipped", CANDIDATE_ARTIFACT_ID="", PAIR_ARTIFACT_ID="",
            CPU_PAIR="false", CPU_DIAGNOSTIC_ONLY="false", SSR_CAPACITY_DIAGNOSTIC_ONLY="false",
            TIMEOUT_DIAGNOSTICS="false", PROFILE_ID="ready-vote-slo-v2", PRIVATE_READY_HANDOFF="b" * 64,
            PRIVATE_READY_DESCRIPTOR="", SETUP_STATUS="1", MANIFEST_READY="0", PRE_CANDIDATE="1", SUPERVISOR_EXIT="2",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "outputs"

            def authorize(expected, **changes):
                output.write_text("")
                env = {**initial, **changes, "GITHUB_OUTPUT": str(output)}
                result = subprocess.run(
                    ["/bin/bash", "-c", classify], env=env, capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text(), f"mode={expected}\n" if expected else "")
                state = dict(
                    cpu_only=False, private_partial=expected == "partial", private_ready=expected == "ready",
                    manifest_ready=env["MANIFEST_READY"] == "1", load_skipped=env["LOAD_RESULT"] == "skipped",
                    pair_skipped=env["PAIR_RESULT"] == "skipped",
                )
                self.assertEqual(allows_cleanup(**state), bool(expected))
                self.assertEqual(allows_cleanup(signal=True, **state), expected == "ready")

            complete = dict(SETUP_STATUS="0", MANIFEST_READY="1", PRE_CANDIDATE="0", SUPERVISOR_EXIT="")
            authorize("partial")
            authorize("ready", **complete)
            paired = dict(CPU_PAIR="true", PROFILE_ID="authenticated-page-load-v1")
            authorize("partial", **paired)
            authorize("ready", **complete, **paired)
            authorize("", CPU_PAIR="true")
            authorize("", **complete, CPU_PAIR="true")
            for drift in (
                dict(GITHUB_RUN_ATTEMPT="2"), dict(VALIDATION_RESULT="failure"), dict(NORMAL_CONFIRMATION="false"),
                dict(CPU_PAIR=""), dict(CPU_DIAGNOSTIC_ONLY="true"), dict(SSR_CAPACITY_DIAGNOSTIC_ONLY="true"),
                dict(TIMEOUT_DIAGNOSTICS="true"), dict(PROFILE_ID="read-mix-concurrency-ramp-v1"),
                dict(PROFILE_ID="tournament-lifecycle-10k-v1"), dict(PRIVATE_READY_HANDOFF=""),
                dict(CANDIDATE_ARTIFACT_ID="10"), dict(PAIR_ARTIFACT_ID="20"),
                *({job: status} for job in ("LOAD_RESULT", "PAIR_RESULT") for status in ("", "success", "failure", "cancelled")),
            ):
                authorize("", **drift)
                authorize("", **complete, **drift)
                authorize("", **(paired | drift))
                authorize("", **(paired | complete | drift))
            for marker in ("", "0", "02", "invalid", "256"):
                authorize("", SUPERVISOR_EXIT=marker)
                authorize("", **paired, SUPERVISOR_EXIT=marker)
            authorize("", PRE_CANDIDATE="0")
            authorize("", PRIVATE_READY_DESCRIPTOR="unexpected")
            authorize("", SETUP_STATUS="0")
            authorize("", MANIFEST_READY="1")
        lifecycle = {"lifecycle": True, "cpu_only": False, "ssr_only": False}
        self.assertTrue(allows_cleanup(**lifecycle))
        self.assertFalse(allows_cleanup(signal=True, **lifecycle))
        ready = {**lifecycle, "cleanup_flag": False, "manifest_missing": False, "setup_success": True, "manifest_ready": True}
        for signal in (True, False):
            self.assertTrue(allows_cleanup(signal=signal, **ready))
            for change in ({"load_skipped": False}, {"pair_skipped": False}, {"setup_success": False}):
                self.assertFalse(allows_cleanup(signal=signal, **{**ready, **change}))
            started = {**ready, "load_skipped": False, "namespace_closed": True}
            self.assertFalse(allows_cleanup(signal=signal, **started))
            self.assertTrue(allows_cleanup(signal=signal, **started, manual_clear=True))
        for denied in (
            {"cleanup_flag": False},
            {"manifest_missing": False},
            {"setup_success": False, "cleanup_flag": False},
            {"manifest_ready": False, "cleanup_flag": False},
            {"load_skipped": False},
            {"pair_skipped": False},
            {"cpu_only": False, "ssr_only": False},
        ):
            with self.subTest(denied=denied):
                self.assertFalse(allows_cleanup(**denied))
        self.assertIn(
            "needs.fixture-setup.outputs.manifest_ready == '1'",
            finalizer[finalizer.index("id: external-finalize"):],
        )
        self.assertIn("namespace_closed_status == '0'", finalizer[finalizer.index("id: cleanup"):])

        parser_match = re.search(
            r"(?ms)^\s*read_supervisor_exit_status\(\) \{\n\s*/usr/bin/python3 - \"\$1\" <<'PY'\n(.*?)^\s*PY\n\s*\}",
            fixture_setup,
        )
        self.assertIsNotNone(parser_match)
        parser_source = textwrap.dedent(parser_match.group(1))

        def parse_status(raw: bytes) -> subprocess.CompletedProcess[bytes]:
            with tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                marker = directory / "supervisor.exit"
                marker.write_bytes(raw)
                marker.chmod(0o600)
                return subprocess.run(
                    [sys.executable, "-c", parser_source, str(marker)],
                    capture_output=True,
                    check=False,
                )

        for valid in (b"0\n", b"1\n", b"137\n", b"255\n"):
            with self.subTest(valid_status=valid):
                parsed = parse_status(valid)
                self.assertEqual(parsed.returncode, 0)
                self.assertEqual(parsed.stdout, valid)
                self.assertEqual(parsed.stderr, b"")
        for malformed in (b"00\n", b"+1\n", b"256\n", b"1", b"1\n\n", b"\xff\n"):
            with self.subTest(invalid_status=malformed):
                parsed = parse_status(malformed)
                self.assertEqual(parsed.returncode, 2)
                self.assertEqual(parsed.stdout, b"")
                self.assertEqual(parsed.stderr, b"")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            marker = directory / "supervisor.exit"
            marker.write_bytes(b"1\n")
            marker.chmod(0o600)
            hardlink = directory / "linked"
            os.link(marker, hardlink)
            linked = subprocess.run(
                [sys.executable, "-c", parser_source, str(marker)],
                capture_output=True,
                check=False,
            )
            self.assertEqual(linked.returncode, 2)
            self.assertEqual(linked.stdout, b"")

    def test_live_launch_sanitizer_is_a_fresh_secret_free_failure_barrier(self) -> None:
        source = _workflow("platform-live-launch.yml")
        jobs = _job_blocks(source)
        self.assertIn("if: ${{ always() }}", jobs["validate-live-inputs"])
        self.assertIn("needs: validate-live-inputs", jobs["live-sanity"])
        self.assertIn("environment: production", jobs["live-sanity"])
        self.assertIn("needs: live-sanity", jobs["sanitize-live-report"])
        self.assertIn("if: ${{ always() }}", jobs["sanitize-live-report"])
        self.assertNotIn("actions/checkout@", jobs["sanitize-live-report"])
        self.assertIn("platform-live-launch-sanitized-", jobs["live-sanity"])
        self.assertNotIn("platform-live-launch-raw-", jobs["live-sanity"])
        self.assertNotRegex(jobs["sanitize-live-report"], r"secrets\.PROD_SSH_")
        self.assertIn("download", jobs["sanitize-live-report"].lower())
        self.assertIn("steps.cleanup_ssh.outcome == 'success'", jobs["live-sanity"])
        self.assertIn('input_path="$RUNNER_TEMP/live-launch-input.json"', jobs["live-sanity"])
        self.assertIn('rm -f -- "$input_path"', jobs["live-sanity"])
        self.assertIn('test ! -e "$input_path"', jobs["live-sanity"])
        self.assertNotIn("actions/checkout@", jobs["live-sanity"])
        self.assertIn("HANDOFF_ARTIFACT_ID", jobs["live-sanity"])
        self.assertNotIn("artifact-digest", jobs["live-sanity"])
        self.assertIn('metadata.get("digest")', jobs["live-sanity"])
        self.assertIn("MAX_ARCHIVE_BYTES", jobs["live-sanity"])
        self.assertIn("ArtifactRedirect", jobs["live-sanity"])
        self.assertIn("trap cleanup_raw_report EXIT", jobs["live-sanity"])
        self.assertIn("contents: none", jobs["live-sanity"])
        self.assertIn("contents: read", jobs["validate-live-inputs"])

    def test_candidate_jobs_never_receive_production_ssh_secrets(self) -> None:
        candidate_markers = (
            "platform_build_release.sh",
            "platform_load.py",
            "platform_live_launch_report.py",
            "platform_cpu_diagnostic_pair.py",
        )
        for workflow_name in (
            "platform-production-deploy.yml",
            "platform-production-external-load.yml",
            "platform-live-launch.yml",
        ):
            jobs = _job_blocks(_workflow(workflow_name))
            for job_name, body in jobs.items():
                if any(marker in body for marker in candidate_markers):
                    if job_name == "cpu-diagnostic-pair":
                        self.assertIn("ref: ${{ env.TARGET_SHA }}", body)
                        self.assertIn("test \"$(git rev-parse HEAD)\" = \"$TARGET_SHA\"", body)
                        self.assertIn("needs:\n      - validate-external-inputs", body)
                        continue
                    self.assertNotRegex(
                        body,
                        r"(?:secrets\.PROD_SSH_|PROD_SSH_(?:HOST|USER|KEY):)",
                        f"candidate code and deployment credentials share {workflow_name}:{job_name}",
                    )

    def test_secret_jobs_are_fresh_fixed_dispatch_boundaries(self) -> None:
        sources = _maintenance_sources()
        _assert_maintenance_boundary(self, sources)
        for part, before, after in (
            ("deploy", "  maintenance:\n", "  other:\n"),
            ("deploy", "./.github/workflows/platform-maintenance.yml", "foreign/workflow@main"),
            ("deploy", "      phase: activate", "      phase: confirm"),
            ("deploy", "      phase: activate", "      phase: activate\n    steps: []"),
            ("deploy", "      phase: activate\n    secrets:", "      phase: activate\n    secrets: inherit"),
            ("deploy", "      phase: activate\n    secrets:", "      phase: activate\n    secrets:\n      EXTRA: value"),
            ("qa", "      phase: release", "      phase: activate"),
            ("callee", "environment: production", "environment: other"),
            ("callee", "steps:\n", "steps:\n      - uses: actions/checkout@main\n"),
            ("callee", "inputs.phase == 'activate' && secrets.PROD_SSH_KEY", "secrets.PROD_SSH_KEY"),
            ("callee", "expected = \"", "expected = \"0"),
            ("controller", "--max-redirs 0", "--max-redirs 1"),
            ("transport", "StrictHostKeyChecking yes", "StrictHostKeyChecking no"),
        ):
            with self.subTest(part=part, mutation=after):
                self.assertIn(before, sources[part])
                altered = {**sources, part: sources[part].replace(before, after, 1)}
                with self.assertRaises(AssertionError):
                    _assert_maintenance_boundary(self, altered)
        for workflow_name in (
            "platform-production-deploy.yml",
            "platform-production-external-load.yml",
            "platform-live-launch.yml",
        ):
            jobs = _job_blocks(_workflow(workflow_name))
            secret_jobs = {
                name: body
                for name, body in jobs.items()
                if "secrets.PROD_SSH_KEY" in body
            }
            if workflow_name == "platform-production-deploy.yml":
                # Verified above as a non-executable forward to the fixed production job.
                self.assertEqual(secret_jobs.pop("maintenance"), _job_blocks(sources["deploy"])["maintenance"])
            self.assertTrue(secret_jobs, workflow_name)
            for job_name, body in secret_jobs.items():
                if job_name == "production":
                    self.assertIn("actions/checkout@", body, f"{workflow_name}:{job_name}")
                    self.assertIn("path: trusted-classifier", body, f"{workflow_name}:{job_name}")
                    self.assertNotIn("ref: ${{ env.TARGET_SHA }}", body, f"{workflow_name}:{job_name}")
                elif job_name == "host-capability-preflight":
                    self.assertIn("actions/checkout@", body, f"{workflow_name}:{job_name}")
                    self.assertIn("ref: ${{ env.TARGET_SHA }}", body, f"{workflow_name}:{job_name}")
                    self.assertIn("fetch-depth: 1", body, f"{workflow_name}:{job_name}")
                    self.assertIn("persist-credentials: false", body, f"{workflow_name}:{job_name}")
                    self.assertIn("path: target-source", body, f"{workflow_name}:{job_name}")
                    self.assertIn("needs.validate-dispatch.result == 'success'", body)
                    self.assertLess(
                        body.index("Rebind outer artifact and verify source-bound inner bundle before extraction"),
                        body.index("Validate root SSH identity and installed generation"),
                    )
                    self.assertIn('actions/artifacts/${HOST_TOOLS_ARTIFACT_ID}', body)
                    self.assertIn('--expected-source-sha "$HOST_TOOLS_SHA"', body)
                    self.assertIn('--source-root "$GITHUB_WORKSPACE/host-tools-source"', body)
                    self.assertIn("workflow_run.get(\"head_sha\") != source_sha", body)
                    self.assertNotIn("gh attestation verify", body)
                    self.assertNotIn("attestations: write", body)
                    self.assertIn(
                        '/usr/bin/python3 -I -B "$GITHUB_WORKSPACE/host-tools-source/platform/tools/platform_host_tools_bundle.py" verify',
                        body,
                    )
                    self.assertNotIn(
                        '$GITHUB_WORKSPACE/target-source/platform/tools/platform_host_tools_bundle.py',
                        body,
                    )
                    self.assertIn(
                        '"$GITHUB_WORKSPACE/target-source/platform/tools/platform_host_tools_installed_check.py"',
                        body,
                    )
                elif job_name == "cpu-diagnostic-pair":
                    self.assertIn("ref: ${{ env.TARGET_SHA }}", body)
                    self.assertIn("test \"$(git rev-parse HEAD)\" = \"$TARGET_SHA\"", body)
                    self.assertIn("platform_cpu_diagnostic_pair.py parent", body)
                    self.assertIn("needs:\n      - validate-external-inputs", body)
                    pair_source = (
                        REPO_ROOT / "platform" / "tools" / "platform_cpu_diagnostic_pair.py"
                    ).read_text(encoding="utf-8")
                    self.assertIn(
                        "/opt/oldsparky/platform/current/tools/platform_workflow_remote_dispatch.py",
                        pair_source,
                    )
                    self.assertIn('"cpu-diagnostic-plan"', pair_source)
                    self.assertIn("clear_worker_environment=True", pair_source)
                    self.assertIn("_hide_ssh_material(", pair_source)
                else:
                    self.assertNotIn("actions/checkout@", body, f"{workflow_name}:{job_name}")
                self.assertNotRegex(
                    body,
                    r"platform_(?:build_release|load|live_launch_report)\.py|platform_build_release\.sh",
                    f"candidate executable in {workflow_name}:{job_name}",
                )
                self.assertIn("environment: production", body, f"{workflow_name}:{job_name}")
                if job_name != "cpu-diagnostic-pair":
                    self.assertIn("platform_workflow_remote_dispatch.py", body)
                self.assertNotIn("bash -s --", body, f"{workflow_name}:{job_name}")
                self.assertNotRegex(body, r"\bssh\s+[^\n]*&\s*$")

    def test_remote_fixture_background_is_detached_at_trusted_boundary(self) -> None:
        dispatcher = DISPATCHER.read_text(encoding="utf-8")
        self.assertIn("start_new_session=True", dispatcher)
        self.assertIn("close_fds=True", dispatcher)
        self.assertIn('stdin=subprocess.PIPE', dispatcher)
        self.assertIn('_control_email_stdin(payload["control_email"])', dispatcher)
        external = _workflow("platform-production-external-load.yml")
        self.assertIn(
            'external-fixture --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT" < "$input_path"',
            external,
        )
        self.assertNotIn(
            'external-fixture --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT" < "$input_path" &',
            external,
        )
        self.assertNotIn("ssh \"$PROD_SSH_USER@$PROD_SSH_HOST\" bash", external)

    def test_deploy_validation_is_always_running_and_precedes_mode_branches(self) -> None:
        source = _workflow("platform-production-deploy.yml")
        jobs = _job_blocks(source)
        validation = jobs["validate-dispatch"]
        self.assertIn("if: ${{ always() }}", validation)
        self.assertIn('case "$DEPLOY_MODE" in', validation)
        self.assertIn("preflight|deploy|baseline-reconcile|recovery-deploy)", validation)
        self.assertIn("platform_workflow_input_guard.py deployment", validation)
        for argument in (
            "--classifier-run-id",
            "--classifier-run-attempt",
            "--web-compression",
        ):
            self.assertIn(argument, validation)
        self.assertIn("needs: validate-dispatch", source)
        for mode in ("inputs.mode == 'preflight'", "inputs.mode == 'deploy'"):
            self.assertIn(mode, source)
        self.assertLess(
            source.index("case \"$DEPLOY_MODE\" in"),
            source.index("inputs.mode == 'preflight'"),
        )
        self.assertLess(
            source.index("case \"$DEPLOY_MODE\" in"),
            source.index("inputs.mode == 'deploy'"),
        )
        self.assertIn("needs.validate-dispatch.result == 'success'", source)

    def test_secret_consumers_revalidate_closed_handoffs_and_exact_sha(self) -> None:
        deploy = _workflow("platform-production-deploy.yml")
        external = _workflow("platform-production-external-load.yml")
        live = _workflow("platform-live-launch.yml")
        for source in (deploy, external, live):
            self.assertIn("exact target SHA", source)
            self.assertIn("set(payload)", source)
        self.assertIn("RELEASE.provenance.json", deploy)
        self.assertIn("PUBLISHED_ARTIFACT_DIGEST", deploy)
        self.assertIn("sha256sum -c", deploy)
        self.assertIn(
            'trusted_tool="$trusted_root/platform/tools/platform_production_classifier_artifact.py"',
            deploy,
        )
        self.assertIn('"$trusted_tool" manifest "$route_dir/artifact.zip"', deploy)
        self.assertIn('--target-sha "$TARGET_SHA"', deploy)
        self.assertIn("--require-reconcile-source", deploy)
        self.assertIn("trusted_classifier_default.outputs.sha", deploy)
        self.assertIn("digest", deploy)


if __name__ == "__main__":
    unittest.main()
