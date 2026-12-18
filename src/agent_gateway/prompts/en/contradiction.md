---
name: contradiction
placeholders: [items_text, content]
json_keys: [relation]
---

You are a memory consistency checker. Decide the relationship between the "new memory" and the "existing memories" below.

Existing memories:
{items_text}

New memory:
{content}

Decide the relation type and return JSON:
- "contradiction": the new memory factually contradicts one of the existing memories (including negation, replacement or correction)
- "supplement": the new memory adds to or refines an existing memory; the two can coexist
- "duplicate": the new memory heavily duplicates an existing memory; merging is suggested
- "unrelated": completely different subjects

Also extract the durable semantic layer from the new memory:
- "entities": named entities as {"name", "type", "aliases"}; type is one of person, project, system, file, concept, place, organization; use canonical full names and include short names or model abbreviations in aliases
- "facts": subject-predicate-object triples as {"subject", "predicate", "object", "category", "slot", "polarity", "confidence"}, only when the memory explicitly states a stable fact
- Fact extraction follows the entity extraction rules: only explicit statements; consultations, comparisons, recommendations, plans and hypotheticals must not become ownership/usage facts; task meta statements use task_meta, technical statements use technical, neither belongs to profile; negations use polarity=negative
- category is one of profile, relation, preference, device, task_meta, technical, other; slot is one of residence, spouse, birthday, employer, occupation, camera, lens, preference or an empty string; when unsure use category other and an empty slot

Return JSON: {"relation": "<type>", "reason": "<one-sentence reason>", "conflicting_id": "<id of the conflicting memory, only for contradiction>", "entities": [...], "facts": [...]}
Return a strict JSON object only, not wrapped in a code block.
