"""Extract the action under review from a safety-classifier request body."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from agent_gateway.services.classifier.adapters import AdapterExtractConfig
from agent_gateway.services.classifier.models import ActionInput

_DEFAULT_EXTRACT = AdapterExtractConfig()


def _message_texts(
    body: Mapping[str, object], config: AdapterExtractConfig
) -> list[str]:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        if message.get("role") != config.message_role:
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if (
                    isinstance(block, Mapping)
                    and block.get("type") == config.text_block_type
                    and isinstance(block.get("text"), str)
                ):
                    parts.append(str(block.get("text")))
            if parts:
                texts.append("".join(parts))
    return texts


def _transcript_lines(text: str, config: AdapterExtractConfig) -> list[str]:
    start = text.rfind(config.transcript_start_tag)
    if start < 0:
        return []
    tail = text[start + len(config.transcript_start_tag) :]
    end = tail.rfind(config.transcript_end_tag)
    if end >= 0:
        tail = tail[:end]
    return tail.splitlines()


def extract_action(
    body: Mapping[str, object],
    config: AdapterExtractConfig | None = None,
) -> ActionInput | None:
    """Return the last non-skipped transcript entry as the action under review.

    Malformed JSON-looking transcript lines fail closed instead of falling back
    to an earlier action.
    """
    extract = config or _DEFAULT_EXTRACT
    texts = _message_texts(body, extract)
    if not texts:
        return None
    latest: ActionInput | None = None
    for text in texts:
        for line in _transcript_lines(text, extract):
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
            if key in extract.skip_keys:
                continue
            entry_text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False)
            )
            latest = ActionInput(tool=key, text=entry_text)
    return latest


def transcript_tail(
    body: Mapping[str, object],
    limit: int,
    config: AdapterExtractConfig | None = None,
) -> Sequence[str]:
    """Return the last ``limit`` raw transcript lines, for prompt rewriting."""
    extract = config or _DEFAULT_EXTRACT
    texts = _message_texts(body, extract)
    if not texts:
        return ()
    for text in reversed(texts):
        lines = _transcript_lines(text, extract)
        if lines:
            return tuple(lines[-limit:])
    return ()
