"""Unit tests for configurable per-model pricing formulas."""

from __future__ import annotations

import unittest
from decimal import Decimal

from agent_gateway.services.usage.pricing import (
    FormulaError,
    compile_formula,
    evaluate_formula,
    format_amount,
    pricing_from_payload,
)


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "timestamp": "2026-12-27T04:00:00+00:00",
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_read_tokens": 200,
        "cache_write_tokens": 50,
    }
    row.update(overrides)
    return row


class FormulaTests(unittest.TestCase):
    def test_arithmetic_and_variables(self) -> None:
        formula = compile_formula(
            "(input_tokens - cache_read_tokens) * 0.3 / 1000000"
            " + cache_read_tokens * 0.006 / 1000000"
            " + output_tokens * 1.2 / 1000000"
            " + cache_write_tokens * 0.5 / 1000000"
        )
        result = evaluate_formula(formula, _row())
        expected = (
            Decimal("800") * Decimal("0.3")
            + Decimal("200") * Decimal("0.006")
            + Decimal("500") * Decimal("1.2")
            + Decimal("50") * Decimal("0.5")
        ) / Decimal("1000000")
        self.assertEqual(result, expected)

    def test_conditional_tiers_and_functions(self) -> None:
        formula = compile_formula(
            "(input_tokens * 2 if input_tokens > 128000 else input_tokens * 1)"
            " + max(output_tokens, 100) + abs(-5)"
        )
        self.assertEqual(
            evaluate_formula(formula, _row(input_tokens=200, output_tokens=10)),
            Decimal("200") + Decimal("100") + Decimal("5"),
        )
        self.assertEqual(
            evaluate_formula(formula, _row(input_tokens=200000, output_tokens=10)),
            Decimal("400000") + Decimal("100") + Decimal("5"),
        )

    def test_time_helpers_use_row_timezone(self) -> None:
        formula = compile_formula(
            "hour_in('Asia/Shanghai') * 100 + weekday_in('Asia/Shanghai')"
        )
        row = _row(timestamp="2026-12-27T01:30:00+00:00")  # Sunday 09:30 +08
        self.assertEqual(evaluate_formula(formula, row), Decimal("906"))

    def test_rounding_is_half_up_two_places(self) -> None:
        self.assertEqual(format_amount(Decimal("0.005")), "0.01")
        self.assertEqual(format_amount(Decimal("33.505")), "33.51")
        self.assertEqual(format_amount(Decimal("33.504")), "33.50")
        self.assertEqual(format_amount(Decimal("0")), "0.00")

    def test_failed_formulas_raise(self) -> None:
        with self.assertRaises(FormulaError):
            compile_formula("")
        with self.assertRaises(FormulaError):
            compile_formula("unknown_variable * 2")
        with self.assertRaises(FormulaError):
            compile_formula("__import__('os').getcwd()")
        with self.assertRaises(FormulaError):
            compile_formula("input_tokens.real")
        with self.assertRaises(FormulaError):
            compile_formula("input_tokens[0]")
        with self.assertRaises(FormulaError):
            compile_formula("lambda x: x")
        with self.assertRaises(FormulaError):
            compile_formula("input_tokens.__class__")
        with self.assertRaises(FormulaError):
            evaluate_formula(
                compile_formula("input_tokens / (output_tokens - 500)"), _row()
            )
        with self.assertRaises(FormulaError):
            evaluate_formula(
                compile_formula("input_tokens - output_tokens * 100"), _row()
            )
        with self.assertRaises(FormulaError):
            evaluate_formula(compile_formula("hour_in('Not/AZone')"), _row())

    def test_boolean_operators_short_circuit(self) -> None:
        guarded_and = compile_formula(
            "1 if output_tokens != 0 and input_tokens / output_tokens > 0 else 0"
        )
        self.assertEqual(
            evaluate_formula(guarded_and, _row(output_tokens=0)),
            Decimal("0"),
        )
        guarded_or = compile_formula(
            "1 if output_tokens == 0 or input_tokens / output_tokens > 0 else 0"
        )
        self.assertEqual(
            evaluate_formula(guarded_or, _row(output_tokens=0)),
            Decimal("1"),
        )


class PricingConfigTests(unittest.TestCase):
    def test_rules_are_keyed_by_provider_and_model_and_duplicates_keep_first(
        self,
    ) -> None:
        config = pricing_from_payload(
            {
                "currency_symbol": "¥",
                "models": [
                    {
                        "provider": "p1",
                        "model": "model-a",
                        "formula": "input_tokens * 1 / 1000000",
                    },
                    {
                        "provider": "p1",
                        "model": "model-a",
                        "formula": "input_tokens * 9 / 1000000",
                    },
                    {
                        "provider": "p2",
                        "model": "model-a",
                        "formula": "input_tokens * 2 / 1000000",
                    },
                    {"provider": "p1", "model": "model-b", "formula": ""},
                    {"provider": "p1", "model": "model-c", "formula": "bad("},
                    {"model": "no-provider", "formula": "input_tokens"},
                ],
            }
        )
        self.assertTrue(config.valid)
        self.assertEqual(config.currency_symbol, "¥")
        self.assertEqual(set(config.rules), {("p1", "model-a"), ("p2", "model-a")})
        self.assertTrue(any("duplicate" in w for w in config.warnings))
        self.assertTrue(any("missing provider" in w for w in config.warnings))
        self.assertTrue(any("empty formula" in w for w in config.warnings))
        self.assertTrue(any("invalid" in w for w in config.warnings))

    def test_currency_symbol_must_be_one_character(self) -> None:
        for bad in ("", "US$", 123, " "):
            with self.subTest(symbol=bad):
                config = pricing_from_payload(
                    {
                        "currency_symbol": bad,
                        "models": [
                            {
                                "provider": "p",
                                "model": "m",
                                "formula": "input_tokens",
                            }
                        ],
                    }
                )
                self.assertFalse(config.valid)
                self.assertEqual(dict(config.rules), {})


if __name__ == "__main__":
    unittest.main()
