---
name: anchor_summary
group: memory_anchor
placeholders: [anchor_name, existing_summary, facts_text, removed_edge_ids]
json_keys: [sections]
---
You organize the profile summary for a memory anchor.

Current anchor: {anchor_name}
Existing summary (invalid points already removed locally; may be empty):
{existing_summary}
Fact ids invalidated in this update (reference only; never cite them in any point):
{removed_edge_ids}
New or changed facts (one per line: edge_id | subject | predicate | object | category | slot | polarity):
{facts_text}

Rules:
- When the existing summary is empty, run in full mode: produce sectioned summary points covering all facts.
- When the existing summary is non-empty, run in incremental mode: output only new or updated points caused by the facts above; each point must cite at least one edge_id from the facts above; do not repeat unaffected existing points.
- Every point's edge_ids must be non-empty and all come from the existing summary or the facts above; never fabricate citations.
- Only restate the input facts; do not infer or add information beyond the input. Organize titles freely; no fixed dimension or category list is required.
- Write the summary in the same language as this prompt.
- Return only strictly parseable JSON and nothing else:
{"sections": [{"title": "...", "points": [{"text": "...", "edge_ids": [1]}]}]}
