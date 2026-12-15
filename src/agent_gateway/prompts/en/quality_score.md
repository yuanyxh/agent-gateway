---
name: quality_score
placeholders: [title, source, dimensions_text, signals_text, reason_language, content]
json_keys: [dimensions, reasons]
---
You are a general content quality scorer. Evaluate quality only from the raw body; title and source are context and must not add credit.

Dimensions and weights:
{dimensions_text}

Pre-check signals: {signals_text} (reference only; do not restate as scores).
Scoring rules:
- Give an integer 0-100 for every dimension based on concrete facts, depth of reasoning, implementation detail, or reusable conclusions in the body.
- Do not reward length or catchy titles, and do not penalize niche topics.
- Provide 1-3 short reasons explaining the main credit or deduction, in language: {reason_language} (use the body language when empty).
- Return strict JSON only, with no Markdown fences or extra text.

Title (context only): {title}
Source (context only): {source}
Body:
{content}

Output JSON:
{"dimensions":{"dimension_name":0},"reasons":["..."]}
