"""Topic refill: generate new topics once when the active queue is empty."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.knowledge import knowledge_engine as engine
from agent_gateway.services.knowledge import knowledge_pool as pool
from agent_gateway.services.knowledge import knowledge_refill as refill


class TopicGenerationTest(unittest.TestCase):
    def _topic(self) -> dict:
        return {
            "id": 1,
            "name": "Existing",
            "kind": "principle",
            "scope": "",
            "exclude": "",
        }

    def _ok(self) -> dict:
        return {
            "code": engine.OK,
            "concept": "Concept",
            "why_now": "",
            "body": "Body",
            "evidence": "Evidence",
            "urls": [],
            "calls": 2,
        }

    def test_generation_inserts_topics_and_continues(self):
        with (
            patch.object(refill, "config") as cfg,
            patch.object(engine, "CARDS_PER_TOPIC_PER_RUN", 1),
            patch.object(pool, "unseen_count", return_value=0),
            patch.object(pool, "next_topic", side_effect=[None, self._topic()]),
            patch.object(pool, "topic_names", return_value=["Existing"]),
            patch.object(
                engine, "propose_topics", return_value=([{"name": "New"}], 1)
            ) as propose,
            patch.object(pool, "insert_topics", return_value=1) as insert,
            patch.object(pool, "concepts_of", return_value=[]),
            patch.object(pool, "disliked_titles", return_value=[]),
            patch.object(engine, "advance", return_value=self._ok()),
            patch.object(pool, "commit_card"),
            patch.object(pool, "reset_topic_fail"),
        ):
            cfg.knowledge_max_fail_streak.return_value = 3
            cfg.knowledge_topic_target.return_value = 5
            budget, added, results = refill._refill_topics(10)
        self.assertEqual((budget, added), (7, 1))
        self.assertEqual(len(results), 1)
        propose.assert_called_once_with("Existing")
        insert.assert_called_once_with([{"name": "New"}])

    def test_generation_charges_retry_against_budget(self):
        with (
            patch.object(refill, "config") as cfg,
            patch.object(engine, "CARDS_PER_TOPIC_PER_RUN", 1),
            patch.object(pool, "unseen_count", return_value=0),
            patch.object(pool, "next_topic", side_effect=[None, self._topic()]),
            patch.object(pool, "topic_names", return_value=["Existing"]),
            patch.object(engine, "propose_topics", return_value=([{"name": "New"}], 2)),
            patch.object(pool, "insert_topics", return_value=1),
            patch.object(pool, "concepts_of", return_value=[]),
            patch.object(pool, "disliked_titles", return_value=[]),
            patch.object(engine, "advance", return_value=self._ok()),
            patch.object(pool, "commit_card"),
            patch.object(pool, "reset_topic_fail"),
        ):
            cfg.knowledge_max_fail_streak.return_value = 3
            cfg.knowledge_topic_target.return_value = 5
            budget, added, _ = refill._refill_topics(10)
        self.assertEqual((budget, added), (6, 1))

    def test_generation_empty_logs_error_and_stops(self):
        with (
            patch.object(refill, "config") as cfg,
            patch.object(pool, "unseen_count", return_value=0),
            patch.object(pool, "next_topic", return_value=None),
            patch.object(pool, "topic_names", return_value=["Existing"]),
            patch.object(engine, "propose_topics", return_value=([], 1)) as propose,
            patch.object(pool, "insert_topics", return_value=0),
        ):
            cfg.knowledge_max_fail_streak.return_value = 3
            cfg.knowledge_topic_target.return_value = 5
            with self.assertLogs(refill.logger, level="ERROR") as logs:
                budget, added, results = refill._refill_topics(10)
        self.assertEqual((budget, added, results), (9, 0, []))
        self.assertIn(
            "topic pool exhausted and generation produced none", "\n".join(logs.output)
        )
        propose.assert_called_once_with("Existing")

    def test_generation_runs_at_most_once_per_round(self):
        with (
            patch.object(refill, "config") as cfg,
            patch.object(pool, "unseen_count", return_value=0),
            patch.object(pool, "next_topic", return_value=None),
            patch.object(pool, "topic_names", return_value=["Existing"]),
            patch.object(
                engine,
                "propose_topics",
                side_effect=[([{"name": "First"}], 1), ([{"name": "Second"}], 1)],
            ) as propose,
            patch.object(pool, "insert_topics", return_value=1),
        ):
            cfg.knowledge_max_fail_streak.return_value = 3
            cfg.knowledge_topic_target.return_value = 5
            budget, added, results = refill._refill_topics(10)
        self.assertEqual((budget, added, results), (9, 0, []))
        propose.assert_called_once()


if __name__ == "__main__":
    unittest.main()
