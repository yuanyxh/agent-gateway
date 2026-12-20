---
name: entity_merge
group: memory_brain
placeholders: [name_a, kind_a, name_b, kind_b, schema]
json_keys: [same_entity]
---
You decide whether two memory entity names refer to the same real-world object.

Shared fact schema (entity type uses an open descriptor):
{schema}

Entity A: {name_a} (type: {kind_a})
Entity B: {name_b} (type: {kind_b})

Guidelines:
- Consider aliases, casing, spaces and hyphens, common abbreviations and equivalent notations.
- Treat conflicting types as different entities unless the names clearly denote one object.
- When unsure, return a low confidence; guessing is forbidden.

Return only strictly parsable JSON; output nothing else:
{"same_entity": true|false, "confidence": 0.0, "reason": "<one sentence>"}
