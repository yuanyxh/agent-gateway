"""Term coverage and snippet extraction for lexical arms."""

from __future__ import annotations


def term_coverage(text: str, needles: list[str]) -> float:
    if not needles:
        return 0.0
    lowered = text.lower()
    return sum(1 for needle in needles if needle in lowered) / len(needles)
