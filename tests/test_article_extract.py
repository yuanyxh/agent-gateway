import unittest
from unittest.mock import patch

from agent_gateway.services.markdown import article

BODY = (
    "<html><body><nav>导航菜单</nav><article><p>"
    + "正文内容。" * 60
    + "</p></article></body></html>"
)


class ArticleExtractTest(unittest.TestCase):
    def test_uses_extractor_when_it_returns_text(self) -> None:
        text = "# 标题\n\n" + "正文" * 120
        with patch.object(article, "_extract", lambda *a, **k: text):
            out = article.extract_article(BODY)
        self.assertTrue(out.startswith("# 标题"))

    def test_requests_links_from_extractor(self) -> None:
        seen = {}

        def fake(*args: object, **kwargs: object) -> str:
            seen.update(kwargs)
            return "# 标题\n\n" + "正文" * 120

        with patch.object(article, "_extract", fake):
            article.extract_article(BODY)
        self.assertTrue(seen.get("include_links"))

    def test_falls_back_when_extractor_returns_short_text(self) -> None:
        with patch.object(article, "_extract", lambda *a, **k: "短"):
            out = article.extract_article(BODY)
        self.assertIn("正文内容", out)
        self.assertNotIn("导航菜单", out)

    def test_falls_back_when_extractor_raises(self) -> None:
        def boom(*a: object, **k: object) -> None:
            raise RuntimeError("extract failed")

        with patch.object(article, "_extract", boom):
            out = article.extract_article(BODY)
        self.assertIn("正文内容", out)

    def test_fallback_is_logged_with_raw_length(self) -> None:
        def boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("boom")

        cases = {
            "unavailable": None,
            "short": lambda *a, **k: "短",
            "error": boom,
        }
        for name, extractor in cases.items():
            with self.subTest(name=name):
                with patch.object(article, "_extract", extractor):
                    with self.assertLogs(article.logger, level="WARNING") as logs:
                        article.extract_article(BODY)
                text = "\n".join(logs.output)
                self.assertIn("falling back to full-page conversion", text)
                self.assertIn(f"raw_chars={len(BODY)}", text)

    def test_prepends_html_title_when_extract_has_no_heading(self) -> None:
        raw = "<html><head><title>页面标题</title></head><body>x</body></html>"
        with patch.object(article, "_extract", lambda *a, **k: "正文" * 120):
            out = article.extract_article(raw)
        self.assertTrue(out.startswith("# 页面标题"))

    def test_keeps_existing_heading(self) -> None:
        raw = "<html><head><title>页面标题</title></head><body>x</body></html>"
        text = "# 已有标题\n\n" + "正文" * 120
        with patch.object(article, "_extract", lambda *a, **k: text):
            out = article.extract_article(raw)
        self.assertTrue(out.startswith("# 已有标题"))
        self.assertNotIn("页面标题", out)

    def test_truncates_extracted_text(self) -> None:
        with patch.object(article, "_extract", lambda *a, **k: "x" * 5000):
            out = article.extract_article(BODY, max_chars=3000)
        self.assertIn("truncated", out)
        self.assertLess(len(out), 5000)

    def test_normalizes_detached_headings_and_relative_links(self) -> None:
        extracted = (
            "# \n\t\t\n\t\n\t\tDetached Heading\n\n"
            "See [Guide](/guide/start) and ![Logo](/assets/logo.png).\n\n"
            + "Body text. "
            * 30
        )
        with patch.object(article, "_extract", lambda *a, **k: extracted):
            out = article.extract_article(
                BODY, base_url="https://example.com/blog/post"
            )
        self.assertIn("# Detached Heading", out)
        self.assertNotIn("\t", out)
        self.assertIn("(https://example.com/guide/start)", out)
        self.assertIn("(https://example.com/assets/logo.png)", out)


if __name__ == "__main__":
    unittest.main()
