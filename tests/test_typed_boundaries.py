import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core.types import (
    BoundaryError,
    optional_object,
    require_bool,
    require_int,
    require_number,
    require_object,
    require_string,
    require_string_list,
)


class BoundaryHelpersTest(unittest.TestCase):
    def test_require_object_accepts_mapping(self) -> None:
        self.assertEqual(require_object({"a": 1}, "cfg"), {"a": 1})

    def test_require_object_rejects_non_object(self) -> None:
        values: list[object] = [[], "x", 1, None]
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(BoundaryError) as ctx:
                    require_object(value, "cfg")
                self.assertIn("cfg", str(ctx.exception))
                self.assertIn("expected object", str(ctx.exception))

    def test_require_object_rejects_non_string_keys(self) -> None:
        with self.assertRaises(BoundaryError) as ctx:
            require_object({1: "x"}, "cfg")
        self.assertIn("keys must be strings", str(ctx.exception))

    def test_require_object_rejects_invalid_nested_values(self) -> None:
        cases: list[tuple[object, str]] = [
            ({"a": {1: "x"}}, "cfg.a"),
            ({"a": [1, b"x"]}, "cfg.a[1]"),
            ({"a": float("nan")}, "cfg.a"),
            ({"a": object()}, "cfg.a"),
        ]
        for value, where in cases:
            with self.subTest(where=where):
                with self.assertRaises(BoundaryError) as ctx:
                    require_object(value, "cfg")
                self.assertIn(where, str(ctx.exception))

    def test_require_object_rejects_cycles(self) -> None:
        cyclic: list[object] = []
        cyclic.append(cyclic)
        with self.assertRaises(BoundaryError) as ctx:
            require_object({"a": cyclic}, "cfg")
        self.assertIn("cyclic value", str(ctx.exception))

    def test_optional_object_accepts_null(self) -> None:
        self.assertIsNone(optional_object(None, "cfg"))

    def test_scalar_helpers_accept_expected_types(self) -> None:
        self.assertEqual(require_string("s", "f"), "s")
        self.assertTrue(require_bool(True, "f"))
        self.assertEqual(require_int(3, "f"), 3)
        self.assertEqual(require_number(2, "f"), 2.0)

    def test_scalar_helpers_reject_wrong_types(self) -> None:
        cases = [
            (require_string, 3),
            (require_bool, 1),
            (require_int, True),
            (require_number, True),
        ]
        for helper, value in cases:
            with self.subTest(helper=helper, value=value):
                with self.assertRaises(BoundaryError) as ctx:
                    helper(value, "field")
                self.assertIn("field", str(ctx.exception))

    def test_require_number_rejects_non_finite(self) -> None:
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(BoundaryError) as ctx:
                    require_number(value, "limit")
                self.assertIn("limit", str(ctx.exception))

    def test_require_string_list_validates_each_item(self) -> None:
        self.assertEqual(require_string_list(["a", "b"], "f"), ["a", "b"])
        with self.assertRaises(BoundaryError) as ctx:
            require_string_list(["a", 1], "f")
        self.assertIn("f[1]", str(ctx.exception))

    def test_require_string_list_rejects_non_list(self) -> None:
        with self.assertRaises(BoundaryError):
            require_string_list("a,b", "f")


if __name__ == "__main__":
    unittest.main()
