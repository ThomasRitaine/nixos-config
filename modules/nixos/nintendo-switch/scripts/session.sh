#!/usr/bin/env bash
set -euo pipefail

: "${PEGASUS_FE_BIN:?PEGASUS_FE_BIN must be provided in the environment}"

GAMESCOPE=/run/wrappers/bin/gamescope

# Sunshine captures the screen through KMS: it reads the framebuffer of a DRM
# plane picked when the stream starts. With direct scanout, gamescope hands a
# fullscreen client's buffer straight to the display, possibly on another
# plane, and the plane Sunshine reads is left without a framebuffer
# ("Couldn't get drm fb for plane [0]"), which freezes and then drops the
# Moonlight stream. Forcing composition keeps every frame on gamescope's
# own buffer.
# The flag is only passed if this gamescope build supports it, so an
# unsupported flag can never stop the session from starting.
extra_args=()
gamescope_help="$("$GAMESCOPE" --help 2>&1 || true)"
case "$gamescope_help" in
*--force-composition*)
  extra_args+=(--force-composition)
  ;;
*)
  echo "session.sh: gamescope has no --force-composition, starting without it" >&2
  ;;
esac

while true; do
  # Wait until any HDMI/DP output reports "connected"
  until grep -qx connected /sys/class/drm/card*-*/status 2>/dev/null; do
    sleep 5
  done

  "$GAMESCOPE" -W 1920 -H 1080 -r 60 -f "${extra_args[@]}" -- "${PEGASUS_FE_BIN}" || true
  sleep 3
done
