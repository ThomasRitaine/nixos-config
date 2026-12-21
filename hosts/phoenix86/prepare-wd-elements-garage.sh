# Executed as root via systemd `+` ExecStartPre on phoenix86 before garage drops to garage:garage.
# Guards against nofail leaving /mnt/wd-elements unmounted and migrates garage-data ownership once.
# Sentinel lives in a root-owned directory outside /var/lib/garage and /mnt/wd-elements.

DATA_DIR="/mnt/wd-elements/garage-data"
SENTINEL_DIR="/var/lib/garage-migrations"
SENTINEL="$SENTINEL_DIR/chown-wd-elements-v1"

if ! mountpoint -q /mnt/wd-elements; then
  echo "Refusing to prepare $DATA_DIR: /mnt/wd-elements is not mounted" >&2
  exit 1
fi

if [[ -e "$SENTINEL" && -d "$DATA_DIR" && "$(stat -c '%U:%G' "$DATA_DIR")" == "garage:garage" ]]; then
  exit 0
fi

rm -f "$SENTINEL"
install -d -m 0700 -o garage -g garage "$DATA_DIR"
ionice -c 3 chown -R -P garage:garage "$DATA_DIR"
install -d -m 0755 -o root -g root "$SENTINEL_DIR"
install -m 0644 -o root -g root /dev/null "$SENTINEL"
