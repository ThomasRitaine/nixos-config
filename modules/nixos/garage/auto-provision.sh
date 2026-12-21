# Executed as garage:garage by garage-auto-provision.service after garage.service starts.
# Connects to bootstrap peers (when not vps-8karm) and stages capacity/zone ONLY if this
# node is neither assigned in the current layout nor already staged.

: "${GARAGE_HOSTNAME:?GARAGE_HOSTNAME must be set}"
: "${GARAGE_CAPACITY:?GARAGE_CAPACITY must be set}"
: "${GARAGE_ZONE:?GARAGE_ZONE must be set}"
: "${BOOTSTRAP_PEERS_FILE:?BOOTSTRAP_PEERS_FILE must be set}"

LOCAL_NODE_ID=""
for _ in $(seq 1 30); do
  if id_out="$(garage node id 2>/dev/null)"; then
    candidate="$(printf '%s\n' "$id_out" | head -n 1 | cut -d@ -f1)"
    if [[ "$candidate" =~ ^[0-9a-f]{64}$ ]]; then
      LOCAL_NODE_ID="$candidate"
      break
    fi
  fi
  sleep 1
done

if [[ -z "$LOCAL_NODE_ID" ]]; then
  echo "Timed out waiting for valid Garage node ID on $GARAGE_HOSTNAME" >&2
  exit 1
fi

# garage node id reads node_key.pub from disk before garage server binds :3901.
# Wait until the local RPC endpoint is actually accepting requests.
rpc_ready=0
LAYOUT_JSON=""
for _ in $(seq 1 60); do
  if LAYOUT_JSON="$(garage json-api GetClusterLayout 2>/dev/null)" && \
    jq -e 'has("roles") and has("stagedRoleChanges")' >/dev/null 2>&1 <<<"$LAYOUT_JSON"; then
    rpc_ready=1
    break
  fi
  sleep 1
done

if (( rpc_ready == 0 )); then
  echo "Timed out waiting for local Garage RPC endpoint on $GARAGE_HOSTNAME" >&2
  exit 1
fi

if [[ "$GARAGE_HOSTNAME" != "vps-8karm" ]]; then
  if [[ -r "$BOOTSTRAP_PEERS_FILE" ]]; then
    mapfile -t peers < <({
      grep -v '^[[:space:]]*#' "$BOOTSTRAP_PEERS_FILE" | tr -s '[:space:]' '\n' | grep -v '^$'
    } || true)
    for peer in "${peers[@]}"; do
      # garage node connect accepts exactly one <node> positional argument.
      garage node connect "$peer" || echo "warn: failed to connect to peer $peer" >&2
    done
  fi

  synced=0
  for _ in $(seq 1 10); do
    if layout_check="$(garage json-api GetClusterLayout 2>/dev/null)" && \
      jq -e '.version > 0' >/dev/null 2>&1 <<<"$layout_check"; then
      synced=1
      break
    fi
    sleep 3
  done
  if (( synced == 0 )); then
    echo "Refusing to stage on $GARAGE_HOSTNAME: cluster layout version is still 0 after peer sync timeout" >&2
    exit 1
  fi

  LAYOUT_JSON="$(garage json-api GetClusterLayout)"
  jq -e 'has("roles") and has("stagedRoleChanges")' >/dev/null <<<"$LAYOUT_JSON"
fi

if jq -e --arg id "$LOCAL_NODE_ID" 'any(.roles[]?; .id == $id)' >/dev/null <<<"$LAYOUT_JSON"; then
  echo "Node $LOCAL_NODE_ID ($GARAGE_HOSTNAME) already assigned in current layout; skipping staging"
  exit 0
fi

if jq -e --arg id "$LOCAL_NODE_ID" 'any(.stagedRoleChanges[]?; .id == $id)' >/dev/null <<<"$LAYOUT_JSON"; then
  echo "Node $LOCAL_NODE_ID ($GARAGE_HOSTNAME) already has staged layout changes; skipping staging"
  exit 0
fi

garage layout assign -c "$GARAGE_CAPACITY" -z "$GARAGE_ZONE" "$LOCAL_NODE_ID"
