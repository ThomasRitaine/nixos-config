{
  config,
  inputs,
  lib,
  pkgs,
  ...
}:

let
  agyPkg = inputs.antigravity-nix.packages.${pkgs.stdenv.hostPlatform.system}.google-antigravity-cli;
  channelSecretFile = ../../../secrets/servers/vps-8karm/cinemistou-bot-channel.env.age;
  hasChannelSecret = builtins.pathExists channelSecretFile;
  jellyfinSecretFile = ../../../secrets/servers/vps-8karm/cinemistou-bot-jellyfin.env.age;
  hasJellyfinSecret = builtins.pathExists jellyfinSecretFile;

  botSrc = pkgs.runCommandLocal "cinemistou-bot-src" { } ''
    mkdir -p "$out/adapters"
    cp ${./scorer.py} "$out/scorer.py"
    cp ${./db.py} "$out/db.py"
    cp ${./clients.py} "$out/clients.py"
    cp ${./reqd.py} "$out/reqd.py"
    cp ${./req_cli.py} "$out/req_cli.py"
    cp ${./worker.py} "$out/worker.py"
    cp ${./gateway.py} "$out/gateway.py"
    cp ${./adapters/__init__.py} "$out/adapters/__init__.py"
    cp ${./adapters/base.py} "$out/adapters/base.py"
    cp ${./adapters/whatsapp_cloud.py} "$out/adapters/whatsapp_cloud.py"
    cp ${./mcp_server.py} "$out/mcp_server.py"
    cp ${./pretooluse_gate.py} "$out/pretooluse_gate.py"
    cp ${./agent.md} "$out/agent.md"
    cp ${./agy-settings.json} "$out/agy-settings.json"
    cp ${../cinemistou/ratings.py} "$out/ratings.py"
    cp ${../cinemistou/ratings-overrides.json} "$out/ratings-overrides.json"
  '';

  restoreFahScript = pkgs.writeShellScript "cinemistou-worker-restore-fah" ''
    if [ -f /home/app-manager/applications/cinemistou/req-bot/.fah-paused ]; then
      ${pkgs.docker}/bin/docker start foldingathome || true
      ${pkgs.coreutils}/bin/rm -f /home/app-manager/applications/cinemistou/req-bot/.fah-paused
    fi
  '';

  waitReqdSocketScript = pkgs.writeScript "cinemistou-reqd-wait-socket" ''
    #!${pkgs.python3}/bin/python3
    import os
    import socket
    import sys
    import time

    sock_path = os.environ.get("CINEMISTOU_SOCK_PATH", "/run/cinemistou-req/reqd.sock")
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(1.0)
                s.connect(sock_path)
            sys.exit(0)
        except OSError:
            time.sleep(0.1)
    print(f"Timed out waiting for {sock_path}", file=sys.stderr)
    sys.exit(1)
  '';

  cinemistouReqCli = pkgs.writeShellScriptBin "cinemistou-req" ''
    export PYTHONPATH="${botSrc}"
    exec ${pkgs.python3}/bin/python3 ${botSrc}/req_cli.py "$@"
  '';

  mcpConfigJson = pkgs.writeText "cinemistou-mcp-config.json" (
    builtins.toJSON {
      mcpServers.cinemistou = {
        command = "${pkgs.python3}/bin/python3";
        args = [ "${botSrc}/mcp_server.py" ];
        env = {
          PYTHONPATH = "${botSrc}";
          CINEMISTOU_SOCK_PATH = "/run/cinemistou-req/reqd.sock";
        };
        tools = {
          search_catalog.eager = true;
          check_library.eager = true;
          search_releases.eager = true;
          submit_request.eager = true;
          get_request_status.eager = true;
          list_tv_channels.eager = true;
          search_tv_guide.eager = true;
        };
      };
    }
  );

  hooksJson = pkgs.writeText "cinemistou-hooks.json" (
    builtins.toJSON {
      cinemistou-silo-gate = {
        enabled = true;
        PreToolUse = [
          {
            matcher = "*";
            hooks = [
              {
                type = "command";
                command = "${pkgs.python3}/bin/python3 ${botSrc}/pretooluse_gate.py";
                timeout = 5;
              }
            ];
          }
        ];
      };
    }
  );
in
{
  users.groups.cinemistou-bot = { };
  users.groups.cinemistou-req = { };

  users.users.cinemistou-bot = {
    isSystemUser = true;
    description = "Siloed Cinemistou WhatsApp request bot";
    group = "cinemistou-bot";
    extraGroups = [ "cinemistou-req" ];
    home = "/var/lib/cinemistou-bot/home";
    createHome = false;
  };

  users.users.thomas.extraGroups = [ "cinemistou-req" ];
  users.users."app-manager".extraGroups = [ "cinemistou-req" ];

  environment.systemPackages = [ cinemistouReqCli ];

  age.secrets =
    lib.optionalAttrs hasChannelSecret {
      cinemistou-bot-channel = {
        file = channelSecretFile;
        owner = "cinemistou-bot";
        group = "cinemistou-bot";
        mode = "0400";
      };
    }
    // lib.optionalAttrs hasJellyfinSecret {
      cinemistou-bot-jellyfin = {
        file = jellyfinSecretFile;
        owner = "app-manager";
        group = "cinemistou-req";
        mode = "0400";
      };
    };

  environment.etc."traefik/dynamic/cinemistou-bot.yml".source = ./traefik-route.yml;

  # Read-only silo owned root:cinemistou-bot under ~/.gemini/config (which agy v1.6.0
  # discovers reliably even in non-git workspaces) so the bot cannot alter its own
  # agent prompt, MCP server config, or fail-closed PreToolUse hook.
  systemd.tmpfiles.rules = [
    "d /var/lib/cinemistou-bot 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home/.gemini 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home/.gemini/antigravity-cli 0700 cinemistou-bot cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home/.gemini/config 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home/.gemini/config/agents 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home/.gemini/config/agents/cinemistou-concierge 0750 root cinemistou-bot -"
    "L+ /var/lib/cinemistou-bot/home/.gemini/config/agents/cinemistou-concierge/agent.md - - - - ${botSrc}/agent.md"
    "L+ /var/lib/cinemistou-bot/home/.gemini/config/mcp_config.json - - - - ${mcpConfigJson}"
    "L+ /var/lib/cinemistou-bot/home/.gemini/config/hooks.json - - - - ${hooksJson}"
    "d /var/lib/cinemistou-bot/workspace 0750 root cinemistou-bot -"
    "L+ /var/lib/cinemistou-bot/agy-settings.json - - - - ${botSrc}/agy-settings.json"
    "d /home/app-manager/applications/cinemistou/req-bot 0750 app-manager users -"
  ];

  systemd.services.cinemistou-reqd = {
    description = "Cinemistou Media Request Control-Plane Daemon";
    after = [ "network.target" "docker.service" ];
    wantedBy = [ "multi-user.target" ];
    path = [
      pkgs.docker
      pkgs.coreutils
    ];
    serviceConfig = {
      User = "app-manager";
      Group = "cinemistou-req";
      SupplementaryGroups = [
        "docker"
        "users"
      ];
      RuntimeDirectory = "cinemistou-req";
      RuntimeDirectoryMode = "0750";
      RuntimeDirectoryPreserve = "yes";
      UMask = "0007";
      Environment = [
        "PYTHONPATH=${botSrc}"
        "CINEMISTOU_SOCK_PATH=/run/cinemistou-req/reqd.sock"
        "CINEMISTOU_DB_PATH=/home/app-manager/applications/cinemistou/req-bot/state.db"
        "BOT_PUBLIC_BASE_URL=https://bot.cinemistou.com"
      ];
      EnvironmentFile =
        [ "-/home/app-manager/applications/cinemistou/req-bot/env" ]
        ++ lib.optionals hasJellyfinSecret [ config.age.secrets.cinemistou-bot-jellyfin.path ];
      ExecStart = "${pkgs.python3}/bin/python3 ${botSrc}/reqd.py";
      ExecStartPost = "${waitReqdSocketScript}";
      Restart = "always";
      RestartSec = 3;
      MemoryMax = "512M";
    };
  };

  systemd.services.cinemistou-worker = {
    description = "Cinemistou Post-Download Media Worker";
    after = [ "network.target" "docker.service" "cinemistou-reqd.service" ];
    wantedBy = [ "multi-user.target" ];
    path = [
      pkgs.docker
      pkgs.coreutils
      pkgs.ffmpeg-headless
      pkgs.unar
      pkgs.jq
    ];
    serviceConfig = {
      User = "app-manager";
      Group = "cinemistou-req";
      SupplementaryGroups = [
        "docker"
        "users"
      ];
      Environment = [
        "PYTHONPATH=${botSrc}"
        "PYTHONDONTWRITEBYTECODE=1"
        "CINEMISTOU_DB_PATH=/home/app-manager/applications/cinemistou/req-bot/state.db"
        "CINEMISTOU_MEDIA_BIN=/run/current-system/sw/bin/cinemistou-media"
        "CINEMISTOU_RATINGS_OVERRIDES=${botSrc}/ratings-overrides.json"
        "BOT_PUBLIC_BASE_URL=https://bot.cinemistou.com"
      ];
      EnvironmentFile =
        [ "-/home/app-manager/applications/cinemistou/req-bot/env" ]
        ++ lib.optionals hasJellyfinSecret [ config.age.secrets.cinemistou-bot-jellyfin.path ]
        ++ lib.optionals (config.age.secrets ? cinemistou-tmdb) [ config.age.secrets.cinemistou-tmdb.path ];
      ExecStart = "${pkgs.python3}/bin/python3 ${botSrc}/worker.py";
      ExecStopPost = "${restoreFahScript}";
      Restart = "always";
      RestartSec = 5;
      MemoryHigh = "2G";
      MemoryMax = "4G";
    };
  };

  systemd.services.cinemistou-bot-gateway = {
    description = "Cinemistou WhatsApp Bot Webhook Gateway";
    after = [ "network-online.target" "cinemistou-reqd.service" ];
    wants = [ "network-online.target" "cinemistou-reqd.service" ];
    wantedBy = [ "multi-user.target" ];
    path = [
      agyPkg
      pkgs.python3
      pkgs.coreutils
      pkgs.bash
    ];
    serviceConfig = {
      User = "cinemistou-bot";
      Group = "cinemistou-bot";
      SupplementaryGroups = [ "cinemistou-req" ];
      Environment = [
        "PYTHONPATH=${botSrc}"
        "PYTHONDONTWRITEBYTECODE=1"
        "HOME=/var/lib/cinemistou-bot/home"
        "CINEMISTOU_SOCK_PATH=/run/cinemistou-req/reqd.sock"
        "AGY_BIN=${agyPkg}/bin/agy"
        "AGY_MODEL=gemini-4-hydrogen"
        "AGY_EFFORT=medium"
        "AGY_WORKSPACE=/var/lib/cinemistou-bot/workspace"
        "AGY_SETTINGS=/var/lib/cinemistou-bot/agy-settings.json"
        "PERSONAL_MEMORY_DISABLE_HOOK=1"
        "GATEWAY_HOST=127.0.0.1"
        "GATEWAY_PORT=8788"
        "ADMIN_CORS_ORIGIN=https://ntfy.thomas.ritaine.com"
      ];
      EnvironmentFile =
        lib.optionals hasChannelSecret [ config.age.secrets.cinemistou-bot-channel.path ]
        ++ [ "-/var/lib/cinemistou-bot/channel.env" ];
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
      ReadWritePaths = [
        "/var/lib/cinemistou-bot/home/.gemini/antigravity-cli"
        "-/run/cinemistou-req"
      ];
      MemoryMax = "1G";
      CPUQuota = "200%";
      ExecStart = "${pkgs.python3}/bin/python3 ${botSrc}/gateway.py";
      Restart = "always";
      RestartSec = 3;
    };
  };

  services.restic.backups.daily.paths = [
    "/home/app-manager/applications/cinemistou/req-bot"
  ];
}
