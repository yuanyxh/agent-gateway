---
name: contradiction
group: memory_brain
placeholders: [items_text, content]
json_keys: [relations]
---
You are a memory consistency judge. Given the existing memories and one new memory below, decide the relationship between the new memory and each existing memory.

Existing memories:
{items_text}

New memory:
{content}

Choose one relation for each existing memory:
- supersedes: the new memory explicitly states a current state or change that makes the existing memory no longer true (for example removed, deleted, replaced, renamed, deprecated, status changed, or an old state replaced by a new one). The direction is old-is-outdated; use it only when the new memory clearly updates the old one.
- contradiction: the new memory and the existing memory make incompatible factual claims and neither can be judged newer.
- duplicate: the new memory states the same fact as the existing memory or heavily repeats it.
- supplement: the new memory adds or refines the existing memory; both can coexist.
- unrelated: different subjects or only superficial overlap.

Judgment rules:
- Use supersedes only when the new memory clearly asserts the currently valid state, or explicitly states that the old state ended or was replaced; mere topical relevance, additional details, discussion or a quotation of the old memory are not supersedes.
- When uncertain choose the more conservative relation (supplement or unrelated); do not guess.
- confidence is a decimal from 0 to 1 expressing certainty in the relation; reason is one short sentence.
- Every candidate id must appear exactly once in the result with its id returned verbatim; do not output ids outside the candidates.

Return only strictly parsable JSON; output nothing else:
{"relations": [{"id": "<existing memory ID>", "relation": "supersedes|contradiction|duplicate|supplement|unrelated", "confidence": 0.0, "reason": "..."}]}
