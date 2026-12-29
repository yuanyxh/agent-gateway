"""Quality gate for memory facts."""

import contextvars
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.llm import client as llm_client
from agent_gateway.core.log_utils import setup_logging as _log_setup
from agent_gateway.services.summarize.summary_llm import (
    _llm_chat,
)

from agent_gateway.services.summarize.constants import (
    QUALITY_NONTRUNC_PLACEHOLDERS,
    QUALITY_PLACEHOLDER_SUBS,
    QUALITY_TRUNC_PLACEHOLDERS,
    _QUALITY_EMPTY_TITLE,
    _QUALITY_HALF_TRUNC,
    _QUALITY_QUOTE_PAIRS,
)
from agent_gateway.services.summarize import constants as sum_constants


logger = _log_setup("summarize")


def _quality_strip_quoted(text: str) -> str:
    """Remove content inside paired quotes and return the text "outside quotes". Used to exempt placeholder references in meta-discussion."""
    out = text
    for left, right in _QUALITY_QUOTE_PAIRS:
        out = re.sub(
            re.escape(left)
            + r"[^"
            + re.escape(right)
            + r"]{0,200}?"
            + re.escape(right),
            "",
            out,
        )
    return out


def _quality_residual_chars(text: str) -> int:
    """Count of remaining meaningful CJK characters after removing placeholder strings and punctuation/digits/English."""
    t = text.lower()
    for p in QUALITY_PLACEHOLDER_SUBS:
        t = t.replace(p.lower(), "")
    t = re.sub(r"[\s\-*#.。，、：:（）()【】\[\]0-9A-Za-z_`|/\\]+", "", t)
    return len(t)


def _has_cjk(text: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in text)


def _quality_is_cn_short_snapshot(t: str) -> bool:
    """Short CJK clause without sentence punctuation: defer to LLM review, never hard drop."""
    c = "".join(t.split())
    if len(c) >= sum_constants.memory_quality_cn_short_max():
        return False
    if not _has_cjk(t):
        return False
    return not any(mark in t for mark in "。！？!?；;\n")


def _quality_rule_judge(text: str) -> tuple[str, str]:
    """Scheme E v5 rule layer (deterministic, zero LLM): returns (drop/keep/review, reason).

    Core idea: treat the "truncation placeholder" itself as a hard-defect signal, rather
    than using residual information as a weak proxy -- a truncated memory naturally keeps
    a complete prefix -> residual is sufficient -> the old scheme missed it; here, the
    presence of a placeholder string means drop.
    """
    t = text.strip()
    compact = "".join(t.split())
    if len(compact) < sum_constants.memory_quality_min_len():
        return (
            "drop",
            f"too short ({len(compact)}<{sum_constants.memory_quality_min_len()})",
        )
    if _QUALITY_EMPTY_TITLE.match(t):
        return "drop", "empty-value title (no content after the title)"
    if (
        _QUALITY_HALF_TRUNC.search(t)
        and len(compact) < sum_constants.memory_quality_half_max()
    ):
        return "drop", "half-word truncation"
    outside = _quality_strip_quoted(t)
    outside_compact = "".join(outside.split()).lower()
    for p in QUALITY_TRUNC_PLACEHOLDERS:
        if "".join(p.split()).lower() in outside_compact:
            return "drop", f"unquoted truncation placeholder string ({p})"
    compact_all = "".join(t.split()).lower()
    if any(
        "".join(p.split()).lower() in compact_all for p in QUALITY_TRUNC_PLACEHOLDERS
    ):
        return (
            "review",
            "quoted truncation placeholder string (likely meta-discussion, sent to LLM for review)",
        )
    if any(p.lower() in t.lower() for p in QUALITY_NONTRUNC_PLACEHOLDERS):
        if not _has_cjk(t):
            return (
                "keep",
                "placeholder word in non-CJK text (residual metric not applicable)",
            )
        rc = _quality_residual_chars(t)
        if rc < sum_constants.memory_quality_residual_min():
            return (
                "drop",
                f"placeholder word with insufficient residual information ({rc}<{sum_constants.memory_quality_residual_min()})",
            )
        return (
            "keep",
            f"placeholder word but sufficient residual information ({rc} chars)",
        )
    if _quality_is_cn_short_snapshot(t):
        return (
            "review",
            "short CJK clause without sentence punctuation (possibly a state snapshot, sent to LLM for review)",
        )
    return "keep", "passed as normal"


def _quality_llm_judge_once(text: str) -> str:
    """Single LLM quality judgment, returns keep/drop/ERR (parse failure or exception, fail-open)."""
    raw = _llm_chat(
        # The user prefix is a prompt too: it was hardcoded as `f"记忆内容：\n{text}"`,
        # which under English would pair a Chinese prefix with an English system. The
        # system and user each have their own template file (see prompt_loader).
        prompt_loader.prompt("quality_judge_user", text=text),
        temperature=0,
        max_tokens=200,
        system_prompt=prompt_loader.prompt(
            "quality_judge", min_len=str(sum_constants.memory_quality_min_len())
        ),
        retry=llm_client.BACKGROUND_RETRY,
    )
    if not raw:
        return "ERR"
    m = re.search(r'"judge"\s*:\s*"(\w+)"', raw)
    j = m.group(1) if m else ""
    return j if j in ("keep", "drop") else "ERR"


def _quality_llm_review(
    reviews: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """LLM 3-vote review of borderline samples: drop only when all 3 votes are drop, otherwise keep (fail-open).

    Lesson: fail-closed drop permanently harms high-value memories under concurrent
    rate limiting (measured 3/3 ERR); LLM judgment on borderline memories is
    probabilistic, so the most conservative policy avoids false positives, with the
    aggregate layer's retain=false as a backstop.
    """

    def vote(m: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        text = str(m.get("memory") or m.get("content") or "")
        votes = [
            _quality_llm_judge_once(text)
            for _ in range(sum_constants.memory_quality_review_votes())
        ]
        valid = [v for v in votes if v in ("keep", "drop")]
        return m, valid.count("drop") == sum_constants.memory_quality_review_votes()

    contexts = [contextvars.copy_context() for _ in reviews]
    with ThreadPoolExecutor(
        max_workers=sum_constants.memory_quality_llm_threads()
    ) as ex:
        futures = [
            ex.submit(ctx.run, vote, item)
            for ctx, item in zip(contexts, reviews, strict=True)
        ]
        results = [future.result() for future in futures]
    kept = [m for m, is_drop in results if not is_drop]
    dropped = [m for m, is_drop in results if is_drop]
    return kept, dropped


def _filter_memory_quality(memories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Memory input quality gate (Scheme E v5): deterministic drop at the rule layer + LLM 3-vote review of borderline cases.

    Dropped memories are not marked processed -- they keep a chance to be re-evaluated next time.
    """
    kept: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    rule_dropped = 0
    for m in memories:
        text = str(m.get("memory") or m.get("content") or "")
        j, why = _quality_rule_judge(text)
        if j == "drop":
            rule_dropped += 1
            logger.debug(f"quality-gate rule drop: {why} | {text[:50]!r}")
        elif j == "review":
            reviews.append(m)
        else:
            kept.append(m)
    if reviews:
        r_kept, r_dropped = _quality_llm_review(reviews)
        logger.info(
            f"quality-gate LLM review of {len(reviews)} borderline items: drop {len(r_dropped)}, keep {len(r_kept)}"
        )
        kept += r_kept
    if rule_dropped:
        logger.info(f"quality-gate rule layer dropped {rule_dropped} entries")
    return kept
