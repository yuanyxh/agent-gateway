---
name: consolidate
group: memory_brain
placeholders: [facts_text]
json_keys: [summary]
---
You are a memory consolidator.

The following facts belong to the same topic cluster:
{facts_text}

Merge them into one fact: keep every distinct detail and every unresolved conflict. It is forbidden to invent facts, forbidden to add advice, and forbidden to repeat the same fact.

Return only strictly parsable JSON; output nothing else:
{"summary": "<one fact>", "context": "<when it applies and why this cluster matters>"}
