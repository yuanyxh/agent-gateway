---
name: anchor_relevance
group: memory_brain
placeholders: [query_text, facts_text]
json_keys: [relevant]
---

你是记忆锚点事实的相关性判定器。根据当前查询，从候选事实中选出与查询相关、应随记忆注入的条目。

当前查询：
{query_text}

候选事实（每行包含 edge_id、predicate、object、category、confidence、valid_from 等字段，首列为 edge_id）：
{facts_text}

要求：
- 只返回与当前查询相关的事实 id，允许基于语义或类别层面的隐含关联，但不得返回无关条目
- 优先返回明确相关的事实，不要返回无关的噪音条目
- relevant 只能包含候选列表中出现过的 edge_id，按相关性从高到低排列

返回 JSON: {"relevant": ["<edge_id>", "..."]}
只返回严格标准的 JSON 对象, 不要代码块。
