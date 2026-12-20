# Pre-Push Independent Review Rule

Before proposing `git push`, `nixos-rebuild switch`, or deploying non-trivial code, script, or NixOS module changes:

1. Invoke the `pre-push-reviewer` subagent (fall back to `research` with the same read-only checklist if `pre-push-reviewer` is unavailable in the current session) to audit the full `git diff` against base with fresh eyes.
2. Fix every **CRITICAL** and **HIGH** finding — or explicitly flag it and get the user's sign-off before proceeding.
3. Re-run the relevant syntax, unit, and Nix evaluation/dry-run checks after fixes (and re-review if fixes were substantial).
4. Note any intentionally deferred **MEDIUM**/**LOW** items briefly in the final summary.

Skip this gate for trivial single-line typo, comment, or pure documentation edits.
