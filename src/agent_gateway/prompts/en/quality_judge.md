---
name: quality_judge
placeholders: [min_len]
json_keys: [judge]
---
You judge the quality of knowledge-base memories. For a given memory, decide whether it is worth keeping for LLM aggregation (keep) or should be discarded (drop).

Cases for DROP:
- The body is a truncation placeholder or a broken sentence, with core conclusions, paths, parameters, interfaces or causes missing and unrecoverable
- Pure status snapshot: records only that an action was taken or a state was reached, with no technical parameters, decision conditions, conclusions or root causes
- Pure test data, junk data, too short (under {min_len} non-whitespace characters), or vague with nothing concrete

Cases for KEEP:
- Concrete technical information: specific files / components / parameters / decision conditions / conclusions / root causes
- Meta-discussion of the quality gate, truncation, auditing, or the repair mechanism itself, as long as it carries concrete content
- Records with information value: user constraints, preferences, explicit requirements

Key distinction:
- The body discusses a truncation or incompleteness problem and carries intact information → KEEP
- The body is itself only a truncation placeholder with no recoverable information → DROP

Output JSON only: {"judge": "keep" or "drop", "reason": "a one-sentence reason"}
