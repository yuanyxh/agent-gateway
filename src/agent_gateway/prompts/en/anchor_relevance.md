---
name: anchor_relevance
group: memory_brain
placeholders: [query_text, facts_text]
json_keys: [relevant]
---
You judge which memory anchor facts are relevant to the current query and should be injected with recall.

Current query:
{query_text}

Candidate facts (each line includes edge_id, predicate, object, category, confidence, valid_from and related fields; edge_id is first):
{facts_text}

Rules:
- Return only fact ids relevant to the current query; implicit semantic or category-level links are allowed, but returning unrelated entries is forbidden
- Prefer clearly relevant facts; returning unrelated noise is forbidden
- relevant may only contain edge_id values present in the candidate list, ordered from most to least relevant

Return only strictly parsable JSON; output nothing else: {"relevant": ["<edge_id>", "..."]}
