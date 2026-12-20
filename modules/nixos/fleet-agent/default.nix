{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.fleetAgent;

  forbiddenUnits = [
    "sshd.service"
    "firewall.service"
    "nix-daemon.service"
    "nix-daemon.socket"
    "phoenix-liveness.service"
    "polkit.service"
    "systemd-logind.service"
    "systemd-udevd.service"
    "poweroff.target"
    "reboot.target"
    "halt.target"
    "kexec.target"
    "suspend.target"
    "hibernate.target"
    "hybrid-sleep.target"
    "suspend-then-hibernate.target"
  ];

  fileKeys =
    if cfg.hubPublicKeyFile != null && builtins.pathExists cfg.hubPublicKeyFile then
      builtins.filter (
        line: line != "" && !(lib.hasPrefix "#" line)
      ) (map lib.trim (lib.splitString "\n" (builtins.readFile cfg.hubPublicKeyFile)))
    else
      [ ];

  allKeys = lib.unique (cfg.hubPublicKeys ++ fileKeys);

  fromOption = lib.concatStringsSep "," cfg.hubTailscaleIps;

  authorizedKeys = map (key: ''restrict,from="${fromOption}" ${key}'') allKeys;

  hasDocker = cfg.allowedDockerContainers != [ ];

  dockerConfigJson = pkgs.writeText "fleet-docker-helper-config.json" (
    builtins.toJSON {
      docker_bin = "${pkgs.docker}/bin/docker";
      allowed_containers = cfg.allowedDockerContainers;
    }
  );

  fleetDockerHelper = pkgs.writeShellScriptBin "fleet-docker-helper" ''
    export PATH="${lib.makeBinPath [ pkgs.coreutils ]}"
    exec ${pkgs.python3}/bin/python3 ${./docker_helper.py} --config ${dockerConfigJson} -- "$@"
  '';

  fleetSwitchControllersHelper = pkgs.writeShellScriptBin "fleet-switch-controllers-helper" ''
    set -euo pipefail
    export PATH="${lib.makeBinPath [ pkgs.coreutils pkgs.procps ]}:/run/current-system/sw/bin"
    if [[ "$#" -lt 1 || "$#" -gt 4 ]]; then
      echo "ERROR: expected 1 to 4 controller arguments" >&2
      exit 2
    fi
    for arg in "$@"; do
      case "$arg" in
        8bitdo|moonlight) ;;
        *)
          echo "ERROR: invalid controller preset: $arg" >&2
          exit 2
          ;;
      esac
    done
    exec /run/current-system/sw/bin/set-switch-controllers "$@"
  '';

  fleetSwitchReadControllers = pkgs.writeShellScriptBin "fleet-switch-read-controllers" ''
    set -euo pipefail
    if [[ "$#" -ne 0 ]]; then
      echo "ERROR: fleet-switch-read-controllers takes no arguments" >&2
      exit 2
    fi
    exec ${pkgs.python3}/bin/python3 ${./read_switch_controllers.py}
  '';

  fleetSwitchUpdateMetadataHelper = pkgs.writeShellScriptBin "fleet-switch-update-metadata" ''
    set -euo pipefail
    export PATH="${lib.makeBinPath [ pkgs.coreutils ]}:/run/current-system/sw/bin"
    if [[ "$#" -ne 0 ]]; then
      echo "ERROR: update-pegasus-metadata takes no arguments" >&2
      exit 2
    fi
    exec /run/current-system/sw/bin/update-pegasus-metadata
  '';

  agentConfigJson = pkgs.writeText "fleet-agent-config.json" (
    builtins.toJSON {
      host = config.networking.hostName;
      allowed_units = cfg.allowedUnits;
      allowed_docker_containers = cfg.allowedDockerContainers;
      enable_nintendo_switch = cfg.enableNintendoSwitch;
      enable_telemetry_checks = cfg.enableTelemetryChecks;
      monitored_mounts = cfg.monitoredMounts;
      sudo_bin = "/run/wrappers/bin/sudo";
      docker_helper_bin = if hasDocker then "${fleetDockerHelper}/bin/fleet-docker-helper" else null;
      switch_controllers_helper_bin =
        if cfg.enableNintendoSwitch then
          "${fleetSwitchControllersHelper}/bin/fleet-switch-controllers-helper"
        else
          null;
      switch_read_controllers_bin =
        if cfg.enableNintendoSwitch then
          "${fleetSwitchReadControllers}/bin/fleet-switch-read-controllers"
        else
          null;
      switch_update_metadata_bin =
        if cfg.enableNintendoSwitch then
          "${fleetSwitchUpdateMetadataHelper}/bin/fleet-switch-update-metadata"
        else
          null;
    }
  );

  fleetAgentDispatch = pkgs.writeShellScriptBin "fleet-agent-dispatch" ''
    export PATH="${
      lib.makeBinPath [
        pkgs.coreutils
        pkgs.systemd
        pkgs.util-linux
        pkgs.procps
        pkgs.usbutils
      ]
    }"
    exec ${pkgs.python3}/bin/python3 ${./dispatch.py} --config ${agentConfigJson}
  '';

  badUnits = builtins.filter (u: builtins.elem u forbiddenUnits) cfg.allowedUnits;
  badContainerNames = builtins.filter (
    c: builtins.match "^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$" c == null
  ) cfg.allowedDockerContainers;
  badKeys = builtins.filter (
    k:
    !(lib.hasPrefix "ssh-ed25519 " k)
    || lib.hasInfix "\n" k
    || lib.hasInfix "\r" k
    || builtins.match "^ssh-ed25519 [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?$" k == null
  ) allKeys;
  badIps = builtins.filter (
    ip: builtins.match "^[0-9a-fA-F:.]+(/[0-9]{1,3})?$" ip == null
  ) cfg.hubTailscaleIps;
  badMounts = builtins.filter (
    m:
    !(lib.hasPrefix "/" m)
    || lib.hasInfix "\n" m
    || lib.hasInfix "\r" m
    || lib.hasInfix ".." m
    || builtins.match "^/[a-zA-Z0-9._/-]*$" m == null
  ) cfg.monitoredMounts;
  badUnitNames = builtins.filter (
    u: builtins.match "^[a-zA-Z0-9@_.:-]+\\.(service|timer|socket)$" u == null
  ) cfg.allowedUnits;
in
{
  options.services.fleetAgent = {
    enable = lib.mkEnableOption "scoped hub-and-spoke fleet-ops SSH ForceCommand agent";

    hubTailscaleIps = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [
        "100.64.0.1/32"
        "fd7a:115c:a1e0::1/128"
      ];
      description = "Tailscale IP/CIDR addresses permitted in authorized_keys from= restriction.";
    };

    hubPublicKeys = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Ed25519 SSH public keys authorized for the fleet-ops hub.";
    };

    hubPublicKeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "Optional path to a file with fleet-ops Ed25519 public key(s) (ignored if absent).";
    };

    allowedUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Systemd units fleet-ops may inspect, read logs from, and start/stop/restart/reload.";
    };

    allowedDockerContainers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Docker containers fleet-ops may inspect logs/health for and restart via fleet-docker-helper.";
    };

    enableNintendoSwitch = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Enable scoped Nintendo Switch/Eden controller and Pegasus metadata actions.";
    };

    enableTelemetryChecks = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Enable telemetry, USB, and pstore/EFI read-only hardware checks.";
    };

    monitoredMounts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "/" ];
      description = "Filesystem mountpoints included in status and mounts checks.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.hubTailscaleIps != [ ] && badIps == [ ];
        message = "services.fleetAgent.hubTailscaleIps must be non-empty valid IP/CIDR entries; invalid: ${toString badIps}";
      }
      {
        assertion = badKeys == [ ];
        message = "services.fleetAgent: every hub public key must be a single clean ssh-ed25519 key; invalid count: ${toString (builtins.length badKeys)}";
      }
      {
        assertion = badUnits == [ ];
        message = "services.fleetAgent.allowedUnits contains forbidden critical unit(s): ${toString badUnits}";
      }
      {
        assertion = badUnitNames == [ ];
        message = "services.fleetAgent.allowedUnits contains invalid unit name(s): ${toString badUnitNames}";
      }
      {
        assertion = badContainerNames == [ ];
        message = "services.fleetAgent.allowedDockerContainers contains invalid container name(s): ${toString badContainerNames}";
      }
      {
        assertion = badMounts == [ ];
        message = "services.fleetAgent.monitoredMounts contains invalid mount path(s): ${toString badMounts}";
      }
    ];

    users.groups.fleet-ops = { };
    users.users.fleet-ops = {
      isSystemUser = true;
      description = "Scoped remote fleet-ops SSH ForceCommand user";
      group = "fleet-ops";
      extraGroups = [ "systemd-journal" ];
      shell = pkgs.bash;
      openssh.authorizedKeys.keys = authorizedKeys;
    };

    # Kept at the end of sshd_config so no following directive falls inside this Match block.
    services.openssh.extraConfig = lib.mkAfter ''
      Match User fleet-ops
        AllowTcpForwarding no
        AllowStreamLocalForwarding no
        PermitTunnel no
        X11Forwarding no
        AllowAgentForwarding no
        PermitTTY no
        PermitUserEnvironment no
        ForceCommand ${fleetAgentDispatch}/bin/fleet-agent-dispatch
    '';

    security.polkit = {
      enable = true;
      # Polkit rules execute in Duktape (ES5): stick to `var` and `indexOf`.
      extraConfig = ''
        polkit.addRule(function(action, subject) {
          if (action.id !== "org.freedesktop.systemd1.manage-units" || subject.user !== "fleet-ops") {
            return polkit.Result.NOT_HANDLED;
          }

          var allowedUnits = ${builtins.toJSON cfg.allowedUnits};
          var allowedVerbs = [
            "start",
            "stop",
            "restart",
            "reload"
          ];

          var unit = action.lookup("unit");
          var verb = action.lookup("verb");
          // Never allow stopping tailscaled remotely (would cut off all fleet/HA access).
          if (unit === "tailscaled.service" && verb === "stop") {
            return polkit.Result.NO;
          }
          if (allowedUnits.indexOf(unit) !== -1 && allowedVerbs.indexOf(verb) !== -1) {
            return polkit.Result.YES;
          }

          return polkit.Result.NOT_HANDLED;
        });
      '';
    };

    security.sudo.extraRules =
      lib.optionals hasDocker [
        {
          users = [ "fleet-ops" ];
          runAs = "root:root";
          commands = [
            {
              command = "${fleetDockerHelper}/bin/fleet-docker-helper";
              options = [ "NOPASSWD" ];
            }
          ];
        }
      ]
      ++ lib.optionals cfg.enableNintendoSwitch [
        {
          users = [ "fleet-ops" ];
          runAs = "nintendo-switch:users";
          commands = [
            {
              command = "${fleetSwitchControllersHelper}/bin/fleet-switch-controllers-helper";
              options = [ "NOPASSWD" ];
            }
            {
              command = "${fleetSwitchReadControllers}/bin/fleet-switch-read-controllers \"\"";
              options = [ "NOPASSWD" ];
            }
          ];
        }
        {
          users = [ "fleet-ops" ];
          runAs = "root:root";
          commands = [
            {
              command = "${fleetSwitchUpdateMetadataHelper}/bin/fleet-switch-update-metadata \"\"";
              options = [ "NOPASSWD" ];
            }
          ];
        }
      ];
  };
}
