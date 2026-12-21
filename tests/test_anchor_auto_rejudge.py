"""Tests for automatic anchor-worthy rejudge and write-side NULL closure."""

import asyncio
import importlib.util
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.services.memory import (
    anchor_rejudge,
    anchor_validation,
    anchors,
    consolidate,
    entities,
    store,
)

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "backfill_memory_facts",
    ROOT / "scripts" / "backfill_memory_facts.py",
)
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)


def _prompt_rows(prompt: str) -> list[tuple[str, str]]:
    rows = []
    for line in prompt.splitlines():
        parts = [part.strip() for part in line.split(" | ")]
        if len(parts) >= 4 and parts[0].isdigit():
            rows.append((parts[0], parts[2]))
    return rows


def _classify_reply(prompt: str, *, worthy_predicates=()) -> str:
    facts = []
    for edge_id, predicate in _prompt_rows(prompt):
        worthy = predicate in worthy_predicates
        facts.append(
            {
                "id": edge_id,
                "anchor_worthy": worthy,
                "anchor_reason": "长期画像" if worthy else "情境记录",
            }
        )
    return json.dumps({"facts": facts}, ensure_ascii=False)


def _validation_reply(prompt: str) -> str:
    facts = []
    for edge_id, _predicate in _prompt_rows(prompt):
        facts.append(
            {
                "id": edge_id,
                "anchor_worthy": True,
                "subject_bound": True,
                "session_independent": True,
                "source_direct": True,
                "source_about_subject": True,
                "personal_attribute": True,
                "stable_general": True,
                "profile_value": True,
                "anchor_reason": "独立复核通过",
            }
        )
    return json.dumps({"facts": facts}, ensure_ascii=False)


def _seed_edge(
    db_path: str,
    predicate: str,
    obj: str,
    *,
    anchor_worthy=None,
    metadata: dict | None = None,
    valid_to: str | None = None,
    evidence: tuple[str, ...] = ("src",),
) -> int:
    now = "2026-12-21T10:00:00"
    source_id = f"src-{predicate}"
    with store.connect(db_path) as connection:
        if evidence:
            connection.execute(
                "INSERT OR REPLACE INTO memory_nodes "
                "(node_id, layer, type, status, content_hash, title, source_file, "
                "created_at, updated_at, metadata) VALUES "
                "(?, 'hot', '', 'active', ?, ?, '', ?, ?, ?)",
                (
                    source_id,
                    f"hash-{predicate}",
                    f"来源{predicate}",
                    now,
                    now,
                    json.dumps(
                        {
                            "context": "个人长期档案",
                            "fact": f"主体自身长期属性：{obj}",
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
        meta = {"evidence": [source_id]} if evidence else {}
        if metadata:
            meta.update(metadata)
        cursor = connection.execute(
            "INSERT INTO memory_edges "
            "(from_id, to_id, type, predicate, weight, created_at, metadata, "
            "valid_from, valid_to, supports, contradicts, category, slot, polarity, "
            "confidence, anchor_worthy, anchor_reason, functional) "
            "VALUES (?, ?, 'fact', ?, 1.0, ?, ?, ?, ?, 1, 0, 'other', '', '', 0.9, "
            "?, ?, 0)",
            (
                "self",
                obj,
                predicate,
                now,
                json.dumps(meta, ensure_ascii=False),
                now,
                valid_to,
                anchor_worthy,
                "" if anchor_worthy is None else "旧判定",
            ),
        )
        connection.commit()
        return int(cursor.lastrowid)


def _edge_state(db_path: str, edge_id: int) -> tuple:
    with store.connect(db_path) as connection:
        row = connection.execute(
            "SELECT anchor_worthy, anchor_reason, metadata FROM memory_edges "
            "WHERE edge_id=?",
            (edge_id,),
        ).fetchone()
    meta = json.loads(row[2]) if row[2] else {}
    return row[0], row[1], meta


class AutoAnchorRejudgeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()

    def test_skips_llm_when_no_pending_or_unconfigured(self):
        _seed_edge(self.db, "已判定", "甲", anchor_worthy=0)
        _seed_edge(
            self.db, "历史", "乙", anchor_worthy=None, valid_to="2026-12-20T10:00:00"
        )
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client, "achat", new=mock.AsyncMock()
            ) as chat,
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=1000)
            )
        self.assertEqual(result["examined"], 0)
        self.assertEqual(chat.await_count, 0)
        pending = _seed_edge(
            self.db, "未判", "丙", anchor_worthy=None, metadata={"custom": "keep"}
        )
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=False
            ),
            mock.patch.object(
                anchor_rejudge.llm_client, "achat", new=mock.AsyncMock()
            ) as chat,
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=1000)
            )
        self.assertEqual(result["skipped"], "llm_unavailable")
        self.assertEqual(chat.await_count, 0)
        worthy, _reason, meta = _edge_state(self.db, pending)
        self.assertIsNone(worthy)
        self.assertEqual(meta.get("custom"), "keep")
        self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, meta)
        self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)

    def test_null_to_zero_and_one_clears_retry_keys_and_keeps_metadata(self):
        like = _seed_edge(
            self.db, "喜欢", "苦瓜", anchor_worthy=None, metadata={"custom": "like"}
        )
        level = _seed_edge(
            self.db, "等级", "甲等", anchor_worthy=None, metadata={"custom": "level"}
        )

        async def fake_achat(prompt, **kwargs):
            if "validation" in str(kwargs.get("label", "")).lower():
                return _validation_reply(prompt)
            return _classify_reply(prompt, worthy_predicates={"等级"})

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=fake_achat),
            ),
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=5000)
            )
        self.assertEqual(
            {key: result[key] for key in ("examined", "judged", "true", "false")},
            {"examined": 2, "judged": 2, "true": 1, "false": 1},
        )
        self.assertEqual(result["unknown"], 0)
        self.assertEqual(result["failed"], 0)
        for edge_id, worthy, reason in (
            (like, 0, "情境记录"),
            (level, 1, "独立复核通过"),
        ):
            value, stored_reason, meta = _edge_state(self.db, edge_id)
            self.assertEqual(value, worthy)
            self.assertEqual(stored_reason, reason)
            self.assertTrue(meta.get("anchor_judged"))
            self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, meta)
            self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)
            self.assertTrue(meta.get("evidence"))
        _, _, like_meta = _edge_state(self.db, like)
        _, _, level_meta = _edge_state(self.db, level)
        self.assertEqual(like_meta.get("custom"), "like")
        self.assertEqual(level_meta.get("custom"), "level")

    def test_failure_keeps_null_backs_off_and_recovers_idempotently(self):
        edge_id = _seed_edge(
            self.db, "会失败", "戊", anchor_worthy=None, metadata={"custom": "keep"}
        )

        async def failing_achat(prompt, **kwargs):
            raise RuntimeError("classification failed")

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=failing_achat),
            ) as first_chat,
        ):
            first = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=10000)
            )
        self.assertEqual(first_chat.await_count, 1)
        self.assertEqual(first["examined"], 1)
        self.assertEqual(first["failed"], 1)
        self.assertEqual(first["unknown"], 1)
        self.assertEqual(first["judged"], 0)
        worthy, reason, meta = _edge_state(self.db, edge_id)
        self.assertIsNone(worthy)
        self.assertEqual(reason, "")
        self.assertFalse(meta.get("anchor_judged"))
        self.assertEqual(meta.get(anchor_rejudge.RETRY_ATTEMPTS_KEY), 1)
        self.assertEqual(
            meta.get(anchor_rejudge.RETRY_NEXT_AT_KEY),
            10000 + anchor_rejudge.AUTO_REJUDGE_BASE_BACKOFF_SECONDS,
        )
        self.assertEqual(meta.get("custom"), "keep")

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client, "achat", new=mock.AsyncMock()
            ) as skipped_chat,
        ):
            again = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=10000)
            )
        self.assertEqual(again["examined"], 0)
        self.assertEqual(skipped_chat.await_count, 0)

        due = 10000 + anchor_rejudge.AUTO_REJUDGE_BASE_BACKOFF_SECONDS
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(
                    side_effect=lambda prompt, **kwargs: _classify_reply(prompt)
                ),
            ),
        ):
            recovered = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=due)
            )
        self.assertEqual(recovered["examined"], 1)
        self.assertEqual(recovered["judged"], 1)
        self.assertEqual(recovered["false"], 1)
        worthy, reason, meta = _edge_state(self.db, edge_id)
        self.assertEqual(worthy, 0)
        self.assertEqual(reason, "情境记录")
        self.assertTrue(meta.get("anchor_judged"))
        self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, meta)
        self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)
        self.assertEqual(meta.get("custom"), "keep")
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client, "achat", new=mock.AsyncMock()
            ) as idle_chat,
        ):
            idle = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=due)
            )
        self.assertEqual(idle["examined"], 0)
        self.assertEqual(idle_chat.await_count, 0)

    def test_retry_delay_is_exponential_and_capped(self):
        base = anchor_rejudge.AUTO_REJUDGE_BASE_BACKOFF_SECONDS
        self.assertEqual(anchor_rejudge.retry_delay(1), base)
        self.assertEqual(anchor_rejudge.retry_delay(2), base * 2)
        self.assertEqual(anchor_rejudge.retry_delay(3), base * 4)
        self.assertEqual(
            anchor_rejudge.retry_delay(100),
            anchor_rejudge.AUTO_REJUDGE_MAX_BACKOFF_SECONDS,
        )

    def test_new_edges_first_and_due_retries_are_not_starved(self):
        old = _seed_edge(
            self.db,
            "旧重试",
            "己",
            anchor_worthy=None,
            metadata={
                anchor_rejudge.RETRY_ATTEMPTS_KEY: 2,
                anchor_rejudge.RETRY_NEXT_AT_KEY: 1000,
                "custom": "old",
            },
        )
        new = _seed_edge(self.db, "新未判", "庚", anchor_worthy=None)
        prompts = []

        async def fake_achat(prompt, **kwargs):
            prompts.append(prompt)
            return _classify_reply(prompt)

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=fake_achat),
            ),
        ):
            first = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=5000, limit=1)
            )
            self.assertEqual(first["examined"], 1)
            self.assertIn("新未判", prompts[0])
            self.assertNotIn("旧重试", prompts[0])
            self.assertEqual(_edge_state(self.db, new)[0], 0)
            worthy, _reason, meta = _edge_state(self.db, old)
            self.assertIsNone(worthy)
            self.assertEqual(meta.get("custom"), "old")
            second = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=5000, limit=1)
            )
        self.assertEqual(second["examined"], 1)
        self.assertIn("旧重试", prompts[1])
        worthy, _reason, meta = _edge_state(self.db, old)
        self.assertEqual(worthy, 0)
        self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, meta)
        self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)

    def test_batch_failure_is_isolated(self):
        ids = [
            _seed_edge(self.db, predicate, obj, anchor_worthy=None)
            for predicate, obj in (
                ("成功甲", "一"),
                ("成功乙", "二"),
                ("失败甲", "三"),
                ("失败乙", "四"),
            )
        ]

        async def fake_achat(prompt, **kwargs):
            rows = _prompt_rows(prompt)
            if any(predicate.startswith("失败") for _id, predicate in rows):
                raise RuntimeError("batch failed")
            return _classify_reply(prompt)

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=fake_achat),
            ),
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(
                    db_path=self.db,
                    now=9000,
                    limit=4,
                    batch_size=2,
                    concurrency=2,
                )
            )
        self.assertEqual(result["examined"], 4)
        self.assertEqual(result["llm_calls"], 2)
        self.assertEqual(result["judged"], 2)
        self.assertEqual(result["false"], 2)
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["unknown"], 2)
        for edge_id in ids[:2]:
            self.assertEqual(_edge_state(self.db, edge_id)[0], 0)
            self.assertNotIn(
                anchor_rejudge.RETRY_ATTEMPTS_KEY,
                _edge_state(self.db, edge_id)[2],
            )
        for edge_id in ids[2:]:
            worthy, _reason, meta = _edge_state(self.db, edge_id)
            self.assertIsNone(worthy)
            self.assertEqual(meta.get(anchor_rejudge.RETRY_ATTEMPTS_KEY), 1)
            self.assertEqual(
                meta.get(anchor_rejudge.RETRY_NEXT_AT_KEY),
                9000 + anchor_rejudge.AUTO_REJUDGE_BASE_BACKOFF_SECONDS,
            )

    def test_tick_bounds_rows_batches_and_concurrency(self):
        ids = [
            _seed_edge(self.db, f"批量{index}", f"值{index}", anchor_worthy=None)
            for index in range(82)
        ]
        active = 0
        peak = 0
        prompts = []

        async def fake_achat(prompt, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            prompts.append(prompt)
            await asyncio.sleep(0.01)
            active -= 1
            return _classify_reply(prompt)

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=fake_achat),
            ),
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(
                    db_path=self.db,
                    now=12000,
                    limit=9999,
                    batch_size=999,
                    concurrency=99,
                    timeout=999,
                )
            )
        self.assertLessEqual(anchor_rejudge.AUTO_REJUDGE_MAX_EDGES, 80)
        self.assertLessEqual(anchor_rejudge.AUTO_REJUDGE_BATCH_SIZE, 40)
        self.assertLessEqual(anchor_rejudge.AUTO_REJUDGE_CONCURRENCY, 2)
        self.assertLessEqual(anchor_rejudge.AUTO_REJUDGE_TIMEOUT, 60.0)
        self.assertEqual(result["examined"], 80)
        self.assertEqual(result["llm_calls"], 2)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(all(len(_prompt_rows(prompt)) == 40 for prompt in prompts))
        self.assertLessEqual(peak, 2)
        with store.connect(self.db) as connection:
            pending = connection.execute(
                "SELECT COUNT(*) FROM memory_edges "
                "WHERE type='fact' AND valid_to IS NULL "
                "AND anchor_worthy IS NULL"
            ).fetchone()[0]
        self.assertEqual(pending, 2)
        for edge_id in ids[:80]:
            self.assertEqual(_edge_state(self.db, edge_id)[0], 0)
        for edge_id in ids[80:]:
            self.assertIsNone(_edge_state(self.db, edge_id)[0])

    def test_old_and_corrupt_metadata_are_compatible(self):
        old = _seed_edge(
            self.db,
            "旧元数据",
            "辛",
            anchor_worthy=None,
            metadata={"legacy": "keep", "fact_classified": True},
        )
        corrupt = _seed_edge(
            self.db, "损坏元数据", "壬", anchor_worthy=None, evidence=()
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "UPDATE memory_edges SET metadata='not-json' WHERE edge_id=?",
                (corrupt,),
            )
            connection.commit()

        async def fake_achat(prompt, **kwargs):
            return _classify_reply(prompt)

        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=fake_achat),
            ),
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=15000)
            )
        self.assertEqual(result["examined"], 2)
        self.assertEqual(result["judged"], 2)
        worthy, _reason, meta = _edge_state(self.db, old)
        self.assertEqual(worthy, 0)
        self.assertEqual(meta.get("legacy"), "keep")
        self.assertTrue(meta.get("anchor_judged"))
        self.assertEqual(_edge_state(self.db, corrupt)[0], 0)

    def test_script_and_auto_share_rejudge_semantics(self):
        db_one = os.path.join(self._tmp.name, "one.sqlite")
        db_two = os.path.join(self._tmp.name, "two.sqlite")
        db_three = os.path.join(self._tmp.name, "three.sqlite")
        db_four = os.path.join(self._tmp.name, "four.sqlite")
        for db_path in (db_one, db_two, db_three, db_four):
            with store.connect(db_path) as connection:
                connection.commit()
        edge_one = _seed_edge(
            db_one, "共享成功", "癸", anchor_worthy=None, metadata={"custom": "x"}
        )
        edge_two = _seed_edge(
            db_two, "共享成功", "癸", anchor_worthy=None, metadata={"custom": "x"}
        )
        edge_three = _seed_edge(
            db_three, "共享失败", "子", anchor_worthy=None, metadata={"custom": "y"}
        )
        edge_four = _seed_edge(
            db_four, "共享失败", "子", anchor_worthy=None, metadata={"custom": "y"}
        )

        async def success_achat(prompt, **kwargs):
            return _classify_reply(prompt)

        async def failure_achat(prompt, **kwargs):
            raise RuntimeError("shared failure")

        with mock.patch.object(
            backfill.llm_client,
            "achat",
            new=mock.AsyncMock(side_effect=success_achat),
        ):
            script_ok = backfill.run(
                db_one,
                dry_run=False,
                rejudge_anchors=True,
                active_only=True,
                limit=0,
                classify_batch=10,
            )
        self.assertEqual(script_ok["rejudge_anchors"]["judged"], 1)
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=success_achat),
            ),
        ):
            auto_ok = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=db_two, now=20000)
            )
        self.assertEqual(auto_ok["judged"], 1)
        one_state = _edge_state(db_one, edge_one)
        two_state = _edge_state(db_two, edge_two)
        self.assertEqual(one_state[:2], two_state[:2])
        self.assertEqual(one_state[2].get("custom"), "x")
        self.assertEqual(two_state[2].get("custom"), "x")
        for state in (one_state, two_state):
            self.assertTrue(state[2].get("anchor_judged"))
            self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, state[2])
            self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, state[2])

        with mock.patch.object(
            backfill.llm_client,
            "achat",
            new=mock.AsyncMock(side_effect=failure_achat),
        ):
            script_fail = backfill.run(
                db_three,
                dry_run=False,
                rejudge_anchors=True,
                active_only=True,
                limit=0,
                classify_batch=10,
            )
        self.assertEqual(script_fail["rejudge_anchors"]["failed"], 1)
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(side_effect=failure_achat),
            ),
        ):
            auto_fail = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=db_four, now=20000)
            )
        self.assertEqual(auto_fail["failed"], 1)
        three_state = _edge_state(db_three, edge_three)
        four_state = _edge_state(db_four, edge_four)
        self.assertIsNone(three_state[0])
        self.assertIsNone(four_state[0])
        for state in (three_state, four_state):
            self.assertEqual(state[2].get("custom"), "y")
            self.assertEqual(state[2].get(anchor_rejudge.RETRY_ATTEMPTS_KEY), 1)
            self.assertIn(anchor_rejudge.RETRY_NEXT_AT_KEY, state[2])

    def test_rejudge_verdict_distinguishes_false_inconclusive_and_true(self):
        base = {
            "anchor_worthy": True,
            "subject_bound": True,
            "session_independent": True,
            "source_direct": True,
            "source_about_subject": True,
            "personal_attribute": True,
            "stable_general": True,
            "profile_value": True,
            "anchor_reason": "独立复核通过",
        }
        missing_gate = {
            key: value for key, value in base.items() if key != "stable_general"
        }
        cases = [
            ("missing_gate", missing_gate, True, None),
            ("none_gate", {**base, "stable_general": None}, True, None),
            ("empty_reason", {**base, "anchor_reason": ""}, True, None),
            ("missing_source", base, False, None),
            ("false_gate", {**base, "stable_general": False}, True, 0),
            ("complete", base, True, 1),
        ]
        for label, verdict, has_source, expected in cases:
            with self.subTest(label=label):
                db = os.path.join(self._tmp.name, f"rejudge-{label}.sqlite")
                with store.connect(db) as connection:
                    connection.commit()
                edge_id = _seed_edge(
                    db,
                    "复核判定",
                    "值",
                    anchor_worthy=None,
                    evidence=("src",) if has_source else (),
                )

                async def fake_achat(prompt, *, verdict=verdict, **kwargs):
                    if "validation" in str(kwargs.get("label", "")).lower():
                        ids = [edge for edge, _pred in _prompt_rows(prompt)]
                        return json.dumps(
                            {"facts": [{"id": ids[0], **verdict}]},
                            ensure_ascii=False,
                        )
                    return _classify_reply(prompt, worthy_predicates={"复核判定"})

                with (
                    mock.patch.object(
                        anchor_rejudge.llm_client,
                        "is_configured",
                        return_value=True,
                    ),
                    mock.patch.object(
                        anchor_rejudge.llm_client,
                        "achat",
                        new=mock.AsyncMock(side_effect=fake_achat),
                    ),
                ):
                    result = asyncio.run(
                        anchor_rejudge.run_auto_rejudge(db_path=db, now=30000)
                    )
                worthy, reason, meta = _edge_state(db, edge_id)
                if expected is None:
                    self.assertIsNone(worthy)
                    self.assertEqual(reason, "")
                    self.assertEqual(result["judged"], 0)
                    self.assertEqual(meta.get(anchor_rejudge.RETRY_ATTEMPTS_KEY), 1)
                    self.assertIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)
                else:
                    self.assertEqual(worthy, expected)
                    self.assertEqual(result["judged"], 1)
                    self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, meta)
                    self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)
                    if expected == 1:
                        self.assertEqual(reason, "独立复核通过")

    def test_consolidation_scheduler_runs_auto_rejudge_each_tick(self):
        ensure = mock.AsyncMock()
        rejudge = mock.AsyncMock(return_value={"examined": 0})
        sleep = mock.AsyncMock(side_effect=[None, asyncio.CancelledError()])
        state = {"daily": time.time(), "weekly": time.time()}
        with (
            mock.patch.object(consolidate.anchor_rejudge, "run_auto_rejudge", rejudge),
            mock.patch.object(consolidate, "read_state", return_value=state),
            mock.patch.object(consolidate, "run_daily", mock.AsyncMock()) as daily,
            mock.patch.object(consolidate, "run_weekly", mock.AsyncMock()) as weekly,
            mock.patch.object(consolidate.asyncio, "sleep", sleep),
            mock.patch.object(consolidate.schedule_status, "configure"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(
                    consolidate.consolidation_scheduler(
                        ensure, start_delay=0, interval_seconds=3600
                    )
                )
        ensure.assert_awaited_once()
        rejudge.assert_awaited_once()
        daily.assert_not_awaited()
        weekly.assert_not_awaited()


class WriteSideAnchorNullTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()

    def _store(self, fact: dict, **kwargs):
        with (
            mock.patch.object(anchors, "refresh_anchor_embedding", return_value=False),
        ):
            return entities.store_facts(
                {"m1": {"entities": [], "facts": [fact]}},
                db_path=self.db,
                **kwargs,
            )

    def test_omitted_anchor_worthy_stays_null_without_llm(self):
        fact = {
            "subject": "合成主体",
            "predicate": "未提供判定",
            "object": "值",
            "category": "profile",
        }
        with (
            mock.patch.object(
                anchor_validation.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_validation.llm_client, "chat", new=mock.Mock()
            ) as chat,
        ):
            self._store(fact, memory_texts={"m1": "来源直接陈述主体长期属性"})
        chat.assert_not_called()
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='未提供判定'"
            ).fetchone()
        self.assertIsNone(row[0])

    def test_true_without_reason_and_unconfigured_validator_stays_null(self):
        fact = {
            "subject": "合成主体",
            "predicate": "缺理由",
            "object": "值",
            "category": "profile",
            "anchor_worthy": True,
            "anchor_reason": "",
        }
        with mock.patch.object(
            anchor_validation.llm_client, "is_configured", return_value=False
        ):
            self._store(fact, memory_texts={"m1": "来源直接陈述主体长期属性"})
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='缺理由'"
            ).fetchone()
        self.assertIsNone(row[0])

    def test_write_side_null_is_discovered_and_judged_by_auto_tick(self):
        fact = {
            "subject": "合成主体",
            "predicate": "写入待判",
            "object": "值",
            "category": "profile",
            "anchor_worthy": True,
            "anchor_reason": "首次理由",
        }
        with mock.patch.object(
            anchor_validation.llm_client, "is_configured", return_value=False
        ):
            self._store(fact, memory_texts={"m1": "来源直接陈述主体长期属性"})
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='写入待判'"
            ).fetchone()
        self.assertIsNone(row[0])
        with (
            mock.patch.object(
                anchor_rejudge.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_rejudge.llm_client,
                "achat",
                new=mock.AsyncMock(
                    side_effect=lambda prompt, **kwargs: _classify_reply(prompt)
                ),
            ),
        ):
            result = asyncio.run(
                anchor_rejudge.run_auto_rejudge(db_path=self.db, now=25000)
            )
        self.assertEqual(result["examined"], 1)
        self.assertEqual(result["judged"], 1)
        self.assertEqual(result["false"], 1)
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy, anchor_reason, metadata FROM memory_edges "
                "WHERE predicate='写入待判'"
            ).fetchone()
        self.assertEqual(row[0], 0)
        self.assertEqual(row[1], "情境记录")
        meta = json.loads(row[2])
        self.assertTrue(meta.get("anchor_judged"))
        self.assertNotIn(anchor_rejudge.RETRY_ATTEMPTS_KEY, meta)
        self.assertNotIn(anchor_rejudge.RETRY_NEXT_AT_KEY, meta)

    def test_write_verdict_consistent_with_rejudge_for_all_outcomes(self):
        base = {
            "anchor_worthy": True,
            "subject_bound": True,
            "session_independent": True,
            "source_direct": True,
            "source_about_subject": True,
            "personal_attribute": True,
            "stable_general": True,
            "profile_value": True,
            "anchor_reason": "独立复核通过",
        }
        missing_gate = {
            key: value for key, value in base.items() if key != "stable_general"
        }
        cases = [
            ("missing_gate", missing_gate, True, None),
            ("none_gate", {**base, "stable_general": None}, True, None),
            ("empty_reason", {**base, "anchor_reason": ""}, True, None),
            ("missing_source", base, False, None),
            ("false_gate", {**base, "stable_general": False}, True, 0),
            ("complete", base, True, 1),
        ]
        for label, verdict, has_source, expected in cases:
            with self.subTest(label=label):
                db = os.path.join(self._tmp.name, f"write-{label}.sqlite")
                with store.connect(db) as connection:
                    connection.commit()
                fact = {
                    "subject": "合成主体",
                    "predicate": "复核判定",
                    "object": "值",
                    "category": "profile",
                    "anchor_worthy": True,
                    "anchor_reason": "初次理由",
                }
                response = json.dumps(
                    {"facts": [{"id": "0", **verdict}]}, ensure_ascii=False
                )
                kwargs = (
                    {"memory_texts": {"m1": "来源直接陈述主体长期属性"}}
                    if has_source
                    else {}
                )
                with (
                    mock.patch.object(
                        anchors, "refresh_anchor_embedding", return_value=False
                    ),
                    mock.patch.object(
                        anchor_validation.llm_client,
                        "is_configured",
                        return_value=True,
                    ),
                    mock.patch.object(
                        anchor_validation.llm_client,
                        "chat",
                        new=mock.Mock(return_value=response),
                    ),
                ):
                    entities.store_facts(
                        {"m1": {"entities": [], "facts": [fact]}},
                        db_path=db,
                        **kwargs,
                    )
                with store.connect(db) as connection:
                    row = connection.execute(
                        "SELECT anchor_worthy, anchor_reason FROM memory_edges "
                        "WHERE predicate='复核判定'"
                    ).fetchone()
                self.assertEqual(row[0], expected, label)
                if expected is None:
                    self.assertEqual(row[1], "")
                elif expected == 1:
                    self.assertEqual(row[1], "独立复核通过")

    def test_unknown_verdict_and_validation_exception_stay_null(self):
        fact = {
            "subject": "合成主体",
            "predicate": "未知判定",
            "object": "值",
            "category": "profile",
            "anchor_worthy": True,
            "anchor_reason": "首次理由",
        }
        response = json.dumps(
            {"facts": [{"id": "0", "anchor_worthy": "unknown"}]},
            ensure_ascii=False,
        )
        with (
            mock.patch.object(
                anchor_validation.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_validation.llm_client,
                "chat",
                new=mock.Mock(return_value=response),
            ),
        ):
            self._store(fact, memory_texts={"m1": "来源直接陈述主体长期属性"})
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='未知判定'"
            ).fetchone()
        self.assertIsNone(row[0])

        second = {
            "subject": "合成主体",
            "predicate": "异常判定",
            "object": "值",
            "category": "profile",
            "anchor_worthy": True,
            "anchor_reason": "首次理由",
        }
        with (
            mock.patch.object(
                anchor_validation.llm_client, "is_configured", return_value=True
            ),
            mock.patch.object(
                anchor_validation,
                "validate_sync",
                side_effect=RuntimeError("validation unavailable"),
            ),
        ):
            self._store(second, memory_texts={"m1": "来源直接陈述主体长期属性"})
        with store.connect(self.db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='异常判定'"
            ).fetchone()
        self.assertIsNone(row[0])


if __name__ == "__main__":
    unittest.main()
