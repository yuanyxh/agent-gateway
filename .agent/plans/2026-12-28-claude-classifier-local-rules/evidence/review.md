# Independent review and resolution

Reviewer: fresh general-purpose subagent, uncommitted workspace changes, read-only.

## Findings fixed

| ID | Finding | Resolution |
| --- | --- | --- |
| P0-1 | Nested/delegated invocations (env/command/timeout/bash -c/find -exec) bypassed guards and block rules | Flatten bash-classify `inner_commands` recursively into invocation facts; collect env assignments from `env` wrapper args and nested shell `-c` scripts; added wrapper/nested regression cases |
| P0-2 | `allow-python-heredoc` + static provider allow bypasses (Path.open, yaml import, unquoted heredoc, getattr, chained -c) | Removed default allow rule (heredoc now escalates by default); harden provider (quoted delimiter, plain python command, no yaml/dunder/private attrs/getattr, Path.open checks); opt-in user policy test |
| P0-3 | Sensitive glob hits dropped by literal filter; `allow-readonly` did not require LOW risk | Keep all sensitive path hits regardless of spelling (`guard-sensitive-path`), require `risk: [LOW]` for readonly allow; added glob tests |
| P0-4 | Transcript closed-tag/truncated JSON fell back to earlier safe action | Use last transcript end tag; malformed JSON-looking lines fail closed (`extract_action` returns None -> escalate) |
| P0-5 | Rewritten action could be silently truncated; truncation not logged | Rewriter reports `action_truncated`; proxy skips rewrite and forwards original request when action exceeds budget; rewrite event records `truncated`, logs trace_id |
| P0-6 | Action/context injected raw into compact prompt | Prompt embeds untrusted values as JSON with `<`/`>` escaped and explicit untrusted-data instruction |
| P1-1 | New events missing from channel list; static emitter scan missed classifier package; contract out of sync | Registered all events in CHANNELS, exported contracts, extended static emitter scan to `services/classifier/`, updated tests |
| P1-2 | One broken provider invalidated whole policy bundle | Per-provider import failures are non-fatal (logged); structural providers.yaml errors still fail bundle; test added |
| P1-3 | Hot reload compared mtime/size; invalid UTF-8 escaped error handling | Signature now content SHA-256; loaders wrap Unicode/read errors; failed reload keeps previous bundle and retries only after content changes; tests added |
| P1-4 | New events lacked trace_id | Added optional trace_id to all classifier local/policy event specs and log calls; contracts re-exported |
| P1-5 | `/raw` classifier requests could be short-circuited or rewritten | Local classifier and rewrite skip `state.raw`; integration test retains original two-message request |
| P1-6 | Shapes/path facts were not addressable by policy DSL | Added `shapes`, `write_path_matches`, `read_path_matches` predicates; default guard references declared shapes; YAML-only shape test added |
| P1-7 | Block/allow conflict not recorded | Added `classifier_local_conflict` event, engine logging and test |
| P2-1 | `validate` omitted commands/rewrite/provider labels; json-out no expanduser; explain arg collision | `list_config_files` covers all config faces with defaults/user labels; expanduser; `explain` uses action_text directly |
| P2-3 | Dead cached flag and unused parameter | Removed `cached` from rewrite event/contract; removed unused parameter/duplicate char estimate |
| P2-4 | Local row could zero cost of mixed bucket | Track nonlocal rows; local rows contribute 0 without clearing sibling cost; test added |
| P2-5 | Local usage rows stored transcript previews | Local classifier rows store empty input/context/actual-user previews; integration asserts empty |
| P2-6 | Disabled rule unknown keys accepted; unused imports/fields | Disabled rule validates allowed keys; cleaned unused code; tests renamed removed default heredoc rule |

## Deferred / documented

- Evaluation and custom fact providers still run synchronously in the proxy event loop (no hard timeout); default providers are fast, custom plugins should stay bounded. Documented in plan offset instead of adding an async/thread pool change.
- Upstream classifier verdict cache is intentionally not implemented (verdict depends on current context; avoids stale allow). Plan offset.
- `replay --show-escalated` remains an explicit local terminal diagnostic; no raw commands are written to repo evidence/logs.
- Local usage insert still duplicates the api_usage column list; schema tested by full suite.
- Project-level `<workspace>/.utility/classifier/` directory from plan draft not implemented because proxy requests carry no trusted workspace context; user directory covers override/extension.
