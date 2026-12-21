#!/usr/bin/env bash
# app-manager-apps-inner: runs as app-manager (via scoped NOPASSWD sudo).
# Only touches apps under $APPS_ROOT that carry the $MARKER file, i.e. apps
# created through this tool. Existing hand-made apps (vaultwarden, cinemistou,
# authentik, ...) are listed but never modified.
set -euo pipefail

APPS_ROOT="${APPS_ROOT:?APPS_ROOT must be set by the wrapper}"
MARKER=".app-manager-apps"
MAX_PUT_BYTES=$((1024 * 1024))
MAX_PUSH_BYTES=$((200 * 1024 * 1024))
# `docker compose` subcommands allowed on managed apps.
COMPOSE_ALLOWED=" up down ps logs restart stop start build pull config exec images top "

die() {
  echo "ERROR: $*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: app-manager-apps <command> [args...]

Manage docker compose apps in /home/app-manager/applications as app-manager.
Only apps created by this tool (marker file .app-manager-apps) can be modified.

Commands:
  list
    List all apps; managed ones are flagged with [managed].
  push <app> <src-dir>
    Copy <src-dir> into applications/<app>/ (creates + marks the app if new).
    Never copies .git/, .env or data/ (secrets and runtime state stay put).
    Files present in the app but not in <src-dir> are kept.
  put <app> <relpath>
    Write stdin to applications/<app>/<relpath> with mode 0600 (e.g. .env).
  mkdir <app> <relpath>
    Create a directory owned by app-manager (e.g. data/ bind mounts).
  ls <app> [relpath]
    List files of a managed app (secrets are not printed).
  compose <app> <up|down|ps|logs|restart|stop|start|build|pull|config|exec|images|top> [args...]
    Run `docker compose` in applications/<app>/.
EOF
}

validate_app() {
  local app="${1:-}"
  [[ "$app" =~ ^[a-z0-9][a-z0-9-]{0,47}$ ]] \
    || die "App name must match ^[a-z0-9][a-z0-9-]{0,47}\$, got: '${app}'"
}

validate_relpath() {
  local p="${1:-}"
  [[ -n "$p" ]] || die "Path must not be empty"
  [[ "$p" != /* && "$p" != -* ]] || die "Path must be relative and must not start with '-': $p"
  [[ "$p" != *$'\n'* && "$p" != *$'\r'* ]] || die "Path must not contain newlines"
  if [[ "$p" == ".." || "$p" == "../"* || "$p" == *"/../"* || "$p" == *"/.." ]]; then
    die "Path must not contain '..' segments: $p"
  fi
}

resolve_under() {
  local root="$1" rel="$2" target
  target="$(realpath -m -- "$root/$rel")"
  [[ "$target" == "$root" || "$target" == "$root/"* ]] || die "Resolved path escapes $root: $rel"
  printf '%s\n' "$target"
}

app_dir() {
  printf '%s/%s\n' "$APPS_ROOT" "$1"
}

require_managed() {
  local dir
  dir="$(app_dir "$1")"
  [[ -d "$dir" ]] || die "App '$1' does not exist (use push first)"
  [[ -f "$dir/$MARKER" ]] || die "App '$1' was not created by app-manager-apps; refusing to modify it"
}

cmd_list() {
  local d name
  shopt -s nullglob
  for d in "$APPS_ROOT"/*/; do
    name="$(basename "$d")"
    if [[ -f "$d/$MARKER" ]]; then
      printf '%-32s [managed]\n' "$name"
    else
      printf '%s\n' "$name"
    fi
  done
}

cmd_push() {
  local app="${1:-}"
  validate_app "$app"
  local dir bad
  dir="$(app_dir "$app")"
  if [[ -e "$dir" && ! -f "$dir/$MARKER" ]]; then
    die "App '$app' already exists and was not created by app-manager-apps; refusing to overwrite it"
  fi

  # Global (not local) so the EXIT trap can still see it after we return.
  STAGING="$(mktemp -d "$APPS_ROOT/.push-$app.XXXXXX")"
  trap 'rm -rf -- "$STAGING"' EXIT
  local staging="$STAGING"

  # Tarball comes from the unprivileged outer wrapper on stdin.
  head -c "$((MAX_PUSH_BYTES + 1))" \
    | tar -x -C "$staging" --no-same-owner --no-same-permissions --delay-directory-restore \
    || die "Could not extract archive from stdin"
  if [[ "$(du -sb -- "$staging" | cut -f1)" -gt "$MAX_PUSH_BYTES" ]]; then
    die "Push is larger than $((MAX_PUSH_BYTES / 1024 / 1024)) MiB"
  fi

  # Plain files and directories only: no symlinks, devices, fifos...
  bad="$(find "$staging" -mindepth 1 ! -type f ! -type d -print -quit)"
  [[ -z "$bad" ]] || die "Refusing non-regular file in push: ${bad#"$staging"/}"
  # Never ship secrets/runtime state, even if the outer wrapper was bypassed.
  rm -rf -- "$staging/.git" "$staging/.env" "$staging/data" "$staging/$MARKER"

  if [[ ! -d "$dir" ]]; then
    mkdir -m 0750 -- "$dir"
    printf 'Created by app-manager-apps on %s\n' "$(date -Is)" > "$dir/$MARKER"
    echo "Created new app: $dir"
  fi
  rsync -r --times --perms --chmod=go-w,o-rwx -- "$staging/" "$dir/"
  echo "Pushed $(find "$staging" -type f | wc -l) file(s) to $dir"
}

cmd_put() {
  local app="${1:-}" rel="${2:-}"
  validate_app "$app"
  require_managed "$app"
  validate_relpath "$rel"
  [[ "$(basename -- "$rel")" != "$MARKER" ]] || die "Cannot overwrite the marker file"
  local dir target size
  dir="$(app_dir "$app")"
  target="$(resolve_under "$dir" "$rel")"
  [[ ! -L "$target" ]] || die "Refusing to write through a symlink: $rel"
  mkdir -p -- "$(dirname -- "$target")"
  PUT_TMP="$(mktemp "$(dirname -- "$target")/.put.XXXXXX")"
  trap 'rm -f -- "$PUT_TMP"' EXIT
  local tmp="$PUT_TMP"
  head -c "$((MAX_PUT_BYTES + 1))" > "$tmp"
  size="$(stat -c %s -- "$tmp")"
  [[ "$size" -le "$MAX_PUT_BYTES" ]] || die "Input larger than $((MAX_PUT_BYTES / 1024)) KiB"
  chmod 0600 -- "$tmp"
  mv -f -- "$tmp" "$target"
  trap - EXIT
  echo "Wrote $size bytes to $target (0600)"
}

cmd_mkdir() {
  local app="${1:-}" rel="${2:-}"
  validate_app "$app"
  require_managed "$app"
  validate_relpath "$rel"
  local target
  target="$(resolve_under "$(app_dir "$app")" "$rel")"
  mkdir -p -m 0750 -- "$target"
  echo "Directory ready: $target"
}

cmd_ls() {
  local app="${1:-}" rel="${2:-.}"
  validate_app "$app"
  require_managed "$app"
  [[ "$rel" == "." ]] || validate_relpath "$rel"
  local target
  target="$(resolve_under "$(app_dir "$app")" "$rel")"
  ls -la -- "$target"
}

cmd_compose() {
  local app="${1:-}" sub="${2:-}"
  validate_app "$app"
  require_managed "$app"
  [[ -n "$sub" && "$COMPOSE_ALLOWED" == *" $sub "* ]] \
    || die "compose subcommand must be one of:$COMPOSE_ALLOWED(got: '${sub}')"
  shift 2

  # Reject compose project/file/env overrides so calls stay confined to the managed app.
  local skip_next=0 arg
  for arg in "$@"; do
    if (( skip_next == 1 )); then
      skip_next=0
      continue
    fi
    if [[ "$arg" == "--" ]]; then
      break
    fi
    if [[ "$sub" == "exec" && "$arg" != -* ]]; then
      break
    fi
    case "$arg" in
      --file|--file=*|--env-file|--env-file=*|--project-directory|--project-directory=*|--project-name|--project-name=*)
        die "Refusing override flag in compose: $arg"
        ;;
      -e|--env|-u|--user|-w|--workdir|--index)
        if [[ "$sub" == "exec" ]]; then
          skip_next=1
        fi
        ;;
      -e?*|-u?*|-w?*)
        if [[ "$sub" != "exec" ]]; then
          if [[ "$arg" == *p* ]]; then
            die "Refusing override flag in compose: $arg"
          fi
          if [[ "$sub" != "logs" && "$arg" == *f* ]]; then
            die "Refusing override flag in compose: $arg"
          fi
        fi
        ;;
      -[!-]*)
        if [[ "$arg" == *p* ]]; then
          die "Refusing override flag in compose: $arg"
        fi
        if [[ "$sub" != "logs" && "$arg" == *f* ]]; then
          die "Refusing override flag in compose: $arg"
        fi
        ;;
    esac
  done

  local dir
  dir="$(app_dir "$app")"
  cd -- "$dir"
  exec docker compose --project-directory "$dir" "$sub" "$@"
}

main() {
  [[ -d "$APPS_ROOT" ]] || die "Apps root not found: $APPS_ROOT"
  local cmd="${1:-}"
  shift || true
  case "$cmd" in
    list) cmd_list ;;
    push) cmd_push "$@" ;;
    put) cmd_put "$@" ;;
    mkdir) cmd_mkdir "$@" ;;
    ls) cmd_ls "$@" ;;
    compose) cmd_compose "$@" ;;
    ""|-h|--help|help) usage ;;
    *) usage >&2; die "Unknown command: $cmd" ;;
  esac
}

main "$@"
