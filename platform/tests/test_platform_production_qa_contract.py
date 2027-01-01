import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import inspect
from io import BytesIO
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from tools import platform_prepare_external_vote_fixture as fixture
from tools import platform_tournament_load as hosted_load
from tools.platform_prepare_external_vote_fixture import (
    FIXTURE_TIMING_STAGES,
    FixtureStageTimings,
    prepare,
    project_fixture_timing_summary,
    summarize_fixture_setup_http,
    write_fixture_timing_receipt,
)
from tools.platform_production_qa import (
    HttpMetricsRecorder,
    ProductionQa,
    QaFailure,
    is_local_origin,
    lifecycle_bracket_rounds,
    normalize_path_for_slugs,
    write_burst_tournament_name,
)


class ProductionQaContractTests(unittest.TestCase):
    def test_external_fixture_setup_http_summary_is_route_and_status_aggregated(self) -> None:
        recorder = HttpMetricsRecorder()
        for method, path, status, ok, elapsed, response_bytes in (
            ("POST", "/tournaments", 201, True, 0.2, 240),
            ("POST", "/tournaments/private-slug/join", 201, True, 0.1, 120),
            ("PATCH", "/tournaments/private-slug/status", 500, False, 0.4, 80),
            ("POST", "/unrecognized/private-id", 400, False, 0.3, 40),
        ):
            recorder.record(
                phase="external_vote_fixture_setup",
                method=method,
                path=path,
                status_code=status,
                elapsed_seconds=elapsed,
                ok=ok,
                started_at=1.0,
                finished_at=1.0 + elapsed,
                response_bytes=response_bytes,
            )
        summary = summarize_fixture_setup_http(SimpleNamespace(http_metrics=recorder))
        self.assertEqual(summary["requests"], 4)
        self.assertEqual(summary["errors"], 2)
        self.assertEqual(
            summary["by_route"]["POST tournaments_collection"]["status_counts"],
            {"201": 1},
        )
        self.assertEqual(
            summary["by_route"]["PATCH tournament_detail"]["response_bytes_total"],
            80,
        )
        self.assertEqual(summary["by_route"]["other"]["errors"], 1)
        self.assertNotIn("private-slug", json.dumps(summary))
        self.assertNotIn("private-id", json.dumps(summary))

    def test_read_mix_fixture_schedule_uses_supported_future_ready_window(self) -> None:
        qa = ProductionQa(
            origin="http://127.0.0.1",
            report_path=Path("/tmp/platform-production-qa-schedule-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="write-burst",
            scale_users=500,
            write_burst_users_per_tournament=500,
        )
        create_response = {
            "id": "tournament-id",
            "slug": "scheduled-fixture",
            "status": "registration_open",
        }
        request_as = AsyncMock(return_value=create_response)
        qa.request_as = request_as

        result = asyncio.run(
            qa.create_write_burst_tournament(
                object(),
                organizer={"id": "organizer-id"},
                label="external_ready",
                index=1,
                scheduled_ready_window=True,
            )
        )

        create_payload = request_as.await_args_list[0].kwargs["json_payload"]
        registration_close = datetime.fromisoformat(
            create_payload["registration_closes_at"].replace("Z", "+00:00")
        )
        ready_start = datetime.fromisoformat(
            create_payload["ready_check_starts_at"].replace("Z", "+00:00")
        )
        ready_end = datetime.fromisoformat(
            create_payload["ready_check_ends_at"].replace("Z", "+00:00")
        )
        captain_start = datetime.fromisoformat(
            create_payload["captain_selection_starts_at"].replace("Z", "+00:00")
        )
        self.assertGreater(ready_start, datetime.now(UTC))
        self.assertEqual(ready_start - registration_close, timedelta(minutes=1))
        self.assertEqual(ready_end - ready_start, timedelta(minutes=120))
        self.assertEqual(captain_start, ready_end)
        self.assertEqual(result["slug"], "scheduled-fixture")
        self.assertEqual(create_payload["visibility"], "public")
        self.assertNotIn("invite_code", create_payload)
        request_as.assert_awaited_once()
        self.assertEqual(request_as.await_args.args[2:4], ("POST", "/tournaments"))

    def test_unscheduled_fixture_opens_registration_after_create(self) -> None:
        qa = ProductionQa(
            origin="http://127.0.0.1",
            report_path=Path("/tmp/platform-production-qa-unscheduled-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="write-burst",
            scale_users=500,
            write_burst_users_per_tournament=500,
        )
        create_response = {
            "id": "tournament-id",
            "slug": "unscheduled-fixture",
            "status": "registration_closed",
        }
        request_as = AsyncMock(side_effect=(create_response, {}))
        qa.request_as = request_as

        asyncio.run(
            qa.create_write_burst_tournament(
                object(),
                organizer={"id": "organizer-id"},
                label="external_ready",
                index=1,
            )
        )

        self.assertEqual(request_as.await_count, 2)
        self.assertEqual(request_as.await_args_list[0].kwargs["json_payload"]["visibility"], "public")
        self.assertNotIn("invite_code", request_as.await_args_list[0].kwargs["json_payload"])
        self.assertEqual(
            request_as.await_args_list[1].args[2:4],
            ("PATCH", "/tournaments/unscheduled-fixture/status"),
        )
        self.assertEqual(
            request_as.await_args_list[1].kwargs["json_payload"],
            {"status": "registration_open"},
        )

    def test_rostered_participant_requires_retained_scale_mode(self) -> None:
        kwargs = {
            "origin": "http://127.0.0.1",
            "report_path": Path("/tmp/platform-production-qa-test.json"),
            "http_timeout": 1.0,
            "rostered_participant_email": "owner@example.com",
        }

        with self.assertRaisesRegex(ValueError, "--mode scale and --keep-data"):
            ProductionQa(keep_data=False, mode="targeted", **kwargs)

        qa = ProductionQa(keep_data=True, mode="scale", **kwargs)

        self.assertEqual(qa.rostered_participant_email, "owner@example.com")

    def test_control_participant_requires_state_and_retained_scale_mode(self) -> None:
        kwargs = {
            "origin": "http://127.0.0.1",
            "report_path": Path("/tmp/platform-production-qa-control-test.json"),
            "http_timeout": 1.0,
            "control_participant_email": "owner@example.com",
        }

        with self.assertRaisesRegex(ValueError, "control-participant-state"):
            ProductionQa(keep_data=True, mode="scale", **kwargs)

        with self.assertRaisesRegex(ValueError, "mode scale and --keep-data"):
            ProductionQa(
                keep_data=False,
                mode="targeted",
                control_participant_state="assigned",
                **kwargs,
            )

        qa = ProductionQa(
            keep_data=True,
            mode="scale",
            control_participant_state="assigned",
            tournament_visibility="invite_only",
            profile_journey=True,
            **kwargs,
        )
        self.assertEqual(qa.tournament_visibility, "invite_only")
        self.assertTrue(qa.profile_journey)
        self.assertEqual(qa.control_participant_state, "assigned")

    def test_profile_payloads_have_changeable_general_deadlock_and_captain_data(self) -> None:
        qa = ProductionQa(
            origin="http://127.0.0.1",
            report_path=Path("/tmp/platform-production-qa-profile-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="scale",
            scale_users=20,
            scale_teams=2,
        )
        user = {"id": "user", "label": "p", "profile_index": 0}
        initial = qa._profile_write_payloads(user, changed=False)
        changed = qa._profile_write_payloads(user, changed=True)

        self.assertNotEqual(initial[0], changed[0])
        self.assertNotEqual(initial[1], changed[1])
        self.assertNotEqual(initial[2], changed[2])
        self.assertEqual(len(initial[2]["slots"]), 6)

    def test_read_mix_models_manual_page_refreshes_without_background_refresh(self) -> None:
        qa = ProductionQa(
            origin="http://127.0.0.1",
            report_path=Path("/tmp/platform-production-qa-read-mix-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="read-mix",
            scale_users=20,
            scale_site_mix_users=20,
            scale_bracket_view_users=20,
        )

        self.assertEqual(qa.scale_users, 20)
        self.assertEqual(qa.scale_site_mix_users, 20)
        self.assertEqual(qa.scale_bracket_view_users, 20)
        self.assertTrue(qa.marker.startswith("preprod"))

        source = Path(ProductionQa.run_scale_site_mix.__code__.co_filename).read_text()
        self.assertIn("manual_workspace_refresh", source)
        self.assertIn("manual_bracket_refresh", source)
        self.assertIn("If-None-Match", source)

    def test_preprod_progress_snapshot_bounds_large_identity_lists(self) -> None:
        qa = ProductionQa(
            origin="http://127.0.0.1",
            report_path=Path("/tmp/platform-production-qa-progress-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="scale",
        )
        user_ids = [str(uuid4()) for _ in range(100)]
        qa.user_ids.extend(user_ids)
        qa.report["user_ids"] = qa.user_ids

        progress = qa._preprod_report_snapshot(progress=True)
        final = qa._preprod_report_snapshot(progress=False)

        self.assertEqual(progress["user_ids"]["count"], 100)
        self.assertEqual(progress["user_ids"]["first"], user_ids[:4])
        self.assertEqual(progress["user_ids"]["last"], user_ids[-4:])
        self.assertTrue(
            progress["fixture_progress"][
                "exact_identity_report_deferred_until_phase_completion"
            ]
        )
        self.assertEqual(final["user_ids"], user_ids)
        asyncio.run(self._check_private_inventory())

    async def _check_private_inventory(self):
        # Exercise the actual seed loop, including a partial final batch. The
        # fake session records the SQL and the transaction owning each batch.
        # The CLI and package imports can load distinct copies of the QA module.
        production_qa = inspect.getmodule(fixture.ProductionQa)
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(production_qa, "from_url"),
            patch.object(production_qa.httpx, "AsyncClient", side_effect=AssertionError("unexpected HTTP")),
        ):
            path = Path(directory) / "external-vote.json"
            qa = fixture.ProductionQa(
                origin=fixture.PUBLIC_ORIGIN, report_path=path, http_timeout=1, keep_data=True,
                mode="write-burst", tournament_visibility="invite_only",
                write_burst_users_per_tournament=251, write_burst_profile="single-ready",
            )
            qa.scale_users = 502
            qa.report.update(requested_users=502, created_users=0)
            run = fixture._PrivateReadyRun(qa)
            created, transactions = [], []
            roles = [SimpleNamespace(id=i, slug=role) for i, role in enumerate(("authenticated_user", "player"))]

            def add(row):
                if isinstance(row, fixture.m.User):
                    row.id = str(uuid4())
                    created.append(row)

            async def checkpoint(statement):
                compiled = statement.compile(dialect=postgresql.dialect())
                self.assertIn("UPDATE platform.preprod_test_runs", str(compiled))
                self.assertIn("RETURNING", str(compiled))
                self.assertIn(run.run_id, compiled.params.values())
                transactions.append(compiled.params["report"])
                return run.run_id

            db = SimpleNamespace(
                add=add, scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: roles)),
                flush=AsyncMock(), execute=AsyncMock(), scalar=checkpoint,
                commit=AsyncMock(side_effect=lambda: transactions.append(len(created))),
            )
            with (
                patch.object(production_qa, "session_factory", lambda: lambda: nullcontext(db)),
                patch.object(production_qa, "hash_password", return_value="unused"),
                patch.object(qa, "record_preprod_run", side_effect=AssertionError("compact progress")),
            ):
                users = await qa.bulk_register_scale_users(private_user_checkpoint=run.users)
            self.assertEqual(len(users), 502)
            self.assertTrue(all(u.public_tournament_credits == u.private_tournament_credits == 0 for u in created))
            first, commit1, second, commit2, analyze = transactions
            self.assertEqual((commit1, commit2, analyze), (500, 502, 502))
            for snapshot, n in ((first, 500), (second, 502)):
                self.assertEqual(snapshot["user_ids"], [row.id for row in created[:n]])
                self.assertEqual(snapshot["created_users"], n)
                self.assertNotIn("fixture_progress", snapshot)

            owners = [users[0], users[251]]
            with patch.object(fixture, "session_factory", lambda: lambda: nullcontext(db)):
                with self.assertRaises(fixture.QaFailure):
                    await run.check_owners([owners[0], owners[0]])
                db.execute.return_value = [(row["id"], role.slug) for row in owners for role in roles]
                await run.check_owners(owners)
                db.execute.return_value.append((owners[0]["id"], "admin"))
                with self.assertRaises(fixture.QaFailure):
                    await run.check_owners(owners)
                # Ambiguous COMMIT. Failure must use the durable prefix even
                # when memory contains a different, longer inventory.
                db.scalar = AsyncMock(return_value=SimpleNamespace(report=first))
                qa.report.update(finished_at=datetime.now(UTC).isoformat())
                await run.finish(passed=False)
                self.assertEqual(json.loads(path.read_text())["user_ids"], first["user_ids"])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                db.scalar.return_value = None
                with self.assertRaises(fixture.QaFailure):
                    await run.users(db, 500)

    def test_origin_and_many_slug_normalization(self) -> None:
        self.assertTrue(is_local_origin("http://127.0.0.1"))
        self.assertTrue(is_local_origin("http://localhost:3000"))
        self.assertFalse(is_local_origin("https://example.com"))
        self.assertEqual(
            normalize_path_for_slugs(
                "/tournaments/first-slug/bracket?teams_view=summary",
                tournament_slug=None,
                tournament_slugs=["first-slug", "second-slug"],
            ),
            "/tournaments/{slug}/bracket",
        )

    def test_write_burst_tournament_names_are_unique_and_within_public_limit(self) -> None:
        marker = "preprod2609012009294e7a"
        names = {
            write_burst_tournament_name(marker, index, "external_ready")
            for index in range(1, 41)
        }

        self.assertEqual(len(names), 40)
        self.assertTrue(all(len(name) <= 25 for name in names))
        self.assertTrue(all(marker[-10:] in name for name in names))

    def test_external_fixture_stage_timings_use_monotonic_elapsed_fields(self) -> None:
        self.assertEqual(
            FIXTURE_TIMING_STAGES,
            (
                "bulk_user_creation",
                "permission_grants",
                "tournament_api_setup",
                "ready_check_starts",
                "fixture_finalization",
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt_path = root / "fixture-timing.json"
            report_path = root / "external-vote.json"
            manifest_path = root / "manifest.json"
            events: list[str] = []

            class FakeClient:
                async def aclose(self) -> None:
                    events.append("client_closed")

            class FakeQa:
                def __init__(self, **_kwargs: object) -> None:
                    self.report: dict[str, object] = {"marker": "private-marker"}
                    self.marker = "private-marker"
                    self.session_cookie_name = "session"
                    self.csrf_cookie_name = "csrf"
                    self.session_tokens_by_user_id = {
                        str(index): f"session-{index}" for index in range(14)
                    }
                    self.csrf_tokens_by_user_id = {
                        str(index): f"csrf-{index}" for index in range(14)
                    }
                    self.tournament_ids: list[str] = []

                async def new_client(self, _origin: str) -> FakeClient:
                    events.append("new_client")
                    return FakeClient()

                async def record_preprod_run(self, *, status: str, **_kwargs: object) -> None:
                    events.append(f"record_{status}")

                async def bulk_register_scale_users(self) -> list[dict[str, str]]:
                    events.append("bulk_user_creation")
                    return [{"id": str(index)} for index in range(14)]

                def preseed_csrf_tokens(self, _users: list[dict[str, str]]) -> None:
                    events.append("csrf_preseed")

                def scenario(self, name: str, _passed: bool, _details: object) -> None:
                    events.append(name)

                async def grant_tournament_permissions(
                    self, _organizers: list[dict[str, str]], _users: list[dict[str, str]]
                ) -> None:
                    events.append("permission_grants")

                def phase(self, _name: str):
                    return nullcontext()

                async def prepare_ready_burst_tournament(
                    self,
                    _client: FakeClient,
                    *,
                    organizer: dict[str, str],
                    **_kwargs: object,
                ) -> dict[str, object]:
                    events.append("tournament_api_setup")
                    self.tournament_ids = ["tournament-1"]
                    return {
                        "id": "tournament-1",
                        "slug": "fixture-slug",
                        "organizer": organizer,
                    }

                async def request_as(self, *_args: object, **_kwargs: object) -> None:
                    events.append("ready_check_starts")

            args = SimpleNamespace(
                env_file=root / "env",
                origin="https://old-sparky.com",
                local_origin="http://127.0.0.1:8010",
                report_path=report_path,
                manifest_path=manifest_path,
                tournament_count=1,
                users_per_tournament=14,
                concurrency=1,
                http_timeout=1.0,
                runner_sha=None,
                source_binding_base64=None,
            )
            with (
                patch("tools.platform_prepare_external_vote_fixture.os.geteuid", return_value=0),
                patch("tools.platform_prepare_external_vote_fixture.load_env_file"),
                patch("tools.platform_prepare_external_vote_fixture.ProductionQa", FakeQa),
                patch(
                    "tools.platform_prepare_external_vote_fixture.time.perf_counter",
                    side_effect=(10.0, 11.25, 20.0, 22.0, 30.0, 33.0, 40.0, 44.0, 50.0, 56.0),
                ),
            ):
                report = asyncio.run(prepare(args))

            expected_events = [
                "new_client",
                "record_running",
                "bulk_user_creation",
                "csrf_preseed",
                "external_vote_fixture_users_created",
                "permission_grants",
                "tournament_api_setup",
                "ready_check_starts",
                "external_vote_fixture_ready_rounds_created",
                "record_passed",
                "client_closed",
            ]
            self.assertEqual(events, expected_events)
            self.assertTrue(report["passed"])
            self.assertEqual(os.stat(receipt_path).st_mode & 0o777, 0o600)
            timing_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(
                set(timing_receipt), {"schema", "clock", "stages", "setup_http"}
            )
            self.assertEqual(timing_receipt["schema"], 1)
            self.assertEqual(timing_receipt["clock"], "time.perf_counter")
            self.assertEqual(timing_receipt["setup_http"], {"requests": 0, "errors": 0, "by_route": {}})
            for name, duration in (
                ("bulk_user_creation", 1250.0),
                ("permission_grants", 2000.0),
                ("tournament_api_setup", 3000.0),
                ("ready_check_starts", 4000.0),
                ("fixture_finalization", 6000.0),
            ):
                stage = timing_receipt["stages"][name]
                self.assertEqual(stage["duration_ms"], duration)
                self.assertTrue(stage["completed"])
                self.assertLessEqual(
                    datetime.fromisoformat(stage["started_at_utc"]),
                    datetime.fromisoformat(stage["finished_at_utc"]),
                )

            source_summary = {
                "mode": "write-burst",
                "control_account_preserved": None,
                "planned_tournaments": 1,
                "completed_tournaments": 1,
                "planned_users": 14,
                "completed_users": 14,
                "passed": True,
                "external_vote_fixture": {
                    "report_path": "/private/path/external-vote.json",
                    "marker": "private-marker",
                },
                "rows": [
                    {
                        "synthetic_users": 14,
                        "report_path": "/private/path/external-vote.json",
                        "result": {
                            "passed": True,
                            "marker": "private-marker",
                            "report_path": "/private/path/external-vote.json",
                        },
                    }
                ],
            }
            source_summary_path = root / "source-matrix-summary.json"
            source_summary_path.write_text(json.dumps(source_summary), encoding="utf-8")
            source_summary_path.chmod(0o600)
            summary_path = root / "matrix-summary.json"
            project_fixture_timing_summary(
                receipt_path,
                source_summary_path,
                summary_path,
                qa_succeeded=True,
            )
            projected = json.loads(summary_path.read_text(encoding="utf-8"))
            self.assertIsNone(projected["control_account_preserved"])
            timing_projection = projected["external_vote_fixture"]["fixture_setup_timings"]
            self.assertEqual(
                set(projected),
                {
                    "schema",
                    "mode",
                    "control_account_preserved",
                    "planned_tournaments",
                    "completed_tournaments",
                    "planned_users",
                    "completed_users",
                    "passed",
                    "rows",
                    "external_vote_fixture",
                },
            )
            self.assertEqual(
                timing_projection,
                json.loads(receipt_path.read_text(encoding="utf-8")),
            )
            self.assertEqual(
                projected["external_vote_fixture"]["fixture_setup_http"],
                timing_receipt["setup_http"],
            )
            self.assertNotIn("private-marker", summary_path.read_text(encoding="utf-8"))
            self.assertNotIn("/private/path", summary_path.read_text(encoding="utf-8"))

            malformed = json.loads(receipt_path.read_text(encoding="utf-8"))
            invalid_cases = [
                {**malformed, "unexpected": "private"},
                {
                    **malformed,
                    "stages": {
                        **malformed["stages"],
                        "bulk_user_creation": {"duration_ms": float("nan"), "completed": True},
                    },
                },
                {
                    **malformed,
                    "stages": {
                        **malformed["stages"],
                        "bulk_user_creation": {"duration_ms": float("inf"), "completed": True},
                    },
                },
                {
                    **malformed,
                    "stages": {
                        **malformed["stages"],
                        "bulk_user_creation": {"duration_ms": -1, "completed": True},
                    },
                },
                {
                    **malformed,
                    "stages": {
                        **malformed["stages"],
                        "bulk_user_creation": {"duration_ms": True, "completed": True},
                    },
                },
                {
                    **malformed,
                    "stages": {
                        **malformed["stages"],
                        "bulk_user_creation": {
                            "duration_ms": 1,
                            "completed": True,
                            "token": "private",
                        },
                    },
                },
            ]
            for invalid in invalid_cases:
                with self.subTest(invalid=invalid):
                    receipt_path.write_text(json.dumps(invalid, allow_nan=True), encoding="utf-8")
                    receipt_path.chmod(0o600)
                    with self.assertRaises(ValueError):
                        project_fixture_timing_summary(
                            receipt_path,
                            source_summary_path,
                            summary_path,
                            qa_succeeded=True,
                        )

            receipt_path.write_text(json.dumps(malformed), encoding="utf-8")
            receipt_path.chmod(0o600)
            for invalid_preservation in ("unknown", 0, []):
                source_summary_path.write_text(
                    json.dumps({**source_summary, "control_account_preserved": invalid_preservation}),
                    encoding="utf-8",
                )
                source_summary_path.chmod(0o600)
                with self.subTest(control_account_preserved=invalid_preservation), self.assertRaises(ValueError):
                    project_fixture_timing_summary(
                        receipt_path,
                        source_summary_path,
                        summary_path,
                        qa_succeeded=True,
                    )

            source_summary_path.write_text(
                json.dumps({**source_summary, "control_account_preserved": False}),
                encoding="utf-8",
            )
            source_summary_path.chmod(0o600)
            project_fixture_timing_summary(
                receipt_path,
                source_summary_path,
                summary_path,
                qa_succeeded=True,
            )
            self.assertIs(
                json.loads(summary_path.read_text(encoding="utf-8"))["control_account_preserved"],
                False,
            )

            source_summary_path.write_text(
                json.dumps({key: value for key, value in source_summary.items() if key != "control_account_preserved"}),
                encoding="utf-8",
            )
            source_summary_path.chmod(0o600)
            project_fixture_timing_summary(
                receipt_path,
                source_summary_path,
                summary_path,
                qa_succeeded=True,
            )
            self.assertIsNone(
                json.loads(summary_path.read_text(encoding="utf-8"))["control_account_preserved"]
            )

            partial_timings = FixtureStageTimings()
            with patch(
                "tools.platform_prepare_external_vote_fixture.time.perf_counter",
                side_effect=(100.0, 100.5),
            ):
                with self.assertRaisesRegex(RuntimeError, "stage failed"):
                    with partial_timings.measure("tournament_api_setup"):
                        raise RuntimeError("stage failed")
            write_fixture_timing_receipt(receipt_path, partial_timings)
            source_summary_path.write_text(
                json.dumps({**source_summary, "passed": False}),
                encoding="utf-8",
            )
            source_summary_path.chmod(0o600)
            project_fixture_timing_summary(
                receipt_path,
                source_summary_path,
                summary_path,
                qa_succeeded=False,
            )
            partial = json.loads(summary_path.read_text(encoding="utf-8"))
            partial_stage = partial["external_vote_fixture"]["fixture_setup_timings"][
                "stages"
            ]["tournament_api_setup"]
            self.assertEqual(partial_stage["duration_ms"], 500.0)
            self.assertFalse(partial_stage["completed"])
            self.assertLessEqual(
                datetime.fromisoformat(partial_stage["started_at_utc"]),
                datetime.fromisoformat(partial_stage["finished_at_utc"]),
            )

    def test_tournament_lifecycle_uses_the_current_workspace_and_profile_flow(self) -> None:
        qa = ProductionQa(
            origin="http://127.0.0.1",
            request_origin="https://old-sparky.com",
            report_path=Path("/tmp/platform-production-qa-lifecycle-test.json"),
            http_timeout=1.0,
            keep_data=True,
            mode="tournament-lifecycle",
            lifecycle_tournament_count=2,
            lifecycle_users_per_tournament=28,
            lifecycle_teams_count=4,
        )

        self.assertEqual(qa.scale_users, 56)
        self.assertEqual(qa.lifecycle_teams_count, 4)
        self.assertTrue(qa.collect_performance)
        self.assertEqual(qa.request_origin, "https://old-sparky.com")

        source = inspect.getsource(ProductionQa.run_tournament_lifecycle)
        self.assertIn('workspace?participants_limit=0"', source)
        self.assertIn('&participants_offset=0&workspace_view=detail&include_current_user=false', source)
        self.assertIn('&participants_offset=0&workspace_view=bracket&include_current_user=false', source)
        self.assertIn("/profiles/{target_user_id}", source)
        self.assertIn("/bracket?teams_view=summary", source)
        for flow in (
            ProductionQa.run_tournament_lifecycle, ProductionQa.setup_tournament_state,
            ProductionQa.run_scale, ProductionQa.run,
        ):
            with self.subTest(flow=flow.__name__):
                flow_source = inspect.getsource(flow)
                self.assertNotIn("/matches/seed-opening-round", flow_source)
                self.assertNotIn("/matches/seed-next-round", flow_source)
                self.assertIn("lifecycle_bracket_rounds(", flow_source)
        self.assertIn("/matches/{match['id']}/report", source)
        self.assertIn('"If-None-Match": etag', source)
        self.assertNotIn('f"/tournaments/{tournament[\'slug\']}/participants', source)

        with self.subTest("roster lock creates all slots and reports propagate winners"):
            scheduled = {
                "status": "scheduled", "home_score": None, "away_score": None,
                "winner_team_id": None, "winner_side": None,
            }
            opener = {
                **scheduled, "round_number": 1, "match_format": "bo3", "ready": True,
                "home_source_match_id": None, "away_source_match_id": None,
            }
            first = dict(opener, id="first", sequence_number=1, team_a_id="A", team_b_id="B")
            second = dict(opener, id="second", sequence_number=2, team_a_id="C", team_b_id="D")
            final = {
                **scheduled, "id": "final", "round_number": 2, "sequence_number": 1, "match_format": "bo5",
                "home_source_match_id": "first", "away_source_match_id": "second",
                "team_a_id": None, "team_b_id": None, "ready": False,
            }
            bracket = {
                "tournament_id": "event", "tournament_status": "registration_closed", "status": "ready",
                "revision": 1, "teams": [{"id": team} for team in "ABCD"], "matches": [second, first, final],
            }
            locked = lifecycle_bracket_rounds(bracket, tournament_id="event", team_count=4)
            self.assertEqual(locked, [[first, second], [final]])
            from tools.platform_tournament_lifecycle_contract import verify_bracket

            self.assertEqual(verify_bracket(bracket, tournament_id="event", team_count=4), locked)
            with self.assertRaises(QaFailure):
                lifecycle_bracket_rounds(dict(bracket, revision=True), tournament_id="event", team_count=4)
            two_teams = dict(bracket, teams=bracket["teams"][:2], matches=[dict(first, match_format="bo5")])
            self.assertEqual(lifecycle_bracket_rounds(two_teams, tournament_id="event", team_count=2),
                             [two_teams["matches"]])
            for matches in (
                [first, second], [first, first, final], [first, dict(second, team_a_id="B"), final],
                [first, second, dict(final, home_source_match_id="second")],
            ):
                with self.assertRaises(QaFailure):
                    lifecycle_bracket_rounds(dict(bracket, matches=matches), tournament_id="event", team_count=4)

            def result(match, score):
                return dict(match, status="completed", home_score=score, away_score=0,
                            winner_side="home", winner_team_id=match["team_a_id"])

            semifinals = [result(first, 2), result(second, 2)]
            qualified = dict(final, ready=True, team_a_id="A", team_b_id="C")
            bracket.update(tournament_status="in_progress", revision=3, matches=[*semifinals, qualified])
            options = {"tournament_id": "event", "team_count": 4, "locked_rounds": locked}
            lifecycle_bracket_rounds(bracket, completed_rounds=1, **options)
            for wrong in (dict(qualified, team_b_id="D"), dict(qualified, id="replacement")):
                with self.assertRaises(QaFailure):
                    lifecycle_bracket_rounds(dict(bracket, matches=[*semifinals, wrong]), completed_rounds=1, **options)
            decided = result(qualified, 3)
            bracket.update(tournament_status="completed", revision=4, matches=[*semifinals, decided])
            lifecycle_bracket_rounds(bracket, completed_rounds=2, **options)
            for broken in (
                dict(bracket, revision=3), dict(bracket, tournament_status="in_progress"),
                dict(bracket, matches=[*semifinals, dict(decided, home_score=2)]),
                dict(bracket, matches=[*semifinals, dict(decided, winner_team_id="C")]),
            ):
                with self.assertRaises(QaFailure):
                    lifecycle_bracket_rounds(broken, completed_rounds=2, **options)

        with self.subTest("hosted lifecycle settings are closed before service startup"):
            from python_packages.platform_infra.config import get_settings

            self._check_compact_dispatch()
            with patch.dict(os.environ, {}, clear=True), self.assertRaises(RuntimeError):
                hosted_load.configure()
            with patch.dict(os.environ, hosted_load.HOSTED, clear=True), patch.object(
                hosted_load, "_require_nonproduction_test_host", side_effect=RuntimeError("installed")
            ), self.assertRaisesRegex(RuntimeError, "installed"):
                hosted_load.configure()
            with patch.dict(os.environ, hosted_load.HOSTED, clear=True), patch.object(
                hosted_load, "_require_nonproduction_test_host"
            ):
                os.environ["PLATFORM_CELERY_BROKER_URL"] = "redis://example.invalid:6379/13"
                with self.assertRaises(RuntimeError):
                    hosted_load.configure()
                del os.environ["PLATFORM_CELERY_BROKER_URL"]
                get_settings.cache_clear()
                self.addCleanup(get_settings.cache_clear)
                hosted_load.configure()
                self.assertEqual(os.environ["PLATFORM_ENV_FILE"], "/dev/null")
                self.assertEqual(os.environ["PLATFORM_WEB_ORIGIN"], "http://127.0.0.1:8010")
                self.assertEqual(os.environ["PLATFORM_CSRF_ENABLED"], "true")
                self.assertGreaterEqual(len(os.environ["PLATFORM_SECRET_KEY"]), 32)
                for key, database in (("REDIS_URL", 15), ("CELERY_BROKER_URL", 13), ("CELERY_RESULT_BACKEND", 14)):
                    self.assertEqual(os.environ[f"PLATFORM_{key}"], f"redis://127.0.0.1:6379/{database}")
                adapter = hosted_load.build_qa(
                    hosted_load.FULL, Path(tempfile.gettempdir()), hosted_load.ServerSamples(),
                )
                self.assertEqual((adapter.scale_users, adapter.concurrency), (10_000, 128))
                self.assertFalse(adapter.keep_data)
                self.assertEqual(adapter.request_origin, adapter.origin)
                self.assertIsNone(qa.lifecycle_profile_plan)
                self.assertIsNone(qa.system_sampler.observe_cpu)
                self.assertIsNone(qa.system_sampler._hosted_lock)
                self.assertIsNotNone(adapter.system_sampler._hosted_lock)
                self.assertIsNotNone(adapter.system_sampler.observe_cpu)
                self._check_hosted_profile_plan(adapter.lifecycle_profile_plan)

                self.assertIn('"--keep-alive", "5"', inspect.getsource(hosted_load.run))
                asyncio.run(self._check_hosted_http(adapter))
                asyncio.run(self._check_detail_headers())
                asyncio.run(self._check_hosted_steps(adapter))
                compact = hosted_load.build_qa(
                    hosted_load.FULL, Path(tempfile.gettempdir()), hosted_load.ServerSamples(), compact_overlap=True,
                )
                asyncio.run(self._check_detail_replay(compact, compact_overlap=True))
                asyncio.run(self._check_hosted_guards(adapter))

        for shape, users, teams, matches in (
            (hosted_load.SMOKE, 56, 8, 6), (hosted_load.FULL, 10_000, 1_280, 1_260),
        ):
            with self.subTest(shape=shape):
                report = {
                    "passed": True, "created_users": users, "teams_count": teams, "matches_count": matches,
                    "cleanup": {"ok": True, "users": users, "tournaments": shape.tournaments},
                }
                observed = shape.expected()
                hosted_load.require_complete(shape, observed, report)
                for field in observed:
                    with self.assertRaises(RuntimeError):
                        hosted_load.require_complete(shape, {**observed, field: observed[field] + 1}, report)
                report["cleanup"]["users"] -= 1
                with self.assertRaises(RuntimeError):
                    hosted_load.require_complete(shape, observed, report)

        with self.subTest("only phase aggregates are public, including bounded retries"):
            metrics = HttpMetricsRecorder()
            for status in (503, 200):
                metrics.record(
                    phase="mass_ready_votes", method="POST", path="/private-identifier",
                    status_code=status, elapsed_seconds=0.1, ok=status == 200,
                    started_at=0, finished_at=0.1, response_bytes=100,
                )
            http = metrics.summary()
            row = hosted_load.phase_row("mass_ready_votes", 1.0, http, True)
            self.assertIn("| 2 | 1 | 1 | 100.0 |", row)
            self.assertIn("503=1", row)
            self.assertNotIn("private-identifier", row)
            self.assertIn("unknown", hosted_load.phase_row("mass_ready_votes", 1.0, http, False))
            summary = hosted_load.failure_summary(RuntimeError("private-identifier"))
            self.assertIn("RuntimeError", summary)
            self.assertNotIn("private-identifier", summary)

        with self.subTest("missing telemetry is distinct from observed zero"):
            missing = {"postgres_waits": {"error_class": "timeout"}}
            self.assertEqual(hosted_load.resource_summary([missing]).count("unavailable"), 4)
            sample = {
                "processes": {"deadlock-api": {"process_count": 2, "cpu_percent": 0.0, "rss_bytes": 2**20}},
                "postgres_waits": {"backend_connections": 3, "lock_waiters": 0},
            }
            self.assertIn("mean CPU unavailable", hosted_load.resource_summary([sample]))
            summary = hosted_load.resource_summary([missing, sample, sample])
            self.assertIn("mean CPU 0.00% (intervals=1)", summary)
            self.assertIn("peak RSS 1.00 MiB (samples=2)", summary)
            self.assertIn("PostgreSQL samples 2/3, peak connections 3, peak lock waiters 0", summary)
            self._check_hosted_cpu()

        with self.subTest("private log diagnostics isolate phases and 503s with a bounded numeric sample"):
            server = hosted_load.ServerSamples()
            server.MAX_ROWS = 3
            server.begin("teammate_profile_reads")
            row = (
                b"2026-01-01 WARNING platform.performance request_perf request_id=private-identifier "
                b"path=/tournaments/private/profiles/name status=503 pool_checkout_wait_ms=10000.25 "
                b"pool_connection_hold_ms=0 sql_ms=0 sql_count=0 qa_phase=teammate_profile_reads\n"
            )
            server.drain(BytesIO(
                b"unrelated private text\n"
                + row.replace(b"teammate_profile_reads", b"mass_join")
                + row.replace(b"10000.25", b"nan")
                + b"x" * server.MAX_LINE + row
                + row + row.replace(b"503", b"200").replace(b"10000.25", b"0")
                + row.replace(b"503", b"403") + row
            ))
            self.assertEqual(
                server.finish(),
                "3/1/1/3 | 10000.25/0.00/0.00/0.00 | 10000.25/0.00/0.00/0.00",
            )
            server.begin("mass_join")
            server.drain(BytesIO(row))
            self.assertEqual(server.finish(), "0/0/0/0 | unavailable | unavailable")
            server.begin("initial_bracket_workspace_read_200")
            early = row.replace(b"teammate_profile_reads", b"initial_step_10")
            server.begin_step("initial_step_10")
            server.drain(BytesIO(early))
            recovery_start = server.begin_step("initial_step_11")
            server.drain(BytesIO(early))
            self.assertIn("unavailable", server.step_sql(recovery_start))
            server.drain(BytesIO(early.replace(b"step_10", b"step_11").replace(b"10000.25", b"5")))
            self.assertIn("n=1 p95 5.00/", server.step_sql(recovery_start))
            self.assertIn("2/2/0/0", server.finish())
            server.drain(BytesIO(
                b"INFO platform.performance lock_sql_us count=2 errors=0 calls=6:3521000,10:2000\n"
                b"INFO platform.performance lock_sql_us count=2 errors=0 calls=private:1,2:2\n"
                b"INFO platform.performance lock_sql_us count=2 errors=0 calls=1:1\n"
            ))
            summary = server.lock_summary(1)
            self.assertIn("| 1 | guard | 1 | 3521.000", summary)
            self.assertNotIn("private", summary)
            self.assertIn("coverage incomplete", server.lock_summary(1))

            server.begin("teammate_profile_reads", profile_events=True)
            success = row.replace(b"503", b"200").replace(b"sql_count=0", b"sql_count=3")
            server.drain(BytesIO(b"".join(
                success.rstrip() + b" pool_connection_hold_count=2 profile_read_model_metrics=" + events + b"\n"
                for events in (
                    b"profile_read_model_hit",
                    b"profile_read_model_miss|profile_read_model_hit",
                    b"profile_read_model_miss|profile_read_model_db_fallback|profile_read_model_build",
                    b"profile_read_model_hit",
                )
            )))
            self.assertIn("3/0/0/1", server.finish())
            for label in ("direct hit", "miss+hit", "miss+build"):
                self.assertIn(f"{label} n=1 2.00/3.00", server.profile_summary())
            server.begin("teammate_profile_reads", profile_events=True)
            server.drain(BytesIO(success))
            server.finish()
            self.assertIn("direct hit n=0 unavailable", server.profile_summary())
            self.assertIn("unclassified 1", server.profile_summary())
            self.assertNotIn("private", server.profile_summary())
            server.begin("teammate_profile_reads", profile_events=True)
            malformed = server.parse(success.decode())
            malformed.update(pool_connection_hold_count=1, profile_read_model_metrics=42)
            invalid = [malformed, {**malformed, "profile_read_model_metrics": None}]
            with patch.object(server, "parse", side_effect=invalid):
                server.drain(BytesIO(success * 2))
            self.assertIn("2/0/0/0", server.finish())
            self.assertIn("unclassified 2", server.profile_summary())

    def _check_hosted_profile_plan(self, plan):
        from python_packages.platform_domain.tournaments import build_seeded_opening_round_matches
        from tools.platform_external_tournament_lifecycle import Tournament

        targets, details, expected = [], {}, {}
        for index in range(20):
            slug = f"cup-{index}"
            users = [f"{slug}-{number}" for number in range(500)]
            roster = {str(seed): users[(seed - 1) * 7:seed * 7] for seed in range(1, 65)}
            opening = [
                {"team_a_id": match.home_label, "team_b_id": match.away_label}
                for match in build_seeded_opening_round_matches(list(roster))
            ]
            external = Tournament(
                {}, [SimpleNamespace(user_id=user) for user in users], roster=roster, rounds=[opening],
            )
            external._profile_targets()
            expected.update(external.targets)
            details[slug] = {"bracket": {"teams": [
                {"id": team, "seed": int(team), "members": [{"user_id": u} for u in members]}
                for team, members in roster.items()
            ]}}
            targets.extend({"tournament": {"slug": slug}, "user": {"id": user}} for user in users)
        plan.rotate(targets, details)
        self.assertEqual(len(targets), 10_000)
        self.assertEqual({
            item["user"]["id"]: (item["teammate_id"], item["opponent_id"]) for item in targets
        }, expected)
        for key in ("teammate_id", "opponent_id"):
            self.assertEqual(len({item[key] for item in targets}), 8_960)
            self.assertTrue(all(item[key] != item["user"]["id"] for item in targets))
        plan.verify(slug, opening)
        with self.assertRaises(RuntimeError):
            plan.verify(slug, opening[::-1])
        with self.assertRaises(RuntimeError):
            plan.rotate(targets[:-1], details)

    def _check_hosted_cpu(self):
        from tools.platform_production_qa import PROCESS_CLK_TCK

        cpu = hosted_load.CpuWindows()

        def capture(now, ticks, *, start=1, steal=0):
            cpu.observe(now, {"cpu0": (now * 100, now * 40)}, {"cpu0": steal}, [
                {"pid": 50001, "start_time_ticks": start, "utime": ticks, "stime": 0,
                 "cmdline": "gunicorn apps.platform_api.app.main:app private", "comm": "gunicorn"},
                {"pid": 50002, "start_time_ticks": 1, "utime": 0, "stime": 0,
                 "cmdline": "postgres", "comm": "postgres"},
            ])

        capture(0, 0)
        capture(1, 3 * PROCESS_CLK_TCK, steal=10)
        capture(2, 5 * PROCESS_CLK_TCK, steal=15)
        capture(3, 0, steal=1)  # ticks reset
        capture(4, 8 * PROCESS_CLK_TCK, start=2)  # reused PID
        capture(5, 9 * PROCESS_CLK_TCK, start=2)
        text = cpu.summary(0.1, 4.9)
        self.assertIn("cpu0 busy 60.00% (3/3, 3.00s)", text)
        self.assertIn("cpu0 steal 5.00% (1/3, 1.00s)", text)
        self.assertIn("API 200.00% (1/3, 1.00s)", text)
        self.assertIn("PostgreSQL 0.00% (3/3, 3.00s)", text)
        self.assertIn("worker unavailable", text)
        self.assertNotIn("private", text)
        self.assertNotIn("50001", text)
        self.assertIn("API unavailable", cpu.summary(2, 4))
        self.assertIn("cores unavailable", cpu.summary(2.1, 3.9))

    def _check_compact_dispatch(self):
        import yaml

        workflow = Path(__file__).resolve().parents[2] / ".github/workflows/platform-tournament-load.yml"
        spec = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        triggers = spec.get("on", spec.get(True))
        self.assertEqual(set(triggers), {"pull_request", "workflow_dispatch"})
        self.assertEqual(triggers["pull_request"]["branches"], ["dev"])
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inputs), {"compact_overlap"})
        self.assertIs(inputs["compact_overlap"]["default"], False)
        self.assertEqual(inputs["compact_overlap"]["type"], "boolean")
        self.assertEqual(spec["permissions"], {"contents": "read"})
        job = spec["jobs"]["lifecycle"]
        dispatch = "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/dev'"
        pull_request = (
            "github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository"
        )
        self.assertEqual(job["if"], f"({pull_request}) || ({dispatch})")
        guard, checkout = job["steps"][:2]
        self.assertEqual(guard["if"], "github.event_name == 'workflow_dispatch'")
        self.assertFalse(guard.get("continue-on-error", False))
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        ref_check = 'test "$GITHUB_REF" = refs/heads/dev'
        self.assertEqual(guard["run"], ref_check)
        for ref, expected in (("refs/heads/dev", 0), ("refs/heads/Dev", 1), ("refs/tags/dev", 1)):
            with self.subTest(ref=ref):
                result = subprocess.run(["bash", "-ec", ref_check], env={"GITHUB_REF": ref}, timeout=5, check=False)
                self.assertEqual(result.returncode, expected)
        step = job["steps"][-1]
        self.assertEqual(step["env"]["COMPACT_OVERLAP"], "${{ " + dispatch + " && inputs.compact_overlap == true }}")
        self.assertNotIn("${{", step["run"])
        self.assertIn('if [[ "$COMPACT_OVERLAP" == true ]]; then', step["run"])
        self.assertIn("set -- --compact-overlap", step["run"])
        self.assertIn('tools.platform_tournament_load "$@"', step["run"])
        self.assertFalse(hosted_load.compact_overlap_requested([]))
        self.assertTrue(hosted_load.compact_overlap_requested(["--compact-overlap"]))
        for invalid in (["true"], ["--compact-overlap=false"], ["--compact-overlap", "--other"]):
            with self.assertRaises(ValueError):
                hosted_load.compact_overlap_requested(invalid)

    async def _check_detail_headers(self):
        from python_packages.platform_infra import performance

        async def app(_scope, _receive, send):
            performance.record_workspace_stage("workspace_bracket", 0.002)
            await send({"type": "http.response.start", "status": 200})

        async def header(environment="test", enabled="1", marker="mixed_lock_detail", method="GET",
                         route="/api/v1/tournaments/{slug}/workspace"):
            scope = {
                "type": "http", "method": method, "path": "/api/v1/tournaments/private/workspace",
                "route": SimpleNamespace(path=route),
                "headers": [(b"x-platform-qa-phase", marker.encode())],
            }
            send = AsyncMock()
            with (
                patch.dict(os.environ, PLATFORM_RUNTIME_SERVICE="api", PLATFORM_HOSTED_DETAIL_TIMINGS=enabled),
                patch.object(performance, "get_settings", return_value=SimpleNamespace(
                    platform_perf_log_enabled=True, platform_environment=environment,
                )),
                patch.object(performance.RequestPerformanceMiddleware, "_log_if_slow"),
            ):
                await performance.RequestPerformanceMiddleware(app)(scope, None, send)
            return dict(send.await_args.args[0].get("headers", ())).get(b"x-platform-detail-us")

        for marker in ("mixed_lock_detail", "mixed_control_detail", "mixed_compact_detail"):
            value = await header(marker=marker)
            self.assertRegex(value, rb"^[0-9]+,0,0,0,0,0,2000,0,0$")
            self.assertIsNone(await header(environment="production", marker=marker))
        self.assertIsNotNone(await header(route="/{slug}/workspace"))
        self.assertIsNone(await header(route="/{slug}/profiles/{user_id}"))
        self.assertIsNone(await header(enabled="0"))
        self.assertIsNone(await header(marker="post_assignment_detail_read"))
        self.assertIsNone(await header(method="POST"))
        for bad in ("1,2,3", "100,0,0,0,0,0,0,nan,3", "100,0,0,0,0,0,0,0,3000000000"):
            row = hosted_load.DetailRead({}, attempts=1)
            row.response(1, bad)
            self.assertFalse(row.api)
        retried = hosted_load.DetailRead({}, attempts=2)
        retried.response(1, "100,0,0,0,0,0,0,0,3")
        self.assertFalse(retried.api)

    async def _check_hosted_steps(self, adapter):
        self.assertEqual(sum(row[2] for row in hosted_load.BRACKET_STEPS), 10_000)
        self.assertEqual(
            [row[1] for row in hosted_load.BRACKET_STEPS if row[0] == "measure"],
            [5, 10, 20, 30, 40, 60, 80, 100, 150, 200],
        )
        diagnostics = []
        hooks = []
        with (
            patch.object(asyncio.get_running_loop(), "call_later") as schedule,
            patch.object(hosted_load, "gc", SimpleNamespace(callbacks=hooks)),
        ):
            with self.assertRaises(RuntimeError), hosted_load.CpuWindows().window("short", diagnostics):
                raise RuntimeError("interrupted")
            schedule.assert_called_once()
            schedule.return_value.cancel.assert_called_once()
            self.assertEqual(hooks, [])
            clock = 100.0
            readings = SimpleNamespace(monotonic=lambda: clock, process_time=lambda: 0.0)
            cpu = hosted_load.CpuWindows()
            measured = hosted_load.BracketStep(10, starts=[100.5, 100.625, 100.75], delays=[450, 10, 0])
            with patch.object(hosted_load, "time", readings), cpu.window("measured", diagnostics, step=measured):
                hook, = hooks
                await asyncio.to_thread(hook, "start", {})
                clock = 100.03125
                await asyncio.to_thread(hook, "stop", {})
                cpu.observe_sampler(99.5, 100.125)  # straddles the opening boundary
                cpu.observe_sampler(100.0625, 100.125)
                cpu.observe_sampler(100.125, 100.1875)
                clock = 100.25
                hook("start", {})
                clock = 100.375
                hook("stop", {})
                clock = 101.0
            self.assertEqual(hooks, [])
        self.assertIn("loop lag p95/max ms unavailable (n=0)", diagnostics[0])
        self.assertIn("sampler p95/max ms unavailable (n=0)", diagnostics[0])
        self.assertIn("sampler p95/max ms 62.50/62.50 (n=2)", diagnostics[1])
        self.assertIn("loop GC p95/max ms 125.00/125.00 (n=1)", diagnostics[1])
        self.assertIn("launch delays overlapping sampler/loop GC 1/1 of 2 positive", diagnostics[1])
        now = 100.0
        step = hosted_load.BracketStep(10)

        async def sleep(seconds):
            nonlocal now
            now += seconds
            await asyncio.sleep(0)

        async def read(_item):
            step.attempts += 1
            await asyncio.sleep(0)

        await step.run(range(10), read, clock=lambda: now, sleep=sleep)
        self.assertEqual((step.completed, step.attempts), (10, 10))
        self.assertAlmostEqual(step.launch_rate, 10)
        self.assertFalse(step.pressure())
        step.delays = [34] * 10
        self.assertFalse(step.pressure())
        step.delays = [77] * 10
        self.assertTrue(step.pressure())
        step.delays = [0] * 10
        step.errors = 1
        self.assertTrue(step.pressure())
        self.assertIn("10/10/10/0", step.summary("measure", 10))

        async def stall(seconds):
            await sleep(seconds + 2)

        failed = hosted_load.BracketStep(10)
        with self.assertRaises(ExceptionGroup):
            await failed.run(range(10), read, clock=lambda: now, sleep=stall)
        self.assertEqual(failed.starts, [])
        self.assertIn("10/0/0/10", failed.summary("measure", 10))

        now = 100.0
        scheduler = asyncio.current_task()
        final_due = now + 0.1

        def late_final_dispatch_clock():
            if now >= final_due and asyncio.current_task() is not scheduler:
                return now + 1.01
            return now

        dispatch = hosted_load.BracketStep(10)
        dispatch_read = AsyncMock()
        with self.assertRaises(ExceptionGroup) as failure:
            await dispatch.run(range(2), dispatch_read, clock=late_final_dispatch_clock, sleep=sleep)
        self.assertEqual(len(failure.exception.exceptions), 1)
        error = failure.exception.exceptions[0]
        self.assertIsInstance(error, RuntimeError)
        self.assertEqual(str(error), "Bracket arrival schedule stalled")
        dispatch_read.assert_awaited_once_with(0)
        self.assertEqual((dispatch.starts, dispatch.delays, dispatch.partial), ([100.0], [0.0], []))

        async def late(seconds):
            await sleep(seconds + (0.12 if not delayed.starts else 0))

        async def delayed_read(_item):
            delayed.attempts += 1
            await asyncio.sleep(0)

        delayed = hosted_load.BracketStep(200)
        await delayed.run(range(20), delayed_read, clock=lambda: now, sleep=late)
        self.assertEqual((len(delayed.starts), delayed.completed, delayed.deferred), (8, 8, 12))
        self.assertEqual(delayed.partial, [])
        self.assertIn("20/8/8/0, deferred 12", delayed.summary("measure", 20))

        async def reject(_item):
            raise RuntimeError("invalid graph")

        rejected = hosted_load.BracketStep(10)
        with self.assertRaises(ExceptionGroup):
            await rejected.run([1], reject, clock=lambda: now, sleep=sleep)
        self.assertEqual(rejected.durations, [])
        self.assertEqual(len(rejected.partial), 1)
        self.assertIn("validated-read interval ms unavailable, partial n=1", rejected.summary("measure", 1))

        checked = []
        released = asyncio.Event()

        async def lock(tournament):
            if tournament["slug"] == "second":
                await asyncio.wait_for(released.wait(), timeout=1)
            return {"payload": {"status": "locked"}}

        async def detail(item, *, expected_team_count=None, return_payload=False):
            self.assertEqual(expected_team_count, None if return_payload else 64)
            checked.append(item["user"]["id"])
            released.set()
            await asyncio.sleep(0)
            if return_payload:
                return self._compact_workspace()

        locked, covered = await adapter.lifecycle_lock_wave(
            [{"slug": "first", "id": "private"}, {"slug": "second"}], lock, None, detail,
            {"first": [{"id": 1}, {"id": 2}], "second": [{"id": 3}, {"id": 4}]},
        )
        self.assertEqual(len(locked), 2)
        self.assertEqual(checked, [2])
        self.assertEqual(covered, {2})
        self.assertIn("Lock POSTs 2, interval ms", adapter.diagnostics[-1])
        with patch.object(hosted_load, "emit"):
            await adapter.replay_details()
        self.assertEqual(checked, [2, 2, 2])
        self.assertIn("timings 0/1", adapter.diagnostics[-1])
        await self._check_detail_replay(adapter)

        launches, markers = [], []

        async def pace(current, batch, read):
            markers.append(current.marker)
            launches.extend(batch)
            current.completed = len(batch)
            current.attempts = len(batch)
            current.starts = [i / current.rate for i in range(len(batch))]
            current.delays = [1] * len(batch)
            current.durations = [1] * len(batch)
            if current.rate == 40:
                current.errors = 1
                current.attempts += 1

        with patch.object(hosted_load.BracketStep, "run", pace):
            await adapter.lifecycle_initial_reads(list(range(10_000)), read, None)
            with self.assertRaises(RuntimeError):
                await adapter.lifecycle_initial_reads([1], read, None)
        self.assertEqual(sorted(launches), list(range(10_000)))
        self.assertEqual(launches[:3], [0, 500, 1000])
        self.assertEqual(markers, [f"initial_step_{i}" for i in range(12)])
        self.assertEqual(sum(
            line.startswith("initial_step_") and "Driver CPU" in line for line in adapter.diagnostics
        ), 12)
        self.assertIn("loop lag p95/max ms", " ".join(adapter.diagnostics))
        self.assertIn("backoff target 5/s", " ".join(adapter.diagnostics))
        self.assertNotIn("measure target 60/s", " ".join(adapter.diagnostics))
        self.assertIn("Skipped target 60/s for 840 reads", " ".join(adapter.diagnostics))
        self.assertIn("Skipped target 200/s for 2800 reads", " ".join(adapter.diagnostics))

        async def interrupted(current, batch, read):
            if current.rate == 200:
                current.deferred = len(batch) - 1172
                batch = batch[:1172]
            await pace(current, batch, read)
            current.errors = 0
            current.attempts = current.completed

        launches.clear()
        markers.clear()
        adapter.diagnostics.clear()
        with patch.object(hosted_load.BracketStep, "run", interrupted):
            await adapter.lifecycle_initial_reads(list(range(10_000)), read, None)
        self.assertEqual(launches, [t * 500 + i for i in range(500) for t in range(20)])
        self.assertEqual(markers[-3:], ["initial_step_10", "initial_step_10_tail", "initial_step_11"])
        summary = " ".join(adapter.diagnostics)
        self.assertIn("Partial at 200/s. No capacity credit", summary)
        self.assertIn("2800/1172/1172/0, deferred 1628", summary)
        self.assertIn("1628/1628/1628/0", summary)
        self.assertIn("recovery target 5/s", summary)
        self.assertIn("10000/10000/0", summary)

        async def one_deferred(current, batch, read):
            if current.rate == 200:
                current.deferred = 1
                batch = batch[:-1]
                await pace(current, batch, read)
            else:
                await interrupted(current, batch, read)

        launches.clear()
        adapter.diagnostics.clear()
        with patch.object(hosted_load.BracketStep, "run", one_deferred):
            await adapter.lifecycle_initial_reads(list(range(10_000)), read, None)
        self.assertEqual(launches, [t * 500 + i for i in range(500) for t in range(20)])
        self.assertIn("backoff target 5/s, actual unavailable", " ".join(adapter.diagnostics))
        tail = hosted_load.BracketStep(5, starts=[1], delays=[1], durations=[10])
        self.assertIsNone(tail.launch_rate)
        self.assertFalse(tail.pressure())
        for field, value in (("errors", 1), ("durations", [1001]), ("delays", [101])):
            with patch.object(tail, field, value):
                self.assertTrue(tail.pressure())

        async def failed_backoff(current, batch, read):
            await interrupted(current, batch, read)
            if current.marker.endswith("_tail"):
                current.delays = [101] * len(batch)

        with patch.object(hosted_load.BracketStep, "run", failed_backoff), self.assertRaisesRegex(
            RuntimeError, "Persistent pressure"
        ):
            await adapter.lifecycle_initial_reads(list(range(10_000)), read, None)
        self.assertIn("10000/9830/170", adapter.diagnostics[-1])

    async def _check_hosted_guards(self, adapter):
        from python_packages.platform_infra import db
        from tests import test_platform_tournament_teams as teams

        queries = []

        async def execute(statement):
            queries.append(str(statement))
            if "GROUP BY tournament_id" in str(statement):
                return SimpleNamespace(all=active.items)

        def session():
            return nullcontext(SimpleNamespace(
                connection=AsyncMock(), begin=nullcontext, execute=execute,
            ))

        comparisons = AsyncMock(return_value={"outer": 9.0, "intersect": 3.0, "array": 1.0})
        identifiers = [f"private-{i}" for i in range(20)]
        active = dict.fromkeys(identifiers, 448)
        diagnostics = []
        with (
            patch.object(db, "session_factory", return_value=session),
            patch.object(teams, "compare_assignment_guards", comparisons),
        ):
            await hosted_load.compare_guards(identifiers, diagnostics, after_lock=False)
            self.assertEqual([call.kwargs["order"] for call in comparisons.await_args_list], list(range(46)))
            self.assertEqual(queries, [
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
                "SET LOCAL statement_timeout = '15s'",
            ] * 46)
            self.assertNotIn("private-", " ".join(diagnostics))
            self.assertFalse(any(call.kwargs["other_only"] for call in comparisons.await_args_list))
            comparisons.reset_mock()
            with patch.object(asyncio, "timeout", wraps=asyncio.timeout) as budget:
                await hosted_load.compare_guards(identifiers, diagnostics, after_lock=True)
            budget.assert_called_once_with(240)
            self.assertEqual(sum("WHERE released_at IS NULL GROUP BY tournament_id" in q for q in queries), 1)
            self.assertIn("8512 peer commitments", " ".join(diagnostics))
            self.assertNotIn("private-", " ".join(diagnostics))
            self.assertEqual([call.kwargs["other_only"] for call in comparisons.await_args_list],
                             [False] * 46 + [True] * 46)
            self.assertEqual([call.kwargs["order"] for call in comparisons.await_args_list], list(range(46)) * 2)
            self.assertIn("Guard other width 20", diagnostics[-1])
            comparisons.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "guard tournament population"):
                await hosted_load.compare_guards(identifiers[:-1] + [identifiers[0]], diagnostics, after_lock=True)
            with patch.dict(active, {identifiers[0]: 447, identifiers[1]: 449}), self.assertRaisesRegex(
                RuntimeError, "active guard commitments"
            ):
                await hosted_load.compare_guards(identifiers, diagnostics, after_lock=True)
            comparisons.assert_not_awaited()
            comparisons.return_value = {"outer": float("nan"), "intersect": 3.0, "array": 1.0}
            with self.assertRaises(ExceptionGroup):
                await hosted_load.compare_guards(identifiers, diagnostics, after_lock=True)
            self.assertTrue(comparisons.await_args.kwargs["after_lock"])
        smoke = hosted_load.build_qa(hosted_load.SMOKE, Path(tempfile.gettempdir()), hosted_load.ServerSamples())
        self.assertIsNone(smoke.lifecycle_profile_plan)
        self.assertIsNone(smoke.system_sampler.observe_cpu)
        with (
            patch.object(hosted_load, "compare_guards", new_callable=AsyncMock) as compare,
            patch.object(hosted_load, "compare_activations", new_callable=AsyncMock) as activations,
            patch.object(hosted_load, "emit"),
        ):
            adapter.tournament_ids = identifiers
            for qa in (smoke, adapter):
                with patch.object(qa.system_sampler, "sample", new=AsyncMock()):
                    for phase in (
                        "mass_join", "assignment_publish", "assignment_lock", "post_assignment_detail_read",
                        "teammate_profile_reads", "opponent_profile_reads", "mixed_bracket_profile_reads_round_6",
                        "completed_state_read_storm",
                    ):
                        await qa.run_lifecycle_phase(phase, AsyncMock())
                        self.assertEqual(any(
                            line.startswith(phase + " window ") for line in qa.diagnostics
                        ), qa is adapter)
            self.assertEqual([call.kwargs["after_lock"] for call in compare.await_args_list], [False, True])
            activations.assert_awaited_once_with(identifiers, adapter.diagnostics)
        await self._check_hosted_activations(identifiers)

    async def _check_hosted_activations(self, identifiers):
        from sqlalchemy.dialects.postgresql.asyncpg import dialect
        from apps.platform_api.app.services import tournament_workflow
        from python_packages.platform_infra import db

        runs = [SimpleNamespace(
            id=f"private-run-{i}", tournament_id=key, organizer_user_id="private-user", bracket_revision=0,
        ) for i, key in enumerate(identifiers)]
        sessions, rollbacks, savepoints, calls, diagnostics = [], [], [], [], []
        guard_result = (448, False)
        state = (1, "locked", 448, 63)
        plan = {
            "Execution Time": 3.5,
            "Plan": {
                "Node Type": "Seq Scan", "Relation Name": "player_tournament_commitments",
                "Filter": "private-filter", "Total Cost": 90, "Plan Rows": 1, "Actual Rows": 8512,
                "Actual Loops": 1, "Shared Hit Blocks": 7, "Shared Read Blocks": 8,
                "Shared Dirtied Blocks": 9, "Temp Written Blocks": 0,
            },
        }
        triggers = [{"Trigger Name": name, "Time": 2.5, "Calls": 448} for name in (
            "trg_player_tournament_commitments_assignment_tournament",
            "trg_player_commitment_period", "private-trigger",
        )]

        def session():
            active = []
            sessions.append(active)
            driver = dialect()

            async def begin_nested():
                initial = active.copy()

                async def rollback():
                    active[:] = initial
                    savepoints.append(len(initial))
                return SimpleNamespace(rollback=rollback)

            async def explain(sql, values):
                self.assertTrue(sql.startswith("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "))
                self.assertNotIn("private-", sql)
                self.assertIn(identifiers[0], values)
                writes = "INSERT INTO" in sql
                if writes:
                    active.append(identifiers[0])
                return SimpleNamespace(scalar_one=lambda: [{**plan, "Triggers": triggers if writes else []}])

            async def execute(statement, params=None):
                label = statement.get_execution_options().get("assignment_lock_stage")
                if label == "guard":
                    calls.append("guard")
                    return SimpleNamespace(one=lambda: guard_result)
                if label == "activate":
                    values = statement.compile(dialect=driver).params.values()
                    active.append(next(key for key in identifiers if key in values))
                    fused = len(statement.selected_columns) == 3
                    calls.append("fused" if fused else "insert")
                    return SimpleNamespace(one=lambda: (448, False, 448) if fused else (448,))
                sql = str(statement)
                if "LEFT JOIN" in sql:
                    return SimpleNamespace(all=lambda: runs)
                if "GROUP BY tournament_id" in sql:
                    self.assertEqual(len(active), len(set(active)))
                    return SimpleNamespace(all=lambda: [(key, 448, 448) for key in active])
                if "count(DISTINCT user_id)" in sql:
                    return SimpleNamespace(one=lambda: (0, 0, 8960, 8960))
                if params:
                    return SimpleNamespace(one=lambda: state)
                self.assertEqual(sql, "SET LOCAL statement_timeout = '15s'")

            return nullcontext(SimpleNamespace(
                connection=AsyncMock(return_value=SimpleNamespace(dialect=driver, exec_driver_sql=explain)),
                execute=execute, get=AsyncMock(), flush=AsyncMock(), begin_nested=begin_nested,
                rollback=AsyncMock(side_effect=lambda: rollbacks.append(len(active))),
            ))

        with (
            patch.object(db, "session_factory", return_value=session),
            patch.object(tournament_workflow, "finalize_deadlock_assignment_with_commitments",
                         new=AsyncMock(return_value=(False, ()))) as finalize,
        ):
            await hosted_load.compare_activations(identifiers, diagnostics)
            self.assertEqual(calls[:7], ["guard", "insert", "fused", "fused", "guard", "insert", "guard"])
            self.assertEqual(savepoints, [0] * 6 + [19] * 6)
            self.assertEqual(rollbacks, [19] + [0] * 85)
            self.assertEqual(finalize.await_count, 80)
            self.assertEqual(len(rollbacks), len(sessions))
            summary = " ".join(diagnostics)
            self.assertNotIn("private-", summary)
            self.assertIn("8512 peer commitments", summary)
            self.assertIn("0041 448/2.500", summary)
            self.assertIn("1/8512/1", summary)
            for width in (1, 5, 10, 20):
                self.assertIn(f"Service locks width {width}, 20 verified", summary)
            guard_result = (448, True)
            calls.clear()
            with self.assertRaisesRegex(RuntimeError, "baseline activation guard"):
                await hosted_load.compare_activations(identifiers, [])
            self.assertEqual(calls, ["guard"])
            self.assertEqual(savepoints[-1], 0)
            state = (1, "locked", 448, 62)
            with self.assertRaises(ExceptionGroup):
                await hosted_load._service_locks(runs, 5, [])
            self.assertEqual(len(rollbacks), len(sessions))
            with self.assertRaisesRegex(RuntimeError, "published rollback fixture"):
                await hosted_load.compare_activations(identifiers[:-1] + [identifiers[0]], [])
        with self.assertRaisesRegex(RuntimeError, "trigger count"):
            hosted_load.activation_plan_summary([plan], inserted=448)
        plan["Execution Time"] = float("nan")
        with self.assertRaisesRegex(RuntimeError, "plan metric"):
            hosted_load.activation_plan_summary([plan], inserted=0)

    @staticmethod
    def _compact_workspace():
        return {
            "tournament": {"id": "private"},
            "bracket": {
                "tournament_id": "private", "revision": 1, "status": "ready", "matches": [],
                "teams": [{"id": str(i), "seed": i, "members": []} for i in range(1, 65)],
            },
        }

    async def _check_detail_replay(self, adapter, *, compact_overlap=False):
        import httpx

        for invalidate in (
            lambda b: b.update(tournament_id="other"),
            lambda b: b.update(revision=0),
            lambda b: b.update(matches=[{}]),
            lambda b: b["teams"].pop(),
            lambda b: b["teams"][0].update(id="2"),
            lambda b: b["teams"][0].update(seed=2),
            lambda b: b["teams"][0].pop("members"),
            lambda b: b["teams"][0]["members"].append({}),
        ):
            payload = self._compact_workspace()
            invalidate(payload["bracket"])
            with self.assertRaisesRegex(RuntimeError, "compact detail roster"):
                hosted_load.validate_compact_detail(payload, "private", 64)

        release = asyncio.Event()
        calls, public = [], []
        retried = False
        detail = "/tournaments/private/workspace?participants_limit=0&participants_offset=0&workspace_view=detail"
        compact = self._compact_workspace()
        client = await adapter.new_client()
        adapter.session_tokens_by_user_id.update({"one": "private-one", "two": "private-two"})

        async def lock(cup):
            if cup["slug"] == "peer":
                await asyncio.wait_for(release.wait(), 1)
            return {"payload": {"status": "locked"}}

        async def read(item, *, expected_team_count=None, return_payload=False):
            self.assertEqual(return_payload, compact_overlap or adapter.current_phase == "mixed_compact_detail")
            self.assertEqual(expected_team_count, None if return_payload else 64)
            payload = await adapter.request_as(
                client, item["user"], "GET", detail + "&include_current_user=false", expected=200,
            )
            if item["user"]["id"] == "two":
                release.set()
            if return_payload:
                return payload

        async def send(_client, request, **kwargs):
            nonlocal retried
            phase = request.headers["x-platform-qa-phase"]
            summary = compact_overlap or phase == "mixed_compact_detail"
            path = "/api/v1" + detail + ("&teams_view=summary" if summary else "") + "&include_current_user=false"
            self.assertEqual(request.url.raw_path, path.encode())
            if summary:
                self.assertEqual(request.headers["accept"], "application/json")
            if (
                compact_overlap and phase == "mixed_compact_detail"
                and "private-two" in request.headers["cookie"] and not retried
            ):
                retried = True
                return httpx.Response(503, json={}, request=request)
            calls.append((phase, request.headers["cookie"], hosted_load.time.monotonic()))
            timing = {"mixed_lock_detail": 18000, "mixed_control_detail": 2500, "mixed_compact_detail": 1500}[phase]
            return httpx.Response(200, json=compact if summary else {}, request=request, headers={
                "x-platform-detail-us": f"{timing},100,600,400,0,0,0,0,3",
            })

        users = {"private": [{"id": name} for name in ("skip", "one", "two")], "peer": []}
        measurements = adapter.http_metrics
        initial = len(measurements.samples)
        adapter.tournament_ids = list(range(20))
        with (
            patch.object(httpx.AsyncClient, "send", autospec=True, side_effect=send),
            patch.object(hosted_load, "compare_guards", new_callable=AsyncMock),
            patch.object(hosted_load, "compare_activations", new_callable=AsyncMock),
            patch.object(hosted_load, "emit", side_effect=public.append),
            patch.object(adapter.system_sampler, "sample", new=AsyncMock()),
        ):
            try:
                _, checked = await adapter.run_lifecycle_phase("assignment_lock", lambda: adapter.lifecycle_lock_wave(
                    [{"slug": slug, "id": slug} for slug in users], lock, None, read, users,
                ))
            finally:
                await client.aclose()
        self.assertEqual(checked, set() if compact_overlap else {"one", "two"})
        phases = ["mixed_lock_detail", "mixed_compact_detail"]
        if not compact_overlap:
            phases.insert(1, "mixed_control_detail")
        self.assertEqual([call[0] for call in calls], [phase for phase in phases for _ in range(2)])
        self.assertEqual([call[1] for call in calls[:2]] * len(phases), [call[1] for call in calls])
        self.assertIs(adapter.http_metrics, measurements)
        self.assertEqual(len(measurements.samples), initial + 2)
        self.assertIn("mixed_compact_detail (outside totals)", public[-1])
        summary = " ".join(adapter.diagnostics)
        self.assertIn("/18.00/", summary)
        comparison = adapter.diagnostics[-1]
        self.assertIn("timings 1/2" if compact_overlap else "timings 2/2", comparison)
        self.assertIn("/1.50/0.10/0.60/0.40/", comparison)
        sizes = f"body bytes p95 {len(httpx.Response(200, json=compact).content)} (n=2)"
        self.assertIn(sizes, comparison)
        self.assertNotIn("private", summary + "".join(public))
        if compact_overlap:
            self.assertTrue(retried)
            self.assertIn("| 3 | 1 | 1 |", public[-1])
            self.assertIn("Paired compact overlap minus compact replay validated", comparison)
            self.assertIn("/18.00/0.10/0.60/0.40/", comparison)
            self.assertEqual(summary.count(sizes), 2)
            self.assertNotIn("mixed_control_detail", "".join(public))
            no_reads = AsyncMock()
            _, checked = await adapter.lifecycle_lock_wave(
                [{"slug": "private"}], lock, None, no_reads, users,
            )
            await adapter.replay_details()
            self.assertEqual(checked, set())
            no_reads.assert_not_awaited()
            self.assertIn("No matched comparison", adapter.diagnostics[-1])
        else:
            self.assertIn("mixed_control_detail (outside totals)", public[-2])
            self.assertIn("Paired mixed minus control validated", summary)
            self.assertIn("body bytes p95 2 (n=2)", summary)
            self.assertIn("Paired control minus compact validated", comparison)
            self.assertIn("/2.50/0.10/0.60/0.40/", comparison)

    async def _check_hosted_http(self, adapter):
        import httpx

        class PrivateFailure(httpx.TransportError):
            pass

        user = {"id": "private-user"}
        adapter.session_tokens_by_user_id[user["id"]] = "private-session"
        adapter.csrf_tokens_by_user_id[user["id"]] = "private-csrf"
        lost = httpx.RemoteProtocolError("private-message")
        reads = [httpx.ReadError("private-path"), PrivateFailure("private-data")]
        calls = []
        public = []
        peer_started = asyncio.Event()
        peer_finished = asyncio.Event()

        async def send(sender, request, **kwargs):
            calls.append(sender)
            if request.method == "GET":
                if reads:
                    raise reads.pop(0)
            else:
                self.assertEqual(request.headers["x-csrf-token"], "private-csrf")
                self.assertIn("private-session", request.headers["cookie"])
                self.assertEqual(request.headers["x-platform-qa-phase"], "match_report_round_3")
                self.assertEqual(json.loads(request.content), {"expected_revision": 49})
                if request.url.path.endswith("/first/report"):
                    await peer_started.wait()
                    raise lost
                peer_started.set()
                await asyncio.sleep(0.01)
                peer_finished.set()
            return httpx.Response(200, json={}, request=request)

        with (
            patch.object(httpx.AsyncClient, "send", autospec=True, side_effect=send),
            patch.object(httpx, "Limits", wraps=httpx.Limits) as limits,
            patch.object(hosted_load, "emit", side_effect=public.append),
            patch.object(adapter.system_sampler, "sample", new=AsyncMock()),
        ):
            client = await adapter.new_client()
            try:
                with self.assertRaises(ValueError):
                    await adapter.new_client("https://example.invalid")
                with patch("asyncio.sleep", new=AsyncMock()):
                    await adapter.run_lifecycle_phase(
                        "teammate_profile_reads",
                        lambda: adapter.request_as(client, user, "GET", "/private-profile", expected=200),
                    )
                self.assertEqual(calls, [client] * 3)
                self.assertIn("ReadError=1", public[0])
                self.assertIn("OtherTransportError=1", public[0])

                async def report_wave():
                    await asyncio.gather(*(
                        adapter.request_as(
                            client, user, "POST", f"/tournaments/private/matches/{match}/report",
                            expected=200, json_payload={"expected_revision": 49},
                        )
                        for match in ("first", "peer")
                    ))

                with self.assertRaises(httpx.RemoteProtocolError) as raised:
                    await adapter.run_lifecycle_phase("match_report_round_3", report_wave)
                self.assertIs(raised.exception, lost)
                self.assertTrue(peer_finished.is_set())
                self.assertIsNot(client, adapter.score_client)
                self.assertEqual(calls[3:], [adapter.score_client] * 2)
                self.assertEqual(adapter.clients, [client, adapter.score_client])
                for registered in adapter.clients:
                    self.assertFalse(registered.follow_redirects)
                    self.assertFalse(registered.trust_env)
                    self.assertEqual(registered.timeout, httpx.Timeout(60))
                self.assertEqual([call.kwargs for call in limits.call_args_list], [
                    {"max_connections": 128, "max_keepalive_connections": idle, "keepalive_expiry": 1.0}
                    for idle in (128, 0)
                ])
                self.assertIn("| 2 | 1 | unknown |", public[1])
                self.assertIn("RemoteProtocolError=1 mean/max=", public[1])
                self.assertIn("ms last=+", public[1])
                self.assertNotIn("ReadError", public[1])
                self.assertNotIn("private", " ".join(public).lower())
            finally:
                for registered in adapter.clients:
                    await registered.aclose()
                await adapter.system_sampler.stop()


if __name__ == "__main__":
    unittest.main()
