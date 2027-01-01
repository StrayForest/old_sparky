from __future__ import annotations

import unittest

from python_packages.platform_domain.deadlock import (
    prepare_captain_round_entries,
)
from python_packages.platform_domain.deadlock.captain_round import (
    CaptainRoundEntryState,
    CaptainRoundError,
    CaptainRoundState,
)


class PlatformDeadlockCaptainRoundTests(unittest.TestCase):
    @staticmethod
    def _candidate_rows() -> list[dict[str, object]]:
        return [
            {
                "user_id": "u1",
                "rank": "Ascendant",
                "subrank": 2,
                "playtime": "1501-2000",
                "captain_priority_bucket": 0,
                "strength": 12.0,
            },
            {
                "user_id": "u2",
                "rank": "Ascendant",
                "subrank": 4,
                "playtime": "1001-1500",
                "captain_priority_bucket": 0,
                "strength": 11.2,
            },
            {
                "user_id": "u3",
                "rank": "Phantom",
                "subrank": 1,
                "playtime": "3000+",
                "captain_priority_bucket": 1,
                "strength": 13.7,
            },
            {
                "user_id": "u4",
                "rank": "Phantom",
                "subrank": 3,
                "playtime": "2001-3000",
                "captain_priority_bucket": 1,
                "strength": 13.1,
            },
            {
                "user_id": "u5",
                "rank": "Oracle",
                "subrank": 6,
                "playtime": "1501-2000",
                "captain_priority_bucket": 2,
                "strength": 15.8,
            },
        ]

    def test_prepare_captain_round_entries_orders_priority_then_strength(self):
        entries = prepare_captain_round_entries(self._candidate_rows(), teams_count=2)

        self.assertEqual(
            [(entry.user_id, entry.state, entry.offer_order) for entry in entries],
            [
                ("u1", "offered", 1),
                ("u2", "offered", 2),
                ("u3", "queued", 3),
                ("u4", "queued", 4),
                ("u5", "queued", 5),
            ],
        )

        for order in (0, -1):
            with self.subTest(order=order), self.assertRaisesRegex(
                CaptainRoundError, r"^Captain-round offer order must be positive\.$"
            ):
                CaptainRoundEntryState(user_id="u1", offer_order=order, state="offered")
        with self.assertRaisesRegex(CaptainRoundError, r"^Unknown captain-round entry state\.$"):
            CaptainRoundEntryState(user_id="u1", offer_order=1, state="unknown")

        round_state = CaptainRoundState.active(round_id=1, teams_count=2, entries=entries)
        for actor, choice, status in (
            ("outsider", "accept", "missing"),
            ("u3", "accept", "queued"),
        ):
            with self.subTest(actor=actor, status=status):
                unchanged, decision = round_state.respond(actor, choice)
                self.assertEqual(unchanged, round_state)
                self.assertEqual(decision.status, status)
                self.assertEqual(decision.user_id, actor)
                self.assertEqual((decision.accepted_count, decision.offered_count), (0, 2))
                self.assertEqual(decision.newly_offered_user_ids, ())
                self.assertEqual(decision.cancelled_user_ids, ())
        with self.assertRaisesRegex(CaptainRoundError, r"^Unknown captain-round response choice\.$"):
            round_state.respond("u1", "unknown")

    def test_auto_assign_immediately_assigns_top_captains_and_queues_rest(self):
        entries = prepare_captain_round_entries(
            self._candidate_rows(),
            teams_count=4,
            auto_assign=True,
        )

        self.assertEqual(
            [(entry.user_id, entry.state, entry.assigned_team_id) for entry in entries],
            [
                ("u1", "assigned", "3"),
                ("u2", "assigned", "4"),
                ("u3", "assigned", "1"),
                ("u4", "assigned", "2"),
                ("u5", "queued", None),
            ],
        )

    def test_auto_assign_falls_back_to_neutral_and_no_when_priority_pool_is_short(self):
        entries = prepare_captain_round_entries(
            self._candidate_rows(),
            teams_count=5,
            auto_assign=True,
        )

        self.assertEqual(
            [entry.user_id for entry in entries if entry.state == "assigned"],
            ["u1", "u2", "u3", "u4", "u5"],
        )

        required_entries = prepare_captain_round_entries(
            self._candidate_rows(), teams_count=2, auto_assign=True,
            required_captain_user_ids={"u5"},
        )
        self.assertEqual(
            [(entry.user_id, entry.offer_order, entry.state, entry.assigned_team_id)
             for entry in required_entries],
            [
                ("u5", 1, "assigned", "1"),
                ("u1", 2, "assigned", "2"),
                ("u2", 3, "queued", None),
                ("u3", 4, "queued", None),
                ("u4", 5, "queued", None),
            ],
        )
        with self.assertRaisesRegex(CaptainRoundError, r"^More required captains than team slots\.$"):
            prepare_captain_round_entries(
                self._candidate_rows(), teams_count=2, auto_assign=True,
                required_captain_user_ids={"u1", "u2", "u5"},
            )
