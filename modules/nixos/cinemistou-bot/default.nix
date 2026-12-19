{
  lib,
  pkgs,
  ...
}:

let
  botSrc = pkgs.runCommandLocal "cinemistou-bot-src" { } ''
    mkdir -p "$out"
    cp ${./scorer.py} "$out/scorer.py"
    cp ${./db.py} "$out/db.py"
    cp ${./clients.py} "$out/clients.py"
    cp ${./reqd.py} "$out/reqd.py"
    cp ${./req_cli.py} "$out/req_cli.py"
    cp ${./mcp_server.py} "$out/mcp_server.py"
    cp ${./pretooluse_gate.py} "$out/pretooluse_gate.py"
    cp ${./agent.md} "$out/agent.md"
    cp ${./agy-settings.json} "$out/agy-settings.json"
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
    createHome = true;
    shell = pkgs.nologin;
  };

  users.users.thomas.extraGroups = [ "cinemistou-req" ];
  users.users."app-manager".extraGroups = [ "cinemistou-req" ];

  environment.systemPackages = [ cinemistouReqCli ];

  # Read-only workspace silo owned root:cinemistou-bot so the bot cannot alter its
  # own agent prompt, MCP server config, or fail-closed PreToolUse hook.
  systemd.tmpfiles.rules = [
    "d /var/lib/cinemistou-bot 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/home 0700 cinemistou-bot cinemistou-bot -"
    "d /var/lib/cinemistou-bot/workspace 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/workspace/.agents 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/workspace/.agents/agents 0750 root cinemistou-bot -"
    "d /var/lib/cinemistou-bot/workspace/.agents/agents/cinemistou-concierge 0750 root cinemistou-bot -"
    "L+ /var/lib/cinemistou-bot/workspace/.agents/agents/cinemistou-concierge/agent.md - - - - ${botSrc}/agent.md"
    "L+ /var/lib/cinemistou-bot/workspace/.agents/mcp_config.json - - - - ${mcpConfigJson}"
    "L+ /var/lib/cinemistou-bot/workspace/.agents/hooks.json - - - - ${hooksJson}"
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
      UMask = "0007";
      Environment = [
        "PYTHONPATH=${botSrc}"
        "CINEMISTOU_SOCK_PATH=/run/cinemistou-req/reqd.sock"
        "CINEMISTOU_DB_PATH=/home/app-manager/applications/cinemistou/req-bot/state.db"
        "BOT_PUBLIC_BASE_URL=https://bot.cinemistou.com"
      ];
      EnvironmentFile = [ "-/home/app-manager/applications/cinemistou/req-bot/env" ];
      ExecStart = "${pkgs.python3}/bin/python3 ${botSrc}/reqd.py";
      Restart = "always";
      RestartSec = 3;
      MemoryMax = "512M";
    };
  };

  services.restic.backups.daily.paths = [
    "/home/app-manager/applications/cinemistou/req-bot"
  ];
}
