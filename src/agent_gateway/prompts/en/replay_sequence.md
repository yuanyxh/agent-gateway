---
name: replay_sequence
group: memory_brain
placeholders: [current, sequences_text]
json_keys: [reinforce]
---
You replay memory sequences. Current memory:
{current}

Below are association paths that start from it. Each line is one path; `id|title` is a node and the arrow is the jump direction:
{sequences_text}

Decide which paths are real associations: semantically coherent and sensible; when two unrelated topics are associated only because of vector similarity, keeping them is forbidden.

Return only strictly parsable JSON; output nothing else:
{"reinforce": [["<neuron id>", "<neuron id>", "..."]]}
