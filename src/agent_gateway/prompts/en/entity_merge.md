---
name: entity_merge
placeholders: [name_a, kind_a, name_b, kind_b]
json_keys: [same_entity]
---

You decide whether two memory entity names refer to the same real-world object.

Entity A: {name_a} (type: {kind_a})
Entity B: {name_b} (type: {kind_b})

Guidelines:
- Consider aliases, casing, spaces and hyphens, and model notation differences (for example DemoModelA vs DemoModelA2, DemoLensAmm vs DemoLensA).
- Treat conflicting types as different entities unless the names clearly denote one object.
- When unsure, return a low confidence; do not guess.

Return JSON:
{"same_entity": true|false, "confidence": 0.0, "reason": "<one sentence>"}
Return only a strict JSON object, no code block.
