---
name: gen_merge
group: memory_summary
placeholders: [topic, facts, target, context]
json_keys: [action]
---
将以下记忆事实补充到已有知识笔记中（追加新信息）。

待沉淀主题：{topic}
相关事实：
{facts}

目标笔记：{target}
目标笔记相关段落（按与事实相关度选取，非全文件）：
{context}

### 要求

1. **严格基于相关事实写作**：只使用其中出现的信息，禁止编造
2. **只写已有内容未覆盖的新增信息**：已有内容已写过的细节不要重复
3. **时间线演进**：与已有内容构成先后演进时标注日期，保留变化过程
4. **内容冲突时**：以事实为准，注明与旧结论的差异
5. 篇幅由事实信息量决定，事实密度优先，不要空泛扩写
6. 正文不需要 # 标题行（脚本会写）
7. **修正旧结论时**：若本次内容否定了旧段结论（supersedes 语义），"supersedes" 置 true；仅补充新信息置 false
8. **无增量判定（重要）**：先对比「相关事实」与「目标笔记相关段落」。若相关事实的全部要点已被既有内容覆盖、本次无实质新增信息 → 返回 {"action": "no_increment", "reason": "简述哪些内容已存在"}。仅当存在未被覆盖的新增信息时才正常返回；不确定时视为有增量（宁保留勿丢失）

返回 JSON：{"action": "merge", "title": "本节标题", "content": "Markdown 正文", "supersedes": true 或 false}
或无增量时：{"action": "no_increment", "reason": "重复点简述"}
只返回严格标准的 JSON 对象，不要代码块包裹。
