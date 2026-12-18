---
name: memory-study
description: Deeply study a codebase, repo, or doc folder and synthesize durable Markdown memories in ~/memory/default/.
---

# memory-study

1. Read the target repo/docs broadly, then inspect core modules and configs.
2. Self-quiz on architecture, invariants, edge cases, and failure modes; verify against live files.
3. Run `memctl search "<topic>"` to avoid duplicates.
4. Write structured Markdown memories in `~/memory/default/projects/` or `topics/` with a 1-line YAML `description`, exact file paths/commands, and `#time:YYYY-MM-DD` provenance.
5. Re-read edited files and run `memctl reindex`.
