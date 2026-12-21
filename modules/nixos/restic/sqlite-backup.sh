#!/usr/bin/env bash
set -euo pipefail

umask 077

STAGE_DIR="${SQLITE_BACKUP_STAGE_DIR:-/run/restic/sqlite-backups}"
DATE_FORMAT="+%Y-%m-%d %H:%M:%S"
FAILURES=0
CURRENT_RUN_DIR=""
CURRENT_FINAL_TMP=""

log() {
  local level="$1"
  local message="$2"
  echo "[$(date "$DATE_FORMAT")] [$level] $message"
}

cleanup() {
  if [[ -n "$CURRENT_FINAL_TMP" && -e "$CURRENT_FINAL_TMP" ]]; then
    rm -f -- "$CURRENT_FINAL_TMP"
  fi
  if [[ -n "$CURRENT_RUN_DIR" && -d "$CURRENT_RUN_DIR" ]]; then
    rm -rf -- "$CURRENT_RUN_DIR"
  fi
}
trap cleanup EXIT

if [[ -z "$STAGE_DIR" || "$STAGE_DIR" == "/" ]]; then
  log "ERROR" "Refusing to use unsafe stage dir: '$STAGE_DIR'"
  exit 1
fi

# SQLite's .backup dot-command parses shell-like quotes/escapes, not SQL '' doubling.
if [[ "$STAGE_DIR" == *"'"* || "$STAGE_DIR" == *'"'* || "$STAGE_DIR" == *'\'* || "$STAGE_DIR" =~ [[:space:]] ]]; then
  log "ERROR" "Refusing to use unsafe stage dir containing quotes, backslashes, or whitespace: '$STAGE_DIR'"
  exit 1
fi

cur_uid="$(id -u)"
cur_gid="$(id -g)"

rm -rf -- "$STAGE_DIR"
if [[ "$cur_uid" -eq 0 ]]; then
  # 0711 lets the DB owner traverse into its own 0700 out dir and 0755 src bind mount without listing others.
  install -d -m 0711 -o root -g root "$(dirname -- "$STAGE_DIR")" "$STAGE_DIR"
else
  mkdir -p -m 0700 -- "$STAGE_DIR"
fi

for entry in "$@"; do
  if [[ "$entry" != *=* ]]; then
    log "ERROR" "Invalid SQLite backup entry (expected label=path): $entry"
    FAILURES=$((FAILURES + 1))
    continue
  fi

  label="${entry%%=*}"
  db_path="${entry#*=}"
  if [[ ! "$label" =~ ^[A-Za-z0-9._-]+$ || -z "$db_path" ]]; then
    log "ERROR" "Invalid SQLite backup label or path: $entry"
    FAILURES=$((FAILURES + 1))
    continue
  fi

  src_real="$(readlink -f -- "$db_path" || true)"
  if [[ -z "$src_real" || ! -f "$src_real" ]]; then
    log "WARN" "[$label] SQLite database not found, skipping: $db_path"
    continue
  fi

  uid="$(stat -c '%u' -- "$src_real")"
  gid="$(stat -c '%g' -- "$src_real")"
  src_dir="$(dirname -- "$src_real")"
  src_base="$(basename -- "$src_real")"

  run_dir="$(mktemp -d "$STAGE_DIR/.run.XXXXXX")"
  CURRENT_RUN_DIR="$run_dir"
  out_dir="$run_dir/out"
  dest_tmp="$out_dir/${label}.sqlite3"
  final_out="$STAGE_DIR/${label}.sqlite3"

  ok=0
  if [[ "$cur_uid" -eq "$uid" && "$cur_gid" -eq "$gid" ]]; then
    chmod 0700 -- "$run_dir"
    mkdir -m 0700 -- "$out_dir"
    if sqlite3 -bail -batch -ifexists -cmd ".timeout 15000" "$src_real" ".backup '$dest_tmp'"; then
      ok=1
    fi
  elif [[ "$cur_uid" -eq 0 ]]; then
    chmod 0711 -- "$run_dir"
    src_mnt="$run_dir/src"
    mkdir -m 0755 -- "$src_mnt"
    mkdir -m 0700 -- "$out_dir"
    chown "$uid:$gid" -- "$out_dir"
    # Bind-mount src_dir inside a private mount namespace so SQLite's unixFullPathname
    # (which calls getcwd() and opens absolute paths for db/-wal/-shm) never traverses
    # /var/lib/private (0700 root:root) after setpriv drops privileges.
    if unshare --mount -- "$BASH" -euo pipefail -c '
      mount --make-rprivate /
      mount --bind -- "$1" "$2"
      exec setpriv --reuid="$3" --regid="$4" --clear-groups \
        sqlite3 -bail -batch -ifexists -cmd ".timeout 15000" "$2/$5" "$6"
    ' _ "$src_dir" "$src_mnt" "$uid" "$gid" "$src_base" ".backup '$dest_tmp'"; then
      ok=1
    fi
  else
    log "ERROR" "[$label] Cannot drop privileges from uid $cur_uid to $uid:$gid for $src_real"
    rm -rf -- "$run_dir"
    CURRENT_RUN_DIR=""
    FAILURES=$((FAILURES + 1))
    continue
  fi

  if (( ok == 1 )); then
    # Reclaim out_dir before touching dest_tmp and copy with O_NOFOLLOW into a fresh
    # root-owned 0600 temp file so a service cannot race a symlink into chown/chmod.
    if [[ "$cur_uid" -eq 0 ]]; then
      chown 0:0 -- "$out_dir"
      chmod 0700 -- "$out_dir"
    fi
    if [[ -f "$dest_tmp" && ! -L "$dest_tmp" ]]; then
      final_tmp="$(mktemp "$STAGE_DIR/.${label}.tmp.XXXXXX")"
      CURRENT_FINAL_TMP="$final_tmp"
      if dd if="$dest_tmp" of="$final_tmp" iflag=nofollow bs=1M status=none && [[ -s "$final_tmp" ]]; then
        chmod 0600 -- "$final_tmp"
        mv -f -- "$final_tmp" "$final_out"
        CURRENT_FINAL_TMP=""
        rm -rf -- "$run_dir"
        CURRENT_RUN_DIR=""
        size="$(du -h "$final_out" | cut -f1)"
        log "INFO" "[$label] Online SQLite backup complete: $final_out ($size)"
        continue
      fi
      rm -f -- "$final_tmp"
      CURRENT_FINAL_TMP=""
    fi
  fi

  log "ERROR" "[$label] Online SQLite backup failed for $src_real"
  rm -rf -- "$run_dir"
  CURRENT_RUN_DIR=""
  FAILURES=$((FAILURES + 1))
done

if (( FAILURES > 0 )); then
  log "ERROR" "Online SQLite backups finished with $FAILURES failure(s)."
  exit 1
fi

log "INFO" "All online SQLite backups complete."
