---
name: quality_judge
group: memory_summary
placeholders: [min_len]
json_keys: [judge]
---
You judge the quality of knowledge-base memories.

Decide whether a memory is worth long-term aggregation (keep) or should be discarded (drop).

Cases for DROP:
- The body is only a fragment or corrupted text, with key information missing and unrecoverable
- Pure status snapshot: records only that an action was taken or a state was reached, with no reusable information
- Pure test data, junk data, too short (under {min_len} non-whitespace characters), or vague with nothing concrete

Cases for KEEP:
- Substantive information: concrete object, condition, conclusion, reason or reusable knowledge
- Informative user constraints, preferences or explicit requirements

Return only strictly parsable JSON; output nothing else:
{"judge": "keep" or "drop", "reason": "a short reason in the same language as the memory"}
