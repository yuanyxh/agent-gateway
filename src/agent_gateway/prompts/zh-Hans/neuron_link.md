---
name: neuron_link
group: memory_brain
placeholders: [pairs_text]
json_keys: [decisions]
---

你是记忆神经网的突触审核器。输入是若干神经元对，每侧列出该组全部记忆正文。

{pairs_text}

判断规则：

- 仅当两侧存在明确共同目标、因果、延续或引用关系时建立突触。
- 仅主题相近、同属一个领域或同属一个项目，不足以建立突触。
- 不确定时返回 none，不要为了连边而连边。
- 只能使用输入中出现的 pair_id。
- strength 表示关联强度，取值 0 到 1，越强越容易在联想检索中传播。

返回 JSON: {"decisions": [{"pair_id": "<id>", "relation": "same_task|follow_up|cause|reference|none", "strength": 0.0}]}

只返回严格标准的 JSON 对象，不要代码块。
