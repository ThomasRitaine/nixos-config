# Executed as root via systemd `+` ExecStartPre before garage drops to garage:garage.
# One-time migration of /var/lib/garage ownership with an O(1) top-level drift guard.
# Sentinel lives in a root-owned directory outside /var/lib/garage.

SENTINEL_DIR="/var/lib/garage-migrations"
SENTINEL="$SENTINEL_DIR/chown-garage-v1"
GARAGE_DIR="/var/lib/garage"

if [[ -e "$SENTINEL" ]]; then
  needs_migrate=0
  for dir in "$GARAGE_DIR" "$GARAGE_DIR/meta" "$GARAGE_DIR/data"; do
    if [[ -d "$dir" ]] && [[ "$(stat -c '%U:%G' "$dir")" != "garage:garage" ]]; then
      needs_migrate=1
      break
    fi
  done
  if [[ "$needs_migrate" -eq 0 ]]; then
    exit 0
  fi
  rm -f "$SENTINEL"
fi

install -d -o garage -g garage "$GARAGE_DIR" "$GARAGE_DIR/meta"
ionice -c 3 chown -R -P garage:garage "$GARAGE_DIR"
install -d -m 0755 -o root -g root "$SENTINEL_DIR"
install -m 0644 -o root -g root /dev/null "$SENTINEL"
