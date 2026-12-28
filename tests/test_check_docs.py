import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

_ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "check_docs", _ROOT / "scripts" / "check_docs.py"
)
assert _SPEC is not None and _SPEC.loader is not None
check_docs: ModuleType = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check_docs)


class CheckDocsInternalFieldsTest(unittest.TestCase):
    def test_rejects_internal_field_in_human_doc(self) -> None:
        errors = check_docs._internal_field_violations(
            "docs/zh/guides/operations.md",
            "请求预览字段 `input_preview` 会保留。\n",
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("input_preview", errors[0])
        self.assertIn("DOC-20", errors[0])

    def test_allows_public_tool_config_and_prompt_identifiers(self) -> None:
        text = (
            "工具 `recall` 接受 `include_archived`；配置 `search.engines.bing.min_interval`；"
            "提示词 `quality_score` 返回 `type_checks` 与 `type_hits`。\n"
        )
        self.assertEqual(
            check_docs._internal_field_violations("docs/zh/guides/memory.md", text),
            [],
        )

    def test_skips_paths_and_filenames_by_shape(self) -> None:
        text = (
            "备份 `<GATEWAY_HOME>/summarize_last_run` 与 `data/memory_sync.sqlite`。\n"
        )
        self.assertEqual(
            check_docs._internal_field_violations("docs/zh/guides/operations.md", text),
            [],
        )

    def test_reference_allows_public_api_fields_but_rejects_internal_storage(
        self,
    ) -> None:
        public = check_docs._internal_field_violations(
            "docs/zh/reference/rest-api.md",
            "响应包含 `hot_ready` 与 `scope_ids`。\n",
        )
        self.assertEqual(public, [])
        internal = check_docs._internal_field_violations(
            "docs/zh/reference/rest-api.md",
            "存储字段 `memory_projection_scan_seen` 不应出现在参考页。\n",
        )
        self.assertEqual(len(internal), 1)
        self.assertIn("DOC-20", internal[0])

    def test_rejects_response_field_list_even_without_underscores(self) -> None:
        zh_errors = check_docs._response_field_list_violations(
            "docs/zh/guides/retrieval.md",
            "状态返回 `running`、`done`、`total` 与 `error`。\n",
        )
        self.assertEqual(len(zh_errors), 1)
        self.assertIn("DOC-20", zh_errors[0])
        en_errors = check_docs._response_field_list_violations(
            "docs/en/guides/mcp.md",
            "The response returns `success`, `layer`, and `status`.\n",
        )
        self.assertEqual(len(en_errors), 1)
        self.assertIn("DOC-20", en_errors[0])

    def test_response_field_list_rule_allows_single_header_and_reference(self) -> None:
        header = check_docs._response_field_list_violations(
            "docs/zh/troubleshooting.md",
            "响应带 `Retry-After` 头，按提示退避重试。\n",
        )
        self.assertEqual(header, [])
        reference = check_docs._response_field_list_violations(
            "docs/zh/reference/rest-api.md",
            "响应包含 `queue`、`size` 与 `dropped`。\n",
        )
        self.assertEqual(reference, [])
        fenced = check_docs._response_field_list_violations(
            "docs/zh/guides/operations.md",
            '```json\n{"response returns": "`queue`, `size`"}\n```\n',
        )
        self.assertEqual(fenced, [])

    def test_cleaned_guides_do_not_regress_to_field_lists(self) -> None:
        anchors = (_ROOT / "docs/zh/guides/memory-anchors.md").read_text()
        anchors_en = (_ROOT / "docs/en/guides/memory-anchors.md").read_text()
        self.assertNotIn("`queue`（`size`", anchors)
        self.assertNotIn("`queue` (`size`", anchors_en)
        retrieval = (_ROOT / "docs/zh/guides/retrieval.md").read_text()
        retrieval_en = (_ROOT / "docs/en/guides/retrieval.md").read_text()
        self.assertNotIn("状态返回 `running`", retrieval)
        self.assertNotIn("Status returns `running`", retrieval_en)
        scheduler = (_ROOT / "docs/zh/guides/scheduler-and-summarize.md").read_text()
        scheduler_en = (_ROOT / "docs/en/guides/scheduler-and-summarize.md").read_text()
        self.assertNotIn("REFINE_STATS", scheduler)
        self.assertNotIn("REFINE_STATS", scheduler_en)
        mcp = (_ROOT / "docs/zh/guides/mcp.md").read_text()
        mcp_en = (_ROOT / "docs/en/guides/mcp.md").read_text()
        self.assertNotIn("返回 `success`", mcp)
        self.assertNotIn("returns `success`", mcp_en)

    def test_public_identifiers_are_derived_from_contracts(self) -> None:
        allowed = check_docs._public_identifiers()
        self.assertIn("recall", allowed)
        self.assertIn("include_archived", allowed)
        self.assertIn("quality_score", allowed)
        self.assertIn("min_interval", allowed)
        self.assertIn("allowed_write_prefixes", allowed)
        self.assertIn("has_option", allowed)
        self.assertNotIn("input_preview", allowed)


if __name__ == "__main__":
    unittest.main()
