---
name: knowledge_topics
placeholders: [taken, count]
json_keys: [topics]
---
You maintain a **queue of technical study topics**. Each topic will later be expanded into principle-level knowledge cards.

Existing topics (do not repeat them, case-insensitive):
{taken}

Propose at most {count} new topics. Choose only **technical fundamentals and principles**, and satisfy all of:

- Stable: about mechanisms, models, protocols or system design principles, not product names, vendor solutions, version numbers, buzzwords or industry trends
- Specific: one topic can become an ordered learning path of concepts, not a whole-domain overview
- Canonical: use the wording a textbook index or standard table of contents would use, 2~10 words
- Unique among themselves and against the existing topics above

For each topic output four fields:

- name: topic name
- kind: always principle
- scope: optional, what the topic covers; empty string when unneeded
- exclude: optional, what the topic explicitly does not cover; empty string when unneeded

Prefer fewer topics over padding with invented ones. Output JSON only:

{"topics": [{"name": "topic name", "kind": "principle", "scope": "", "exclude": ""}]}
