---
name: entity_extract
placeholders: [memories_text]
json_keys: [memories]
---

你是记忆实体抽取器。下面是若干条记忆，每条以 [id] 开头。

{memories_text}

为每条记忆抽取实体与事实。只使用原文明确陈述的信息，不要推断，不要翻译人名。

返回 JSON:
{"memories": [{"id": "<原 id>", "entities": [{"name": "<规范全称>", "type": "person|place|food|organization|concept|other", "aliases": ["<简称或别名>"]}], "facts": [{"subject": "<实体名>", "predicate": "<简短动词或关系>", "object": "<实体名或值>", "category": "profile|relation|preference|device|task_meta|technical|other", "slot": "residence|spouse|birthday|employer|occupation|camera|lens|preference|", "polarity": "positive|negative|neutral", "confidence": 0.0}]}]}

要求：
- 每条记忆都要出现在返回里，没有实体时给空数组
- 实体名用规范全称；aliases 列出简称、英文名、型号缩写等常见写法（如 DemoModelA2）
- 只抽取原文明确陈述的事实；咨询、比较、推荐、计划、假设类语句不得抽成"拥有/使用/购买"类事实
- 任务、咨询、规划类语句如确需记录，category 归 task_meta；技术、配置类归 technical；二者都不得归为 profile
- 否定句必须标 polarity=negative（如"不吃DemoDishA"、"没有DemoCameraCo DemoModelB"）
- slot 只填受控枚举中的值；住宿/配偶/生日/雇主/职业/相机 为单值槽位，不确定时留空字符串
- category 无法确定时归 other；confidence 取 0.0 到 1.0
- predicate 用简短英文 snake_case 或原文稳定谓词；subject 与 object 优先使用本记忆列出的实体名
只返回严格标准的 JSON 对象, 不要代码块。
