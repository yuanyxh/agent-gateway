"""Single-shot text summarization on top of the shared LLM client."""

from __future__ import annotations

from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.llm import client as llm_client

MAX_INPUT_CHARS = 50_000
DEFAULT_MAX_TOKENS = 600


def summarize_text(
    text: str, instruction: str = "", max_tokens: int = DEFAULT_MAX_TOKENS
) -> dict[str, Any]:
    """Summarize `text`; returns `{ok, summary, chars, input_truncated}` or an error."""
    body = (text or "").strip()
    if not body:
        return {"ok": False, "error": "text is required"}
    truncated = len(body) > MAX_INPUT_CHARS
    style = (instruction or "").strip() or prompt_loader.prompt(
        "summarize_default_instruction"
    )
    summary = llm_client.chat(
        prompt_loader.prompt(
            "summarize_text", instruction=style, content=body[:MAX_INPUT_CHARS]
        ),
        max_tokens=max(64, min(int(max_tokens), 4000)),
        label="summarize",
    )
    if summary is None:
        return {"ok": False, "error": "llm_unavailable"}
    result = summary.strip()
    return {
        "ok": True,
        "summary": result,
        "chars": len(result),
        "input_truncated": truncated,
    }
