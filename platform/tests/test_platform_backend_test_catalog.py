from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from tools import platform_test_catalog as catalog


class PlatformBackendTestCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cases = catalog.discover_test_cases()

    def test_catalog_is_snapshot_complete_and_unique(self) -> None:
        self.assertEqual(catalog.catalog_issues(self.cases), [])
        self.assertEqual(catalog.intentional_skip_issues(self.cases), [])
        ids = [case.test_id for case in self.cases]
        self.assertEqual(len(ids), len(set(ids)))
        snapshot = catalog.registry_payload()["snapshot"]
        for field, expected in catalog.EXPECTED_SNAPSHOT.items():
            if field in snapshot:
                self.assertEqual(snapshot[field], expected)
        tool_contract_ids = {
            case.test_id
            for case in catalog.cases_for_contour("backend-tool-contract", self.cases)
        }
        self.assertIn(
            "tests.test_platform_backup_restore_drill.PlatformBackupRestoreDrillTests.test_run_disk_guarded_command_captures_only_opted_in_failure_output",
            tool_contract_ids,
        )
        self.assertIn(
            "tests.test_platform_backup_restore_drill.PlatformBackupRestoreDrillTests.test_run_disk_guarded_command_preserves_primary_when_reap_fails",
            tool_contract_ids,
        )

        from tools.platform_ci_classifier import ClassifierError, classify
        from tools.platform_early_change_checks import (
            SOURCE_OWNER_MODULES,
            _parse_name_status,
            select_priority_modules,
            validate_classifier_binding,
            validate_workflow_binding,
        )
        from tools.platform_test_runner import _parse_args, _select_cases
        from tools.platform_verify import (
            _backend_contour_command,
            _verification_contract_commands,
            impact_plan,
        )

        target_sha = "a" * 40
        path_owner = {
            "platform/tools/platform_backup_success_guard.py": "test_platform_backup_success_guard",
            "platform/tools/platform_incident_deploy_baseline.py": "test_platform_incident_deploy_baseline",
            "platform/tools/platform_release_chain_timing.py": "test_platform_release_chain_timing",
        }
        changed_paths = tuple(sorted(path_owner))
        route = classify(
            changed_paths,
            event="push",
            target_sha=target_sha,
            branch="dev",
        )
        self.assertFalse(route["fallback"])
        validate_classifier_binding(
            route,
            expected_digest=str(route["digest"]),
            expected_target_sha=target_sha,
            expected_event="push",
            expected_class="full",
            expected_fallback="false",
            expected_gates=route["expected_gates"],
        )
        workflow_identity = {
            "GITHUB_RUN_ID": "50230524923",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_SHA": target_sha,
            "GITHUB_EVENT_NAME": "push",
        }
        validate_workflow_binding(
            expected_run_id="50230524923",
            expected_run_attempt="2",
            expected_artifact_id="90210",
            expected_target_sha=target_sha,
            expected_event="push",
            environment=workflow_identity,
        )
        for field, altered in (
            ("GITHUB_RUN_ID", "50230524924"),
            ("GITHUB_RUN_ATTEMPT", "1"),
            ("GITHUB_SHA", "b" * 40),
            ("GITHUB_EVENT_NAME", "pull_request"),
        ):
            with self.subTest(workflow_identity=field), self.assertRaises(ValueError):
                validate_workflow_binding(
                    expected_run_id="50230524923",
                    expected_run_attempt="2",
                    expected_artifact_id="90210",
                    expected_target_sha=target_sha,
                    expected_event="push",
                    environment={**workflow_identity, field: altered},
                )
        with self.assertRaises(ValueError):
            validate_workflow_binding(
                expected_run_id="50230524923",
                expected_run_attempt="2",
                expected_artifact_id="0",
                expected_target_sha=target_sha,
                expected_event="push",
                environment=workflow_identity,
            )
        selected_modules, disposition = select_priority_modules(
            contour="backend-tool-contract",
            manifest=route,
            event="push",
            expected_target_sha=target_sha,
            changed_paths=changed_paths,
            change_records=tuple(("M", (path,)) for path in changed_paths),
            repo_root=Path(__file__).resolve().parents[2],
        )
        self.assertEqual(disposition, "prioritized")
        self.assertEqual(selected_modules, tuple(sorted(path_owner.values())))
        self.assertEqual(
            _parse_name_status(
                b"M\0platform/tools/platform_backup_success_guard.py\0"
                b"R100\0platform/tools/old_helper.py\0platform/tools/new_helper.py\0"
            ),
            (
                ("M", ("platform/tools/platform_backup_success_guard.py",)),
                (
                    "R100",
                    ("platform/tools/old_helper.py", "platform/tools/new_helper.py"),
                ),
            ),
        )
        with self.assertRaises(ValueError):
            _parse_name_status(b"R100\0platform/tools/old_helper.py\0")
        full_tool_cases = catalog.cases_for_contour("backend-tool-contract", self.cases)
        prioritized_cases = _select_cases(
            "backend-tool-contract", (), priority_modules=selected_modules
        )
        expected_prefix = tuple(
            case for case in full_tool_cases if case.module in set(selected_modules)
        )
        self.assertEqual(
            [case.test_id for case in prioritized_cases[: len(expected_prefix)]],
            [case.test_id for case in expected_prefix],
        )
        self.assertEqual(
            {case.test_id for case in prioritized_cases},
            {case.test_id for case in full_tool_cases},
        )
        self.assertEqual(len({case.test_id for case in prioritized_cases}), len(full_tool_cases))
        parsed_priority = _parse_args(
            [
                "--contour",
                "backend-tool-contract",
                "--prioritize",
                "test_platform_backup_success_guard",
                "--manifest",
                "owner-manifest.json",
                "--quiet",
            ]
        )
        self.assertEqual(parsed_priority.prioritize, ["test_platform_backup_success_guard"])
        with self.assertRaises(SystemExit):
            _select_cases("backend-tool-contract", (), priority_modules=("not_owned",))
        from contextlib import redirect_stderr
        from io import StringIO

        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            _parse_args(["--contour", "backend-unit", "--prioritize", "test_platform_backup_success_guard"])
        command = _backend_contour_command(
            "backend-tool-contract",
            [
                "--prioritize",
                "test_platform_backup_success_guard",
                "--manifest",
                "owner-manifest.json",
                "--summary",
                "owner-summary.json",
                "--quiet",
            ],
        )
        self.assertEqual(
            command[1:],
            [
                "--contour",
                "backend-tool-contract",
                "--prioritize",
                "test_platform_backup_success_guard",
                "--manifest",
                "owner-manifest.json",
                "--summary",
                "owner-summary.json",
                "--quiet",
            ],
        )

        expected_security_owners = {
            "backend-tool-contract": (
                "test_platform_backend_test_catalog",
                "test_platform_release_build_contract",
            ),
            "verification-contract": (
                "test_platform_ci_classifier",
                "test_platform_verification_contract",
            ),
        }
        self.assertEqual(
            SOURCE_OWNER_MODULES[".github/workflows/platform-security.yml"],
            expected_security_owners,
        )
        for source_path, contour_owners in SOURCE_OWNER_MODULES.items():
            with self.subTest(source_path=source_path):
                self.assertTrue((Path(__file__).resolve().parents[2] / source_path).is_file())
                source_route = classify(
                    [source_path], event="push", target_sha=target_sha, branch="dev"
                )
                source_plan = impact_plan([source_path])
                self.assertEqual(source_plan["status"], "routed")
                self.assertIs(source_plan["skip_authority"], False)
                for contour, expected_modules in contour_owners.items():
                    self.assertIn(contour, source_plan["owner_contours"])
                    self.assertTrue(
                        set(expected_modules).issubset(source_plan["owner_modules"])
                    )
                    exact_modules, exact_disposition = select_priority_modules(
                        contour=contour,
                        manifest=source_route,
                        event="push",
                        expected_target_sha=target_sha,
                        changed_paths=(source_path,),
                        change_records=(("M", (source_path,)),),
                        repo_root=Path(__file__).resolve().parents[2],
                    )
                    self.assertEqual(exact_disposition, "prioritized")
                    self.assertEqual(exact_modules, tuple(sorted(expected_modules)))
                    contour_cases = catalog.cases_for_contour(contour, self.cases)
                    ordered = _select_cases(
                        contour, (), priority_modules=exact_modules
                    )
                    prefix = tuple(
                        case for case in contour_cases if case.module in set(exact_modules)
                    )
                    self.assertEqual(
                        [case.test_id for case in ordered[: len(prefix)]],
                        [case.test_id for case in prefix],
                    )
                    self.assertEqual(
                        {case.test_id for case in ordered},
                        {case.test_id for case in contour_cases},
                    )
                    self.assertEqual(
                        len({case.test_id for case in ordered}), len(contour_cases)
                    )

        verification_priority = _parse_args(
            [
                "--contour",
                "verification-contract",
                "--prioritize",
                "test_platform_ci_classifier",
                "test_platform_verification_contract",
                "--manifest",
                "owner-manifest.json",
            ]
        )
        self.assertEqual(
            verification_priority.prioritize,
            ["test_platform_ci_classifier", "test_platform_verification_contract"],
        )
        _, verification_runner, _ = _verification_contract_commands(
            [
                "--prioritize",
                "test_platform_ci_classifier",
                "test_platform_verification_contract",
                "--manifest",
                "owner-manifest.json",
                "--quiet",
            ]
        )
        self.assertIn("--prioritize", verification_runner)
        self.assertEqual(
            verification_runner.count("test_platform_ci_classifier"), 1
        )
        self.assertEqual(
            verification_runner.count("test_platform_verification_contract"), 1
        )

        unknown_path = "platform/tools/platform_docs_check.py"
        unknown_route = classify(
            [unknown_path], event="push", target_sha=target_sha, branch="dev"
        )
        unknown_modules, unknown_disposition = select_priority_modules(
            contour="backend-tool-contract",
            manifest=unknown_route,
            event="push",
            expected_target_sha=target_sha,
            changed_paths=(unknown_path,),
            change_records=(("M", (unknown_path,)),),
            repo_root=Path(__file__).resolve().parents[2],
        )
        self.assertEqual(unknown_modules, ())
        self.assertNotEqual(unknown_disposition, "prioritized")

        removed_path = changed_paths[0]
        removed_modules, removed_disposition = select_priority_modules(
            contour="backend-tool-contract",
            manifest=classify(
                [removed_path], event="push", target_sha=target_sha, branch="dev"
            ),
            event="push",
            expected_target_sha=target_sha,
            changed_paths=(removed_path,),
            change_records=(("D", (removed_path,)),),
            repo_root=Path(__file__).resolve().parents[2],
        )
        self.assertEqual(removed_modules, ())
        self.assertNotEqual(removed_disposition, "prioritized")

        old_path = "platform/tools/platform_backup_success_guard.py"
        new_path = "platform/tools/platform_incident_deploy_baseline.py"
        renamed_route = classify(
            [new_path], event="push", target_sha=target_sha, branch="dev"
        )
        renamed_modules, renamed_disposition = select_priority_modules(
            contour="backend-tool-contract",
            manifest=renamed_route,
            event="push",
            expected_target_sha=target_sha,
            changed_paths=tuple(sorted((old_path, new_path))),
            change_records=(("R100", (old_path, new_path)),),
            repo_root=Path(__file__).resolve().parents[2],
        )
        self.assertEqual(renamed_modules, ())
        self.assertNotEqual(renamed_disposition, "prioritized")

        tampered_route = dict(route)
        tampered_route["target_sha"] = "b" * 40
        with self.assertRaises(ClassifierError):
            validate_classifier_binding(
                tampered_route,
                expected_digest=str(route["digest"]),
                expected_target_sha=target_sha,
                expected_event="push",
                expected_class="full",
                expected_fallback="false",
                expected_gates=route["expected_gates"],
            )

        import yaml

        workflow = yaml.safe_load(
            (Path(__file__).resolve().parents[2] / ".github/workflows/platform-security.yml")
            .read_text(encoding="utf-8")
        )
        classifier = workflow["jobs"]["classifier"]
        upload = next(
            step
            for step in classifier["steps"]
            if step.get("name") == "Publish route manifest"
        )
        self.assertEqual(upload.get("id"), "route_upload")
        self.assertEqual(
            classifier["outputs"]["route_artifact_id"],
            "${{ steps.route_upload.outputs.artifact-id }}",
        )
        backend_steps = workflow["jobs"]["backend-static"]["steps"]
        download = next(
            step
            for step in backend_steps
            if step.get("name") == "Download exact classifier artifact for owner ordering"
        )
        self.assertEqual(
            download["with"]["artifact-ids"],
            "${{ needs.classifier.outputs.route_artifact_id }}",
        )
        helper_index = next(
            index
            for index, step in enumerate(backend_steps)
            if step.get("name") == "Run the complete tool-contract contour with verified owners first"
        )
        owner_run = backend_steps[helper_index]["run"]
        self.assertLess(
            owner_run.index("tools/platform_verify.py backend-unit"),
            owner_run.index("tools/platform_early_change_checks.py"),
        )
        self.assertLess(
            owner_run.index("tools/platform_verify.py backend-unit"),
            owner_run.index("tools/platform_verify.py performance-contract"),
        )
        self.assertIn(
            "--contour backend-tool-contract", owner_run
        )
        self.assertNotIn("continue-on-error", backend_steps[helper_index])

        verification_job = workflow["jobs"]["verification-contract"]
        verification_steps = verification_job["steps"]
        verification_download = next(
            step
            for step in verification_steps
            if step.get("name")
            == "Download exact classifier artifact for verification owner ordering"
        )
        self.assertEqual(
            verification_download["with"]["artifact-ids"],
            "${{ needs.classifier.outputs.route_artifact_id }}",
        )
        self.assertEqual(
            verification_download["with"]["path"],
            "${{ runner.temp }}/platform-ci-route-${{ github.run_id }}-${{ github.run_attempt }}",
        )
        verification_run = next(
            step
            for step in verification_steps
            if step.get("name")
            == "Run canonical verification contract and external catalog contour once"
        )
        self.assertEqual(
            verification_run["env"]["PLATFORM_EARLY_ROUTE_ARTIFACT_ID"],
            "${{ needs.classifier.outputs.route_artifact_id }}",
        )
        for key in (
            "DIGEST",
            "TARGET_SHA",
            "EVENT",
            "CLASS",
            "FALLBACK",
            "GATES",
            "ARTIFACT_ID",
        ):
            self.assertIn(f"PLATFORM_EARLY_ROUTE_{key}", verification_run["env"])
        self.assertIn("--contour verification-contract", verification_run["run"])
        self.assertIn("tools/platform_early_change_checks.py", verification_run["run"])
        self.assertNotIn("tools/platform_verify.py verification-contract", verification_run["run"])
        self.assertNotIn("--focused", verification_run["run"])
        self.assertNotIn("continue-on-error", verification_run)

    def test_declared_module_owners_are_disjoint(self) -> None:
        declared = (
            set(catalog.EXTERNAL_MODULE_OWNERS),
            set(catalog.PERFORMANCE_MODULES),
            set(catalog.PRIVILEGED_MODULES),
            set(catalog.TOOL_MODULES),
            set(catalog.UNIT_MODULES),
        )
        self.assertEqual(sum(map(len, declared)), len(set().union(*declared)))

    def test_backend_aggregate_is_the_disjoint_union_of_contours(self) -> None:
        backend_ids = {case.test_id for case in catalog.backend_cases(self.cases)}
        contour_ids = [
            {case.test_id for case in catalog.cases_for_contour(contour, self.cases)}
            for contour in catalog.BACKEND_CONTOURS
        ]
        self.assertEqual(backend_ids, set().union(*contour_ids))
        for index, current in enumerate(contour_ids):
            for other in contour_ids[index + 1 :]:
                self.assertTrue(current.isdisjoint(other))

    def test_privileged_ci_shards_are_dynamic_disjoint_and_complete(self) -> None:
        shards = {
            name: catalog.cases_for_backend_privileged_shard(name, self.cases)
            for name in catalog.BACKEND_PRIVILEGED_SHARDS
        }
        self.assertEqual(tuple(shards), ("recovery-first", "recovery-second", "rollback-restore", "remaining"))
        privileged = catalog.cases_for_contour("backend-privileged", self.cases)
        self.assertCountEqual(
            [case.test_id for cases in shards.values() for case in cases],
            [case.test_id for case in privileged],
        )
        recovery = [case for case in privileged if case.module == catalog.BACKEND_PRIVILEGED_RECOVERY_MODULE]
        cutoff = "test_immutable_recovery_wrapper_rejects_partial_quiesce_snapshot_before_systemd"
        self.assertEqual(max(case.method_name for case in shards["recovery-first"]), cutoff)
        self.assertEqual(list(shards["recovery-first"]), [case for case in recovery if case.method_name <= cutoff])
        self.assertEqual(list(shards["recovery-second"]), [case for case in recovery if case.method_name > cutoff])
        rollback_modules = {"test_platform_candidate_rollback_lifecycle", "test_platform_backup_restore_drill"}
        self.assertEqual(
            list(shards["rollback-restore"]),
            [case for case in privileged if case.module in rollback_modules],
        )
        for name, cases in shards.items():
            self.assertTrue(cases)
            with self.subTest(shard=name), self.assertRaises(ValueError):
                catalog.cases_for_backend_privileged_shard(name, ())
        with self.assertRaises(ValueError):
            catalog.cases_for_backend_privileged_shard("recovery-boundaries", self.cases)

    def test_external_owners_are_explicit_and_excluded_from_backend(self) -> None:
        external_ids = {
            case.test_id
            for case in self.cases
            if case.module in catalog.EXTERNAL_MODULE_OWNERS
        }
        all_ids = {case.test_id for case in self.cases}
        backend_ids = {case.test_id for case in catalog.backend_cases(self.cases)}
        self.assertTrue(external_ids)
        self.assertTrue(external_ids.isdisjoint(backend_ids))
        self.assertEqual(all_ids, backend_ids | external_ids)
        self.assertEqual(
            {
                case.contour
                for case in self.cases
                if case.module in catalog.EXTERNAL_MODULE_OWNERS
            },
            set(catalog.EXTERNAL_MODULE_OWNERS.values()),
        )

    def test_each_contour_has_machine_readable_owner_and_timeout(self) -> None:
        payload = catalog.registry_payload()
        contours = {item["id"] for item in payload["contours"]}
        self.assertEqual(contours, set(catalog.BACKEND_CONTOURS))
        for item in payload["contours"]:
            self.assertTrue(item["runner"])
            self.assertIn(item["timeout_class"], {"short", "long"})
            self.assertGreater(item["timeout_seconds"], 0)

    def test_each_contour_has_stable_boundary_snapshot_and_rationale(self) -> None:
        payload = catalog.registry_payload()
        entries = {
            item["id"]: item
            for item in (*payload["contours"], *payload["external_contours"])
        }
        expected_contours = {
            *catalog.BACKEND_CONTOURS,
            catalog.VERIFICATION_CONTOUR,
        }
        self.assertEqual(set(entries), expected_contours)
        for contour in expected_contours:
            entry = entries[contour]
            expected = catalog.EXPECTED_CONTOUR_SNAPSHOT[contour]
            self.assertEqual(
                {field: entry[field] for field in expected},
                dict(expected),
            )
            self.assertEqual(entry["rationale"], catalog.CONTOUR_RATIONALE[contour])

    def test_focus_selector_can_be_resolved_without_importing_the_database(self) -> None:
        selected = catalog.cases_for_contour(
            "backend-unit",
            self.cases,
        )
        self.assertTrue(selected)
        self.assertTrue(all(case.contour == "backend-unit" for case in selected))

    def test_catalog_matches_unittest_discovery_exactly(self) -> None:
        def flatten(suite: unittest.TestSuite):
            for item in suite:
                if isinstance(item, unittest.TestSuite):
                    yield from flatten(item)
                else:
                    yield item

        discovered_ids = {
            f"tests.{test.id()}"
            for test in flatten(unittest.TestLoader().discover("tests"))
        }
        self.assertEqual(
            discovered_ids,
            {case.test_id for case in self.cases},
        )

        with tempfile.TemporaryDirectory(prefix="platform-catalog-cache-") as directory:
            tests_root = Path(directory)
            source_path = tests_root / "test_sample.py"
            source_path.write_text(
                "import unittest\n"
                "class SampleTests(unittest.TestCase):\n"
                "    def test_alpha(self): pass\n",
                encoding="utf-8",
            )
            first = catalog.discover_test_cases(tests_root)
            self.assertEqual([case.method_name for case in first], ["test_alpha"])
            self.assertIs(first, catalog.discover_test_cases(tests_root))

            original_stat = source_path.stat()
            source_path.write_text(
                "import unittest\n"
                "class SampleTests(unittest.TestCase):\n"
                "    def test_bravo(self): pass\n",
                encoding="utf-8",
            )
            self.assertEqual(source_path.stat().st_size, original_stat.st_size)
            os.utime(
                source_path,
                ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
            )
            second = catalog.discover_test_cases(tests_root)
            self.assertEqual([case.method_name for case in second], ["test_bravo"])
            self.assertIsNot(first, second)

            extra_path = tests_root / "test_extra.py"
            extra_path.write_text(
                "import unittest\n"
                "class ExtraTests(unittest.TestCase):\n"
                "    def test_gamma(self): pass\n",
                encoding="utf-8",
            )
            with_extra = catalog.discover_test_cases(tests_root)
            self.assertEqual(
                {case.test_id for case in with_extra},
                {
                    "tests.test_sample.SampleTests.test_bravo",
                    "tests.test_extra.ExtraTests.test_gamma",
                },
            )
            self.assertIsNot(second, with_extra)

            extra_path.unlink()
            without_extra = catalog.discover_test_cases(tests_root)
            self.assertEqual(without_extra, second)
            self.assertIsNot(with_extra, without_extra)


if __name__ == "__main__":
    unittest.main()
