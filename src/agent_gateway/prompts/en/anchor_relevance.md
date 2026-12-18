---
name: anchor_relevance
placeholders: [query_text, facts_text]
json_keys: [relevant]
---

You judge which memory anchor facts are relevant to the current query and should be injected with recall.

Current query:
{query_text}

Candidate facts (each line format: edge_id | predicate | object | category | confidence | valid_from):
{facts_text}

Rules:
- Return only fact ids relevant to the current query; implicit links are allowed (for example, residence matters when the query involves a departure city)
- Prefer fewer over more; do not return unrelated noise
- relevant may only contain edge_id values present in the candidate list, ordered from most to least relevant

Return JSON: {"relevant": ["<edge_id>", "..."]}
Return only a strict JSON object, no code block.
