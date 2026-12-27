from __future__ import annotations

import asyncio
import hashlib
import io
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

from tools import platform_cleanup_retained_matrix
from tools.platform_production_qa import ProductionQa


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "tools"
    / "platform_recover_retained_report.py"
)
SPEC = importlib.util.spec_from_file_location(
    "platform_recover_retained_report_tested", SCRIPT_PATH
)
assert SPEC is not None and SPEC.loader is not None
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


class RetainedWriteBurstReportRecoveryTests(unittest.TestCase):
    def test_recovered_lifecycle_summary_never_claims_terminal_success(self) -> None:
        path = recovery.lifecycle.ROOT / "gha-25/external-vote/external-vote.json"
        marker = "preprod261222000001abcd"
        report = {
            "marker": marker, "origin_class": "production_origin", "mode": "write-burst",
            "report_path": str(path), "tournament_visibility": "invite_only",
            "user_ids": [str(uuid4()) for _ in range(500)], "tournament_ids": [],
            "lifecycle": {
                "fixture_kind": "tournament_lifecycle_10k_v1", "external_run_id": "25",
                "external_run_attempt": "2", "source_git_sha": "a" * 40, "app_target_sha": "a" * 40,
                "source_binding_sha256": None, "input_handoff_sha256": "b" * 64,
            },
        }
        args = dict(marker=marker, report_path=path, control_email="control@example.invalid")
        summary = recovery.build_recovered_summary(report, **args, load_run_id="25")
        self.assertIs(summary["passed"], False)
        self.assertEqual(summary["planned_tournaments"], 20)
        self.assertEqual(summary["completed_users"], 500)
        self.assertNotIn("input_handoff_sha256", json.dumps(summary))
        with self.assertRaises(RuntimeError):
            recovery.build_recovered_summary(report, **args, load_run_id="26")

        del report["lifecycle"]
        report.update(
            runner_sha="a" * 40, app_target_sha="a" * 40, source_binding_sha256=None,
            external_vote=dict(
                fixture_kind="external_ready_private_v1", tournament_count=40, users_per_tournament=500,
                preparation_origin="http://127.0.0.1:8010", measurement_origin=recovery.EXPECTED_ORIGIN,
            ), requested_users=20_000,
        )
        for count in (0, 500, 20_000):
            report.update(
                created_users=count, user_ids=[str(uuid4()) for _ in range(count)],
                tournament_ids=[str(uuid4()) for _ in range(39)] if count == 20_000 else [],
            )
            summary = recovery.build_recovered_summary(report, **args, load_run_id="25")
            self.assertIs(summary["passed"], False)
            self.assertEqual(summary["planned_tournaments"], 40)
            self.assertEqual(summary["completed_tournaments"], len(report["tournament_ids"]))
            self.assertEqual(summary["completed_users"], count)
            self.assertLess(len(json.dumps(report, indent=2).encode()), 1_048_576)
            if count in (0, 500):
                self._check_missing_private_reports(report)
        with self.assertRaises(RuntimeError):
            recovery.build_recovered_summary(report, **args, load_run_id="26")
        report["user_ids"] = {"complete_inventory_in_final_report": True, "count": 20_000}
        with self.assertRaises((RuntimeError, ValueError)):
            recovery.build_recovered_summary(report, **args, load_run_id="25")
        self._check_private_preseed_recovery()
        self._check_no_profile_recovery()

    def _check_no_profile_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_root = root / "gha-25"
            run_root.mkdir(mode=0o700)
            witness = run_root / "partial-root-empty.json"
            control_id = str(uuid4())
            args = SimpleNamespace(
                run_root=run_root, mode="external-vote", load_run_id="25", control_email="control@example.invalid",
            )
            settings = SimpleNamespace(platform_environment="production", platform_web_origin=recovery.EXPECTED_ORIGIN)

            def execute(*, blocked=False, row=None, control=True):
                db = AsyncMock()
                db.__aenter__.return_value = db
                db.scalar.side_effect = [not blocked, row]
                db.scalars.return_value = SimpleNamespace(all=lambda: [control_id] if control else [])
                with patch.object(recovery, "session_factory", return_value=lambda: db):
                    try:
                        return asyncio.run(recovery.recover(args))
                    finally:
                        db.commit.assert_not_awaited()
                        if blocked:
                            db.scalars.assert_not_awaited()
                            db.scalar.assert_awaited_once()
                        if len(db.scalar.await_args_list) == 2:
                            locked, lookup = [call.args[0].compile() for call in db.scalar.await_args_list]
                            self.assertIn("pg_try_advisory_xact_lock", str(locked))
                            digest = hashlib.sha256(b"oldsparky:retained-load:25").digest()
                            self.assertEqual(list(locked.params.values()), [int.from_bytes(digest[:8], "big", signed=True)])
                            self.assertIn("preprod_test_runs.report_path LIKE", str(lookup))
                            self.assertIn(str(run_root), lookup.params.values())
                            self.assertIn(f"{run_root}/".replace("/", "//").replace("_", "/_"), lookup.params.values())

            with (
                patch.object(recovery, "RUN_ROOT_PATTERN", re.compile(re.escape(str(root)) + r"/gha-(?P<run_id>25)")),
                patch.object(recovery, "get_settings", return_value=settings),
                patch.object(recovery, "validate_platform_settings"),
            ):
                for kwargs in ({"row": str(uuid4())}, {"control": False}, {"blocked": True}):
                    with self.assertRaises(RuntimeError):
                        execute(**kwargs)
                    self.assertFalse(witness.exists())
                for name in ("diagnostic-abort-binding.json", "private-ready-empty.json", "manifest.json",
                             "lifecycle-attempt.json", "matrix-summary.json", "event-triggered.json", "unknown"):
                    extra = run_root / name
                    recovery._write_root_json(extra, {"fixture_kind": "external_load"}, canonical=True)
                    with self.assertRaises(RuntimeError):
                        execute()
                    extra.unlink()
                mixed = run_root / "read-mix"
                mixed.mkdir(mode=0o700)
                with self.assertRaises(RuntimeError):
                    execute()
                mixed.rmdir()
                (run_root / "cleanup-recovery-25-123.stderr").touch(mode=0o600)
                self.assertEqual(execute(), {"users": 0, "tournaments": 0})
                self.assertEqual(json.loads(witness.read_bytes()), {
                    "schema": 1, "empty": True, "passed": False, "external_run_id": "25",
                })
                with self.assertRaises(RuntimeError):
                    execute(row=str(uuid4()))  # A previous witness cannot replace a fresh lookup.
                self.assertFalse((run_root / "external-vote").exists())
                self.assertFalse((run_root / "matrix-summary.json").exists())

    def _check_private_preseed_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_root = root / "gha-25"
            run_root.mkdir(mode=0o700)
            path, summary = recovery._recovery_paths(run_root, "external-vote")
            attempt = run_root / "private-ready-attempt.json"
            proof = run_root / "private-ready-empty.json"
            marker = "preprod261222000001abcd"
            control_id = str(uuid4())
            intent = {
                "schema": 1, "fixture_kind": "external_ready_private_v1", "external_run_id": "25",
                "external_run_attempt": "1", "input_handoff_sha256": "c" * 64, "marker": marker,
                "runner_sha": "a" * 40, "app_target_sha": "a" * 40, "source_binding_sha256": None,
                "report_path": str(path), "tournament_count": 1, "users_per_tournament": 14,
                "control_user_id": control_id, "preprod_run_id": str(uuid4()),
            }
            args = SimpleNamespace(
                run_root=run_root, mode="external-vote", load_run_id="25", control_email="control@example.invalid",
            )
            progress = {
                "run_id": "25", "run_attempt": "1", "profile_id": "external-vote", "source_sha": "a" * 40,
                "phase": "fixture_setup_requested", "stop_marker_seen": False,
            }
            settings = SimpleNamespace(platform_environment="production", platform_web_origin=recovery.EXPECTED_ORIGIN)

            def execute(*, busy=False, control=control_id, rows=(), user=None, tournament=None):
                db = AsyncMock()
                db.__aenter__.return_value = db
                db.scalar.side_effect = [not busy, user, tournament]
                db.scalars.side_effect = [
                    *([SimpleNamespace(all=lambda: [control] if control else [])] if attempt.exists() else []),
                    SimpleNamespace(all=lambda: rows),
                ]
                with patch.object(recovery, "session_factory", return_value=lambda: db):
                    try:
                        return asyncio.run(recovery.recover(args))
                    finally:
                        db.commit.assert_not_awaited()
                        if busy:
                            db.scalars.assert_not_awaited()
                            self.assertIn("pg_try_advisory_xact_lock", str(db.scalar.await_args.args[0]))

            def reject(**kwargs):
                with self.assertRaises((ValueError, RuntimeError, OSError)):
                    execute(**kwargs)
                self.assertFalse(proof.exists())
                self.assertFalse(summary.exists())

            with (
                patch.object(recovery.lifecycle, "ROOT", root),
                patch.object(recovery, "RUN_ROOT_PATTERN", re.compile(re.escape(str(root)) + r"/gha-(?P<run_id>25)")),
                patch.object(recovery, "get_settings", return_value=settings),
                patch.object(recovery, "validate_platform_settings"), patch("builtins.print"),
            ):
                path.parent.mkdir(mode=0o700)
                reject()  # An unbound directory alone never proves an empty run.
                recovery._write_root_json(attempt, intent, canonical=True)
                progress_path = run_root / "observer-progress.json"
                recovery._write_root_json(progress_path, progress, canonical=True)
                for kwargs in (
                    {"busy": True}, {"user": "found"}, {"tournament": "found"},
                    {"control": None}, {"control": str(uuid4())},
                ):
                    reject(**kwargs)
                for change in (
                    {"external_run_attempt": "2"}, {"external_run_id": "26"}, {"schema": True},
                    {"fixture_kind": "external_load"}, {"users_per_tournament": 501},
                    {"runner_sha": "b" * 40}, {"input_handoff_sha256": None}, {"unknown": True},
                    {"report_path": str(summary)}, {"source_binding_sha256": "f" * 64},
                ):
                    recovery._write_root_json(attempt, {**intent, **change}, canonical=True)
                    reject()
                recovery._write_root_json(attempt, intent, canonical=True)
                for unexpected in (
                    run_root / "lifecycle-attempt.json", run_root / "diagnostic-abort-binding.json",
                    run_root / "matrix-summary.json", run_root / "control.json", path, path.parent / "manifest.json",
                ):
                    unexpected.touch(mode=0o600)
                    reject()
                    unexpected.unlink()
                path.parent.chmod(0o755)
                reject()
                path.parent.chmod(0o700)
                attempt.chmod(0o644)
                reject()
                attempt.chmod(0o600)
                path.parent.rmdir()  # Interrupted after intent, before mkdir.
                self.assertEqual(execute(), {"users": 0, "tournaments": 0})
                path.parent.mkdir(mode=0o700)
                self.assertEqual(execute(), {"users": 0, "tournaments": 0})
                self.assertIs(json.loads(proof.read_bytes())["passed"], False)
                self.assertNotIn(control_id, proof.read_text())
                self.assertFalse(summary.exists())
                with self.assertRaises(RuntimeError):
                    execute(user="replay detected a new user")
                proof.unlink()
                # The producer lost its COMMIT response. The fresh SELECT
                # must recognize a durable zero-user row and recover it.
                stored = {
                    "marker": marker, "origin_class": "production_origin", "mode": "write-burst",
                    "report_path": str(path), "tournament_visibility": "invite_only",
                    "user_ids": [], "tournament_ids": [], "requested_users": 14, "created_users": 0,
                    "runner_sha": "a" * 40, "app_target_sha": "a" * 40, "source_binding_sha256": None,
                    "external_vote": {
                        "fixture_kind": "external_ready_private_v1", "tournament_count": 1, "users_per_tournament": 14,
                        "preparation_origin": "http://127.0.0.1:8010", "measurement_origin": recovery.EXPECTED_ORIGIN,
                    },
                }
                run = SimpleNamespace(
                    id=str(uuid4()), report_path=str(path), origin=recovery.EXPECTED_ORIGIN, marker=marker,
                    requested_users=14, created_users=0, tournaments_created=0, report=stored,
                )
                reject(rows=[run])
                run.id = intent["preprod_run_id"]
                attempt.unlink()
                reject(rows=[run])
                recovery._write_root_json(path, stored, canonical=True)
                reject(rows=[run])
                path.unlink()
                diagnostic = run_root / "diagnostic-abort-binding.json"
                recovery._write_root_json(diagnostic, {"fixture_kind": "external_load"}, canonical=True)
                reject(rows=[run])
                diagnostic.unlink()
                recovery._write_root_json(attempt, intent, canonical=True)
                self.assertEqual(execute(rows=[run])["users"], 0)
                self.assertFalse(proof.exists())
                self.assertFalse(json.loads(summary.read_bytes())["passed"])
                self.assertNotIn(control_id, path.read_text())

    def _check_missing_private_reports(self, report: dict) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            run_root = root / "gha-25"
            run_root.mkdir(mode=0o700)
            path, summary = recovery._recovery_paths(run_root, "external-vote")
            run = SimpleNamespace(
                id=str(uuid4()), report_path=str(path), origin=recovery.EXPECTED_ORIGIN, marker=report["marker"],
                requested_users=report["requested_users"], created_users=report["created_users"],
                tournaments_created=0, report=dict(report, report_path=str(path)),
            )
            path.parent.mkdir(mode=0o700)
            control_id = str(uuid4())
            intent = {
                "schema": 1, "fixture_kind": "external_ready_private_v1", "external_run_id": "25",
                "external_run_attempt": "1", "input_handoff_sha256": "c" * 64, "marker": run.marker,
                "runner_sha": "a" * 40, "app_target_sha": "a" * 40, "source_binding_sha256": None,
                "report_path": str(path), "tournament_count": 40, "users_per_tournament": 500,
                "control_user_id": control_id, "preprod_run_id": run.id,
            }
            recovery._write_root_json(run_root / "private-ready-attempt.json", intent, canonical=True)
            db = AsyncMock()
            db.__aenter__.return_value = db
            db.scalar.return_value = True
            db.scalars.side_effect = [SimpleNamespace(all=lambda: [control_id]), SimpleNamespace(all=lambda: [run])]
            args = SimpleNamespace(
                run_root=run_root, mode="external-vote", load_run_id="25", control_email="control@example.invalid",
            )
            settings = SimpleNamespace(platform_environment="production", platform_web_origin=recovery.EXPECTED_ORIGIN)
            with (
                patch.object(recovery.lifecycle, "ROOT", root),
                patch.object(recovery, "RUN_ROOT_PATTERN", re.compile(re.escape(str(root)) + r"/gha-(?P<run_id>25)")),
                patch.object(recovery, "get_settings", return_value=settings),
                patch.object(recovery, "validate_platform_settings"),
                patch.object(recovery, "session_factory", return_value=lambda: db),
                patch("builtins.print"),
            ):
                recovered = asyncio.run(recovery.recover(args))
                self.assertEqual(recovered["users"], run.created_users)
                self.assertEqual(recovered["tournaments"], 0)
                self.assertFalse(json.loads(summary.read_bytes())["passed"])
                manifest = platform_cleanup_retained_matrix.load_matrix_manifest(
                    summary, run_root=run_root, expected_control_email=args.control_email,
                )
                self.assertEqual(manifest["rows"][0]["user_ids"], report["user_ids"])
                self.assertEqual(manifest["rows"][0]["private_ready"]["created_users"], run.created_users)
                db.commit.assert_not_awaited()

    def test_control_email_stdin_is_bounded_and_normalized_before_recovery(self) -> None:
        with patch.object(
            sys,
            "argv",
            [
                "platform_recover_retained_report.py",
                "--run-root",
                "/opt/oldsparky/platform/shared/production-retained-matrix/gha-1",
                "--load-run-id",
                "1",
                "--control-email-stdin",
                "--mode",
                "external-vote",
            ],
        ):
            args = recovery.parse_args()
        self.assertTrue(args.control_email_stdin)
        self.assertIsNone(args.control_email)
        self.assertEqual(
            recovery.resolve_control_email(
                args, io.BytesIO(b"Control@Example.invalid\n")
            ),
            "control@example.invalid",
        )

        invalid = (
            b"control@example.invalid",
            b" control@example.invalid\n",
            b"control@example.invalid \n",
            b"control@example.invalid\n\n",
            b"control@example.invalid\r\n",
            b"control@example.invalid\x80\n",
            b"x" * (recovery.CONTROL_EMAIL_MAX_BYTES + 1) + b"\n",
        )
        for raw in invalid:
            with self.subTest(raw_length=len(raw)):
                with self.assertRaisesRegex(ValueError, "control email input is invalid"):
                    recovery.read_control_email_stdin(io.BytesIO(raw))

    def test_legacy_control_email_argument_remains_supported(self) -> None:
        with patch.object(
            sys,
            "argv",
            [
                "platform_recover_retained_report.py",
                "--run-root",
                "/opt/oldsparky/platform/shared/production-retained-matrix/gha-1",
                "--load-run-id",
                "1",
                "--control-email",
                "Control@Example.invalid",
            ],
        ):
            args = recovery.parse_args()
        self.assertEqual(
            recovery.resolve_control_email(args), "control@example.invalid"
        )

    def test_main_delivers_stdin_identity_to_recovery_consumer(self) -> None:
        observed: list[str] = []

        async def consume(args: object) -> int:
            observed.append(args.control_email)
            return 0

        with (
            patch.object(
                sys,
                "argv",
                [
                    "platform_recover_retained_report.py",
                    "--run-root",
                    "/opt/oldsparky/platform/shared/production-retained-matrix/gha-1",
                    "--load-run-id",
                    "1",
                    "--control-email-stdin",
                ],
            ),
            patch.object(
                sys,
                "stdin",
                SimpleNamespace(buffer=io.BytesIO(b"control@example.invalid\n")),
            ),
            patch.object(recovery, "_async_main", consume),
        ):
            self.assertEqual(recovery.main(), 0)
        self.assertEqual(observed, ["control@example.invalid"])

    def test_external_vote_recovery_uses_transport_specific_paths(self) -> None:
        run_root = Path(
            "/opt/oldsparky/platform/shared/production-retained-matrix/gha-32767006384"
        )

        report_path, summary_path = recovery._recovery_paths(run_root, "external-vote")

        self.assertEqual(
            report_path,
            run_root / "external-vote" / "external-vote.json",
        )
        self.assertEqual(
            summary_path,
            run_root / "external-vote" / "matrix-summary.json",
        )

    def test_external_vote_recovery_accepts_write_burst_durable_mode(self) -> None:
        self.assertEqual("write-burst", recovery._expected_stored_mode("external-vote"))
        self.assertEqual("read-mix", recovery._expected_stored_mode("read-mix"))

    def test_durable_provenance_matches_producer_report_shape(self) -> None:
        producer = ProductionQa(
            origin=recovery.EXPECTED_ORIGIN,
            report_path=Path("/tmp/platform-recovery-provenance-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="write-burst",
        )
        run = SimpleNamespace(origin=producer.origin)
        report = producer._preprod_report_snapshot(progress=False)

        self.assertEqual(report.get("origin_class"), "production_origin")
        self.assertNotIn("origin", report)
        recovery._validate_durable_provenance(run, report)

    def test_durable_provenance_rejects_wrong_row_origin_or_report_class(self) -> None:
        valid_report = {"origin_class": "production_origin"}
        invalid_cases = (
            (SimpleNamespace(origin="https://other.invalid"), valid_report),
            (SimpleNamespace(origin=recovery.EXPECTED_ORIGIN), {}),
            (
                SimpleNamespace(origin=recovery.EXPECTED_ORIGIN),
                {"origin_class": "local_origin"},
            ),
            (
                SimpleNamespace(origin=recovery.EXPECTED_ORIGIN),
                {"origin": recovery.EXPECTED_ORIGIN},
            ),
        )

        for run, report in invalid_cases:
            with self.subTest(report_keys=tuple(sorted(report))):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "durable QA provenance is not the canonical production origin",
                ):
                    recovery._validate_durable_provenance(run, report)

    @unittest.skipUnless(os.geteuid() == 0, "root-owned file contract")
    def test_existing_root_report_permissions_are_tightened(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            report_path = Path(temporary) / "write-burst.json"
            report_path.write_text("{}", encoding="utf-8")
            report_path.chmod(0o644)

            self.assertTrue(recovery._regular_file(report_path, required=True))
            self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)

    def test_recovered_summary_is_an_exact_single_row_cleanup_manifest(self) -> None:
        for recovered in (False, True):
            with self.subTest(recovered=recovered), tempfile.TemporaryDirectory() as temporary:
                run_root = Path(temporary) / "gha-32767006384"
                detail_root = run_root / "external-vote"
                detail_root.mkdir(parents=True, mode=0o700)
                report_path = detail_root / "external-vote.json"
                summary_path = detail_root / "matrix-summary.json"
                marker = "preprod260824120000abcd"
                user_ids = [str(uuid4()), str(uuid4())]
                tournament_ids = [str(uuid4())]
                producer = ProductionQa(
                    origin=recovery.EXPECTED_ORIGIN,
                    report_path=report_path,
                    http_timeout=1.0,
                    keep_data=True,
                    mode="write-burst",
                )
                producer.marker = marker
                producer.user_ids.extend(user_ids)
                producer.tournament_ids.extend(tournament_ids)
                producer.report["marker"] = marker
                producer.report["user_ids"] = user_ids
                producer.report["tournament_ids"] = tournament_ids
                producer.report["write_burst"] = {"selection": "all"}
                source_report = producer._preprod_report_snapshot(progress=False)
                self.assertEqual(source_report["mode"], "write-burst")
                self.assertEqual(source_report["origin_class"], "production_origin")
                self.assertNotIn("origin", source_report)

                if recovered:
                    detail_report = recovery._build_recovered_detail_report(
                        source_report,
                        mode="external-vote",
                        marker=marker,
                        report_path=report_path,
                        user_ids=user_ids,
                        tournament_ids=tournament_ids,
                        run_id="32767006384",
                    )
                    summary = recovery.build_recovered_summary(
                        detail_report,
                        marker=marker,
                        report_path=report_path,
                        load_run_id="32767006384",
                        control_email="qa@example.invalid",
                    )
                else:
                    detail_report = source_report
                    summary = {
                        "mode": "write-burst",
                        "completed_tournaments": len(tournament_ids),
                        "rows": [{
                            "synthetic_users": len(user_ids),
                            "report_path": str(report_path),
                            "result": {"marker": marker, "report_path": str(report_path)},
                        }],
                    }

                self.assertEqual(detail_report["mode"], "write-burst")
                self.assertEqual(summary["mode"], "write-burst")
                self.assertFalse(summary.get("passed", False))
                if recovered:
                    self.assertTrue(summary["recovered"])
                    self.assertEqual(summary["completed_users"], len(user_ids))
                    self.assertEqual(summary["write_burst"]["selection"], "all")
                report_path.write_text(
                    json.dumps(detail_report), encoding="utf-8"
                )
                summary_path.write_text(
                    json.dumps(summary), encoding="utf-8"
                )
                report_path.chmod(0o600)
                summary_path.chmod(0o600)

                manifest = platform_cleanup_retained_matrix.load_matrix_manifest(
                    summary_path,
                    run_root=run_root,
                    expected_control_email="qa@example.invalid",
                )
                self.assertEqual(manifest["mode"], "write-burst")
                self.assertEqual(manifest["user_ids"], set(user_ids))
                self.assertEqual(manifest["tournament_ids"], set(tournament_ids))
                self.assertEqual(manifest["rows"][0]["report_path"], str(report_path))

                invalid_detail = dict(detail_report, mode="external-vote")
                report_path.write_text(
                    json.dumps(invalid_detail), encoding="utf-8"
                )
                with self.assertRaisesRegex(ValueError, "canonical production retained-load report"):
                    platform_cleanup_retained_matrix.load_matrix_manifest(
                        summary_path,
                        run_root=run_root,
                        expected_control_email="qa@example.invalid",
                    )

    def test_read_mix_recovery_has_one_tournament(self) -> None:
        user_ids = [str(uuid4())]
        tournament_ids = [str(uuid4())]
        report = {
            "user_ids": user_ids,
            "tournament_ids": tournament_ids,
            "mode": "read-mix",
            "read_mix": {"manual_workspace_refresh": True},
            "performance": {},
        }

        summary = recovery.build_recovered_summary(
            report,
            marker="preprod260824120000abcd",
            report_path=Path(
                "/opt/oldsparky/platform/shared/production-retained-matrix/"
                "gha-32767006384/read-mix/read-mix.json"
            ),
            load_run_id="32767006384",
            control_email="qa@example.invalid",
        )

        self.assertEqual(summary["mode"], "read-mix")
        self.assertEqual(summary["planned_tournaments"], 1)

    def test_uuid_validation_rejects_duplicates_and_noncanonical_values(self) -> None:
        duplicate = str(uuid4())
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            recovery._uuid_list([duplicate, duplicate], field="user_ids")
        with self.assertRaisesRegex(RuntimeError, "canonical"):
            recovery._uuid_list([duplicate.upper()], field="user_ids")


if __name__ == "__main__":
    unittest.main()
