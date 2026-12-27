"""Open anchor-worthiness prompts, independent validation and rejudge filters."""

import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent_gateway.core import prompt_template
from agent_gateway.llm import client as llm_client
from agent_gateway.services.memory import (
    anchor_validation,
    anchors,
    entities,
    facts,
    store,
    anchor_facts,
)
from agent_gateway.services.memory import anchor_embeddings  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PROMPTS = ROOT / "src" / "agent_gateway" / "prompts"
_SPEC = importlib.util.spec_from_file_location(
    "backfill_memory_facts", ROOT / "scripts" / "backfill_memory_facts.py"
)
assert _SPEC is not None and _SPEC.loader is not None
backfill = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backfill)


class AnchorPromptContractTest(unittest.TestCase):
    GATE_FIELDS = (
        "subject_bound",
        "session_independent",
        "source_direct",
        "source_about_subject",
        "personal_attribute",
        "stable_general",
        "profile_value",
        "anchor_worthy",
        "anchor_reason",
    )

    def test_schema_defines_gate_fields(self) -> None:
        for lang in ("zh-Hans", "en"):
            schema = facts.schema_text(lang)
            for token in self.GATE_FIELDS + ("functional",):
                self.assertIn(token, schema)

    def test_anchor_validate_prompt_contract(self) -> None:
        for lang in ("zh-Hans", "en"):
            path = PROMPTS / lang / "anchor_validate.md"
            template = prompt_template.parse_template(
                path.read_text(encoding="utf-8"), "anchor_validate", path
            )
            self.assertEqual(set(template.placeholders), {"facts_text"})
            self.assertEqual(tuple(template.json_keys), ("facts",))
            for token in self.GATE_FIELDS:
                self.assertIn(token, template.text)

    def test_other_prompts_reference_shared_schema(self) -> None:
        expected = {
            "fact_classify": {"facts_text", "schema"},
            "entity_extract": {"memories_text", "schema"},
        }
        for lang in ("zh-Hans", "en"):
            for name, placeholders in expected.items():
                path = PROMPTS / lang / f"{name}.md"
                template = prompt_template.parse_template(
                    path.read_text(encoding="utf-8"), name, path
                )
                self.assertEqual(set(template.placeholders), placeholders)
                self.assertIn("anchor_worthy", template.text)
                self.assertIn("schema", template.text.lower())
        for lang in ("zh-Hans", "en"):
            path = PROMPTS / lang / "contradiction.md"
            template = prompt_template.parse_template(
                path.read_text(encoding="utf-8"), "contradiction", path
            )
            self.assertEqual(set(template.placeholders), {"items_text", "content"})
            self.assertIn("relations", template.json_keys)


class AnchorValidationUnitTest(unittest.TestCase):
    def test_fact_columns_requires_grounded_reason_and_ignores_category(self) -> None:
        self.assertIsNone(
            facts.fact_columns(
                {"anchor_worthy": True, "anchor_reason": "", "category": "新维度"}
            )["anchor_worthy"]
        )
        for category in ("exam_score_alpha", "新维度类别", "profile"):
            columns = facts.fact_columns(
                {
                    "category": category,
                    "anchor_worthy": True,
                    "anchor_reason": "主体自身在后续会话仍成立的描述",
                }
            )
            self.assertEqual(columns["anchor_worthy"], 1)
            self.assertEqual(columns["category"], category.lower())

    def test_apply_verdict_accepts_new_dimension_and_rejects_task_or_missing_gates(
        self,
    ) -> None:
        source = {
            "subject": "合成主体",
            "predicate": "持有",
            "object": "某物",
            "category": "任意新维度",
            "anchor_worthy": True,
            "anchor_reason": "初次理由",
            "source_text": "来源记忆直接陈述合成主体自身的客观状态",
        }
        accepted = anchor_validation.apply_fact(
            source,
            {
                "anchor_worthy": 1,
                "subject_bound": 1,
                "session_independent": 1,
                "source_direct": 1,
                "source_about_subject": 1,
                "personal_attribute": 1,
                "stable_general": 1,
                "profile_value": 1,
                "anchor_reason": "合成主体自身的长期等级，脱离当前会话仍成立",
            },
        )
        self.assertEqual(accepted["anchor_worthy"], 1)
        self.assertEqual(
            accepted["anchor_reason"], "合成主体自身的长期等级，脱离当前会话仍成立"
        )
        self.assertEqual(accepted["category"], "任意新维度")
        rejected = anchor_validation.apply_fact(
            source,
            {
                "anchor_worthy": 0,
                "subject_bound": 1,
                "session_independent": 0,
                "source_direct": 1,
                "source_about_subject": 1,
                "personal_attribute": 0,
                "stable_general": 0,
                "profile_value": 0,
                "anchor_reason": "当前任务的方案决定",
            },
        )
        self.assertEqual(rejected["anchor_worthy"], 0)
        self.assertEqual(rejected["anchor_reason"], "当前任务的方案决定")
        base_verdict = {
            "anchor_worthy": 1,
            "subject_bound": 1,
            "session_independent": 1,
            "source_direct": 1,
            "source_about_subject": 1,
            "personal_attribute": 1,
            "stable_general": 1,
            "profile_value": 1,
            "anchor_reason": "合成主体自身稳定画像",
        }
        for gate in (
            "subject_bound",
            "session_independent",
            "source_direct",
            "source_about_subject",
            "personal_attribute",
            "stable_general",
            "profile_value",
        ):
            explicit_false = anchor_validation.apply_fact(
                source, {**base_verdict, gate: 0}
            )
            self.assertEqual(explicit_false["anchor_worthy"], 0, gate)
            missing_value = anchor_validation.apply_fact(
                source, {**base_verdict, gate: None}
            )
            self.assertIsNone(missing_value["anchor_worthy"], gate)
            missing = {key: value for key, value in base_verdict.items() if key != gate}
            self.assertIsNone(
                anchor_validation.apply_fact(source, missing)["anchor_worthy"],
                gate,
            )
        empty_reason = {**base_verdict, "anchor_reason": ""}
        self.assertIsNone(
            anchor_validation.apply_fact(source, empty_reason)["anchor_worthy"]
        )
        no_source = anchor_validation.apply_fact(
            {key: value for key, value in source.items() if key != "source_text"},
            {**base_verdict, "anchor_reason": "来源缺失"},
        )
        self.assertIsNone(no_source["anchor_worthy"])
        self.assertIsNone(anchor_validation.apply_fact(source, None)["anchor_worthy"])
        incomplete = {
            key: value for key, value in base_verdict.items() if key != "anchor_worthy"
        }
        self.assertIsNone(
            anchor_validation.apply_fact(source, incomplete)["anchor_worthy"]
        )
        mixed_false = {**base_verdict, "stable_general": 0, "profile_value": None}
        self.assertEqual(
            anchor_validation.apply_fact(source, mixed_false)["anchor_worthy"], 0
        )
        columns = {"category": "profile", "slot": "", "polarity": "", "confidence": 0.8}
        accepted_columns = anchor_validation.apply_columns(
            source, columns, base_verdict
        )
        self.assertEqual(accepted_columns["anchor_worthy"], 1)
        inconclusive_columns = anchor_validation.apply_columns(
            source, columns, {**base_verdict, "stable_general": None}
        )
        self.assertIsNone(inconclusive_columns["anchor_worthy"])
        false_columns = anchor_validation.apply_columns(
            source, columns, {**base_verdict, "stable_general": 0}
        )
        self.assertEqual(false_columns["anchor_worthy"], 0)

    def test_parse_verdicts_reads_new_profile_gates(self) -> None:
        raw = json.dumps(
            {
                "facts": [
                    {
                        "id": "7",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": False,
                        "profile_value": "true",
                        "anchor_reason": "合成理由",
                    }
                ]
            }
        )
        parsed = anchor_validation.parse_verdicts(raw, {"7"})
        assert parsed is not None
        self.assertEqual(parsed["7"]["source_about_subject"], 1)
        self.assertEqual(parsed["7"]["personal_attribute"], 1)
        self.assertEqual(parsed["7"]["stable_general"], 0)
        self.assertEqual(parsed["7"]["profile_value"], 1)
        missing = anchor_validation.parse_verdicts(
            json.dumps({"facts": [{"id": "7", "anchor_worthy": True}]}), {"7"}
        )
        assert missing is not None
        self.assertIsNone(missing["7"]["source_about_subject"])
        self.assertIsNone(missing["7"]["personal_attribute"])
        self.assertIsNone(missing["7"]["stable_general"])
        self.assertIsNone(missing["7"]["profile_value"])

    def _store_with_validator(
        self,
        facts_list: list[dict[str, Any]],
        response: str,
        *,
        memory_texts: dict[str, str] | None = None,
    ) -> tuple[str, mock.Mock]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        if memory_texts is None:
            memory_texts = {"m1": "来源记忆直接记录合成主体自身的状态：这是直接陈述。"}
        with (
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=False
            ),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                new=mock.Mock(return_value=response),
            ) as chat,
        ):
            entities.store_facts(
                {"m1": {"entities": [], "facts": facts_list}},
                db_path=db,
                memory_texts=memory_texts,
            )
        return db, chat

    def test_store_facts_runs_independent_validation_and_fails_closed(self) -> None:
        facts_list = [
            {
                "subject": "合成主体",
                "predicate": "评测等级",
                "object": "甲等",
                "category": "exam_score_alpha",
                "anchor_worthy": True,
                "anchor_reason": "初次判定为偏好",
            },
            {
                "subject": "合成主体",
                "predicate": "决定",
                "object": "采用方案甲",
                "category": "task_meta",
                "anchor_worthy": True,
                "anchor_reason": "主体选择",
            },
            {
                "subject": "合成主体",
                "predicate": "修改",
                "object": "配置项",
                "category": "technical",
                "anchor_worthy": True,
                "anchor_reason": "主体方案",
            },
            {
                "subject": "合成主体",
                "predicate": "提及",
                "object": "一次性事项",
                "category": "event",
                "anchor_worthy": False,
                "anchor_reason": "一次性事件",
            },
        ]
        response = json.dumps(
            {
                "facts": [
                    {
                        "id": "0",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": True,
                        "profile_value": True,
                        "anchor_reason": "合成主体自身长期评测等级，脱离当前任务仍成立",
                    },
                    {
                        "id": "1",
                        "anchor_worthy": False,
                        "subject_bound": True,
                        "session_independent": False,
                        "source_direct": False,
                        "anchor_reason": "当前任务的方案选择",
                    },
                    {
                        "id": "2",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": False,
                        "source_direct": False,
                        "anchor_reason": "当前任务的代码细节",
                    },
                ]
            },
            ensure_ascii=False,
        )
        db, chat = self._store_with_validator(facts_list, response)
        chat.assert_called_once()
        prompt = chat.call_args[0][0]
        self.assertIn("subject_bound", prompt)
        self.assertIn("session_independent", prompt)
        self.assertIn("source_direct", prompt)
        self.assertIn("personal_attribute", prompt)
        self.assertIn("stable_general", prompt)
        self.assertIn("profile_value", prompt)
        self.assertIn("来源记忆直接记录合成主体自身的状态", prompt)
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2], row[3])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason, category "
                    "FROM memory_edges WHERE type='fact'"
                ).fetchall()
            }
        self.assertEqual(
            rows["评测等级"],
            (
                1,
                "合成主体自身长期评测等级，脱离当前任务仍成立",
                "exam_score_alpha",
            ),
        )
        self.assertEqual(rows["决定"][0], 0)
        self.assertEqual(rows["决定"][1], "当前任务的方案选择")
        self.assertEqual(rows["修改"][0], 0)
        self.assertEqual(rows["修改"][1], "当前任务的代码细节")
        self.assertEqual(rows["提及"][0], 0)

        db2, _ = self._store_with_validator(facts_list[:1], "not-json")
        with store.connect(db2) as connection:
            worthy = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='评测等级'"
            ).fetchone()[0]
        self.assertIsNone(worthy)

    def test_store_facts_fails_closed_when_validator_unconfigured(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        fact = {
            "subject": "合成主体",
            "predicate": "评测等级",
            "object": "甲等",
            "category": "exam_score_alpha",
            "anchor_worthy": True,
            "anchor_reason": "初次判定为真",
        }
        with (
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=False
            ),
            mock.patch.object(llm_client, "is_configured", return_value=False),
        ):
            entities.store_facts(
                {"m1": {"entities": [], "facts": [fact]}},
                db_path=db,
                memory_texts={"m1": "来源记忆直接陈述合成主体自身成绩"},
            )
        with store.connect(db) as connection:
            worthy = connection.execute(
                "SELECT anchor_worthy FROM memory_edges WHERE predicate='评测等级'"
            ).fetchone()[0]
        self.assertIsNone(worthy)

    def test_store_facts_rejects_instructions_and_internal_metadata(self) -> None:
        facts_list = [
            {
                "subject": "主体甲",
                "predicate": "合成指令甲",
                "object": "指令值",
                "category": "任意指令类",
                "anchor_worthy": True,
                "anchor_reason": "长期指令",
            },
            {
                "subject": "主体甲",
                "predicate": "合成元数据甲",
                "object": "元数据值",
                "category": "任意元数据类",
                "anchor_worthy": True,
                "anchor_reason": "内部标识",
            },
            {
                "subject": "主体甲",
                "predicate": "合成稳定属性",
                "object": "属性值",
                "category": "任意新维度",
                "anchor_worthy": True,
                "anchor_reason": "主体自身长期属性，脱离当前会话仍成立",
            },
        ]
        response = json.dumps(
            {
                "facts": [
                    {
                        "id": "0",
                        "anchor_worthy": False,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": False,
                        "anchor_reason": "合成指令不是主体画像",
                    },
                    {
                        "id": "1",
                        "anchor_worthy": False,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": False,
                        "anchor_reason": "合成系统元数据不是主体画像",
                    },
                    {
                        "id": "2",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": True,
                        "profile_value": True,
                        "anchor_reason": "主体自身长期属性，脱离当前会话仍成立",
                    },
                ]
            },
            ensure_ascii=False,
        )
        db, chat = self._store_with_validator(facts_list, response)
        chat.assert_called_once()
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason "
                    "FROM memory_edges WHERE type='fact'"
                ).fetchall()
            }
        self.assertEqual(rows["合成指令甲"][0], 0)
        self.assertEqual(rows["合成元数据甲"][0], 0)
        self.assertEqual(rows["合成稳定属性"][0], 1)
        self.assertIn("主体", rows["合成稳定属性"][1])

    def test_store_facts_checks_source_memory_directness(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        sources = {
            "m_a": ("合成记录甲", "合成语境甲", "合成内容甲"),
            "m_b": ("合成记录乙", "合成语境乙", "合成内容乙"),
            "m_c": ("合成记录丙", "合成语境丙", "合成内容丙"),
            "m_d": ("合成记录丁", "合成语境丁", "合成内容丁"),
        }
        for node_id, (title, context, fact) in sources.items():
            store.upsert_node(
                node_id,
                layer="hot",
                status="active",
                content_hash_value=f"hash-{node_id}",
                title=title,
                metadata={"context": context, "fact": fact},
                db_path=db,
            )
        parsed = {
            "m_a": {
                "entities": [],
                "facts": [
                    {
                        "subject": "主体甲",
                        "predicate": "合成属性甲",
                        "object": "值甲",
                        "category": "任意类别甲",
                        "anchor_worthy": True,
                        "anchor_reason": "初次理由甲",
                    }
                ],
            },
            "m_b": {
                "entities": [],
                "facts": [
                    {
                        "subject": "主体甲",
                        "predicate": "合成属性乙",
                        "object": "值乙",
                        "category": "任意类别乙",
                        "anchor_worthy": True,
                        "anchor_reason": "初次理由乙",
                    }
                ],
            },
            "m_c": {
                "entities": [],
                "facts": [
                    {
                        "subject": "主体甲",
                        "predicate": "合成属性丙",
                        "object": "值丙",
                        "category": "任意类别丙",
                        "anchor_worthy": True,
                        "anchor_reason": "初次理由丙",
                    }
                ],
            },
            "m_d": {
                "entities": [],
                "facts": [
                    {
                        "subject": "主体甲",
                        "predicate": "合成属性丁",
                        "object": "值丁",
                        "category": "任意新维度",
                        "anchor_worthy": True,
                        "anchor_reason": "初次理由丁",
                    }
                ],
            },
        }
        response = json.dumps(
            {
                "facts": [
                    {
                        "id": "0",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": False,
                        "anchor_reason": "合成附带信息甲",
                    },
                    {
                        "id": "1",
                        "anchor_worthy": False,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": False,
                        "anchor_reason": "合成附带信息乙",
                    },
                    {
                        "id": "2",
                        "anchor_worthy": False,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": False,
                        "anchor_reason": "合成附带信息丙",
                    },
                    {
                        "id": "3",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": True,
                        "profile_value": True,
                        "anchor_reason": "合成来源直接陈述主体属性",
                    },
                ]
            },
            ensure_ascii=False,
        )
        with (
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=False
            ),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                new=mock.Mock(return_value=response),
            ) as chat,
        ):
            entities.store_facts(parsed, db_path=db)
        chat.assert_called_once()
        prompt = chat.call_args[0][0]
        for title, context, fact in sources.values():
            self.assertIn(title, prompt)
            self.assertIn(context, prompt)
            self.assertIn(fact, prompt)
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason "
                    "FROM memory_edges WHERE type='fact'"
                ).fetchall()
            }
        for predicate in ("合成属性甲", "合成属性乙", "合成属性丙"):
            self.assertEqual(rows[predicate][0], 0, predicate)
        self.assertEqual(rows["合成属性丁"][0], 1)
        self.assertIn("来源", rows["合成属性丁"][1])

    def test_validation_handles_synthetic_profile_and_non_profile_cases(self) -> None:
        cases = [
            ("稳定属性甲", "值甲", "新维度甲", True, "合成主体长期稳定属性"),
            ("任务步骤", "步骤甲", "任务类", False, "任务一次步骤"),
            ("环境细节", "环境甲", "环境类", False, "临时环境细节"),
            ("一次性事项", "事项甲", "事件类", False, "一次性事件"),
            ("附带示例", "示例甲", "附带类", False, "附带示例"),
            ("合成指令", "指令甲", "指令类", False, "对助手行为的指令"),
            ("合成元数据", "标识甲", "元数据类", False, "系统自身的元数据"),
        ]
        facts_list = [
            {
                "subject": "主体甲",
                "predicate": predicate,
                "object": obj,
                "category": category,
                "anchor_worthy": True,
                "anchor_reason": "初次理由",
            }
            for predicate, obj, category, _expected, _reason in cases
        ]
        response = json.dumps(
            {
                "facts": [
                    {
                        "id": str(index),
                        "anchor_worthy": expected,
                        "subject_bound": True,
                        "session_independent": expected,
                        "source_direct": expected,
                        "source_about_subject": expected,
                        "personal_attribute": expected,
                        "stable_general": expected,
                        "profile_value": expected,
                        "anchor_reason": reason,
                    }
                    for index, (_p, _o, _c, expected, reason) in enumerate(cases)
                ]
            },
            ensure_ascii=False,
        )
        db, _chat = self._store_with_validator(facts_list, response)
        with store.connect(db) as connection:
            rows = {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy FROM memory_edges "
                    "WHERE type='fact'"
                ).fetchall()
            }
        for predicate, _obj, _category, expected, _reason in cases:
            self.assertEqual(rows[predicate], 1 if expected else 0, predicate)

    def test_task_event_log_can_state_stable_profile_and_open_new_dimension(
        self,
    ) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        store.upsert_node(
            "m_event_log",
            layer="hot",
            status="active",
            content_hash_value="hash-event",
            title="合成事件复盘记录",
            metadata={
                "context": "合成语境",
                "fact": "复盘纠正：主体甲实住合成地点甲",
            },
            db_path=db,
        )
        store.upsert_node(
            "m_exam_archive",
            layer="hot",
            status="active",
            content_hash_value="hash-exam",
            title="合成档案",
            metadata={"context": "合成档案语境", "fact": "主体甲在合成评测取得乙等"},
            db_path=db,
        )
        parsed = {
            "m_event_log": {
                "entities": [],
                "facts": [
                    {
                        "subject": "主体甲",
                        "predicate": "resides_in",
                        "object": "合成地点甲",
                        "category": "任意新维度",
                        "anchor_worthy": True,
                        "anchor_reason": "来源直接陈述主体稳定属性",
                    }
                ],
            },
            "m_exam_archive": {
                "entities": [],
                "facts": [
                    {
                        "subject": "主体甲",
                        "predicate": "exam_result",
                        "object": "乙等",
                        "category": "新开放维度",
                        "anchor_worthy": True,
                        "anchor_reason": "来源直接陈述主体稳定属性",
                    }
                ],
            },
        }
        response = json.dumps(
            {
                "facts": [
                    {
                        "id": "0",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": True,
                        "profile_value": True,
                        "anchor_reason": "事件复盘核心直接陈述主体稳定属性",
                    },
                    {
                        "id": "1",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": True,
                        "profile_value": True,
                        "anchor_reason": "合成档案直接陈述主体稳定属性",
                    },
                ]
            },
            ensure_ascii=False,
        )
        with (
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=False
            ),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                new=mock.Mock(return_value=response),
            ),
        ):
            entities.store_facts(parsed, db_path=db)
        with store.connect(db) as connection:
            rows = {
                row[0]: row[1]
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy FROM memory_edges "
                    "WHERE type='fact'"
                ).fetchall()
            }
        self.assertEqual(rows["resides_in"], 1)
        self.assertEqual(rows["exam_result"], 1)

    def test_source_about_subject_gate_rejects_incidental_example_and_keeps_focus(
        self,
    ) -> None:
        cases = [
            (
                "incidental",
                "合成记录甲",
                "合成工具故障说明（示例：主体甲持有某合成物）",
                {
                    "subject": "主体甲",
                    "predicate": "holds",
                    "object": "某合成物",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "示例中的属性",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": False,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "来源对象是合成工具，主体只是示例",
                },
                0,
            ),
            (
                "retrospective",
                "合成记录乙",
                "复盘纠正：主体甲常住合成地点甲",
                {
                    "subject": "主体甲",
                    "predicate": "resides_in",
                    "object": "合成地点甲",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "复盘核心陈述主体属性",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "复盘核心直接陈述主体稳定属性",
                },
                1,
            ),
            (
                "stable_attribute",
                "合成记录丙",
                "主体甲长期保持某合成属性用于个人兴趣",
                {
                    "subject": "主体甲",
                    "predicate": "has_attribute",
                    "object": "某合成属性",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "长期个人属性",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "来源直接陈述主体长期稳定属性",
                },
                1,
            ),
        ]
        for label, title, source_text, fact, verdict, expected in cases:
            with self.subTest(case=label):
                response = json.dumps(
                    {"facts": [{"id": "0", **verdict}]}, ensure_ascii=False
                )
                db, chat = self._store_with_validator(
                    [fact], response, memory_texts={"m1": f"{title}\n{source_text}"}
                )
                prompt = chat.call_args[0][0]
                self.assertIn(source_text, prompt)
                with store.connect(db) as connection:
                    row = connection.execute(
                        "SELECT anchor_worthy FROM memory_edges "
                        "WHERE type='fact' AND predicate=?",
                        (fact["predicate"],),
                    ).fetchone()
                self.assertEqual(row[0], expected, label)

    def test_synthetic_second_hand_reference_and_direct_personal_attributes(
        self,
    ) -> None:
        cases = [
            (
                "second_hand",
                "合成任务记录：转述其他记录称主体甲偏好某合成方案",
                {
                    "subject": "主体甲",
                    "predicate": "prefers",
                    "object": "某合成方案",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "任务中引用的偏好",
                },
                {
                    "anchor_worthy": False,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": False,
                    "source_about_subject": False,
                    "personal_attribute": False,
                    "stable_general": False,
                    "profile_value": False,
                    "anchor_reason": "当前来源为任务中的二手转述",
                },
                0,
            ),
            (
                "one_off_specific_reaction",
                "合成任务背景：主体甲对某合成对象产生单次反应或顾虑",
                {
                    "subject": "主体甲",
                    "predicate": "reacts_to",
                    "object": "某合成对象",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "单次对象语境中的反应",
                },
                {
                    "anchor_worthy": False,
                    "subject_bound": True,
                    "session_independent": False,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": False,
                    "stable_general": False,
                    "profile_value": False,
                    "anchor_reason": "特定语境下对具体对象的单次反应属情境句",
                },
                0,
            ),
            (
                "direct_long_term_tendency",
                "主体甲直接陈述长期一般倾向：倾向选择某合成类别",
                {
                    "subject": "主体甲",
                    "predicate": "tends_to",
                    "object": "某合成类别",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "来源直接陈述长期一般倾向",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "来源直接陈述主体跨情境一般倾向",
                },
                1,
            ),
            (
                "environment_tool_state",
                "合成机器清单记录：某合成环境仅装有某合成工具",
                {
                    "subject": "主体甲",
                    "predicate": "uses_tool",
                    "object": "某合成工具",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "环境中存在的工具",
                },
                {
                    "anchor_worthy": False,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": False,
                    "source_about_subject": False,
                    "personal_attribute": False,
                    "stable_general": False,
                    "profile_value": False,
                    "anchor_reason": "环境工具清单属于外部环境上下文",
                },
                0,
            ),
            (
                "dated_long_term_responsibility",
                "主体甲自合成年份甲至合成年份乙负责某合成项目甲",
                {
                    "subject": "主体甲",
                    "predicate": "responsible_for",
                    "object": "某合成项目甲",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "来源直接陈述带起止时间的长期职责",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "长期职责及起止时间属于主体持久属性",
                },
                1,
            ),
            (
                "dated_long_term_relationship",
                "主体甲自合成年份甲起与某合成关系方保持某合成关系",
                {
                    "subject": "主体甲",
                    "predicate": "related_to",
                    "object": "某合成关系方",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "来源直接陈述带起始时间的关系",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "长期关系及起始时间属于主体持久属性",
                },
                1,
            ),
            (
                "direct_item",
                "主体甲长期持有某合成物",
                {
                    "subject": "主体甲",
                    "predicate": "holds",
                    "object": "某合成物",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "来源直接陈述长期个人物品",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "来源直接陈述主体长期持有的具体个人物品",
                },
                1,
            ),
            (
                "direct_responsibility",
                "主体甲长期负责某合成职责",
                {
                    "subject": "主体甲",
                    "predicate": "responsible_for",
                    "object": "某合成职责",
                    "category": "任意新维度",
                    "anchor_worthy": True,
                    "anchor_reason": "来源直接陈述长期职责",
                },
                {
                    "anchor_worthy": True,
                    "subject_bound": True,
                    "session_independent": True,
                    "source_direct": True,
                    "source_about_subject": True,
                    "personal_attribute": True,
                    "stable_general": True,
                    "profile_value": True,
                    "anchor_reason": "来源直接陈述主体长期职责",
                },
                1,
            ),
        ]
        for label, source_text, fact, verdict, expected in cases:
            with self.subTest(case=label):
                response = json.dumps(
                    {"facts": [{"id": "0", **verdict}]}, ensure_ascii=False
                )
                db, chat = self._store_with_validator(
                    [fact], response, memory_texts={"m1": source_text}
                )
                prompt = chat.call_args[0][0]
                self.assertIn(source_text, prompt)
                with store.connect(db) as connection:
                    row = connection.execute(
                        "SELECT anchor_worthy FROM memory_edges "
                        "WHERE type='fact' AND predicate=?",
                        (fact["predicate"],),
                    ).fetchone()
                self.assertEqual(row[0], expected, label)

    def test_store_facts_missing_source_fails_closed_without_llm(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        fact = {
            "subject": "合成主体",
            "predicate": "考试成绩",
            "object": "甲等",
            "category": "任意新维度",
            "anchor_worthy": True,
            "anchor_reason": "初次判定为真",
        }
        response = json.dumps(
            {
                "facts": [
                    {
                        "id": "0",
                        "anchor_worthy": True,
                        "subject_bound": True,
                        "session_independent": True,
                        "source_direct": True,
                        "source_about_subject": True,
                        "personal_attribute": True,
                        "stable_general": True,
                        "profile_value": True,
                        "anchor_reason": "模型声称来源直接",
                    }
                ]
            },
            ensure_ascii=False,
        )
        with (
            mock.patch.object(
                anchor_embeddings, "refresh_anchor_embedding", return_value=False
            ),
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                llm_client,
                "chat",
                new=mock.Mock(return_value=response),
            ) as chat,
        ):
            entities.store_facts(
                {"m_missing": {"entities": [], "facts": [fact]}}, db_path=db
            )
        chat.assert_not_called()
        with store.connect(db) as connection:
            row = connection.execute(
                "SELECT anchor_worthy, anchor_reason FROM memory_edges "
                "WHERE type='fact' AND predicate='考试成绩'"
            ).fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(row[1], "")

    def test_validate_sync_splits_large_input_without_truncation(self) -> None:
        long_source = "合成来源记忆直接陈述主体自身状态" * 100
        items = [
            anchor_validation.validation_item(
                str(index),
                {
                    "subject": "合成主体",
                    "predicate": "任意维度",
                    "object": f"值{index}",
                    "anchor_reason": "直接陈述",
                },
                source_text=f"{long_source}{index}",
            )
            for index in range(3)
        ]
        prompts: list[str] = []

        def fake_chat(prompt: str, **kwargs: Any) -> str:
            prompts.append(prompt)
            ids = []
            for line in prompt.splitlines():
                parts = line.split(" | ")
                if len(parts) >= 4 and parts[0].strip().isdigit():
                    ids.append(parts[0].strip())
            return json.dumps(
                {
                    "facts": [
                        {
                            "id": item_id,
                            "anchor_worthy": False,
                            "anchor_reason": "分段验证",
                        }
                        for item_id in ids
                    ]
                },
                ensure_ascii=False,
            )

        with (
            mock.patch.object(anchor_validation, "VALIDATION_PROMPT_BUDGET", 500),
            mock.patch.object(llm_client, "chat", side_effect=fake_chat),
        ):
            verdicts = anchor_validation.validate_sync(items)
        assert verdicts is not None
        self.assertEqual(set(verdicts), {"0", "1", "2"})
        self.assertEqual(len(prompts), 3)
        for index in range(3):
            self.assertTrue(
                any(f"{long_source}{index}" in prompt for prompt in prompts)
            )


class AnchorRejudgeValidationTest(unittest.TestCase):
    def _seed(self, db: str) -> dict[str, Any]:
        anchors.ensure_default_anchors("u", db_path=db, refresh_embedding=False)
        now = "2026-12-17T10:00:00"
        with store.connect(db) as connection:
            self_id = anchor_facts.SELF_ENTITY_ID
            obj_score = entities._ensure_entity(connection, "合成等级", now)
            obj_plan = entities._ensure_entity(connection, "方案甲", now)
            obj_other = entities._ensure_entity(connection, "其他事项", now)
            rows: list[dict[str, Any]] = [
                {
                    "predicate": "评测等级",
                    "to_id": obj_score,
                    "valid_to": None,
                    "worthy": 1,
                    "category": "exam_score_alpha",
                    "reason": "偏好",
                    "source": {
                        "title": "合成主体成绩记录",
                        "context": "个人长期档案",
                        "fact": "合成主体在合成评测中取得甲等成绩",
                    },
                },
                {
                    "predicate": "决定",
                    "to_id": obj_plan,
                    "valid_to": None,
                    "worthy": 1,
                    "category": "task_meta",
                    "reason": "选择",
                    "source": {
                        "title": "合成任务故障排查记录",
                        "context": "任务进展与方案讨论",
                        "fact": "本次任务中决定采用方案甲处理故障",
                    },
                },
                {
                    "predicate": "旧决定",
                    "to_id": obj_plan,
                    "valid_to": "2026-12-18T10:00:00",
                    "worthy": 1,
                    "category": "task_meta",
                    "reason": "旧",
                    "source": {
                        "title": "旧任务记录",
                        "context": "历史任务",
                        "fact": "旧任务中决定采用方案甲",
                    },
                },
                {
                    "predicate": "记录",
                    "to_id": obj_other,
                    "valid_to": None,
                    "worthy": 0,
                    "category": "event",
                    "reason": "一次性",
                    "source": {
                        "title": "事件记录",
                        "context": "一次性事件",
                        "fact": "发生一次性事件",
                    },
                },
            ]
            edge_ids: list[tuple[Any, int]] = []
            for index, row in enumerate(rows, start=1):
                source_id = f"src_{index}"
                source = row["source"]
                connection.execute(
                    "INSERT INTO memory_nodes "
                    "(node_id, layer, type, status, content_hash, title, source_file, "
                    "created_at, updated_at, metadata) VALUES "
                    "(?, 'hot', '', 'active', ?, ?, '', ?, ?, ?)",
                    (
                        source_id,
                        f"hash_{index}",
                        source["title"],
                        now,
                        now,
                        json.dumps(
                            {
                                "context": source["context"],
                                "fact": source["fact"],
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )
                metadata = json.dumps(
                    {
                        "anchor_worthy": bool(row["worthy"]),
                        "anchor_reason": row["reason"],
                        "fact_classified": True,
                        "evidence": [source_id],
                    },
                    ensure_ascii=False,
                )
                connection.execute(
                    "INSERT INTO memory_edges "
                    "(from_id, to_id, type, predicate, weight, created_at, metadata, "
                    "valid_from, valid_to, supports, contradicts, category, slot, "
                    "polarity, confidence, anchor_worthy, anchor_reason, functional) "
                    "VALUES (?, ?, 'fact', ?, 1.0, ?, ?, ?, ?, 1, 0, ?, '', "
                    "'', 0.9, ?, ?, 0)",
                    (
                        self_id,
                        row["to_id"],
                        row["predicate"],
                        now,
                        metadata,
                        now,
                        row["valid_to"],
                        row["category"],
                        row["worthy"],
                        row["reason"],
                    ),
                )
                edge_ids.append((row["predicate"], index))
            connection.commit()
        with store.connect(db) as connection:
            return {
                row[1]: row[0]
                for row in connection.execute(
                    "SELECT edge_id, predicate FROM memory_edges"
                ).fetchall()
            }

    def test_rejudge_filters_active_worthy_and_runs_second_validation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        edge_ids = self._seed(db)
        dry = backfill.run(
            db,
            dry_run=True,
            rejudge_anchors=True,
            anchor="self",
            active_only=True,
            worthy_only=True,
            limit=0,
        )
        self.assertEqual(dry["rejudge_anchors"]["examined"], 2)
        self.assertEqual(dry["rejudge_anchors"]["remaining"], 0)
        calls: list[tuple[str, str]] = []

        async def fake_achat(prompt: str, **kwargs: Any) -> str:
            calls.append((prompt, str(kwargs.get("label", ""))))
            ids: list[str] = []
            for line in prompt.splitlines():
                parts = line.split(" | ")
                if len(parts) >= 4 and parts[0].strip().isdigit():
                    ids.append(parts[0].strip())
            if "validation" in str(kwargs.get("label", "")).lower():
                facts_out: list[dict[str, Any]] = []
                for edge_id in ids:
                    if int(edge_id) == edge_ids["评测等级"]:
                        facts_out.append(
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
                                "anchor_reason": "合成主体自身长期评测等级，脱离当前任务仍成立",
                            }
                        )
                    else:
                        facts_out.append(
                            {
                                "id": edge_id,
                                "anchor_worthy": False,
                                "subject_bound": True,
                                "session_independent": False,
                                "source_direct": False,
                                "anchor_reason": "当前任务的方案决定",
                            }
                        )
                return json.dumps({"facts": facts_out}, ensure_ascii=False)
            return json.dumps(
                {
                    "facts": [
                        {
                            "id": edge_id,
                            "anchor_worthy": True,
                            "anchor_reason": "初次判定为偏好或选择",
                        }
                        for edge_id in ids
                    ]
                },
                ensure_ascii=False,
            )

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=fake_achat)
        ):
            applied = backfill.run(
                db,
                dry_run=False,
                rejudge_anchors=True,
                anchor="self",
                active_only=True,
                worthy_only=True,
                limit=0,
                classify_batch=10,
            )
        self.assertEqual(len(calls), 2)
        validation_prompts = [
            prompt for prompt, label in calls if "validation" in label.lower()
        ]
        self.assertEqual(len(validation_prompts), 1)
        self.assertIn("合成主体在合成评测中取得甲等成绩", validation_prompts[0])
        self.assertIn("合成任务故障排查记录", validation_prompts[0])
        self.assertTrue(applied["backup"])
        self.assertTrue(Path(applied["backup"]).exists())
        backup = sqlite3.connect(applied["backup"])
        try:
            self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            backup.close()
        report = applied["rejudge_anchors"]
        self.assertEqual(report["examined"], 2)
        self.assertEqual(report["judged"], 2)
        self.assertEqual(report["true"], 1)
        self.assertEqual(report["false"], 1)
        self.assertEqual(report["unknown"], 0)
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2], row[3])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason, metadata "
                    "FROM memory_edges"
                ).fetchall()
            }
        self.assertEqual(rows["评测等级"][0], 1)
        self.assertEqual(
            rows["评测等级"][1], "合成主体自身长期评测等级，脱离当前任务仍成立"
        )
        self.assertTrue(json.loads(rows["评测等级"][2]).get("anchor_judged"))
        self.assertEqual(rows["决定"][0], 0)
        self.assertEqual(rows["决定"][1], "当前任务的方案决定")
        self.assertEqual(rows["旧决定"][0], 1)
        self.assertEqual(rows["记录"][0], 0)

    def test_rejudge_classification_failure_clears_old_true_and_metadata(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        self._seed(db)

        async def failing_achat(prompt: str, **kwargs: Any) -> None:
            raise RuntimeError("classification failed")

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=failing_achat)
        ):
            applied = backfill.run(
                db,
                dry_run=False,
                rejudge_anchors=True,
                anchor="self",
                active_only=True,
                worthy_only=True,
                limit=0,
                classify_batch=10,
            )
        report = applied["rejudge_anchors"]
        self.assertEqual(report["examined"], 2)
        self.assertEqual(report["failed"], 2)
        self.assertEqual(report["unknown"], 2)
        self.assertEqual(report["judged"], 0)
        self.assertEqual(report["true"], 0)
        self.assertEqual(report["false"], 0)
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2], row[3])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason, metadata "
                    "FROM memory_edges"
                ).fetchall()
            }
        for predicate in ("评测等级", "决定"):
            self.assertIsNone(rows[predicate][0])
            self.assertEqual(rows[predicate][1], "")
            metadata = json.loads(rows[predicate][2])
            self.assertNotIn("anchor_worthy", metadata)
            self.assertNotIn("anchor_reason", metadata)
            self.assertFalse(metadata.get("anchor_judged"))
        self.assertEqual(rows["旧决定"][0], 1)
        self.assertEqual(rows["记录"][0], 0)

    def test_rejudge_validation_failure_clears_old_true(self) -> None:
        for response in (None, "not-json"):
            with self.subTest(response=response):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                db = os.path.join(tmp.name, "graph.sqlite")
                with store.connect(db) as connection:
                    connection.commit()
                self._seed(db)

                async def fake_achat(prompt: str, **kwargs: Any) -> str | None:
                    ids: list[str] = []
                    for line in prompt.splitlines():
                        parts = line.split(" | ")
                        if len(parts) >= 4 and parts[0].strip().isdigit():
                            ids.append(parts[0].strip())
                    if "validation" in str(kwargs.get("label", "")).lower():
                        return response
                    return json.dumps(
                        {
                            "facts": [
                                {
                                    "id": edge_id,
                                    "anchor_worthy": True,
                                    "anchor_reason": "初次判定为偏好或选择",
                                }
                                for edge_id in ids
                            ]
                        },
                        ensure_ascii=False,
                    )

                with mock.patch.object(
                    backfill.llm_client,
                    "achat",
                    new=mock.AsyncMock(side_effect=fake_achat),
                ):
                    applied = backfill.run(
                        db,
                        dry_run=False,
                        rejudge_anchors=True,
                        anchor="self",
                        active_only=True,
                        worthy_only=True,
                        limit=0,
                        classify_batch=10,
                    )
                report = applied["rejudge_anchors"]
                self.assertEqual(report["examined"], 2)
                self.assertEqual(report["unknown"], 2)
                self.assertEqual(report["judged"], 0)
                self.assertEqual(report["true"], 0)
                self.assertEqual(report["false"], 0)
                with store.connect(db) as connection:
                    rows = {
                        row[0]: (row[1], row[2], row[3])
                        for row in connection.execute(
                            "SELECT predicate, anchor_worthy, anchor_reason, metadata "
                            "FROM memory_edges"
                        ).fetchall()
                    }
                for predicate in ("评测等级", "决定"):
                    self.assertIsNone(rows[predicate][0])
                    self.assertEqual(rows[predicate][1], "")
                    metadata = json.loads(rows[predicate][2])
                    self.assertNotIn("anchor_worthy", metadata)
                    self.assertNotIn("anchor_reason", metadata)
                    self.assertFalse(metadata.get("anchor_judged"))
                self.assertEqual(rows["旧决定"][0], 1)
                self.assertEqual(rows["记录"][0], 0)

    def test_rejudge_missing_source_fails_closed_without_validation(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        self._seed(db)
        with store.connect(db) as connection:
            source_rows = connection.execute(
                "SELECT edge_id, metadata FROM memory_edges "
                "WHERE predicate IN ('评测等级', '决定')"
            ).fetchall()
            for edge_id, raw in source_rows:
                metadata = json.loads(raw)
                metadata["evidence"] = ["missing_source_node"]
                connection.execute(
                    "UPDATE memory_edges SET metadata=? WHERE edge_id=?",
                    (json.dumps(metadata, ensure_ascii=False), edge_id),
                )
            connection.commit()
        calls: list[tuple[str, str]] = []

        async def fake_achat(prompt: str, **kwargs: Any) -> str:
            calls.append((prompt, str(kwargs.get("label", ""))))
            ids = []
            for line in prompt.splitlines():
                parts = line.split(" | ")
                if len(parts) >= 4 and parts[0].strip().isdigit():
                    ids.append(parts[0].strip())
            return json.dumps(
                {
                    "facts": [
                        {
                            "id": edge_id,
                            "anchor_worthy": True,
                            "anchor_reason": "初次判定为真",
                        }
                        for edge_id in ids
                    ]
                },
                ensure_ascii=False,
            )

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=fake_achat)
        ):
            applied = backfill.run(
                db,
                dry_run=False,
                rejudge_anchors=True,
                anchor="self",
                active_only=True,
                worthy_only=True,
                limit=0,
                classify_batch=10,
            )
        self.assertEqual(len(calls), 1)
        self.assertNotIn("validation", calls[0][1].lower())
        report = applied["rejudge_anchors"]
        self.assertEqual(report["examined"], 2)
        self.assertEqual(report["unknown"], 2)
        self.assertEqual(report["judged"], 0)
        self.assertEqual(report["true"], 0)
        self.assertEqual(report["false"], 0)
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2], row[3])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason, metadata "
                    "FROM memory_edges"
                ).fetchall()
            }
        for predicate in ("评测等级", "决定"):
            self.assertIsNone(rows[predicate][0])
            self.assertEqual(rows[predicate][1], "")
            metadata = json.loads(rows[predicate][2])
            self.assertNotIn("anchor_worthy", metadata)
            self.assertNotIn("anchor_reason", metadata)
            self.assertFalse(metadata.get("anchor_judged"))

    def test_rejudge_source_direct_false_rejects_true_verdict(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "graph.sqlite")
        with store.connect(db) as connection:
            connection.commit()
        self._seed(db)

        async def fake_achat(prompt: str, **kwargs: Any) -> str:
            ids: list[str] = []
            for line in prompt.splitlines():
                parts = line.split(" | ")
                if len(parts) >= 4 and parts[0].strip().isdigit():
                    ids.append(parts[0].strip())
            if "validation" in str(kwargs.get("label", "")).lower():
                return json.dumps(
                    {
                        "facts": [
                            {
                                "id": edge_id,
                                "anchor_worthy": True,
                                "subject_bound": True,
                                "session_independent": True,
                                "source_direct": False,
                                "personal_attribute": True,
                                "stable_general": True,
                                "profile_value": True,
                                "anchor_reason": "来源是任务记录附带推断",
                            }
                            for edge_id in ids
                        ]
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "facts": [
                        {
                            "id": edge_id,
                            "anchor_worthy": True,
                            "anchor_reason": "初次判定为真",
                        }
                        for edge_id in ids
                    ]
                },
                ensure_ascii=False,
            )

        with mock.patch.object(
            backfill.llm_client, "achat", new=mock.AsyncMock(side_effect=fake_achat)
        ):
            applied = backfill.run(
                db,
                dry_run=False,
                rejudge_anchors=True,
                anchor="self",
                active_only=True,
                worthy_only=True,
                limit=0,
                classify_batch=10,
            )
        report = applied["rejudge_anchors"]
        self.assertEqual(report["examined"], 2)
        self.assertEqual(report["judged"], 2)
        self.assertEqual(report["true"], 0)
        self.assertEqual(report["false"], 2)
        self.assertEqual(report["unknown"], 0)
        with store.connect(db) as connection:
            rows = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    "SELECT predicate, anchor_worthy, anchor_reason FROM memory_edges"
                ).fetchall()
            }
        for predicate in ("评测等级", "决定"):
            self.assertEqual(rows[predicate][0], 0)
            self.assertIn("来源是任务记录附带推断", rows[predicate][1])


if __name__ == "__main__":
    unittest.main()
