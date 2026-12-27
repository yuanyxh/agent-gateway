---
name: contradiction
group: memory_brain
placeholders: [items_text, content]
json_keys: [relations]
---
你是记忆一致性判定器。下面给出「已有记忆」与一条「新记忆」，逐条判断新记忆相对每条已有记忆的关系。

已有记忆：
{items_text}

新记忆：
{content}

对每条已有记忆选择一种关系：
- supersedes：新记忆明确陈述了当前状态或变更，使该已有记忆不再成立（如被移除、删除、替换、改名、废弃、状态改变、旧状态被新状态取代）。方向是旧的过时，仅用于新记忆确凿更新的情形。
- contradiction：新记忆与已有记忆在事实上互不相容，且不能判断哪条更新。
- duplicate：新记忆与已有记忆表达同一事实或高度重复。
- supplement：新记忆补充或细化已有记忆，两者可以共存。
- unrelated：主题不同或仅有表面关联。

判定原则：
- 只有新记忆明确断言当前有效状态、或明确说明旧状态已结束/被替换时才用 supersedes；仅仅相关、补充细节、讨论或者引用旧记忆都不是 supersedes。
- 不确定时选择更保守的关系（supplement 或 unrelated），不要猜测。
- confidence 为 0 到 1 的小数，表示你对该关系的确定程度；reason 为一句简短理由。
- 每个候选 id 必须恰好出现在结果中一次，id 原样返回；不要输出候选之外的 id。

只返回严格可解析的 JSON，禁止输出其他任何内容：
{"relations": [{"id": "<已有记忆的 ID>", "relation": "supersedes|contradiction|duplicate|supplement|unrelated", "confidence": 0.0, "reason": "..."}]}
