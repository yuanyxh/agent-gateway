"""Open fact classification, flag normalization and profile ordering."""

import unittest
from typing import Any

from agent_gateway.services.memory import facts


class FactRulesTest(unittest.TestCase):
    def test_open_category_and_slot_values_are_trimmed_not_wrapped(self) -> None:
        self.assertEqual(facts.normalize_category(" Profile "), "profile")
        self.assertEqual(facts.normalize_category("invented"), "invented")
        self.assertEqual(facts.normalize_slot(" OCCUPATION "), "occupation")
        self.assertEqual(facts.normalize_slot("camera"), "camera")
        self.assertEqual(facts.normalize_slot("invented"), "invented")
        self.assertEqual(facts.normalize_category(None), "")

    def test_fact_columns_normalize_all_fields(self) -> None:
        columns = facts.fact_columns(
            {
                "category": "device",
                "slot": "preference",
                "polarity": "NEGATIVE",
                "confidence": 1.7,
                "anchor_worthy": "true",
                "anchor_reason": " 稳定偏好 ",
                "functional": False,
            }
        )
        self.assertEqual(
            columns,
            {
                "category": "device",
                "slot": "preference",
                "polarity": "negative",
                "confidence": 1.0,
                "anchor_worthy": 1,
                "anchor_reason": "稳定偏好",
                "functional": 0,
            },
        )
        self.assertIsNone(facts.fact_columns({"confidence": "high"})["confidence"])
        self.assertIsNone(facts.fact_columns({})["anchor_worthy"])
        self.assertIsNone(facts.fact_columns({"functional": "maybe"})["functional"])

    def test_functional_comes_from_model_flag_or_slot(self) -> None:
        self.assertTrue(facts.is_functional("residence", None))
        self.assertTrue(facts.is_functional("camera", True))
        self.assertFalse(facts.is_functional("", None))
        self.assertFalse(facts.is_functional("preference", False))
        self.assertTrue(facts.is_functional("invented", None))

    def test_profile_sort_key_orders_structural_fields(self) -> None:
        base: dict[str, Any] = {
            "confidence": 0.9,
            "valid_from": "2026-12-17T10:00:00",
            "supports": 1,
            "evidence_count": 1,
            "edge_id": 1,
        }
        cases: list[dict[str, Any]] = [
            base,
            {**base, "confidence": 0.5},
            {**base, "supports": 3},
            {**base, "valid_from": "2026-12-18T10:00:00"},
            {**base, "evidence_count": 0},
        ]
        ordered = sorted(cases, key=lambda item: facts.profile_sort_key(**item))
        self.assertEqual(ordered[0]["supports"], 3)
        self.assertIs(ordered[1], cases[3])
        self.assertEqual(ordered[-1]["evidence_count"], 0)


if __name__ == "__main__":
    unittest.main()
