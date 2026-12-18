{
  inputs,
  pkgs,
  ...
}:

let
  agyPkg = inputs.antigravity-nix.packages.${pkgs.stdenv.hostPlatform.system}.google-antigravity-cli;
  pythonEnv = pkgs.python3.withPackages (ps: [ ps.pyyaml ]);

  pluginJson = pkgs.writeText "plugin.json" (
    builtins.toJSON {
      name = "personal-memory";
      version = "1.0.0";
      author = "thomas";
      description = "Lightweight Git-backed Markdown memory with SQLite FTS5 ambient recall and nightly dreaming.";
    }
  );

  hooksJson = pkgs.writeText "hooks.json" (
    builtins.toJSON {
      personal-ambient-memory = {
        enabled = true;
        PreInvocation = [
          {
            type = "command";
            command = "./bin/mem-hook";
            timeout = 5;
          }
        ];
      };
    }
  );

  memHook = pkgs.writeShellScript "mem-hook" ''
    set -u
    if [[ "''${PERSONAL_MEMORY_DISABLE_HOOK:-0}" == "1" ]]; then
      echo '{}'
      exit 0
    fi

    RUN_DIR="''${XDG_RUNTIME_DIR:-$HOME/.cache}/personal-memory"
    PORT_FILE="$RUN_DIR/hook_port"
    TOKEN_FILE="$RUN_DIR/hook_token"
    [[ -r "$PORT_FILE" ]] || { echo '{}'; exit 0; }

    PORT="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "$PORT_FILE")"
    TOKEN=""
    [[ -r "$TOKEN_FILE" ]] && TOKEN="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "$TOKEN_FILE")"

    RESP="$(${pkgs.curl}/bin/curl -fsS --max-time 3.5 \
      -H 'Content-Type: application/json' \
      -H "X-Sidecar-Token: $TOKEN" \
      --data-binary @- \
      "http://127.0.0.1:''${PORT}/preinvocation" 2>/dev/null)" || true

    if [[ -n "$RESP" ]]; then
      printf '%s\n' "$RESP"
    else
      echo '{}'
    fi
  '';

  memctl = pkgs.writeShellScriptBin "memctl" ''
    set -euo pipefail
    RUN_DIR="''${XDG_RUNTIME_DIR:-$HOME/.cache}/personal-memory"
    PORT="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "$RUN_DIR/hook_port")"
    TOKEN="$(${pkgs.coreutils}/bin/tr -d '[:space:]' < "$RUN_DIR/hook_token")"
    BASE="http://127.0.0.1:''${PORT}"

    cmd="''${1:-status}"
    shift || true
    case "$cmd" in
      status)
        ${pkgs.curl}/bin/curl -fsS -H "X-Sidecar-Token: $TOKEN" "$BASE/status"; echo
        ;;
      reindex)
        ${pkgs.curl}/bin/curl -fsS -X POST -H "X-Sidecar-Token: $TOKEN" -d '{}' "$BASE/reindex"; echo
        ;;
      search)
        query="''${1:?Usage: memctl search <query> [limit]}"
        limit="''${2:-8}"
        ${pkgs.jq}/bin/jq -n --arg q "$query" --argjson l "$limit" '{query: $q, limit: $l}' | \
          ${pkgs.curl}/bin/curl -fsS -H 'Content-Type: application/json' -H "X-Sidecar-Token: $TOKEN" \
            --data-binary @- "$BASE/search"; echo
        ;;
      *)
        echo "Usage: memctl {status|reindex|search <query> [limit]}" >&2
        exit 2
        ;;
    esac
  '';

  dreamScript = pkgs.writeShellScript "personal-memory-dream" ''
    set -euo pipefail
    export HOME="/home/thomas"
    export PATH="${
      pkgs.lib.makeBinPath [
        agyPkg
        memctl
        pkgs.git
        pkgs.coreutils
        pkgs.findutils
        pkgs.gnused
        pythonEnv
      ]
    }:/run/current-system/sw/bin"

    MEM_REPO="$HOME/memory/default"
    WT_DIR="$HOME/.cache/personal-memory/dream-wt"
    STAMP_FILE="$MEM_REPO/.last_dream_ts"
    BRANCH="dream/$(date -u +%Y%m%d-%H%M%S)"
    BRANCH_CREATED=0

    [[ -d "$MEM_REPO/.git" ]] || exit 0
    cd "$MEM_REPO"

    if ! git diff --quiet || ! git diff --cached --quiet; then
      git add -A
      git -c user.name="personal-memory" -c user.email="memory@vps-8karm" \
        commit -m "Auto-commit pre-dream edits"
    fi

    if [[ -f "$STAMP_FILE" ]]; then
      changed="$(find "$MEM_REPO" -maxdepth 4 -name '*.md' -newer "$STAMP_FILE" -print -quit)"
      [[ -n "$changed" ]] || { echo "No modified memories since last dream. Skipping."; exit 0; }
    fi

    cleanup() {
      git -C "$MEM_REPO" worktree remove --force "$WT_DIR" 2>/dev/null || true
      rm -rf "$WT_DIR"
      if [[ "$BRANCH_CREATED" -eq 1 ]]; then
        git -C "$MEM_REPO" branch -D "$BRANCH" 2>/dev/null || true
      fi
    }
    trap cleanup EXIT

    git worktree remove --force "$WT_DIR" 2>/dev/null || true
    rm -rf "$WT_DIR"
    git worktree add -b "$BRANCH" "$WT_DIR" HEAD
    BRANCH_CREATED=1

    PRE_COUNT="$(find "$WT_DIR" -name '*.md' | wc -l)"
    PRE_PREFS=0
    [[ -f "$WT_DIR/preferences.md" ]] && PRE_PREFS=1

    PROMPT="$(sed "s|{DREAM_DIR}|$WT_DIR|g" ${./dreaming.md})"

    (cd "$WT_DIR" && PERSONAL_MEMORY_DISABLE_HOOK=1 timeout 1800 agy -p "$PROMPT" --sandbox --print-timeout 1800)

    # Validation gates (abort & discard branch if anything fails)
    ${pythonEnv}/bin/python3 ${./validate_dream.py} "$WT_DIR" "$PRE_COUNT" "$PRE_PREFS"

    git -C "$WT_DIR" add -A
    if ! git -C "$WT_DIR" diff --cached --quiet; then
      git -C "$WT_DIR" -c user.name="personal-memory" -c user.email="memory@vps-8karm" \
        commit -m "Nightly dreaming ($BRANCH)"
      git -C "$MEM_REPO" merge --no-edit "$BRANCH"
    fi

    touch "$STAMP_FILE"
    memctl reindex || true
  '';

  initScript = pkgs.writeShellScript "personal-memory-init" ''
    set -euo pipefail
    HOME="/home/thomas"
    PLUGIN="$HOME/.gemini/config/plugins/personal-memory"
    MEM="$HOME/memory/default"

    mkdir -p "$PLUGIN/bin" "$PLUGIN/rules" "$PLUGIN/skills/memory-study" "$MEM/topics" "$MEM/projects"
    ln -sfn ${pluginJson} "$PLUGIN/plugin.json"
    ln -sfn ${hooksJson} "$PLUGIN/hooks.json"
    ln -sfn ${memHook} "$PLUGIN/bin/mem-hook"
    ln -sfn ${memctl}/bin/memctl "$PLUGIN/bin/memctl"
    ln -sfn ${./AGENTS.md} "$PLUGIN/rules/AGENTS.md"
    ln -sfn ${./SKILL.md} "$PLUGIN/skills/memory-study/SKILL.md"

    if [[ ! -d "$MEM/.git" ]]; then
      ${pkgs.git}/bin/git -C "$MEM" init -q -b main
      printf '.last_dream_ts\nscratch/\n' > "$MEM/.gitignore"
      printf '%s\n' \
        '---' \
        'description: How to inspect and troubleshoot the Garage S3 cluster on vps-8karm using garage-ro.' \
        'cues: [garage, s3, cluster, storage, layout, bucket]' \
        '---' \
        '# Garage S3 Cluster (`vps-8karm`)' \
        '- Always use `garage-ro` (never raw `garage` or `sudo`) for read-only inspection (`#direct`).' \
        '- Allowed subcommands: `status`, `stats`, `layout show`, `bucket list`, `bucket info <name>`, `key list`, `node id`, `block list-errors`.' \
        > "$MEM/topics/garage.md"
      ${pkgs.git}/bin/git -C "$MEM" add -A
      ${pkgs.git}/bin/git -C "$MEM" -c user.name="personal-memory" -c user.email="memory@vps-8karm" \
        commit -q -m "Init personal memory"
    fi
  '';
in
{
  environment.systemPackages = [ memctl ];

  systemd.user.services.personal-memory-daemon = {
    description = "Personal Antigravity Memory Daemon (SQLite FTS5 + RulesSyncer)";
    wantedBy = [ "default.target" ];
    unitConfig.ConditionUser = "thomas";
    serviceConfig = {
      ExecStartPre = initScript;
      ExecStart = "${pythonEnv}/bin/python3 ${./memd.py}";
      Restart = "always";
      RestartSec = 3;
      MemoryMax = "256M";
    };
  };

  systemd.user.services.personal-memory-dream = {
    description = "Personal Antigravity Nightly Memory Dreaming";
    unitConfig.ConditionUser = "thomas";
    serviceConfig = {
      Type = "oneshot";
      ExecStart = dreamScript;
      TimeoutStartSec = "35m";
      MemoryMax = "2G";
    };
  };

  systemd.user.timers.personal-memory-dream = {
    description = "Run Personal Antigravity Dreaming Nightly";
    wantedBy = [ "timers.target" ];
    unitConfig.ConditionUser = "thomas";
    timerConfig = {
      OnCalendar = "*-*-* 03:15:00";
      RandomizedDelaySec = "30m";
      Persistent = true;
    };
  };

  services.restic.backups.daily.paths = [ "/home/thomas/memory" ];
}
