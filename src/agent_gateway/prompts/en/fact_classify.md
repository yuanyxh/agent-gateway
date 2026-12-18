---
name: fact_classify
placeholders: [facts_text]
json_keys: [facts]
---

You classify stored memory facts. Each line starts with an id and lists subject, predicate and object.

{facts_text}

Assign category, slot, polarity and confidence to every fact.

Controlled enums:
- category: profile (stable identity, residence, birthday, occupation), relation (personal relationships), preference (likes and dislikes), device (devices and tools), task_meta (tasks, consultations, plans, temporary states), technical (technical/config/code facts), other (unclassifiable)
- slot: residence, spouse, birthday, employer, occupation, camera, lens, preference, or an empty string when none applies
- polarity: positive, negative, neutral (negations such as "does not eat" or "no longer" must be negative)

Rules:
- Consultations, comparisons, recommendations, hypotheticals and plans belong to task_meta, never profile or device
- When unsure use category other and an empty slot; do not guess
- confidence is between 0.0 and 1.0 and reflects classification certainty

Return JSON:
{"facts": [{"id": "<edge_id>", "category": "...", "slot": "...", "polarity": "positive|negative|neutral", "confidence": 0.0}]}
Return only a strict JSON object, no code block.
