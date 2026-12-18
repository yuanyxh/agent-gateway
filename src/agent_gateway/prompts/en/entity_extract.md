---
name: entity_extract
placeholders: [memories_text]
json_keys: [memories]
---

You extract entities and facts from memory records. Each record starts with its [id].

{memories_text}

Extract entities and facts for every record. Use only what the text explicitly states; do not infer and do not translate names.

Return JSON:
{"memories": [{"id": "<original id>", "entities": [{"name": "<canonical full name>", "type": "person|place|food|organization|concept|other", "aliases": ["<short name or alias>"]}], "facts": [{"subject": "<entity name>", "predicate": "<short verb or relation>", "object": "<entity name or value>", "category": "profile|relation|preference|device|task_meta|technical|other", "slot": "residence|spouse|birthday|employer|occupation|camera|lens|preference|", "polarity": "positive|negative|neutral", "confidence": 0.0}]}]}

Rules:
- Every record must appear in the output; use empty arrays when nothing is found
- Use canonical full entity names; aliases list short names, English names, model abbreviations or other common spellings (e.g. DemoModelA2)
- Only extract facts the text explicitly states; consultations, comparisons, recommendations, plans and hypotheticals must never become ownership/usage/purchase facts
- Tasks and consultations that must be recorded use category task_meta; technical and config statements use technical; neither belongs to profile
- Negations must use polarity=negative (e.g. "does not eat", "does not own")
- slot may only use values from the controlled enum; residence, spouse, birthday, employer, occupation and camera are single-value slots; use an empty string when unsure
- Use category other when unsure; confidence is between 0.0 and 1.0
- Use short English snake_case predicates or stable predicates from the source text; prefer the entity names listed for that record in subject and object
Return only a strict JSON object, no code block.
