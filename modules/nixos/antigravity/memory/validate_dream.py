#!/usr/bin/env python3
"""Validation gate for nightly dreaming worktree before merging to main."""

from __future__ import annotations

import pathlib
import re
import sys

import yaml

FM_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---", re.DOTALL)
MAX_FILE_BYTES = 2 * 1024 * 1024


def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit(
            "Usage: validate_dream.py <worktree_dir> <pre_count> <pre_prefs>"
        )

    root = pathlib.Path(sys.argv[1])
    pre_count = int(sys.argv[2])
    pre_prefs = int(sys.argv[3])

    if pre_prefs == 1 and not (root / "preferences.md").is_file():
        raise SystemExit("Validation failed: preferences.md was deleted.")

    md_files = [
        p
        for p in root.rglob("*.md")
        if not any(part.startswith(".") for part in p.relative_to(root).parts)
    ]

    if pre_count > 4 and len(md_files) < pre_count // 2:
        raise SystemExit(
            f"Validation failed: file count dropped from {pre_count} to {len(md_files)}."
        )

    for p in md_files:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise SystemExit(f"Validation failed: file too large ({p}).")
        raw = p.read_text(encoding="utf-8")
        m = FM_RE.match(raw)
        if not m:
            raise SystemExit(f"Validation failed: missing YAML frontmatter ({p}).")
        meta = yaml.safe_load(m.group(1)) or {}
        if not isinstance(meta, dict) or not str(meta.get("description", "")).strip():
            raise SystemExit(f"Validation failed: missing description ({p}).")


if __name__ == "__main__":
    main()
