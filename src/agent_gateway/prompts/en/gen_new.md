---
name: gen_new
group: memory_summary
placeholders: [topic, facts, dir_tree, tops_block, exclude_dirs]
json_keys: [dir, title, content]
---
Turn the memory facts below into a high-quality knowledge note (a new file).

Topic to persist: {topic}
Related facts:
{facts}

Existing note directory structure:
{dir_tree}

Existing top-level directories: {tops_block}

### Requirements

1. **Write strictly from the related facts**: use only the information they contain. Never invent or fabricate non-existent APIs / component names / method names / version numbers / configuration keys / code / data
2. It is forbidden to fill in details the facts do not provide — leave them out rather than making them up
3. **Timeline evolution**: when the facts span several days, order them chronologically and keep the date markers on key milestones
4. **Directory (`dir`)**: you **must prefer reusing** one of the "existing top-level directories" above. Create a new directory only when none of them can hold this topic, follow the existing directory-level convention, and avoid unnecessary nesting. Never use {exclude_dirs} as the directory
5. **Title (`title`)**: concrete about the object and the problem; broad or misleading titles are forbidden
6. Length follows the amount of factual information; fact density first; vague filler is forbidden
7. It is forbidden to add a `#` level-1 title line to the body (the script writes it)

Return only strictly parsable JSON; output nothing else:
{"dir": "relative directory path", "title": "a concrete title", "content": "Markdown body"}
