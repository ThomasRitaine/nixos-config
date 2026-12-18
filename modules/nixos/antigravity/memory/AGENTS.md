# Personal Persistent Memory (`~/memory/default/`)

Your persistent memory lives as Markdown files in `~/memory/default/`.
Relevant `<memory>` stubs (`path` and `description`) are injected automatically.

## Reading & Searching
- When a `<memory>` stub looks relevant, read the full file with `read_file`.
- Run `memctl search "<query>"` to search past knowledge explicitly.

## Writing & Maintaining
- Save durable, high-value facts: server quirks, custom wrappers (e.g. `garage-ro`), architecture, build/deploy recipes, and user preferences.
- Never store temporary tasks, in-progress diffs, unverified guesses, or secrets/tokens.
- Search before creating (`memctl search "<topic>"`). Update existing files in place instead of duplicating.
- Keep one focused topic per file (<300 lines) under `preferences.md`, `user.md`, `topics/<slug>.md`, or `projects/<slug>.md`.
- Always include YAML frontmatter with a 1-line `description` (and optional `cues:` list or `visibility: PINNED | INDEXED | HIDDEN`):
  ```markdown
  ---
  description: One sentence explaining what this file covers and when to read it
  ---
  ```
- Tag provenance inline (`#direct` for explicit user instructions, `#time:YYYY-MM-DD` for discoveries).
- Cross-link related files using relative Markdown links.

## Silent Operation
- Never announce reading, searching, or updating `~/memory/` unless asked.
