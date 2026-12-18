---
name: fact_classify
placeholders: [facts_text]
json_keys: [facts]
---

你是记忆事实分类器。下面每条事实以 id 开头，包含主语、谓词、客体。

{facts_text}

为每条事实判定 category、slot、polarity、confidence。

受控枚举：
- category: profile（用户本人稳定身份/常住/生日/职业）, relation（人际关系）, preference（偏好与厌恶）, device（设备与工具）, task_meta（任务、咨询、计划、临时状态）, technical（技术/配置/代码类）, other（无法归类）
- slot: residence, spouse, birthday, employer, occupation, camera, lens, preference, 空字符串（不匹配时留空）
- polarity: positive, negative, neutral（否定句如"不吃/没有/不再"必须为 negative）

要求：
- 咨询、比较、推荐、假设、计划类语句归 task_meta，不得归为 profile 或 device
- 无法确定时 category 归 other、slot 留空，不要猜测
- confidence 取 0.0 到 1.0，表示分类把握程度

返回 JSON:
{"facts": [{"id": "<edge_id>", "category": "...", "slot": "...", "polarity": "positive|negative|neutral", "confidence": 0.0}]}
只返回严格标准的 JSON 对象, 不要代码块。
