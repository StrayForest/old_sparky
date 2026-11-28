from __future__ import annotations

import unittest

from apps.platform_api.app.services import patch_translation as translation
from apps.platform_api.app.services.patch_translation_terms import (
    preserves_spirit_scaling_terminology,
)


class PatchTranslationNumericFactPolicyTests(unittest.TestCase):
    def test_operators_are_not_protected_facts(self) -> None:
        source = "Mystic VI ->Ritualist I requires 2000 points."
        protected, replacements = translation.protect_facts(source)
        self.assertNotIn("->", replacements.values())
        self.assertIn("->", protected)
        self.assertEqual(list(replacements.values()), ["2000"])

    def test_units_remain_visible_for_russian_localization(self) -> None:
        source = "Falloff reduced from 20m->58m to 18m→54m; cooldown 8s."
        protected, replacements = translation.protect_facts(source)
        self.assertEqual(list(replacements.values()), ["20", "58", "18", "54", "8"])
        self.assertIn("m->", protected)
        self.assertIn("m→", protected)
        self.assertIn("s.", protected)

    def test_numeric_values_survive_russian_notation(self) -> None:
        source = "Cooldown reduced from 9.5s to 8s; range 20m."
        localized = translation.localize_russian_notation(source)
        self.assertEqual(
            translation._fact_fingerprint(source),
            translation._fact_fingerprint(localized),
        )
        self.assertIn("9,5 с", localized)
        self.assertIn("20 м", localized)


class PatchTranslationSpiritScalingTerminologyTests(unittest.TestCase):
    SOURCE = "Spirit scaling increased by 6% (base and T3)"
    CANONICAL = translation.CANONICAL_GLOSSARY["Spirit Scaling"][0]

    def test_preferred_and_reviewed_full_russian_forms_pass(self) -> None:
        for localized in (
            "Коэффициент масштабирования от спиритической мощи увеличен на 6% (базовое и T3)",
            "Масштабирование от спиритической мощи увеличено на 6% (базовое и T3)",
        ):
            with self.subTest(localized=localized):
                self.assertTrue(
                    preserves_spirit_scaling_terminology(
                        self.SOURCE, localized, self.CANONICAL
                    )
                )

    def test_incomplete_or_untranslated_wording_fails(self) -> None:
        for localized in (
            "Урон увеличен на 6% (базовое и T3)",
            "Спиритическая мощь увеличена на 6% (базовое и T3)",
            "Масштабирование увеличено на 6% (базовое и T3)",
            "Spirit Scaling increased by 6% (base and T3)",
        ):
            with self.subTest(localized=localized):
                self.assertFalse(
                    preserves_spirit_scaling_terminology(
                        self.SOURCE, localized, self.CANONICAL
                    )
                )

    def test_other_source_mechanics_are_outside_this_contract(self) -> None:
        self.assertTrue(
            preserves_spirit_scaling_terminology(
                "Spirit Power increased by 6%",
                "Спиритическая мощь увеличена на 6%",
                self.CANONICAL,
            )
        )


if __name__ == "__main__":
    unittest.main()
