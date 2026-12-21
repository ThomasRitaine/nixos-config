# Executed as root via systemd `+` ExecStartPre on phoenix86 before garage drops to garage:garage.
# Guards against nofail leaving /mnt/wd-elements unmounted and migrates garage-data ownership once.

DATA_DIR="/mnt/wd-elements/garage-data"
SENTINEL="/var/lib/garage/.chown-wd-elements-v1"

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
install -d -o garage -g garage /var/lib/garage
install -m 0644 -o root -g root /dev/null "$SENTINEL"
