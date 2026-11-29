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
        shard_ids = [
            {
                case.test_id
                for case in catalog.cases_for_backend_privileged_shard(shard, self.cases)
            }
            for shard in catalog.BACKEND_PRIVILEGED_SHARDS
        ]
        privileged_ids = {
            case.test_id
            for case in catalog.cases_for_contour("backend-privileged", self.cases)
        }
        self.assertEqual(len(shard_ids), 2)
        self.assertTrue(shard_ids[0])
        self.assertTrue(shard_ids[0].isdisjoint(shard_ids[1]))
        self.assertEqual(set().union(*shard_ids), privileged_ids)
        self.assertEqual(
            {
                case.module
                for case in catalog.cases_for_backend_privileged_shard(
                    "recovery-boundaries", self.cases
                )
            },
            {catalog.BACKEND_PRIVILEGED_RECOVERY_MODULE},
        )
        for shard in catalog.BACKEND_PRIVILEGED_SHARDS:
            with self.subTest(shard=shard), self.assertRaises(ValueError):
                catalog.cases_for_backend_privileged_shard(shard, ())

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
