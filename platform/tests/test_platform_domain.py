from __future__ import annotations

from dataclasses import replace
import unittest

from python_packages.platform_domain.deadlock import (
    RegistrationPayload,
    RegistrationValidationError,
    prepare_ready_check_start,
    calculate_player_strength,
    validate_registration_payload,
)
from python_packages.platform_domain.deadlock.registration import normalize_roles


class PlatformDomainTests(unittest.TestCase):
    def test_strength_bonus_is_smaller_than_subrank_step(self):
        low_hours = calculate_player_strength("Phantom", 2, "0-500")
        high_hours = calculate_player_strength("Phantom", 2, "3000+")
        next_subrank = calculate_player_strength("Phantom", 3, "0-500")

        self.assertGreater(high_hours, low_hours)
        self.assertLess(high_hours - low_hours, next_subrank - low_hours)

    def test_registration_payload_requires_valid_rank(self):
        payload = RegistrationPayload(
            rank="Eternus",
            subrank=2,
            playtime="1001-1500",
            roles=["Carry"],
        )

        for rank in ("", "Bad Rank"):
            with self.subTest(rank=rank), self.assertRaisesRegex(
                RegistrationValidationError, r"^Rank is missing or invalid\.$"
            ):
                validate_registration_payload(replace(payload, rank=rank))

        for subrank in (0, 7):
            with self.subTest(subrank=subrank), self.assertRaisesRegex(
                RegistrationValidationError, r"^Subrank is missing or invalid\.$"
            ):
                validate_registration_payload(replace(payload, subrank=subrank))

        for roles in ([], ["Unknown"], ["Carry", "Unknown"], normalize_roles(["Unknown"])):
            with self.subTest(roles=roles), self.assertRaisesRegex(
                RegistrationValidationError, r"^Roles are missing or invalid\.$"
            ):
                validate_registration_payload(replace(payload, roles=roles))

        with self.assertRaisesRegex(RegistrationValidationError, r"^Playtime is missing or invalid\.$"):
            validate_registration_payload(replace(payload, playtime="1000"))
        with self.assertRaisesRegex(RegistrationValidationError, r"^Captain priority is missing or invalid\.$"):
            validate_registration_payload(replace(payload, captain_priority="maybe"))

    def test_registration_payload_accepts_high_rank_captain_priority(self):
        payload = RegistrationPayload(
            rank="Eternus",
            subrank=2,
            playtime="1001-1500",
            roles=["Carry"],
            captain_priority="yes",
        )

        for subrank in (1, 2, 6):
            with self.subTest(subrank=subrank):
                validate_registration_payload(replace(payload, subrank=subrank))

        raw_roles = ["Support", "Carry", "Unknown", "Support"]
        normalized_roles = normalize_roles(raw_roles)
        self.assertEqual(normalized_roles, ["Carry", "Support"])
        validate_registration_payload(replace(payload, roles=normalized_roles))
        validate_registration_payload(replace(payload, roles=["Carry", "Carry"]))

    def test_ready_check_start_builder_rejects_empty_user_pool(self):
        decision = prepare_ready_check_start([], has_active_round=False)

        self.assertEqual(decision.status, "empty")
        self.assertFalse(decision.should_create_round)
