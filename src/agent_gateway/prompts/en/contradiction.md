---
name: contradiction
group: memory_brain
placeholders: [items_text, content, schema]
json_keys: [relation]
---
You are a memory consistency checker. Decide the relationship between the "new memory" and the "existing memories" below.

Existing memories:
{items_text}

New memory:
{content}

Decide the relation type and return JSON:
- contradiction: the new memory factually contradicts one of the existing memories (including negation, replacement or correction)
- supplement: the new memory adds to or refines an existing memory; the two can coexist
- duplicate: the new memory heavily duplicates an existing memory; merging is suggested
- unrelated: completely different subjects

Also extract the durable semantic layer from the new memory:
- entities: named entities as {"name", "type", "aliases"}; use canonical full names and include short names or common aliases
- facts: subject-predicate-object triples as {"subject", "predicate", "object", "category", "slot", "polarity", "confidence", "source_about_subject", "personal_attribute", "stable_general", "profile_value", "anchor_worthy", "anchor_reason", "functional"}, only when the memory explicitly states a fact; field semantics and the anchor_worthy criterion follow the shared schema, with no binding to category or fixed domain/dimension/keyword lists; source genre does not determine truth; anchor_worthy defaults to false; omit anchor_worthy when uncertain

- Extraction follows the same rules as entity extraction: take only explicit statements; consultations, comparisons, recommendations, plans and hypotheticals are forbidden from becoming lasting facts; negations use negative polarity
- Second-hand relay or citation of another memory, record, label or someone else's conclusion, or citing a preference or evaluation as background, basis or reason for the current task, is not the current source's direct statement; long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes, and specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject; a source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is a situational sentence or current state and is forbidden from being upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time; a fact about a long-term responsibility or relationship itself, including its start/end time and affiliation details, is part of that lasting attribute and does not automatically become situational because it contains a date, project or relationship name, a long-term responsibility or relationship may still be a lasting attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself; a view, theory, concept, principle or design claim the subject raises about a specific topic, object or matter is topic content or a situational sentence and is false even when written as the subject's view, philosophy, long-term principle, preference or standard, and is forbidden from being upgraded by a single sharing or discussion context into a general tendency
- Configurations, identifiers, lists, affiliations or operation records of external environment, tools, devices, accounts, platforms or project state are always false even when written as the subject's ownership, use or identity or directly stated by the source; a personal holding or use item or long-term responsibility must be directly stated by the source core as a lasting attribute of the subject itself; where the source describes software, tools, terminals or devices as the current state, availability or list of a machine, system, configuration or operating environment, or infers the subject's use of a tool from a scenario, operation or problem-handling context, it is external environment context and not a subject profile, and it is forbidden to mark it true merely because the source says only, use or long-term or because the object objectively exists in the subject's environment; an environment list here means availability, installation state or resource inventory of a machine, system, configuration or operating environment, and does not include personal items the source directly states the subject owns or uses long-term, while personal holdings remain part of the subject's own lasting attributes even when stated across multiple items, as separate parts or with specification details, and are not treated as an environment list or as lacking statement focus because of enumeration, parts or detail; it qualifies when the source core directly makes the subject's own long-term attribute, preference or holding its statement focus and not machine or scenario state or an operation record, and the source genre need not be a profile introduction, a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context meeting that focus

Shared fact schema:
{schema}

Return only strictly parsable JSON; output nothing else:
{"relation": "<type>", "reason": "<one-sentence reason>", "conflicting_id": "<id of the conflicting memory, only for contradiction>", "entities": [...], "facts": [...]}
