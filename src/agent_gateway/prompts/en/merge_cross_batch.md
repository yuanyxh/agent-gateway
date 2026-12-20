---
name: merge_cross_batch
group: memory_summary
placeholders: [entries]
json_keys: [groups]
---
These are memory groups produced by batched aggregation; topics may repeat across batches. Consolidate groups whose `topic` is the same or similar into one.

Memory groups:
{entries}

Requirements: after merging, `facts` is ordered chronologically (earliest first); when a topic evolved across batches, keep the evolution and the date markers on key milestones.

Return only strictly parsable JSON; output nothing else:
{"groups": [{"topic": "merged topic", "facts": "complete merged fact text, ordered chronologically", "tags": ["tag"], "retain": true}]}
