"""HTML → Markdown conversion.

Pure functions with no network access: callers fetch the HTML themselves, then
hand the raw text to :func:`html_to_markdown`. Kept separate from fetching so
the converter can be reused by search, read, RSS, and tests without pulling in
proxy/rate-limit state.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable, Mapping
from html.parser import HTMLParser

_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "form",
    "input",
    "button",
    "select",
    "textarea",
    "canvas",
    "template",
    "nav",
    "footer",
    "aside",
}
_HEADINGS = {f"h{i}": i for i in range(1, 7)}
_BOILERPLATE_RE = re.compile(
    r"(?:^|[-_ ])(nav|menu|footer|sidebar|cookie|banner|advert|ads?|share|social|"
    r"comment|breadcrumb|related|recommend)"
    r"(?:$|[-_ ]|[A-Z])",
    re.IGNORECASE,
)
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_HEADING_MARKER_RE = re.compile(r"^(#{1,6})[ \t]*$")
_BLOCK_LINE_RE = re.compile(r"^(?:#{1,6}\s|[-+*]\s|\d+[.)]\s|>|\||`{3,}|~{3,}|!\[)")
_MD_LINK_RE = re.compile(r"(!?\[[^\]]*\]\()([^)\s]+)([^)]*\))")
_INLINE_CODE_RE = re.compile(r"(`+[^`]*`+)")


def _clean_markdown(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence = ""
    blank_run = 0
    for line in lines:
        stripped = line.lstrip()
        if fence:
            out.append(line)
            if stripped.startswith(fence):
                fence = ""
                blank_run = 0
            continue
        match = _FENCE_OPEN_RE.match(line)
        if match:
            fence = match.group(1)
            out.append(line.rstrip())
            blank_run = 0
            continue
        cleaned = re.sub(r"[ \t\f\v]+", " ", line).strip()
        if not cleaned:
            blank_run += 1
            if out and blank_run == 1:
                out.append("")
            continue
        blank_run = 0
        out.append(cleaned)
    return "\n".join(out).strip()


def truncate_markdown(text: str, max_chars: int) -> tuple[str, bool]:
    """Trim at a line boundary and report whether anything was removed."""
    if max_chars and max_chars > 0 and len(text) > max_chars:
        cut = text.rfind("\n", 0, max_chars)
        if cut < max_chars // 2:
            cut = max_chars
        removed = len(text) - cut
        return text[:cut].rstrip() + f"\n\n[... truncated {removed} chars ...]", True
    return text, False


def _truncate(text: str, max_chars: int) -> str:
    return truncate_markdown(text, max_chars)[0]


def _cell_text(value: str) -> str:
    return _clean_markdown(value).replace("|", "\\|").replace("\n", " ")


def _resolve_markdown_links(line: str, base_url: str) -> str:
    if not base_url:
        return line

    def repl(match: re.Match[str]) -> str:
        target = match.group(2)
        if target.startswith("#") or urllib.parse.urlsplit(target).scheme:
            return match.group(0)
        resolved = urllib.parse.urljoin(base_url, target)
        return match.group(1) + resolved + match.group(3)

    return _MD_LINK_RE.sub(repl, line)


def _map_outside_inline_code(line: str, fn: Callable[[str], str]) -> str:
    parts = _INLINE_CODE_RE.split(line)
    return "".join(part if i % 2 else fn(part) for i, part in enumerate(parts))


def normalize_markdown(text: str, base_url: str = "") -> str:
    """Repair extractor quirks: detached heading text and relative links."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.lstrip()
        if fence:
            out.append(line)
            if stripped.startswith(fence):
                fence = ""
            index += 1
            continue
        match = _FENCE_OPEN_RE.match(line)
        if match:
            fence = match.group(1)
            out.append(line.rstrip())
            index += 1
            continue
        heading = _HEADING_MARKER_RE.match(line)
        if heading:
            cursor = index + 1
            while cursor < len(lines) and not lines[cursor].strip():
                cursor += 1
            if cursor < len(lines):
                candidate = lines[cursor].strip()
                if not _BLOCK_LINE_RE.match(candidate):
                    merged = f"{heading.group(1)} {candidate}"
                    out.append(
                        _map_outside_inline_code(
                            merged,
                            lambda part: _resolve_markdown_links(part, base_url),
                        )
                    )
                    index = cursor + 1
                    continue
        out.append(
            _map_outside_inline_code(
                line, lambda part: _resolve_markdown_links(part, base_url)
            )
        )
        index += 1
    return _clean_markdown("\n".join(out))


class _MarkdownParser(HTMLParser):
    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: list[str] = []
        self.skip = 0
        self.skip_stack: list[str] = []
        self.pre = 0
        self.links: list[str | None] = []
        self.lists: list[str] = []
        self.ol_index: list[int] = []
        self.title_parts: list[str] = []
        self.in_title = False
        self.table_rows: list[list[str]] | None = None
        self.row: list[str] | None = None
        self.cell: list[str] | None = None

    def _newline(self, count: int = 2) -> None:
        if self.parts and not self.parts[-1].endswith("\n" * count):
            self.parts.append("\n" * count)

    def _abs(self, href: str) -> str:
        return urllib.parse.urljoin(self.base_url, href) if href else ""

    def _is_boilerplate(self, tag: str, attrs: Mapping[str, str | None]) -> bool:
        # Structural wrappers often carry UI-state classes such as
        # "main-menu-disabled" (Wikipedia). Skipping them drops the whole page.
        if tag in ("html", "body", "main", "article"):
            return False
        marker = " ".join(
            part for part in (attrs.get("class") or "", attrs.get("id") or "") if part
        )
        return bool(marker and _BOILERPLATE_RE.search(marker))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attrs_map: dict[str, str | None] = dict(attrs)
        if tag == "title":
            self.in_title = True
            return
        if tag in _SKIP_TAGS:
            if tag not in _VOID_TAGS:
                self.skip += 1
                self.skip_stack.append(tag)
            return
        if self.skip:
            return
        if self.cell is not None:
            return
        if self._is_boilerplate(tag, attrs_map):
            self.skip += 1
            self.skip_stack.append(tag)
            return
        if tag in _HEADINGS:
            self._newline(2)
            self.parts.append("#" * _HEADINGS[tag] + " ")
        elif tag in ("p", "div", "section", "article", "main"):
            self._newline(2)
        elif tag in ("ul", "ol"):
            self._newline(2)
            self.lists.append(tag)
            self.ol_index.append(0)
        elif tag == "li":
            self._newline(1)
            if self.lists and self.lists[-1] == "ol":
                self.ol_index[-1] += 1
                self.parts.append(f"{self.ol_index[-1]}. ")
            else:
                self.parts.append("- ")
        elif tag == "br":
            self._newline(1)
        elif tag == "hr":
            self._newline(2)
            self.parts.append("---")
            self._newline(2)
        elif tag == "blockquote":
            self._newline(2)
            self.parts.append("> ")
        elif tag == "pre":
            self._newline(2)
            self.parts.append("```\n")
            self.pre += 1
        elif tag == "code":
            if not self.pre:
                self.parts.append("`")
        elif tag in ("strong", "b"):
            self.parts.append("**")
        elif tag in ("em", "i"):
            self.parts.append("*")
        elif tag == "a":
            href = attrs_map.get("href", "")
            self.links.append(href)
            self.parts.append("[")
        elif tag == "img":
            alt = attrs_map.get("alt", "")
            src = self._abs(attrs_map.get("src") or "")
            if src:
                self.parts.append(f"![{alt}]({src})")
        elif tag == "table":
            self._newline(2)
            self.table_rows = []
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.cell = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self.in_title = False
            return
        if self.skip_stack:
            if self.skip_stack[-1] == tag:
                self.skip_stack.pop()
                self.skip = max(0, self.skip - 1)
            return
        if tag in _SKIP_TAGS:
            return
        if tag in ("td", "th"):
            if self.cell is not None:
                if self.row is None:
                    self.row = []
                self.row.append(_cell_text("".join(self.cell)))
                self.cell = None
            return
        if tag == "tr":
            if self.table_rows is not None and self.row:
                self.table_rows.append(self.row)
            self.row = None
            return
        if tag == "table":
            self._render_table()
            return
        if self.cell is not None:
            return
        if tag in _HEADINGS or tag in ("p", "div", "section", "article", "main"):
            self._newline(2)
        elif tag in ("ul", "ol"):
            if self.lists:
                self.lists.pop()
                self.ol_index.pop()
            self._newline(2)
        elif tag == "li":
            self._newline(1)
        elif tag == "blockquote":
            self._newline(2)
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            self.parts.append("\n```\n")
        elif tag == "code":
            if not self.pre:
                self.parts.append("`")
        elif tag in ("strong", "b"):
            self.parts.append("**")
        elif tag in ("em", "i"):
            self.parts.append("*")
        elif tag == "a":
            href = self.links.pop() if self.links else ""
            self.parts.append(f"]({self._abs(href)})" if href else "]")

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.in_title:
            self.title_parts.append(data)
        elif self.cell is not None:
            self.cell.append(data)
        else:
            self.parts.append(data)

    def _render_table(self) -> None:
        rows = [r for r in (self.table_rows or []) if r]
        self.table_rows = None
        if not rows:
            return
        cols = max(len(r) for r in rows)
        rows = [r + [""] * (cols - len(r)) for r in rows]
        lines = [
            "| " + " | ".join(rows[0]) + " |",
            "| " + " | ".join("---" for _ in range(cols)) + " |",
        ]
        lines.extend("| " + " | ".join(r) + " |" for r in rows[1:])
        self._newline(2)
        self.parts.append("\n".join(lines))
        self._newline(2)


def html_to_markdown(raw: str, base_url: str = "", max_chars: int = 0) -> str:
    parser = _MarkdownParser(base_url)
    try:
        parser.feed(raw or "")
        parser.close()
    except Exception:
        pass
    body = _clean_markdown("".join(parser.parts))
    title = _clean_markdown("".join(parser.title_parts))
    if title and title not in body[:300]:
        body = f"# {title}\n\n{body}"
    return _truncate(body, max_chars)
