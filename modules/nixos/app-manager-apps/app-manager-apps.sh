#!/usr/bin/env bash
# app-manager-apps: unprivileged front-end (runs as the calling user).
# Everything is delegated to app-manager-apps-inner via scoped sudo, except
# packing the source directory for `push`, which must happen as the caller
# because app-manager cannot read the caller's home.
set -euo pipefail

APPS_INNER="${APPS_INNER:?APPS_INNER must be set by the wrapper}"
APPS_SUDO="${APPS_SUDO:-}"

run_inner() {
  if [[ -n "$APPS_SUDO" ]]; then
    "$APPS_SUDO" -n -u app-manager "$APPS_INNER" "$@"
  else
    "$APPS_INNER" "$@"
  fi
}

if [[ "${1:-}" == "push" ]]; then
  [[ $# -eq 3 ]] || { echo "Usage: app-manager-apps push <app> <src-dir>" >&2; exit 1; }
  app="$2"
  src="$3"
  [[ -d "$src" ]] || { echo "ERROR: source directory not found: $src" >&2; exit 1; }
  # Secrets (.env) and runtime state (data/) are never shipped; use `put`/`mkdir`.
  tar -C "$src" -cf - --exclude-vcs --exclude=./.env --exclude=./data . \
    | run_inner push "$app"
  exit "${PIPESTATUS[1]}"
fi

run_inner "$@"
