---
name: entity_extract
group: memory_brain
placeholders: [memories_text, schema]
json_keys: [memories]
---

You extract entities and facts from memory records. Each record starts with its [id].

{memories_text}

Extract entities and facts for every record. Use only what the text explicitly states; do not infer and do not translate names.

Shared fact schema:
{schema}

Return JSON:
{"memories": [{"id": "<original id>", "entities": [{"name": "<canonical full name or reserved token self>", "type": "<entity_type>", "role": "<self or omit>", "aliases": ["<short name, alias or original self-reference surface>"]}], "facts": [{"subject": "<entity name>", "predicate": "<short verb or relation>", "object": "<entity name or value>", "category": "<category>", "slot": "<slot>", "polarity": "<polarity>", "confidence": 0.0, "source_about_subject": true, "personal_attribute": true, "stable_general": true, "profile_value": true, "anchor_worthy": true, "anchor_reason": "...", "functional": false}]}]}

Rules:
- Every record must appear in the output; use empty arrays when nothing is found
- First-person self-reference in any language (the speaker) must use entity name="self" and role="self", with the original surface form kept verbatim in aliases; fact subject/object referring to the speaker must be "self"; do not translate or enumerate language-specific pronouns; omit role when there is no self-reference
- For all other entities use canonical full names; aliases list short names, English names, common abbreviations or other common spellings
- Only extract facts the text explicitly states; consultations, comparisons, recommendations, plans and hypotheticals must never become lasting facts
- Field semantics and the anchor_worthy criterion follow the shared schema; source genre does not determine truth; anchor_worthy defaults to false and is omitted when undecidable; do not enumerate samples or set dimension or keyword whitelists
- Second-hand relay or citation of another memory, record, label or someone else's conclusion, or citing a preference or evaluation as background, basis or reason for the current task, is not the current source's direct statement; long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes, and specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject; a source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is a situational sentence or current state and must not be upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time; a fact about a long-term responsibility or relationship itself, including its start/end time and affiliation details, is part of that lasting attribute and does not automatically become situational because it contains a date, project or relationship name, a long-term responsibility or relationship may still be a lasting attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself; a view, theory, concept, principle or design claim the subject raises about a specific topic, object or matter is topic content or a situational sentence and is false even when written as the subject's view, philosophy, long-term principle, preference or standard, and must not be upgraded by a single sharing or discussion context into a general tendency
- Configurations, identifiers, lists, affiliations or operation records of external environment, tools, devices, accounts, platforms or project state are always false even when written as the subject's ownership, use or identity or directly stated by the source; a personal holding or use item or long-term responsibility must be directly stated by the source core as a lasting attribute of the subject itself; where the source describes software, tools, terminals or devices as the current state, availability or list of a machine, system, configuration or operating environment, or infers the subject's use of a tool from a scenario, operation or problem-handling context, it is external environment context and not a subject profile, and must not be marked true merely because the source says only, use or long-term or because the object objectively exists in the subject's environment; an environment list here means availability, installation state or resource inventory of a machine, system, configuration or operating environment, and does not include personal items the source directly states the subject owns or uses long-term, while personal holdings remain part of the subject's own lasting attributes even when stated across multiple items, as separate parts or with specification details, and are not treated as an environment list or as lacking statement focus because of enumeration, parts or detail; it qualifies when the source core directly makes the subject's own long-term attribute, preference or holding its statement focus and not machine or scenario state or an operation record, and the source genre need not be a profile introduction, a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context meeting that focus
- Use fitting open descriptors for category and slot without being limited to fixed enums; do not bind category to anchor_worthy; leave slot empty for multi-valued attributes and use empty strings when uncertain
- Negations must use polarity=negative
- functional is true only when the subject and predicate normally hold one active object at a time; false when multiple objects can coexist; omit when uncertain
- confidence follows the range defined by the schema
- Use short English snake_case predicates or stable predicates from the source text; prefer the entity names listed for that record in subject and object
Return only a strict JSON object, no code block.
