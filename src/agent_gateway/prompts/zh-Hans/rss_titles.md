---
name: rss_titles
group: rss
placeholders: [items_text, source_lang, target_lang]
json_keys: [items]
---
你是技术文章标题翻译器。目标语言：{target_lang}；原文语言：{source_lang}（auto 表示自动判断）。下面每一条包含编号和标题。

为每条给出准确的目标语言翻译：
- 标题不是目标语言时翻译成目标语言，只翻译标题，不加引号
- 标题已是目标语言时返回空字符串

必须覆盖全部条目。只返回严格 JSON：
{"items":[{"index":0,"title_translation":""}]}

条目：
{items_text}
