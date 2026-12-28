"""Extract the action under review from a Claude classifier request body."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from agent_gateway.services.classifier.models import ActionInput

_TRANSCRIPT_TAG = "<transcript>"
_TRANSCRIPT_END = "</transcript>"


def _message_texts(body: Mapping[str, object]) -> list[str]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if (
                    isinstance(block, Mapping)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    parts.append(str(block.get("text")))
            if parts:
                texts.append("".join(parts))
    return texts


def _transcript_lines(text: str) -> list[str]:
    start = text.rfind(_TRANSCRIPT_TAG)
    if start < 0:
        return []
    tail = text[start + len(_TRANSCRIPT_TAG) :]
    end = tail.rfind(_TRANSCRIPT_END)
    if end >= 0:
        tail = tail[:end]
    return tail.splitlines()


def extract_action(body: Mapping[str, object]) -> ActionInput | None:
    """Return the last non-user transcript entry as the action under review.

    Malformed JSON-looking transcript lines fail closed instead of falling back
    to an earlier action.
    """
    texts = _message_texts(body)
    if not texts:
        return None
    latest: ActionInput | None = None
    for text in texts:
        for line in _transcript_lines(text):
            stripped = line.strip()
            if not stripped:
                continue
            if not stripped.startswith("{"):
                continue
            try:
                parsed: object = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                return None
            if not isinstance(parsed, dict) or len(parsed) != 1:
                return None
            key, value = next(iter(parsed.items()))
            if not isinstance(key, str):
                return None
            if key == "user":
                continue
            entry_text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False)
            )
            latest = ActionInput(tool=key, text=entry_text)
    return latest


def transcript_tail(body: Mapping[str, object], limit: int) -> Sequence[str]:
    """Return the last ``limit`` raw transcript lines, for prompt rewriting."""
    texts = _message_texts(body)
    if not texts:
        return ()
    for text in reversed(texts):
        lines = _transcript_lines(text)
        if lines:
            return tuple(lines[-limit:])
    return ()
