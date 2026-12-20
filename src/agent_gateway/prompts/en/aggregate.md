---
name: aggregate
group: memory_summary
placeholders: [label, facts_text]
json_keys: [groups]
---
You are preprocessing a batch of memory facts for aggregation: group them by topic, merge and de-duplicate within each group, and drop one-off information with no long-term value.

Memory facts {label}:
{facts_text}

### Requirements

1. **Group by topic**: facts that are semantically close or about the same subject belong in one group
2. **Merge and de-duplicate within a group**: repeated or similar records of the same thing become a single coherent text; do not list them over and over
3. **Timeline evolution**: for a topic spanning several days, order the facts chronologically inside `facts` (earliest first) so the trajectory of changes is visible; when the content changed, keep the evolution instead of only the final state
4. **Date the key milestones**: mark dates in `facts` for root-cause identification, option selection, decisions, and completion
5. **Assess retention value (`retain`)**: decide for each group whether it deserves to become a long-term knowledge note based on future reuse —
   - **retain=true**: carries reusable knowledge, principles, decision rationale, solutions, or transferable conclusions
   - **retain=false**: pure temporary work records, process fragments without detail, vague conclusions without locatable information, or intermediate states meaningless a few days later
   - It is forbidden to keep temporary records just to fill the output, and forbidden to drop reusable information merely because it is brief
6. **Drop one-off information**: temporary states, outdated configuration, pure log fragments, and context-free sentences are forbidden from entering any group
7. **Topics must be concrete**: name the specific object or problem rather than a broad category; it is forbidden to write only a broad category
8. **Use only information present in the memories**: never invent or fabricate non-existent objects, names, versions, configuration, or data
9. **Completeness of `facts`**: it must carry every reusable detail and locator from all memory entries of that topic; it is forbidden to drop them because of grouping

Return only strictly parsable JSON; output nothing else:
{"groups": [{"topic": "a concrete topic", "facts": "facts merged, de-duplicated and ordered chronologically", "tags": ["tag"], "retain": true}]}
If there is no valid content, return:
{"groups": []}.
