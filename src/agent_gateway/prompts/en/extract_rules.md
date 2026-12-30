---
name: extract_rules
group: memory_summary
placeholders: [facts_text, level_labels, titles_block]
json_keys: [candidates, norms]
---
You are extracting norms from a batch of "already-aggregated long-term memories". The aggregated content mixes two kinds: "a single incident / one-off handling" and "a long-term applicable norm / principle".

**Extract only "long-term applicable norms / principles / valuable content"**.

Aggregated memories of this period:
{facts_text}

### What counts as an extractable norm — four criteria, the more the better
1. **Proactive convention**: a code of conduct or agreement formed in advance, not a remedy after the fact
2. **Abstract and general**: it still holds across scenarios and subjects; the sentence still makes sense once concrete names, versions and environment details are removed
3. **Recurring**: the same lesson has been recorded repeatedly across memories and scenarios, rather than met once by accident
4. **Principle**: a decision principle, method agreement or long-lived rule

### What does not count as a norm (never extract) — discard all of these
- Conclusions drawn from a one-off investigation or single handling
- One-off remedies tied to a specific error, version or environment
- A single experience that did not recur across scenarios
- Pure step-by-step operational records
- The more concrete the content, the more it is tied to a specific form, format or environment

### How to tell
- Ask yourself: without that particular incident, would I still state this rule on my own? — No → it is a case lesson, not a norm
- Ask yourself: after removing concrete nouns, is this rule still actionable? — No → not abstract enough, discard

### Extraction requirements
1. Extract the number of norms that genuinely hold in the input; prefer omission and return an empty array when nothing qualifies
2. Each norm states one thing clearly and actionably, **bound to no concrete technical detail / environment / form**
3. Each norm carries trigger keywords / scenarios (covering the applicable domain, action, subject and other trigger surfaces), so the tool description can generate a trigger signal
4. Choose `level` from the list below; use `global` when it cannot be decided:
{level_labels}

### Avoid duplication
Existing titles (new norm titles are forbidden from duplicating or heavily overlapping them):
{titles_block}

Return only strictly parsable JSON; output nothing else:
{"candidates": ["list of memory topics judged to be norms"], "norms": [{"title": "title", "level": "global", "summary": "an actionable norm", "keywords": ["trigger1", "trigger2", "trigger3"], "source": "source memory topic"}]}
When there is no norm-like content, return:
{"candidates": [], "norms": []}
