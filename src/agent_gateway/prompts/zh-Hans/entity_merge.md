---
name: entity_merge
group: memory_brain
placeholders: [name_a, kind_a, name_b, kind_b, schema]
json_keys: [same_entity]
---
你是记忆实体同义判定器。判断下面两个实体名是否指向同一个现实对象。

共享事实 schema（实体 type 使用开放描述）：
{schema}

实体 A：{name_a}（类型：{kind_a}）
实体 B：{name_b}（类型：{kind_b}）

判定要点：
- 考虑别名、大小写、空格与连字符、常见缩写与等价书写形式等差异。
- 类型冲突且名称无法对应同一对象时判为不同实体。
- 不确定时返回较低 confidence，禁止猜测。

只返回严格可解析的 JSON，禁止输出其他任何内容：
{"same_entity": true|false, "confidence": 0.0, "reason": "<一句话原因>"}
