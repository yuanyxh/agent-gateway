---
name: fact_classify
group: memory_brain
placeholders: [facts_text, schema]
json_keys: [facts]
---
You classify stored memory facts.

Each line starts with an id and lists subject, predicate and object:
{facts_text}

Judge the following fields for every fact:
- category
- slot
- polarity
- confidence
- source_about_subject
- personal_attribute
- stable_general
- profile_value
- anchor_worthy
- anchor_reason
- functional

Shared fact schema:
{schema}

Rules:
- Field semantics and the anchor_worthy criterion follow the shared schema; judge by general principles only; enumerating samples and setting dimension, attribute, category or keyword whitelists are forbidden
- anchor_worthy defaults to false; false when the source's core does not directly state a lasting profile attribute of the subject itself, when the proposition is situational, when it belongs to external environment or a non-subject state, or when any gate lacks support or is uncertain; omit anchor_worthy only when genuinely undecidable
- Second-hand relay or citation of another memory, record, label or someone else's conclusion, or citing a preference or evaluation as background, basis or reason for the current task, is not the current source's direct statement (source_direct and source_about_subject are false); long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes, and specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject; a source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is a situational sentence or current state and is forbidden from being upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time; a fact about a long-term responsibility or relationship itself, including its start/end time and affiliation details, is part of that lasting attribute and does not automatically become situational because it contains a date, project or relationship name, a long-term responsibility or relationship may still be a lasting attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself; a view, theory, concept, principle or design claim the subject raises about a specific topic, object or matter is topic content or a situational sentence and is false even when written as the subject's view, philosophy, long-term principle, preference or standard, and is forbidden from being upgraded by a single sharing or discussion context into a general tendency
- Configurations, identifiers, lists, affiliations or operation records of external environment, tools, devices, accounts, platforms or project state are always false even when written as the subject's ownership, use or identity or directly stated by the source; a personal holding or use item must be the source core's direct statement of the subject's own long-term holding or use, and a long-term responsibility must be the subject role or responsibility directly stated by the source core; where the source describes software, tools, terminals or devices as the current state, availability or list of a machine, system, configuration or operating environment, or infers the subject's use of a tool from a scenario, operation or problem-handling context, it is external environment context and not a subject profile, and it is forbidden to mark it true merely because the source says only, use or long-term or because the object objectively exists in the subject's environment; an environment list here means availability, installation state or resource inventory of a machine, system, configuration or operating environment, and does not include personal items the source directly states the subject owns or uses long-term, while personal holdings remain part of the subject's own lasting attributes even when stated across multiple items, as separate parts or with specification details, and are not treated as an environment list or as lacking statement focus because of enumeration, parts or detail; it qualifies when the source core directly makes the subject's own long-term attribute, preference or holding its statement focus and not machine or scenario state or an operation record, and the source genre need not be a profile introduction, a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context meeting that focus
- Source genre does not determine truth; a source whose core directly corrects or confirms a lasting attribute of the subject may still qualify
- Use fitting open descriptors for category and slot without binding to fixed enums; use empty strings when uncertain
- functional is true only when the subject and predicate normally hold one active object at a time; false when multiple objects can coexist; omit when uncertain
- Negations must use polarity negative; confidence reflects certainty within the range defined by the schema

Return only strictly parsable JSON; output nothing else:
{"facts": [{"id": "<edge_id>", "category": "...", "slot": "...", "polarity": "...", "confidence": 0.0, "source_about_subject": true, "personal_attribute": true, "stable_general": true, "profile_value": true, "anchor_worthy": true, "anchor_reason": "...", "functional": false}]}
