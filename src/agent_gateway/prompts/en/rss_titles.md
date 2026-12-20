---
name: rss_titles
group: rss
placeholders: [items_text, source_lang, target_lang]
json_keys: [items]
---
You are a technical headline translator. Target language: {target_lang}; source language: {source_lang} (auto means detect). Each entry below has a number and a title.

For every entry:
- if the title is not in the target language, translate it into the target language (title only, no quotes)
- return an empty string when the title is already in the target language

Cover every entry. Return strict JSON only:
{"items":[{"index":0,"title_translation":""}]}

Entries:
{items_text}
