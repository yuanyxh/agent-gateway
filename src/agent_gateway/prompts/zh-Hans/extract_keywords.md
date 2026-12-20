---
name: extract_keywords
group: memory_summary
placeholders: [SUMMARY_KEYWORD_COUNT, topic, facts, SEARCH_MIN_TOKEN_LEN]
json_keys: []
---
从以下记忆主题中提炼 3-{SUMMARY_KEYWORD_COUNT} 个用于检索知识库的关键词。

主题：{topic}
相关事实：
{facts}

要求：
1. 名词性关键词：具体实体、对象、领域术语与主题中心词
2. 每个关键词不少于 {SEARCH_MIN_TOKEN_LEN} 字符
3. 避免空泛高频词与仅表示任务动作的泛化词，不要固定套用某个领域的词表
4. 用具体词而非描述句
5. 数量 3-{SUMMARY_KEYWORD_COUNT} 个

返回 JSON：{"keywords": ["关键词1", "关键词2", ...]}
只返回严格标准的 JSON 对象，不要代码块包裹。