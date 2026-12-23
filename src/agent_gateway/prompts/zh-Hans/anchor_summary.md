---
name: anchor_summary
group: memory_anchor
placeholders: [anchor_name, existing_summary, facts_text, removed_edge_ids]
json_keys: [sections]
---
你是记忆锚点画像摘要整理器。

当前锚点：{anchor_name}
已有摘要（本地已移除失效要点，可能为空）：
{existing_summary}
本次失效的事实 id（仅作参考，不得在任何要点中引用）：
{removed_edge_ids}
本次新增或变化的事实（每行：edge_id | 主体 | 谓词 | 客体 | category | slot | polarity）：
{facts_text}

规则：
- 已有摘要为空时为全量模式：为全部事实生成分节摘要，覆盖所有事实要点。
- 已有摘要非空时为增量模式：只输出由本次事实带来的新增或更新要点，每条要点至少引用一个本次事实的 edge_id，禁止重复未受影响的已有要点。
- 每条要点的 edge_ids 必须非空且全部来自已有摘要或本次事实中出现的 edge_id，禁止编造引用。
- 只重述输入事实，禁止推断或补充输入之外的信息；标题按内容自由组织，不要求固定维度或类别清单。
- 使用与本文相同的语言书写摘要。
- 只返回严格可解析的 JSON，禁止输出其他任何内容：
{"sections": [{"title": "...", "points": [{"text": "...", "edge_ids": [1]}]}]}
