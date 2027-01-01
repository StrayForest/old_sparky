from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
import unittest

from apps.platform_api.app.services.tournament_workflow import (
    ReadyCheckVoteWindowError,
    ensure_ready_check_vote_window,
)


class PlatformReadyVoteWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.starts_at = datetime(2026, 6, 26, 12, 0, tzinfo=UTC)
        self.ends_at = self.starts_at + timedelta(minutes=10)

    def test_server_time_boundaries_are_exact(self) -> None:
        accepted = (
            self.starts_at,
            self.starts_at + timedelta(milliseconds=1),
            self.ends_at - timedelta(milliseconds=1),
        )
        for now in accepted:
            with self.subTest(now=now):
                source_tz = timezone(timedelta(hours=3))
                starts_at, ends_at = ensure_ready_check_vote_window(
                    starts_at=self.starts_at.astimezone(source_tz),
                    ends_at=self.ends_at.astimezone(source_tz),
                    now=now,
                )
                self.assertEqual((starts_at, ends_at), (self.starts_at, self.ends_at))
                self.assertIs(starts_at.tzinfo, UTC)
                self.assertIs(ends_at.tzinfo, UTC)

        for now, expected_message, expected_relative_ms in (
            (self.starts_at - timedelta(milliseconds=1), "Ready Check has not started yet.", -1),
            (self.ends_at, "Ready Check has ended.", 600_000),
            (self.ends_at + timedelta(milliseconds=1), "Ready Check has ended.", 600_001),
        ):
            with self.subTest(now=now):
                with self.assertRaises(ReadyCheckVoteWindowError) as rejected:
                    ensure_ready_check_vote_window(
                        starts_at=self.starts_at,
                        ends_at=self.ends_at,
                        now=now,
                    )
                self.assertEqual(str(rejected.exception), expected_message)
                self.assertEqual(rejected.exception.relative_ms, expected_relative_ms)

    def test_missing_or_invalid_schedule_is_rejected(self) -> None:
        for starts_at, ends_at, expected_message in (
            (None, self.ends_at, "This tournament has no scheduled Ready Check window."),
            (self.starts_at, None, "This tournament has no scheduled Ready Check window."),
            (self.starts_at, self.starts_at, "This tournament has an invalid Ready Check window."),
            (self.ends_at, self.starts_at, "This tournament has an invalid Ready Check window."),
        ):
            with self.subTest(starts_at=starts_at, ends_at=ends_at):
                with self.assertRaises(ReadyCheckVoteWindowError) as rejected:
                    ensure_ready_check_vote_window(
                        starts_at=starts_at,
                        ends_at=ends_at,
                        now=self.starts_at,
                    )
                self.assertEqual(str(rejected.exception), expected_message)
                self.assertIsNone(rejected.exception.relative_ms)


if __name__ == "__main__":
    unittest.main()
