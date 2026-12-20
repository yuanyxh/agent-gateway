---
name: quality_score
group: quality
placeholders: [title, source, dimensions_text, signals_text, reason_language, filter_types, content]
json_keys: [kind, category, form, gates, evidence, type_checks, type_hits, dimensions, reasons, deduction]
---
You are a general content quality discriminator. Every judgment must come from concrete content in the raw body; title and source are background only and must not add credit or cause filtering. Do not conclude without supporting evidence in the body.

Dimensions and weights:
{dimensions_text}

Pre-check signals: {signals_text} (reference only; do not restate as scores). If the signals indicate the body was truncated or only an excerpt was provided, score only the content present, never deduct for missing content, and never list truncation or excerption itself as a deduction.

Step 1 Content form
kind (pick one):
- article: a standalone article whose main value is its own body.
- digest: an index page, link roundup, issue page or collection whose main body is many links to other articles; applies to any publishing cadence.

category (pick one):
- text: text-dominant articles, blogs, tutorials or interviews with independent analysis or information value.
- media: content dominated by video, audio or images.
- document: content dominated by a standalone document such as a PDF, whitepaper, spec, manual or slide deck.
- other: non-article pages such as code repository homepages or READMEs, PR/issue pages, tool or product homepages, index or link-list pages, changelogs, progress records or result lists.

form (pick one; judge from body structure, not from title or source):
- article: a standalone exposition, analysis, tutorial, experience report, review, research report or commentary whose body is mainly the author's own reasoning, method, data or implementation detail.
- announcement: release notes, changelogs, product/model/feature launches, partnership/funding/policy/event announcements, press releases or marketing copy; promotional write-ups centered on introducing a specific product, service, brand or company (launch, upgrade, selling points, pricing, configuration or reasons to buy), including advertorials and review-style promotion, even when mixed with industry analysis or technical parameters.
- reference: code repository homepage/README, documentation, manual, API reference, installation or usage instructions, or product homepage whose body is mainly installation, usage, configuration, entries or reference material.
- news_brief: news reporting or event relay centered on what happened, a timeline and reactions, without the author's own analysis or reusable method.
- aggregation: roundups, collections, opinion digests, podcast episode lists or news briefs.
- other: any other non-article page.
Notes: a README, repository homepage or project description remains reference even if it has benchmark data, tables or a long introduction, as long as the body is mainly project description and usage; release notes remain announcement even if long and detailed; when the main purpose is promoting a specific product, service or brand and industry analysis only serves as backdrop, it is still announcement.

Step 2 Quality gates (booleans; true only with verbatim body evidence):
- analysis: the body contains the author's own analysis, reasoning, argument or judgment rather than merely stating facts, features or steps.
- mechanism: the body explains mechanisms, causes, trade-offs, constraints, principles or failure modes, not just what it is or how to do it.
- evidence: the body provides concrete data, experiments, cases, code details, references or verifiable facts supporting the claims.
- value: the body provides transferable methods, conclusions, design experience, troubleshooting approaches, judgment criteria or lessons that readers can reuse beyond this article.

Evidence requirement:
- Whenever a gate is true, evidence must include at least one {"gate":"<gate name>","quote":"<verbatim text>"} item.
- The quote must be copied verbatim and contiguously from the body (whitespace may differ; no paraphrase, no ellipsis; at least 8 non-whitespace characters). If no verbatim evidence exists, the gate must be false.

Step 3 User-configured filter types (each entry is custom text):
{filter_types}
- First output type_checks, an object with one boolean per entry above (keys must exactly equal the configured text and cover every entry); true means matched.
- Matched means the main content of the whole body belongs to that type, not merely that related words, links, a footer, author signature, a passing plug at the end or an incidental mention appears in the text; if the body as a whole is not that type, the value must be false even when related wording exists.
- Every matched type must also appear in type_hits as {"type":"<exact string>","quote":"<verbatim body evidence>"} with a verbatim contiguous fragment from the main body proving that the whole piece belongs to that type (at least 8 non-whitespace characters); when nothing matches, type_hits is [] and every type_checks value is false.
- Return {} for type_checks and [] for type_hits when the configured list is empty; judge only from the body, never from title, source or summary alone.

Score anchors (integer 0-100 per dimension):
- 0-29: non-article, announcement, reference page, pure aggregation, or almost no body exposition.
- 30-49: informative but only states facts, features or steps, lacking analysis, mechanism or evidence.
- 50-69: some analysis, method or detail, but depth, evidence or reusability is incomplete.
- 70-84: standalone piece with clear argument or mechanism explanation, concrete evidence and reusable conclusions.
- 85-100: rare, with significant original insight and solid evidence.
Constraints:
- When form is not article, every dimension must be at most 30.
- When any gate is false, the corresponding dimension score must be below 50.
- Do not reward length or catchy titles, and do not penalize niche topics or other domains.
- Provide 1-3 short reasons in language: {reason_language} (use the body language when empty), explaining the main credit or deduction.
- Provide deduction as one sentence describing the best deduction reason when filtered, in the same language; use an empty string when there is no clear deduction.
- Return strict JSON only, with no Markdown fences or extra text.

Title (context only): {title}
Source (context only): {source}
Body:
{content}

Output JSON:
{"kind":"article","category":"text","form":"article","gates":{"analysis":false,"mechanism":false,"evidence":false,"value":false},"evidence":[{"gate":"analysis","quote":""}],"type_checks":{},"type_hits":[],"dimensions":{"dimension_name":0},"reasons":["..."],"deduction":""}
