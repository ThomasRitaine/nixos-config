#!/usr/bin/env bash

umask 077

# Configuration
APPS_ROOT="/home/app-manager/applications"
DATE_FORMAT="+%Y-%m-%d %H:%M:%S"
FAILURES=0
TMP_OUTPUT=""
ERROR_LOG=""

cleanup_temps() {
  [[ -n "$TMP_OUTPUT" ]] && rm -f "$TMP_OUTPUT"
  [[ -n "$ERROR_LOG" ]] && rm -f "$ERROR_LOG"
}
trap cleanup_temps EXIT

# Helper function for logging
log() {
  local level="$1"
  local message="$2"
  echo "[$(date "$DATE_FORMAT")] [$level] $message"
}

# 1. Check Docker Access
if ! docker info >/dev/null 2>&1; then
  log "ERROR" "Docker is not running or current user cannot access docker socket."
  exit 1
fi

log "INFO" "Starting database dump process in $APPS_ROOT"

# 2. Iterate through all subdirectories (no pipe subshell so FAILURES persists)
while IFS= read -r app_dir; do

  APP_NAME=$(basename "$app_dir")
  COMPOSE_FILE=""

  # Check for compose v1/v2 filenames
  for candidate in docker-compose.yml docker-compose.yaml compose.yml compose.yaml; do
    if [[ -f "$app_dir/$candidate" ]]; then
      COMPOSE_FILE="$candidate"
      break
    fi
  done
  if [[ -z "$COMPOSE_FILE" ]]; then
    continue
  fi

  # Navigate to directory
  cd "$app_dir" || continue

  # 3. Find Containers
  DB_FOUND_IN_APP=false

  # Get running services
  SERVICES=$(docker compose ps --format '{{.Service}}|{{.Image}}|{{.Name}}' 2>/dev/null || true)

  if [[ -z "$SERVICES" ]]; then
    log "WARN" "[$APP_NAME] No running containers found (checked $COMPOSE_FILE)."
    continue
  fi

  # Process each service
  while IFS='|' read -r service image container; do
    # Skip empty lines
    [[ -z "$container" ]] && continue

    OUTPUT_FILE="$app_dir/${service}.sql"
    TMP_OUTPUT=""
    ERROR_LOG=""
    DUMPED=false

    # --- STRATEGY: POSTGRESQL ---
    if [[ "$image" == *"postgres"* ]] || [[ "$image" == *"pgvecto-rs"* ]] || [[ "$image" == *"timescale"* ]]; then
      log "INFO" "[$APP_NAME] Found PostgreSQL service: $service"
      DB_FOUND_IN_APP=true

      # Detect DB User (Default to 'postgres')
      DB_USER=$(docker exec "$container" printenv POSTGRES_USER 2>/dev/null || true)
      [[ -z "$DB_USER" ]] && DB_USER="postgres"

      # Detect Password
      DB_PASS=$(docker exec "$container" printenv POSTGRES_PASSWORD 2>/dev/null || true)

      TMP_OUTPUT=$(mktemp "$app_dir/.${service}.sql.tmp.XXXXXX")
      ERROR_LOG=$(mktemp)

      # RUN DUMP atomically so failures never destroy the last good backup
      if PGPASSWORD="$DB_PASS" docker exec -e PGPASSWORD -u postgres "$container" pg_dumpall --clean --if-exists -U "$DB_USER" >"$TMP_OUTPUT" 2>"$ERROR_LOG" && [[ -s "$TMP_OUTPUT" ]]; then
        mv -f "$TMP_OUTPUT" "$OUTPUT_FILE"
        TMP_OUTPUT=""
        DUMPED=true
      else
        if [[ -s "$ERROR_LOG" ]]; then
          reason="$(head -n 1 "$ERROR_LOG")"
        else
          reason="dump produced empty output"
        fi
        log "ERROR" "[$APP_NAME] Failed to dump $container. Reason: $reason"
        rm -f "$TMP_OUTPUT"
        TMP_OUTPUT=""
        FAILURES=$((FAILURES + 1))
      fi
      rm -f "$ERROR_LOG"
      ERROR_LOG=""

    # --- STRATEGY: MARIADB / MYSQL ---
    elif [[ "$image" == *"mariadb"* ]] || [[ "$image" == *"mysql"* ]]; then
      log "INFO" "[$APP_NAME] Found MariaDB/MySQL service: $service"
      DB_FOUND_IN_APP=true

      # Detect Password
      DB_PASS=$(docker exec "$container" printenv MYSQL_ROOT_PASSWORD 2>/dev/null || true)
      [[ -z "$DB_PASS" ]] && DB_PASS=$(docker exec "$container" printenv MARIADB_ROOT_PASSWORD 2>/dev/null || true)

      if [[ -n "$DB_PASS" ]]; then
        # Determine command
        DUMP_CMD=""
        if docker exec "$container" sh -c "type mariadb-dump" >/dev/null 2>&1; then
          DUMP_CMD="mariadb-dump"
        elif docker exec "$container" sh -c "type mysqldump" >/dev/null 2>&1; then
          DUMP_CMD="mysqldump"
        fi

        if [[ -z "$DUMP_CMD" ]]; then
          log "ERROR" "[$APP_NAME] Neither 'mariadb-dump' nor 'mysqldump' found in container $container."
          FAILURES=$((FAILURES + 1))
          continue
        fi

        TMP_OUTPUT=$(mktemp "$app_dir/.${service}.sql.tmp.XXXXXX")
        ERROR_LOG=$(mktemp)

        # Pass MYSQL_PWD by env name so the password is not exposed in process argv
        if MYSQL_PWD="$DB_PASS" docker exec -e MYSQL_PWD "$container" "$DUMP_CMD" -u root --all-databases --single-transaction --skip-dump-date >"$TMP_OUTPUT" 2>"$ERROR_LOG" && [[ -s "$TMP_OUTPUT" ]]; then
          mv -f "$TMP_OUTPUT" "$OUTPUT_FILE"
          TMP_OUTPUT=""
          DUMPED=true
        else
          if [[ -s "$ERROR_LOG" ]]; then
            reason="$(head -n 1 "$ERROR_LOG")"
          else
            reason="dump produced empty output"
          fi
          log "ERROR" "[$APP_NAME] Failed to dump $container. Reason: $reason"
          rm -f "$TMP_OUTPUT"
          TMP_OUTPUT=""
          FAILURES=$((FAILURES + 1))
        fi
        rm -f "$ERROR_LOG"
        ERROR_LOG=""
      else
        log "WARN" "[$APP_NAME] Skipping $container: No ROOT password variable found."
      fi
    fi

    # Print success message with size if dumped
    if [ "$DUMPED" = true ]; then
      FILE_SIZE=$(du -h "$OUTPUT_FILE" | cut -f1)
      log "INFO" "[$APP_NAME] Backup successful: $OUTPUT_FILE (Size: $FILE_SIZE)"
    fi

  done <<<"$SERVICES"

  # Log if no database was found in this app
  if [ "$DB_FOUND_IN_APP" = false ]; then
    log "INFO" "[$APP_NAME] No database container detected."
  fi

done < <(find "$APPS_ROOT" -mindepth 1 -maxdepth 1 -type d | sort)

if (( FAILURES > 0 )); then
  log "ERROR" "Database dump process completed with $FAILURES failure(s)."
  exit 1
fi

log "INFO" "Database dump process complete."
