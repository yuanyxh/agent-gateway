import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.quality import config as quality_config  # noqa: E402
from agent_gateway.services.quality import engines  # noqa: E402
from agent_gateway.services.quality import service  # noqa: E402
from agent_gateway.services.quality.store import QualityStore  # noqa: E402
from agent_gateway.services.quality.types import EngineResult  # noqa: E402


class FakeLLM:
    name = "llm"

    def __init__(self, fn):
        self.fn = fn
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    def evaluate(self, inp, profile, cfg, *, timeout):
        with self.lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            return self.fn(inp, timeout)
        finally:
            with self.lock:
                self.active -= 1


class QualityServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "quality.sqlite")
        self.cfg = quality_config.QualityConfig(
            enabled=True,
            db_path=self.db_path,
            pipeline=("rules", "llm"),
            profiles={"default": quality_config.default_profile()},
            llm=quality_config.LlmConfig(
                timeout=5.0,
                max_tokens=512,
                concurrency=2,
                max_attempts=2,
                circuit_threshold=2,
                circuit_cooldown=30.0,
            ),
            rules=quality_config.RuleConfig(min_chars=200),
            cache=quality_config.CacheConfig(
                enabled=True, ttl_days=30, max_entries=100
            ),
            observe=quality_config.ObserveConfig(stats_retention_days=30),
        )
        service.reset_state()
        self.config_patch = mock.patch.object(
            service.quality_config, "load_quality_config", return_value=self.cfg
        )
        self.config_patch.start()

    def tearDown(self):
        self.config_patch.stop()
        service.reset_state()
        self.tmp.cleanup()

    def _patch_engines(self, fake):
        rule = engines.RuleEngine()
        return mock.patch.object(service, "resolve_engines", return_value=[rule, fake])

    def test_empty_text_rejected_without_engine(self):
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=80)
        )
        with self._patch_engines(fake):
            result = service.score_text("   ")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "empty_text")
        self.assertEqual(fake.calls, 0)

    def test_short_text_short_circuits_without_llm(self):
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=80)
        )
        with self._patch_engines(fake):
            result = service.score_text("short body")
        self.assertTrue(result["ok"])
        self.assertEqual(result["score"], 0.0)
        self.assertEqual(result["engine"], "rules")
        self.assertEqual(result["signals"], ["too_short"])
        self.assertEqual(fake.calls, 0)

    def test_successful_score_is_cached(self):
        long_text = "meaningful " * 40
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(
                engine="llm",
                ok=True,
                score=80.0,
                dimensions=[{"name": "depth", "score": 80.0, "weight": 1.0}],
                reasons=["solid"],
                category="media",
                types=["release_announcement"],
            )
        )
        with self._patch_engines(fake):
            first = service.score_text(long_text, item_id="a")
            second = service.score_text(long_text, item_id="b")
        self.assertTrue(first["ok"])
        self.assertEqual(first["category"], "media")
        self.assertEqual(first["types"], ["release_announcement"])
        self.assertFalse(first["cached"])
        self.assertTrue(second["ok"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["category"], "media")
        self.assertEqual(second["types"], ["release_announcement"])
        self.assertEqual(fake.calls, 1)
        self.assertEqual(second["id"], "b")

    def test_cache_key_includes_reason_language_title_and_source(self):
        long_text = "meaningful " * 40
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=80.0)
        )
        with self._patch_engines(fake):
            service.score_text(long_text, reason_language="zh", title="t", source="s")
            service.score_text(long_text, reason_language="en", title="t", source="s")
            service.score_text(long_text, reason_language="en", title="t2", source="s")
        self.assertEqual(fake.calls, 3)

    def test_cache_key_includes_prompt_fingerprint(self):
        long_text = "meaningful " * 40
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=80.0)
        )
        tpl = mock.Mock()
        with (
            self._patch_engines(fake),
            mock.patch.object(service, "prompt_template", return_value=tpl),
        ):
            tpl.text = "prompt-a"
            service.score_text(long_text)
            tpl.text = "prompt-b"
            service.score_text(long_text)
        self.assertEqual(fake.calls, 2)

    def test_cache_key_includes_truncated_hint(self):
        long_text = "meaningful " * 40
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=80.0)
        )
        with self._patch_engines(fake):
            service.score_batch([{"id": "a", "text": long_text}], timeout=30)
            service.score_batch(
                [{"id": "b", "text": long_text, "truncated": True}], timeout=30
            )
        self.assertEqual(fake.calls, 2)

    def test_batch_truncated_hint_reaches_engine_and_result(self):
        seen = []

        def fn(inp, timeout):
            seen.append(inp.signals)
            return EngineResult(
                engine="llm",
                ok=True,
                score=70.0,
                reasons=["ok"],
                deduction="missing depth",
                category="text",
                types=[],
            )

        fake = FakeLLM(fn)
        items = [{"id": "0", "text": "good text " * 60, "truncated": True}]
        with self._patch_engines(fake):
            response = service.score_batch(items, timeout=30)
        result = response["results"][0]
        self.assertTrue(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["deduction"], "missing depth")
        self.assertIn("truncated", seen[0])
        self.assertIn("truncated", result["signals"])

    def test_global_concurrency_limit_across_batches(self):
        def fn(inp, timeout):
            time.sleep(0.05)
            return EngineResult(engine="llm", ok=True, score=70.0)

        fake = FakeLLM(fn)
        items = [{"id": str(i), "text": "good text " * 60} for i in range(4)]
        results = []

        def run_batch():
            results.append(service.score_batch(items, timeout=30, concurrency=4))

        with self._patch_engines(fake):
            threads = [threading.Thread(target=run_batch) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(results), 2)
        self.assertLessEqual(fake.max_active, self.cfg.llm.concurrency)

    def test_batch_isolates_failures_and_bounds_concurrency(self):
        def fn(inp, timeout):
            time.sleep(0.02)
            if "FAIL" in inp.text:
                return EngineResult(
                    engine="llm", ok=False, error_code="invalid_response"
                )
            return EngineResult(engine="llm", ok=True, score=75.0, reasons=["ok"])

        fake = FakeLLM(fn)
        items = [
            {"id": str(i), "text": ("FAIL " if i == 2 else "good ") + "word " * 100}
            for i in range(5)
        ]
        with self._patch_engines(fake):
            payload = service.score_batch(items, timeout=30)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["results"]), 5)
        self.assertEqual(
            [r["id"] for r in payload["results"]], ["0", "1", "2", "3", "4"]
        )
        self.assertEqual(payload["stats"]["ok"], 4)
        self.assertEqual(payload["stats"]["failed"], 1)
        self.assertLessEqual(fake.max_active, 2)

    def test_batch_deadline_marks_remaining_items(self):
        def fn(inp, timeout):
            time.sleep(0.2)
            return EngineResult(engine="llm", ok=True, score=70.0)

        fake = FakeLLM(fn)
        items = [{"id": str(i), "text": "good text " * 60} for i in range(4)]
        with (
            mock.patch.object(service.quality_config, "MIN_BATCH_TIMEOUT", 0.05),
            self._patch_engines(fake),
        ):
            payload = service.score_batch(items, timeout=0.05, concurrency=1)
        codes = [r.get("error_code") for r in payload["results"]]
        self.assertIn("deadline_exceeded", codes)

    def test_circuit_breaker_opens_after_failures(self):
        def fn(inp, timeout):
            return EngineResult(engine="llm", ok=False, error_code="llm_unavailable")

        fake = FakeLLM(fn)
        cfg = quality_config.QualityConfig(
            enabled=True,
            db_path=self.db_path,
            profiles={"default": quality_config.default_profile()},
            llm=quality_config.LlmConfig(circuit_threshold=2, circuit_cooldown=30.0),
            rules=quality_config.RuleConfig(min_chars=200),
            cache=quality_config.CacheConfig(enabled=False),
        )
        with (
            mock.patch.object(
                service.quality_config, "load_quality_config", return_value=cfg
            ),
            self._patch_engines(fake),
        ):
            service.score_text(("a" * 500) + "1")
            service.score_text(("a" * 500) + "2")
            third = service.score_text(("a" * 500) + "3")
        self.assertFalse(third["ok"])
        self.assertEqual(third["error_code"], "circuit_open")
        self.assertEqual(fake.calls, 2)

    def test_store_failure_does_not_break_scoring(self):
        long_text = "meaningful " * 40
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=66.0)
        )
        with (
            self._patch_engines(fake),
            mock.patch.object(QualityStore, "cache_get", side_effect=RuntimeError("x")),
            mock.patch.object(QualityStore, "cache_put", side_effect=RuntimeError("x")),
            mock.patch.object(
                QualityStore, "record_event", side_effect=RuntimeError("x")
            ),
        ):
            result = service.score_text(long_text)
        self.assertTrue(result["ok"])
        self.assertEqual(result["score"], 66.0)

    def test_batch_validation_errors(self):
        empty = service.score_batch([])
        self.assertEqual(empty["error_code"], "empty_items")
        too_many = service.score_batch([{"text": "x"} for _ in range(51)])
        self.assertEqual(too_many["error_code"], "too_many_items")
        huge = service.score_batch(
            [{"text": "x" * 60001} for _ in range(11)], max_chars=60000
        )
        self.assertEqual(huge["error_code"], "too_many_chars")
        unknown = service.score_batch([{"text": "x"}], profile="missing")
        self.assertEqual(unknown["error_code"], "unknown_profile")

    def test_batch_char_limit_uses_clipped_lengths(self):
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(engine="llm", ok=True, score=70.0)
        )
        items = [{"id": str(i), "text": "x" * 60000} for i in range(20)]
        with self._patch_engines(fake):
            payload = service.score_batch(items, max_chars=12000, timeout=30)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["stats"]["ok"], 20)

    def test_store_locked_is_not_renamed_as_corrupt(self):
        from agent_gateway.services.quality import store as store_module

        path = Path(self.tmp.name) / "locked.sqlite"
        path.write_bytes(b"placeholder")
        store = QualityStore(str(path))
        with mock.patch.object(
            store_module.sqlite3,
            "connect",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertFalse(store.healthy())
        self.assertTrue(path.exists())
        self.assertIn("locked", store.last_error or "")
        corrupt = list(path.parent.glob("locked.sqlite.corrupt-*"))
        self.assertEqual(corrupt, [])
        store.close()

    def test_stats_reports_counts_scores_and_latency(self):
        long_text = "meaningful " * 40
        fake = FakeLLM(
            lambda inp, timeout: EngineResult(
                engine="llm",
                ok=True,
                score=88.0,
                dimensions=[{"name": "depth", "score": 90.0, "weight": 1.0}],
            )
        )
        with self._patch_engines(fake):
            service.score_text(long_text)
        stats = service.stats(days=7)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["score_buckets"]["80-100"], 1)
        self.assertIsNotNone(stats["avg_score"])
        self.assertIn("depth", stats["dimensions"])
        health = service.health_snapshot()
        self.assertTrue(health["store_ok"])
        self.assertEqual(health["circuit_open"], [])


if __name__ == "__main__":
    unittest.main()
