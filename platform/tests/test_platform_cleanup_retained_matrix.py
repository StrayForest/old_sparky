from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock
from uuid import uuid4

from tools.platform_evidence_sanitizer import sanitized_log_summary


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "tools" / "platform_cleanup_retained_matrix.py"
)
SPEC = importlib.util.spec_from_file_location("platform_cleanup_retained_matrix_tested", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)


class RetainedMatrixManifestTests(unittest.TestCase):
    def test_scoped_lifecycle_cache_projection_includes_only_owned_slugs_and_accounts(self) -> None:
        uid, tid = str(uuid4()), str(uuid4())
        marker = "preprod261222000001abcd"
        keys = cleanup._lifecycle_keys({uid}, marker, {tid: 2})
        self.assertEqual(len(set(keys)), 5)
        self.assertEqual(sum(uid in key for key in keys), 2)
        self.assertEqual(sum("lc03-261222000001abcd" in key for key in keys), 3)
        client = mock.AsyncMock()
        client.delete.return_value = 0
        client.exists.return_value = 0
        with mock.patch.object(cleanup, "redis_client", return_value=client):
            result = asyncio.run(cleanup._delete_and_verify_read_models({tid}, keys))
        self.assertEqual(result["keys_expected"], 9)
        self.assertEqual(client.delete.await_args, client.exists.await_args)
        users = {str(uuid4()) for _ in range(10_000)}
        owned = {str(uuid4()): index for index in range(20)}
        full = cleanup._lifecycle_keys(users, marker, owned)
        client.reset_mock()
        with mock.patch.object(cleanup, "redis_client", return_value=client):
            with self.assertRaises(RuntimeError):
                asyncio.run(cleanup._delete_and_verify_read_models(set(owned), full + [full[0]]))
            client.delete.assert_not_called()
            result = asyncio.run(cleanup._delete_and_verify_read_models(set(owned), full))
        self.assertEqual(result["keys_expected"], 20_140)
        self.assertEqual(client.delete.await_args_list, client.exists.await_args_list)

        users.update(str(uuid4()) for _ in range(10_000))
        slugs = [f"wb{n:02d}-{marker[-10:]}-exter" for n in range(1, 41)]
        slugs[-1] += "-2"
        private_ids = {str(uuid4()) for _ in slugs}
        extra = cleanup._account_and_slug_keys(users, slugs)
        client.reset_mock()
        with mock.patch.object(cleanup, "redis_client", return_value=client):
            result = asyncio.run(cleanup._delete_and_verify_read_models(private_ids, extra))
            self.assertEqual(result["keys_expected"], 40_280)
            self.assertEqual(client.delete.await_args_list, client.exists.await_args_list)
            self.assertEqual(client.delete.await_count, 81)
            self.assertTrue(all(0 < len(call.args) <= 500 for call in client.delete.await_args_list))
            keys = {key for call in client.delete.await_args_list for key in call.args}
            self.assertEqual(len(keys), 40_280)
            self.assertEqual(sum(slugs[-1] in key for key in keys), 3)
            client.reset_mock()
            client.exists.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "Redis"):
                asyncio.run(cleanup._delete_and_verify_read_models(private_ids, extra, verify_only=True))
            client.delete.assert_not_awaited()

    @staticmethod
    def _cleanup_result(*, already_cleaned: bool = False) -> dict[str, object]:
        result: dict[str, object] = {
            "ok": True,
            "markers": 1,
            "users_deleted": 0 if already_cleaned else 1,
            "tournaments_deleted": 0,
            "control_account_preserved": True,
            "remaining_users": 0,
            "remaining_tournaments": 0,
            "remaining_sessions": 0,
            "remaining_audit_logs": 0,
            "read_models": {
                "keys_expected": 0,
                "keys_deleted": 0,
                "keys_remaining": 0,
            },
        }
        if already_cleaned:
            result["already_cleaned"] = True
        return result

    def test_invalid_control_stdin_stops_before_manifest_or_database_cleanup(self) -> None:
        argv = [
            "cleanup",
            "--summary",
            "/tmp/summary.json",
            "--run-root",
            "/tmp/run-root",
            "--control-email-stdin",
            "--confirm",
            cleanup.CONFIRMATION,
            "--result-path",
            "/tmp/result.json",
        ]
        stdin = io.TextIOWrapper(io.BytesIO(b'{"schema":1}\n'), encoding="ascii")
        with (
            mock.patch.object(cleanup.sys, "argv", argv),
            mock.patch.object(cleanup.sys, "stdin", stdin),
            mock.patch.object(cleanup, "load_matrix_manifest") as load_manifest,
            mock.patch.object(cleanup, "dispose_engine", new=mock.AsyncMock()),
            mock.patch.object(cleanup, "dispose_redis_clients", new=mock.AsyncMock()),
        ):
            with self.assertRaisesRegex(RuntimeError, "control email input is invalid"):
                asyncio.run(cleanup._main())
        load_manifest.assert_not_called()

    def test_control_email_stdin_is_bounded_single_ascii_line(self) -> None:
        args = type("Args", (), {"control_email_stdin": True})()
        self.assertEqual(
            cleanup.resolve_control_email(args, stdin=io.BytesIO(b"Control@example.invalid\n")),
            "control@example.invalid",
        )
        self.assertEqual(
            cleanup.resolve_control_email(args, stdin=io.BytesIO(b"Control@example.invalid")),
            "control@example.invalid",
        )
        for raw in (
            b"control@example.invalid\nsecond@example.invalid\n",
            b"control@example.invalid\r\n",
            b"control@example.invalid\x00\n",
            b"control@example.invalid " + b"x" * 240,
            b"control\xff@example.invalid\n",
        ):
            with self.subTest(raw_size=len(raw)):
                with self.assertRaisesRegex(RuntimeError, "control email input is invalid"):
                    cleanup.resolve_control_email(args, stdin=io.BytesIO(raw))

    def test_legacy_control_email_argument_remains_supported(self) -> None:
        args = type(
            "Args", (), {"control_email_stdin": False, "control_email": "Control@example.invalid"}
        )()
        self.assertEqual(cleanup.resolve_control_email(args), "control@example.invalid")

    def test_read_model_cleanup_is_exact_and_verifies_no_projection_remains(self) -> None:
        class RedisStub:
            def __init__(self, remaining: int = 0):
                self.deleted_keys: tuple[str, ...] = ()
                self.remaining = remaining

            async def delete(self, *keys: str) -> int:
                self.deleted_keys = tuple(keys)
                return len(keys)

            async def exists(self, *keys: str) -> int:
                return self.remaining

        tournament_id = "00000000-0000-0000-0000-000000000002"
        tournament_ids = {tournament_id}
        redis_stub = RedisStub()
        with mock.patch.object(cleanup, "redis_client", return_value=redis_stub):
            result = asyncio.run(cleanup._delete_and_verify_read_models(tournament_ids))

        self.assertEqual(result["keys_expected"], 4)
        self.assertEqual(result["keys_deleted"], 4)
        self.assertEqual(result["keys_remaining"], 0)
        self.assertEqual(
            redis_stub.deleted_keys,
            tuple(
                cleanup.read_model_key(tournament_id, model)
                for model in cleanup.READ_MODEL_KINDS
            ),
        )

    def test_read_model_cleanup_fails_closed_when_a_projection_survives(self) -> None:
        class RedisStub:
            async def delete(self, *_keys: str) -> int:
                return 4

            async def exists(self, *_keys: str) -> int:
                return 1

        with mock.patch.object(cleanup, "redis_client", return_value=RedisStub()):
            with self.assertRaisesRegex(RuntimeError, "Redis read-model"):
                asyncio.run(
                    cleanup._delete_and_verify_read_models(
                        {"00000000-0000-0000-0000-000000000003"}
                    )
                )

    def test_write_burst_timeout_recovery_requires_marker_and_synthetic_owner(self) -> None:
        marker = "preprod260824120000abcd"
        user_id = str(uuid4())
        row = {"marker": marker, "tournament_ids": []}
        candidate = type(
            "Candidate",
            (),
            {
                "id": str(uuid4()),
                "description": f"Write burst profile {marker} ready_5s.",
                "organizer_user_id": user_id,
            },
        )()

        recovered = cleanup._merge_recovered_marker_tournaments(
            row,
            [candidate],
            user_ids={user_id},
            mode="write-burst",
        )

        self.assertEqual(recovered, {candidate.id})
        self.assertEqual(row["tournament_ids"], [candidate.id])

    def _write_manifest(self, root: Path, report_path: Path) -> Path:
        marker = "preprod260824120000abcd"
        user_id = str(uuid4())
        tournament_id = str(uuid4())
        report = {
            "marker": marker,
            "report_path": str(report_path),
            "mode": "scale",
            "origin": "https://old-sparky.com",
            "user_ids": [user_id],
            "tournament_ids": [tournament_id],
            "tournament_visibility": "public",
        }
        report_path.write_text(json.dumps(report), encoding="utf-8")
        summary_path = root / "matrix-summary.json"
        summary_path.write_text(
            json.dumps(
                {
                    "control_email": "qa@example.invalid",
                    "completed_tournaments": 1,
                    "rows": [
                        {
                            "synthetic_users": 1,
                            "report_path": str(report_path),
                            "result": {
                                "marker": marker,
                                "report_path": str(report_path),
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return summary_path

    def test_path_escape_is_rejected_before_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            summary_path = root / "matrix-summary.json"
            report_path = root.parent / "outside.json"
            summary_path.write_text(
                json.dumps(
                    {
                        "control_email": "qa@example.invalid",
                        "completed_tournaments": 1,
                        "rows": [
                            {
                                "synthetic_users": 0,
                                "result": {
                                    "marker": "preprod260824120000abcd",
                                    "report_path": str(report_path),
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            summary_path.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "escapes"):
                cleanup.load_matrix_manifest(
                    summary_path,
                    run_root=root,
                    expected_control_email="qa@example.invalid",
                )

    @unittest.skipUnless(os.geteuid() == 0, "permission repair requires the root test user")
    def test_manifest_permission_repair_is_root_only_and_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report_path = root / "batch" / "report.json"
            report_path.parent.mkdir()
            summary_path = self._write_manifest(root, report_path)

            summary_path.chmod(0o644)
            report_path.chmod(0o644)
            manifest = cleanup.load_matrix_manifest(
                summary_path,
                run_root=root,
                expected_control_email="qa@example.invalid",
                repair_permissions=True,
            )

            self.assertEqual(len(manifest["user_ids"]), 1)
            self.assertEqual(stat.S_IMODE(summary_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)

    def test_valid_manifest_is_identity_bound_to_each_report(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report_path = root / "batch" / "report.json"
            report_path.parent.mkdir()
            summary_path = self._write_manifest(root, report_path)

            def trusted_file(path: Path, *, root: Path, **_: object) -> Path:
                resolved = path.resolve()
                resolved.relative_to(root.resolve())
                return resolved

            with mock.patch.object(cleanup, "_regular_root_file", side_effect=trusted_file):
                manifest = cleanup.load_matrix_manifest(
                    summary_path,
                    run_root=root,
                    expected_control_email="qa@example.invalid",
                )
            self.assertEqual(len(manifest["markers"]), 1)
            self.assertEqual(len(manifest["user_ids"]), 1)
            self.assertEqual(len(manifest["tournament_ids"]), 1)

    @unittest.skipUnless(os.geteuid() == 0, "root-owned file contract")
    def test_read_mix_manifest_allows_tournament_id_recovery_after_gateway_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            report_path = root / "read-mix" / "read-mix.json"
            report_path.parent.mkdir()
            marker = "preprod260824120000abcd"
            user_id = str(uuid4())
            report_path.write_text(
                json.dumps(
                    {
                        "marker": marker,
                        "report_path": str(report_path),
                        "mode": "read-mix",
                        "origin": "https://old-sparky.com",
                        "user_ids": [user_id],
                        "tournament_ids": [],
                        "tournament_visibility": "public",
                    }
                ),
                encoding="utf-8",
            )
            summary_path = root / "matrix-summary.json"
            summary_path.write_text(
                json.dumps(
                    {
                        "mode": "read-mix",
                        "control_email": "qa@example.invalid",
                        "completed_tournaments": 0,
                        "rows": [
                            {
                                "synthetic_users": 1,
                                "report_path": str(report_path),
                                "result": {
                                    "marker": marker,
                                    "report_path": str(report_path),
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            report_path.chmod(0o600)
            summary_path.chmod(0o600)

            manifest = cleanup.load_matrix_manifest(
                summary_path,
                run_root=root,
                expected_control_email="qa@example.invalid",
            )

            self.assertEqual(manifest["mode"], "read-mix")
            self.assertEqual(manifest["user_ids"], {user_id})
            self.assertEqual(manifest["tournament_ids"], set())

    def test_already_cleaned_state_is_only_an_artifact_cleanup_result(self) -> None:
        report_path = "/opt/oldsparky/platform/shared/production-retained-matrix/gha-12345/read-mix/read-mix.json"
        marker = "preprod260824120000abcd"
        user_id = "00000000-0000-0000-0000-000000000001"
        manifest = {
            "markers": {marker},
            "_control_email": "control@example.com",
            "user_ids": {user_id},
            "tournament_ids": set(),
            "rows": [{"marker": marker, "report_path": report_path}],
        }
        run = type(
            "Run",
            (),
            {
                "marker": marker,
                "origin": cleanup.EXPECTED_ORIGIN,
                "report_path": report_path,
                "report": {"marker": marker, "report_path": report_path},
                "status": "cleaned",
                "cleanup_state": {
                    "ok": True,
                    "cleaned_by": "platform_cleanup_retained_matrix.py",
                    "control_account_preserved": True,
                    "read_models": {
                        "keys_expected": 0,
                        "keys_deleted": 0,
                        "keys_remaining": 0,
                    },
                },
            },
        )()

        class ScalarResult:
            def all(self):
                return [run]

        class Session:
            def __init__(self):
                self.values = iter((0, 1))

            async def scalars(self, statement):
                return ScalarResult()

            async def scalar(self, statement):
                return next(self.values)

        result = asyncio.run(
            cleanup._already_cleaned_manifest_result(Session(), manifest)
        )
        self.assertIsNotNone(result)
        self.assertTrue(result["already_cleaned"])
        self.assertEqual(result["remaining_users"], 0)
        cleanup.validate_cleanup_completion_result(result)

    def test_matrix_cli_emits_completed_only_after_zero_control_and_redis_proof(self) -> None:
        valid_results = (
            self._cleanup_result(),
            self._cleanup_result(already_cleaned=True),
        )
        for result in valid_results:
            with self.subTest(already_cleaned=result.get("already_cleaned", False)):
                with tempfile.TemporaryDirectory() as temporary:
                    result_path = Path(temporary) / "cleanup-result.json"
                    output = io.StringIO()
                    argv = [
                        "cleanup",
                        "--summary",
                        "/tmp/matrix-summary.json",
                        "--run-root",
                        "/tmp/run-root",
                        "--control-email",
                        "control@example.invalid",
                        "--confirm",
                        cleanup.CONFIRMATION,
                        "--result-path",
                        str(result_path),
                    ]
                    with (
                        mock.patch.object(cleanup.sys, "argv", argv),
                        mock.patch.object(cleanup.sys, "stdout", output),
                        mock.patch.object(cleanup.os, "geteuid", return_value=0),
                        mock.patch.object(cleanup, "load_matrix_manifest", return_value={}),
                        mock.patch.object(
                            cleanup, "cleanup_manifest", new=mock.AsyncMock(return_value=result)
                        ),
                    ):
                        self.assertEqual(asyncio.run(cleanup.async_main()), 0)

                    lines = output.getvalue().splitlines()
                    self.assertEqual(lines[-1], '{"status":"completed"}')
                    self.assertEqual(sanitized_log_summary(lines)["status"], "passed")
                    self.assertNotIn("status", json.loads(result_path.read_text()))

        invalid_results = []
        residual_user = self._cleanup_result()
        residual_user["remaining_users"] = 1
        invalid_results.append(residual_user)
        missing_control = self._cleanup_result()
        missing_control["control_account_preserved"] = False
        invalid_results.append(missing_control)
        residual_projection = self._cleanup_result()
        residual_projection["read_models"] = {
            "keys_expected": 1,
            "keys_deleted": 0,
            "keys_remaining": 1,
        }
        invalid_results.append(residual_projection)
        malformed_count = self._cleanup_result()
        malformed_count["users_deleted"] = True
        invalid_results.append(malformed_count)
        for result in invalid_results:
            with self.subTest(invalid_result=result):
                with tempfile.TemporaryDirectory() as temporary:
                    result_path = Path(temporary) / "cleanup-result.json"
                    output = io.StringIO()
                    argv = [
                        "cleanup",
                        "--summary",
                        "/tmp/matrix-summary.json",
                        "--run-root",
                        "/tmp/run-root",
                        "--control-email",
                        "control@example.invalid",
                        "--confirm",
                        cleanup.CONFIRMATION,
                        "--result-path",
                        str(result_path),
                    ]
                    with (
                        mock.patch.object(cleanup.sys, "argv", argv),
                        mock.patch.object(cleanup.sys, "stdout", output),
                        mock.patch.object(cleanup.os, "geteuid", return_value=0),
                        mock.patch.object(cleanup, "load_matrix_manifest", return_value={}),
                        mock.patch.object(
                            cleanup, "cleanup_manifest", new=mock.AsyncMock(return_value=result)
                        ),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "result is incomplete"):
                            asyncio.run(cleanup.async_main())
                    self.assertEqual(output.getvalue(), "")
                    self.assertFalse(result_path.exists())


if __name__ == "__main__":
    unittest.main()
