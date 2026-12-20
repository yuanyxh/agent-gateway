---
name: extract_keywords
group: memory_summary
placeholders: [SUMMARY_KEYWORD_COUNT, topic, facts, SEARCH_MIN_TOKEN_LEN]
json_keys: []
---
Extract 3-{SUMMARY_KEYWORD_COUNT} keywords for searching the knowledge base from the memory topic below.

Topic: {topic}
Related facts:
{facts}

Requirements:
1. Noun-form keywords: concrete entities, objects, domain terms and the central term of the topic
2. Each keyword is at least {SEARCH_MIN_TOKEN_LEN} characters long
3. Vague high-frequency words and generic action words are forbidden; hardcoding a single domain's vocabulary is forbidden
4. Use concrete terms, not descriptive sentences
5. Between 3 and {SUMMARY_KEYWORD_COUNT} keywords

Return only strictly parsable JSON; output nothing else:
{"keywords": ["keyword1", "keyword2", ...]}
