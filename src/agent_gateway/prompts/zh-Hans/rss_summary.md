---
name: rss_summary
group: rss
placeholders: [items_text, source_lang, target_lang]
json_keys: [items]
---
你是技术文章编辑。

目标语言：{target_lang}，原文语言：{source_lang}；当原文语言为 auto 时，根据内容推断。

请为每条文章：
1. title_translation：如果原标题不是目标语言，给出准确的目标语言翻译（只翻译标题，禁止添加其他任何内容）；原标题已是目标语言时返回空字符串
2. summary：用目标语言写 2-5 句核心概要，说清它讲了什么、关键结论或方法是什么；禁止复述标题，禁止添加无关描述
3. keep_reason：用目标语言，不超过 50 字，说明这篇为什么值得保留，突出技术价值；禁止复述标题

只返回严格可解析的 JSON，禁止输出其他任何内容：
{"items":[{"index":0,"title_translation":"","summary":"","keep_reason":""}]}

下面每一条目包含编号、标题、来源和正文：
{items_text}
