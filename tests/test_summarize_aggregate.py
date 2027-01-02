"""Regression tests for bounded aggregate batch degradation on first-round failure."""

from __future__ import annotations

import unittest
from unittest import mock

from agent_gateway.core.llm_contract import FailureKind
from agent_gateway.llm import client as llm_client
from agent_gateway.services.summarize import aggregate


def _memories(count: int) -> list[dict[str, object]]:
    return [
        {"id": f"m{i}", "memory": f"FACT{i:03d}", "metadata": {"tags": []}}
        for i in range(count)
    ]


def _ok_group(count: int) -> list[dict[str, object]]:
    return [{"topic": f"topic-{count}", "facts": f"FACT x{count}", "retain": True}]


class AggregateBatchSplitTests(unittest.TestCase):
    def test_root_failure_splits_once_and_recovers(self) -> None:
        sizes: list[int] = []

        def fake_round(
            facts_text: str, label: str
        ) -> tuple[list[dict[str, object]] | None, str]:
            count = facts_text.count("FACT")
            sizes.append(count)
            return (None, "invalid json") if count == 60 else (_ok_group(count), "{}")

        with mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round):
            groups, raw = aggregate._aggregate_batch(_memories(60), "")

        self.assertEqual(sizes, [60, 30, 30])
        self.assertIsNotNone(groups)
        assert groups is not None
        self.assertEqual(len(groups), 2)
        self.assertIsNone(raw)

    def test_successful_half_kept_and_only_failing_half_degrades(self) -> None:
        sizes: list[int] = []

        def fake_round(
            facts_text: str, label: str
        ) -> tuple[list[dict[str, object]] | None, str]:
            count = facts_text.count("FACT")
            sizes.append(count)
            if count == 60 or (count == 30 and "FACT030" in facts_text):
                return None, "invalid json"
            return _ok_group(count), "{}"

        with mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round):
            groups, _raw = aggregate._aggregate_batch(_memories(60), "")

        self.assertEqual(sizes, [60, 30, 30, 15, 15])
        self.assertLessEqual(len(sizes), aggregate._MAX_BATCH_ROUNDS)
        self.assertIsNotNone(groups)
        assert groups is not None
        self.assertEqual(len(groups), 3)

    def test_total_rounds_bounded_and_aggregate_json_written_when_unrecoverable(
        self,
    ) -> None:
        sizes: list[int] = []

        def fake_round(facts_text: str, label: str) -> tuple[None, str]:
            sizes.append(facts_text.count("FACT"))
            return None, "invalid json"

        with (
            mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round),
            mock.patch.object(aggregate, "write_error_log") as error_log,
        ):
            groups, rounds = aggregate._run_aggregate_v2(_memories(60))

        self.assertIsNone(groups)
        self.assertEqual(rounds, 0)
        self.assertEqual(sizes, [60, 30, 15, 7, 3])
        self.assertLessEqual(len(sizes), aggregate._MAX_BATCH_ROUNDS)
        error_log.assert_called_once()
        self.assertEqual(error_log.call_args.kwargs["code"], "AGGREGATE_JSON")

    def test_single_item_failure_stops_degradation(self) -> None:
        sizes: list[int] = []

        def fake_round(facts_text: str, label: str) -> tuple[None, str]:
            sizes.append(facts_text.count("FACT"))
            return None, "invalid json"

        with mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round):
            groups, _raw = aggregate._aggregate_batch(_memories(2), "")

        self.assertIsNone(groups)
        self.assertEqual(sizes, [2, 1])

    def test_round_budget_exhausted_keeps_successful_groups(self) -> None:
        sizes: list[int] = []

        def fake_round(
            facts_text: str, label: str
        ) -> tuple[list[dict[str, object]] | None, str]:
            count = facts_text.count("FACT")
            sizes.append(count)
            if count == 60 or (count > 0 and "FACT030" in facts_text):
                return None, "invalid json"
            return _ok_group(count), "{}"

        with (
            mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round),
            mock.patch.object(aggregate.logger, "warning") as warning,
        ):
            groups, raw = aggregate._aggregate_batch(_memories(60), "")

        self.assertEqual(sizes[0], 60)
        self.assertLessEqual(len(sizes), aggregate._MAX_BATCH_ROUNDS)
        self.assertIsNotNone(groups)
        assert groups is not None
        self.assertEqual(len(groups), 1)
        self.assertEqual(raw, "invalid json")
        warning.assert_called()
        self.assertIn("round budget exhausted", warning.call_args.args[0])

    def test_single_item_failure_keeps_successful_groups(self) -> None:
        sizes: list[int] = []

        def fake_round(
            facts_text: str, label: str
        ) -> tuple[list[dict[str, object]] | None, str]:
            count = facts_text.count("FACT")
            sizes.append(count)
            if count == 4 or "FACT003" in facts_text:
                return None, "invalid json"
            return _ok_group(count), "{}"

        with (
            mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round),
            mock.patch.object(aggregate.logger, "warning") as warning,
        ):
            groups, raw = aggregate._aggregate_batch(_memories(4), "")

        self.assertEqual(sizes, [4, 2, 2, 1, 1])
        self.assertIsNotNone(groups)
        assert groups is not None
        self.assertEqual(len(groups), 2)
        self.assertEqual(raw, "invalid json")
        warning.assert_called()
        self.assertIn("single-item segment failed", warning.call_args.args[0])

    def test_partial_degradation_does_not_write_aggregate_json(self) -> None:
        def fake_round(
            facts_text: str, label: str
        ) -> tuple[list[dict[str, object]] | None, str]:
            count = facts_text.count("FACT")
            if count == 60 or (count > 0 and "FACT030" in facts_text):
                return None, "invalid json"
            return _ok_group(count), "{}"

        with (
            mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round),
            mock.patch.object(aggregate, "write_error_log") as error_log,
        ):
            groups, _rounds = aggregate._run_aggregate_v2(_memories(60))

        error_log.assert_not_called()
        self.assertTrue(groups)

    def test_timeout_and_invalid_json_logged_with_distinct_codes(self) -> None:
        with (
            mock.patch.object(
                llm_client,
                "chat_result",
                return_value=llm_client.LLMCallResult(
                    text=None, kind=FailureKind.TIMEOUT_READ
                ),
            ),
            mock.patch.object(aggregate, "write_error_log") as error_log,
        ):
            groups, rounds = aggregate._run_aggregate_v2(_memories(60))

        self.assertIsNone(groups)
        self.assertEqual(rounds, 0)
        error_log.assert_called_once()
        self.assertEqual(error_log.call_args.kwargs["code"], "UNKNOWN")
        self.assertIn("timeout", error_log.call_args.args[0])

        with (
            mock.patch.object(
                llm_client,
                "chat_result",
                return_value=llm_client.LLMCallResult(text="not json", kind=None),
            ),
            mock.patch.object(aggregate, "_parse_json_any", return_value=None),
            mock.patch.object(aggregate, "write_error_log") as error_log,
        ):
            groups, rounds = aggregate._run_aggregate_v2(_memories(60))

        self.assertIsNone(groups)
        self.assertEqual(rounds, 0)
        error_log.assert_called_once()
        self.assertEqual(error_log.call_args.kwargs["code"], "AGGREGATE_JSON")
        self.assertIn("invalid", error_log.call_args.args[0])

    def test_pending_prioritizes_smallest_deepest_failure(self) -> None:
        sizes: list[int] = []

        def fake_round(
            facts_text: str, label: str
        ) -> tuple[list[dict[str, object]] | None, str]:
            count = facts_text.count("FACT")
            sizes.append(count)
            if count == 60 or "FACT045" in facts_text:
                return None, "invalid json"
            return _ok_group(count), "{}"

        with mock.patch.object(aggregate, "_aggregate_round", side_effect=fake_round):
            groups, _raw = aggregate._aggregate_batch(_memories(60), "")

        # After the right half fails, its smaller/deeper fragments are drained
        # before revisiting larger pending segments.
        self.assertEqual(sizes[:4], [60, 30, 30, 15])
        self.assertIsNotNone(groups)
        assert groups is not None
        self.assertGreaterEqual(len(groups), 2)


if __name__ == "__main__":
    unittest.main()
