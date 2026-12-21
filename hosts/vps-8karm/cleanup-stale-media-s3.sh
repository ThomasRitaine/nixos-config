#!/usr/bin/env bash
set -euo pipefail

MOUNTPOINT="/home/app-manager/applications/cinemistou/media-s3"
MAX_ATTEMPTS=5

has_fuse_mount() {
  awk -v mp="$MOUNTPOINT" '
    {
      for (i = 7; i <= NF; i++) {
        if ($i == "-") {
          if ($5 == mp && $(i + 1) ~ /^fuse(\.|$)/) {
            found = 1
            exit 0
          }
          break
        }
      }
    }
    END { exit(found ? 0 : 1) }
  ' /proc/self/mountinfo
}

is_mount_healthy() {
  timeout 2 stat -t -- "$MOUNTPOINT" >/dev/null 2>&1
}

last_err=""
for attempt in $(seq 1 "$MAX_ATTEMPTS"); do
  if ! has_fuse_mount; then
    exit 0
  fi
  if is_mount_healthy; then
    echo "[cleanup-stale-media-s3] FUSE mount on $MOUNTPOINT is responsive; leaving mounted" >&2
    exit 0
  fi
  echo "[cleanup-stale-media-s3] Detaching stale FUSE mount on $MOUNTPOINT (attempt $attempt/$MAX_ATTEMPTS)" >&2
  if ! last_err="$(umount -c -i -- "$MOUNTPOINT" 2>&1)"; then
    last_err="$(umount -c -i -l -- "$MOUNTPOINT" 2>&1)" || true
  else
    last_err=""
  fi
  sleep 0.2
done

if has_fuse_mount; then
  echo "[cleanup-stale-media-s3] WARNING: FUSE mount still present on $MOUNTPOINT after $MAX_ATTEMPTS attempts${last_err:+: $last_err}" >&2
fi
exit 0
