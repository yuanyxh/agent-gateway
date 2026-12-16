---
name: quality_score
placeholders: [title, source, dimensions_text, signals_text, reason_language, content]
json_keys: [category, types, dimensions, reasons]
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

Content category (category, pick one):
- text: text-dominant articles, blogs, news, tutorials or interviews.
- media: content dominated by video, audio or images.
- document: content dominated by a standalone document such as a PDF, whitepaper, spec, manual or slide deck.
- other: pages that fit none of the above, such as code repositories, tool pages or listing pages.

Content types (types, array, multiple allowed; return [] when none match):
- personal_narrative: personal narrative, personal experience or opinion essay
- statistics_only: pure statistics, survey results or data overview
- release_announcement: version release announcement or standalone release notes/changelog
- advertisement: advertisement, sponsorship, promotion or hiring
- tool_showcase: pure tool or project showcase or self-promotion
- duplicate: verbatim or near-verbatim reposted content (not different articles covering the same event)
- outdated: visibly outdated content
- shallow: shallow content without technical detail
- policy_advocacy: policy advocacy, petition or open letter
- institutional_statement: institutional statement, position paper or declaration
- product_launch: model or product launch, availability or open-source release
- podcast_episode: podcast episode list or episode page
- security_roundup: routine security update roundup or vulnerability roundup
- dataset_release: dataset release or benchmark dataset announcement
- opinion_roundup: opinion roundup or curated viewpoints

Title (context only): {title}
Source (context only): {source}
Body:
{content}

Output JSON:
{"category":"text","types":[],"dimensions":{"dimension_name":0},"reasons":["..."]}
