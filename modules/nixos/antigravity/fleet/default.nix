{
  config,
  lib,
  pkgs,
  ...
}:

let
  secretsDir = ../../../../secrets/servers/vps-8karm;
  sshKeyFile = secretsDir + "/fleet-ops-ssh-key.age";
  haEnvFile = secretsDir + "/ha-phoenix86-mcp.env.age";
  haMcpPathFile = secretsDir + "/ha-phoenix86-mcp-path.age";

  hasSshKey = builtins.pathExists sshKeyFile;
  hasHaEnv = builtins.pathExists haEnvFile;
  hasHaMcpPath = builtins.pathExists haMcpPathFile;

  # Pinned from `secrets/secrets.nix` for phoenix86 (100.64.0.16).
  phoenix86HostKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIS+yO1Hkid/PDkYibhe1TtCVL11MzQkMIaP9ThpeDzK";
  knownHostsFile = pkgs.writeText "fleet-ops-known_hosts" ''
    100.64.0.16,phoenix86.internal ${phoenix86HostKey}
  '';

  # Mirror of phoenix86's services.fleetAgent allowlists for hub-side pre-validation.
  hubConfigJson = pkgs.writeText "fleet-hub-config.json" (
    builtins.toJSON {
      hosts = {
        phoenix86 = {
          ip = "100.64.0.16";
          user = "fleet-ops";
          allowed_units = [
            "home-assistant.service"
            "adguardhome.service"
            "garage.service"
            "garage-auto-provision.service"
            "restic-backups-daily.service"
            "greetd.service"
            "nginx.service"
            "beszel-agent.service"
            "tailscaled.service"
            "prometheus-node-exporter.service"
            "phoenix-telemetry.service"
            "cloudflared-tunnel-771c0877-3149-40b3-bd89-7a94aab7b4d9.service"
          ];
          allowed_docker_containers = [ "dispatcharr" ];
          enable_nintendo_switch = true;
          enable_telemetry_checks = true;
        };
      };
    }
  );

  fleetOpsCli = pkgs.writeShellScriptBin "fleet-ops" ''
    export FLEET_SOCK_PATH="''${FLEET_SOCK_PATH:-/run/fleet-ops/fleet-opsd.sock}"
    exec ${pkgs.python3}/bin/python3 ${./fleet_cli.py} "$@"
  '';

  pluginJson = pkgs.writeText "fleet-ops-plugin.json" (
    builtins.toJSON {
      name = "fleet-ops";
      version = "1.0.0";
      author = "thomas";
      description = "Scoped hub-and-spoke fleet operations and Home Assistant MCP tools for phoenix86.";
    }
  );

  hooksJson = pkgs.writeText "fleet-ops-hooks.json" (
    builtins.toJSON {
      fleet-ops-approval-gate = {
        enabled = true;
        PreToolUse = [
          {
            matcher = "call_mcp_tool|mcp_.*";
            hooks = [
              {
                type = "command";
                command = "${pkgs.python3}/bin/python3 ${./pretooluse_gate.py}";
                timeout = 5;
              }
            ];
          }
        ];
      };
    }
  );

  # Link static plugin/agent files and render mcp_config.json with mode 0600 at
  # activation so HA's MCP_SECRET_PATH is never copied into the world-readable /nix/store.
  initScript = pkgs.writeShellScript "antigravity-fleet-init" ''
    set -euo pipefail
    HOME="/home/thomas"
    PLUGIN="$HOME/.gemini/config/plugins/fleet-ops"
    AGENT_DIR="$HOME/.gemini/config/agents/phoenix86-ops"

    mkdir -p "$PLUGIN/rules" "$AGENT_DIR"
    ln -sfn ${pluginJson} "$PLUGIN/plugin.json"
    ln -sfn ${hooksJson} "$PLUGIN/hooks.json"
    ln -sfn ${./AGENTS.md} "$PLUGIN/rules/AGENTS.md"
    ln -sfn ${./agents/phoenix86-ops.md} "$AGENT_DIR/agent.md"

    umask 0077
    ${pkgs.python3}/bin/python3 ${./render_mcp_config.py} \
      --output "$PLUGIN/mcp_config.json" \
      --python-bin "${pkgs.python3}/bin/python3" \
      --fleet-mcp "${./fleet_mcp.py}" \
      --fleet-sock "/run/fleet-ops/fleet-opsd.sock" \
      --ha-phoenix86-path-file "/run/agenix/ha-phoenix86-mcp-path" \
      --ha-phoenix86-base-url "http://127.0.0.1:8086"
  '';
in
{
  users.groups.fleet-ops = { };
  users.users.fleet-ops = {
    isSystemUser = true;
    description = "Hub SSH operator daemon for fleet-ops";
    group = "fleet-ops";
  };

  users.users.thomas.extraGroups = [ "fleet-ops" ];

  environment.systemPackages = [ fleetOpsCli ];

  age.secrets =
    lib.optionalAttrs hasSshKey {
      fleet-ops-ssh-key = {
        file = sshKeyFile;
        owner = "fleet-ops";
        group = "fleet-ops";
        mode = "0400";
      };
    }
    // lib.optionalAttrs hasHaEnv {
      ha-phoenix86-mcp-env = {
        file = haEnvFile;
        owner = "root";
        group = "root";
        mode = "0400";
      };
    }
    // lib.optionalAttrs hasHaMcpPath {
      ha-phoenix86-mcp-path = {
        file = haMcpPathFile;
        owner = "thomas";
        group = "users";
        mode = "0400";
      };
    };

  systemd.services.fleet-opsd = {
    description = "Scoped Fleet Operations SSH Hub Daemon";
    after = [
      "network-online.target"
      "tailscaled.service"
    ];
    wants = [
      "network-online.target"
      "tailscaled.service"
    ];
    wantedBy = [ "multi-user.target" ];
    path = [ pkgs.openssh ];
    serviceConfig = {
      User = "fleet-ops";
      Group = "fleet-ops";
      RuntimeDirectory = "fleet-ops";
      RuntimeDirectoryMode = "0750";
      RuntimeDirectoryPreserve = "yes";
      UMask = "0007";
      Environment = [
        "PYTHONDONTWRITEBYTECODE=1"
        "FLEET_CONFIG=${hubConfigJson}"
        "FLEET_SOCK_PATH=/run/fleet-ops/fleet-opsd.sock"
        "FLEET_SSH_BIN=${pkgs.openssh}/bin/ssh"
        "FLEET_SSH_KEY=/run/agenix/fleet-ops-ssh-key"
        "FLEET_KNOWN_HOSTS=${knownHostsFile}"
      ];
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      NoNewPrivileges = true;
      MemoryMax = "256M";
      ExecStart = "${pkgs.python3}/bin/python3 ${./opsd.py}";
      Restart = "always";
      RestartSec = 3;
    };
  };

  # Verified against homeassistant-ai/ha-mcp tag v9.5.0 (published 2026-12-10):
  # multi-arch linux/amd64 + linux/arm64, runs `ha-mcp-web` on MCP_PORT (8086),
  # supports HA_MCP_DISABLE_SETTINGS_UI=1 and opt-in MCP_HEALTHZ=true (/healthz).
  virtualisation.oci-containers = {
    backend = "docker";
    containers.ha-mcp-phoenix86 = {
      image = "ghcr.io/homeassistant-ai/ha-mcp:9.5.0";
      cmd = [ "ha-mcp-web" ];
      log-driver = "json-file";
      ports = [ "127.0.0.1:8086:8086" ];
      environment = {
        MCP_PORT = "8086";
        HA_MCP_DISABLE_SETTINGS_UI = "1";
        MCP_HEALTHZ = "true";
      };
      environmentFiles = lib.optionals hasHaEnv [ config.age.secrets.ha-phoenix86-mcp-env.path ];
      extraOptions = [
        "--memory=384m"
        "--log-opt=max-size=10m"
        "--log-opt=max-file=2"
        "--health-cmd=python3 -c 'import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:8086/healthz\", timeout=3)'"
        "--health-interval=30s"
        "--health-timeout=5s"
        "--health-retries=3"
      ];
      autoStart = hasHaEnv;
    };
  };

  systemd.services.docker-ha-mcp-phoenix86 = {
    after = [ "tailscaled.service" ];
    wants = [ "tailscaled.service" ];
    unitConfig.ConditionPathExists = "/run/agenix/ha-phoenix86-mcp-env";
  };

  systemd.user.services.antigravity-fleet-init = {
    description = "Install declarative Antigravity fleet-ops plugin and phoenix86-ops subagent";
    before = [ "antigravity-cli-daemon.service" ];
    wantedBy = [ "default.target" ];
    unitConfig.ConditionUser = "thomas";
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = initScript;
    };
  };
}
