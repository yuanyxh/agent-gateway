"""Controlled fact classification, slot validation and profile ordering."""

import unittest

from agent_gateway.services.memory import facts


class FactRulesTest(unittest.TestCase):
    def test_unknown_category_and_slot_normalize_to_defaults(self):
        self.assertEqual(facts.normalize_category(" Profile "), "profile")
        self.assertEqual(facts.normalize_category("invented"), "other")
        self.assertEqual(facts.normalize_slot(" OCCUPATION "), "occupation")
        self.assertEqual(facts.normalize_slot("camera"), "")
        self.assertEqual(facts.normalize_slot("lens"), "")
        self.assertEqual(facts.normalize_slot("invented"), "")
        self.assertEqual(facts.normalize_category(None), "other")

    def test_fact_columns_normalize_all_fields(self):
        columns = facts.fact_columns(
            {
                "category": "device",
                "slot": "preference",
                "polarity": "NEGATIVE",
                "confidence": 1.7,
            }
        )
        self.assertEqual(
            columns,
            {
                "category": "device",
                "slot": "preference",
                "polarity": "negative",
                "confidence": 1.0,
            },
        )
        self.assertIsNone(facts.fact_columns({"confidence": "high"})["confidence"])

    def test_single_value_comes_from_controlled_slots_only(self):
        self.assertTrue(facts.is_single_value("residence"))
        self.assertTrue(facts.is_single_value("occupation"))
        self.assertFalse(facts.is_single_value("preference"))
        self.assertFalse(facts.is_single_value(""))
        self.assertFalse(facts.is_single_value("purchased"))

    def test_profile_sort_key_orders_structural_fields(self):
        base = {
            "category": "profile",
            "confidence": 0.9,
            "valid_from": "2026-12-17T10:00:00",
            "supports": 1,
            "evidence_count": 1,
            "edge_id": 1,
        }
        cases = [
            base,
            {**base, "category": "task_meta"},
            {**base, "confidence": 0.5},
            {**base, "supports": 3},
            {**base, "valid_from": "2026-12-18T10:00:00"},
            {**base, "evidence_count": 0},
        ]
        ordered = sorted(cases, key=lambda item: facts.profile_sort_key(**item))
        self.assertEqual(ordered[0]["supports"], 3)
        self.assertIs(ordered[1], cases[4])
        self.assertEqual(ordered[-1]["category"], "task_meta")
        self.assertEqual(ordered[-2]["evidence_count"], 0)


if __name__ == "__main__":
    unittest.main()
