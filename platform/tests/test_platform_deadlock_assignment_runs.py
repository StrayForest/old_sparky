from __future__ import annotations

import unittest

from python_packages.platform_domain.deadlock import (
    AutoAssignmentEngine,
    AutoAssignmentError,
    AutoAssignmentRunWorkflowError,
    build_auto_assignment_input_fingerprint,
    evaluate_auto_assignment_run_freshness,
    next_auto_assignment_run_statuses,
    transition_auto_assignment_run_status,
)


class PlatformDeadlockAssignmentRunWorkflowTests(unittest.TestCase):
    def test_frozen_fingerprint_distinguishes_gameplay_from_cosmetics(self):
        captain = {
            "user_id": "c", "team_id": "1", "username": "Old", "team_name": "Alpha",
            "rank": "Eternus", "subrank": 6, "playtime": "1501-2000",
            "pool": ["Abrams"], "roles": ["Carry"],
        }

        def fingerprint(**fields):
            return build_auto_assignment_input_fingerprint(
                [{**captain, **fields}], [], [], include_team_names=False
            )

        self.assertEqual(fingerprint(), fingerprint(username="New", team_name="Bravo"))
        self.assertNotEqual(fingerprint(), fingerprint(roles=["Support"]))

    def test_every_reserve_is_distinct_and_excluded_from_leftovers(self):
        profile = {
            "rank": "Phantom", "subrank": 5, "playtime": "1501-2000",
            "roles": ["Carry", "Semi-Carry", "Support", "Semi-Support"], "pool": ["Abrams"],
        }
        captains = [{**profile, "user_id": f"c{i}", "team_id": str(i)} for i in (1, 2)]
        players = [{**profile, "user_id": f"p{i}"} for i in range(13)]
        engine = AutoAssignmentEngine()
        with self.assertRaises(AutoAssignmentError):
            engine.solve(captains, players[:11], [])
        run = engine.solve(captains, players, [])
        assigned = {
            item.player.user_id
            for team in run.teams for item in [*team.assignments, team.reserve_assignment]
        }
        self.assertEqual(len(assigned), 12)
        self.assertEqual(
            {player.user_id for player in run.leftovers},
            {row["user_id"] for row in players} - assigned,
        )

    def test_build_input_fingerprint_normalizes_and_sorts_rows(self):
        fingerprint = build_auto_assignment_input_fingerprint(
            [
                {
                    "user_id": "captain-b",
                    "team_id": "2",
                    "rank": "Ascendant",
                    "subrank": 3,
                    "team_name": "Bravo",
                    "playtime": "1001-1500",
                    "pool": ["Kelvin", "Abrams"],
                    "roles": ["Support", "Carry", "Carry"],
                },
                {
                    "user_id": "captain-a",
                    "team_id": "1",
                    "rank": "Eternus",
                    "subrank": 1,
                    "team_name": "Alpha",
                    "playtime": "3000+",
                    "pool": ["Haze"],
                    "roles": ["Carry"],
                },
            ],
            [
                {
                    "user_id": "player-b",
                    "rank": "Phantom",
                    "subrank": 2,
                    "playtime": "501-1000",
                    "pool": ["Seven", "Abrams"],
                    "roles": ["Support", "Semi-Support"],
                },
                {
                    "user_id": "player-a",
                    "rank": "Oracle",
                    "subrank": 5,
                    "playtime": "1001-1500",
                    "pool": ["Vindicta", "Warden", "Vindicta"],
                    "roles": ["Semi-Carry", "Carry"],
                },
            ],
            [
                {
                    "team_id": "2",
                    "slot_number": 2,
                    "allowed_roles": ["Support", "Carry"],
                    "desired_heroes": ["Kelvin", "Abrams"],
                },
                {
                    "team_id": "1",
                    "slot_number": 1,
                    "allowed_roles": ["Carry", "Carry"],
                    "desired_heroes": ["Haze", "Abrams"],
                },
            ],
        )

        self.assertEqual(
            fingerprint,
            {
                "captains": [
                    {
                        "user_id": "captain-a",
                        "team_id": "1",
                        "team_name": "Alpha",
                        "rank": "Eternus",
                        "subrank": 1,
                        "playtime": "3000+",
                        "pool": ["Haze"],
                        "roles": ["Carry"],
                    },
                    {
                        "user_id": "captain-b",
                        "team_id": "2",
                        "team_name": "Bravo",
                        "rank": "Ascendant",
                        "subrank": 3,
                        "playtime": "1001-1500",
                        "pool": ["Abrams", "Kelvin"],
                        "roles": ["Carry", "Support"],
                    },
                ],
                "ready_players": [
                    {
                        "user_id": "player-a",
                        "rank": "Oracle",
                        "subrank": 5,
                        "playtime": "1001-1500",
                        "pool": ["Vindicta", "Warden"],
                        "roles": ["Carry", "Semi-Carry"],
                    },
                    {
                        "user_id": "player-b",
                        "rank": "Phantom",
                        "subrank": 2,
                        "playtime": "501-1000",
                        "pool": ["Abrams", "Seven"],
                        "roles": ["Semi-Support", "Support"],
                    },
                ],
                "dream_slots": [
                    {
                        "team_id": "1",
                        "slot_number": 1,
                        "allowed_roles": ["Carry"],
                        "desired_heroes": ["Abrams", "Haze"],
                    },
                    {
                        "team_id": "2",
                        "slot_number": 2,
                        "allowed_roles": ["Carry", "Support"],
                        "desired_heroes": ["Abrams", "Kelvin"],
                    },
                ],
            },
        )

    def test_identical_inputs_are_not_stale(self):
        fingerprint = build_auto_assignment_input_fingerprint(
            [
                {
                    "user_id": "captain-a",
                    "team_id": "1",
                    "rank": "Eternus",
                    "subrank": 1,
                    "playtime": "3000+",
                    "pool": ["Haze"],
                    "roles": ["Carry"],
                }
            ],
            [
                {
                    "user_id": "player-a",
                    "rank": "Oracle",
                    "subrank": 5,
                    "playtime": "1001-1500",
                    "pool": ["Vindicta"],
                    "roles": ["Carry"],
                }
            ],
            [
                {
                    "team_id": "1",
                    "slot_number": 1,
                    "allowed_roles": ["Carry"],
                    "desired_heroes": ["Haze"],
                }
            ],
        )

        for stored_fingerprint in (fingerprint, None):
            with self.subTest(legacy_fingerprint=stored_fingerprint is None):
                freshness = evaluate_auto_assignment_run_freshness(
                    run_source_captain_round_id=12,
                    current_source_captain_round_id=12,
                    run_source_ready_round_id=8,
                    current_source_ready_round_id=8,
                    stored_input_fingerprint=stored_fingerprint,
                    current_input_fingerprint=fingerprint,
                )
                self.assertFalse(freshness.is_stale)
                self.assertEqual(freshness.stale_reasons, ())

    def test_changed_inputs_mark_run_stale(self):
        stored_fingerprint = build_auto_assignment_input_fingerprint(
            [
                {
                    "user_id": "captain-a",
                    "team_id": "1",
                    "rank": "Eternus",
                    "subrank": 1,
                    "playtime": "3000+",
                    "pool": ["Haze"],
                    "roles": ["Carry"],
                }
            ],
            [
                {
                    "user_id": "player-a",
                    "rank": "Oracle",
                    "subrank": 5,
                    "playtime": "1001-1500",
                    "pool": ["Vindicta"],
                    "roles": ["Carry"],
                }
            ],
            [
                {
                    "team_id": "1",
                    "slot_number": 1,
                    "allowed_roles": ["Carry"],
                    "desired_heroes": ["Haze"],
                }
            ],
        )
        current_fingerprint = build_auto_assignment_input_fingerprint(
            [
                {
                    "user_id": "captain-b",
                    "team_id": "1",
                    "rank": "Ascendant",
                    "subrank": 3,
                    "playtime": "1001-1500",
                    "pool": ["Kelvin"],
                    "roles": ["Support"],
                }
            ],
            [
                {
                    "user_id": "player-a",
                    "rank": "Oracle",
                    "subrank": 5,
                    "playtime": "1001-1500",
                    "pool": ["Vindicta"],
                    "roles": ["Carry"],
                },
                {
                    "user_id": "player-b",
                    "rank": "Phantom",
                    "subrank": 2,
                    "playtime": "501-1000",
                    "pool": ["Abrams"],
                    "roles": ["Support"],
                },
            ],
            [
                {
                    "team_id": "1",
                    "slot_number": 1,
                    "allowed_roles": ["Support"],
                    "desired_heroes": ["Kelvin"],
                }
            ],
        )

        freshness = evaluate_auto_assignment_run_freshness(
            run_source_captain_round_id=12,
            current_source_captain_round_id=13,
            run_source_ready_round_id=8,
            current_source_ready_round_id=9,
            stored_input_fingerprint=stored_fingerprint,
            current_input_fingerprint=current_fingerprint,
        )

        self.assertTrue(freshness.is_stale)
        self.assertEqual(
            freshness.stale_reasons,
            (
                "captain_round_changed",
                "ready_round_changed",
                "captains_changed",
                "ready_players_changed",
                "dream_slots_changed",
            ),
        )

        for captain_round, ready_round, reason in (
            (None, 8, "captain_round_missing"),
            (13, 8, "captain_round_changed"),
            (12, None, "ready_round_missing"),
            (12, 9, "ready_round_changed"),
        ):
            with self.subTest(reason=reason):
                freshness = evaluate_auto_assignment_run_freshness(
                    run_source_captain_round_id=12,
                    current_source_captain_round_id=captain_round,
                    run_source_ready_round_id=8,
                    current_source_ready_round_id=ready_round,
                    stored_input_fingerprint=stored_fingerprint,
                    current_input_fingerprint=stored_fingerprint,
                )
                self.assertTrue(freshness.is_stale)
                self.assertEqual(freshness.stale_reasons, (reason,))

        for field in ("captains", "ready_players", "dream_slots"):
            with self.subTest(field=field):
                fingerprint = {**stored_fingerprint, field: current_fingerprint[field]}
                freshness = evaluate_auto_assignment_run_freshness(
                    run_source_captain_round_id=12,
                    current_source_captain_round_id=12,
                    run_source_ready_round_id=8,
                    current_source_ready_round_id=8,
                    stored_input_fingerprint=stored_fingerprint,
                    current_input_fingerprint=fingerprint,
                )
                self.assertTrue(freshness.is_stale)
                self.assertEqual(freshness.stale_reasons, (f"{field}_changed",))

        with self.subTest(current_inputs="missing"):
            freshness = evaluate_auto_assignment_run_freshness(
                run_source_captain_round_id=12,
                current_source_captain_round_id=None,
                run_source_ready_round_id=8,
                current_source_ready_round_id=None,
                stored_input_fingerprint=stored_fingerprint,
                current_input_fingerprint=None,
            )
            self.assertTrue(freshness.is_stale)
            self.assertEqual(freshness.stale_reasons, ("captain_round_missing", "ready_round_missing"))

    def test_generated_run_can_be_published(self):
        self.assertEqual(next_auto_assignment_run_statuses("generated"), ("published",))
        self.assertEqual(
            transition_auto_assignment_run_status("generated", "published"),
            "published",
        )

    def test_published_run_can_be_locked_or_superseded(self):
        self.assertEqual(
            next_auto_assignment_run_statuses("published"),
            ("superseded", "locked"),
        )
        self.assertEqual(
            transition_auto_assignment_run_status("published", "locked"),
            "locked",
        )
        self.assertEqual(
            transition_auto_assignment_run_status("published", "superseded"),
            "superseded",
        )

    def test_superseded_run_can_be_republished(self):
        self.assertEqual(next_auto_assignment_run_statuses("superseded"), ("published",))
        self.assertEqual(
            transition_auto_assignment_run_status("superseded", "published"),
            "published",
        )

    def test_locked_run_rejects_further_transitions(self):
        self.assertEqual(next_auto_assignment_run_statuses("locked"), ())
        for status in ("generated", "published", "superseded", "locked"):
            with self.subTest(reapplying=status):
                self.assertEqual(transition_auto_assignment_run_status(status, status), status)
        for current, forbidden in (
            ("generated", ("superseded", "locked", "unknown")),
            ("published", ("generated", "unknown")),
            ("superseded", ("generated", "locked", "unknown")),
            ("locked", ("generated", "published", "superseded", "unknown")),
        ):
            for requested in forbidden:
                with self.subTest(current=current, requested=requested), self.assertRaisesRegex(
                    AutoAssignmentRunWorkflowError, r"^Invalid auto-assignment run status transition\.$"
                ):
                    transition_auto_assignment_run_status(current, requested)

    def test_unknown_status_is_rejected(self):
        with self.assertRaisesRegex(AutoAssignmentRunWorkflowError, r"^Unknown auto-assignment run status\.$"):
            next_auto_assignment_run_statuses("broken")
        with self.assertRaisesRegex(AutoAssignmentRunWorkflowError, r"^Unknown auto-assignment run status\.$"):
            transition_auto_assignment_run_status("broken", "broken")
