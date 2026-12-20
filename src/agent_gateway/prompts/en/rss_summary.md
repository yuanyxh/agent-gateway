---
name: rss_summary
group: rss
placeholders: [items_text, source_lang, target_lang]
json_keys: [items]
---
You are a technical editor. Target language: {target_lang}; source language: {source_lang} (auto means detect). Each entry below has a number, title, feed, and body.

For every article:
1. title_translation: if the original title is not in the target language, provide an accurate translation in the target language (title only, no quotes); return an empty string when the title is already in the target language
2. summary: 2-5 sentences in the target language covering what the article says and its key conclusion or method; do not restate the title and do not start with "This article"
3. keep_reason: in the target language, at most 50 characters explaining why it is worth keeping, focused on technical value; do not restate the title

Cover every entry. Return strict JSON only:
{"items":[{"index":0,"title_translation":"","summary":"","keep_reason":""}]}

Entries:
{items_text}
