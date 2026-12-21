# Local-only Home Assistant on phoenix86 for LAN Wi-Fi lights (Tuya / LSC Smart Connect).
{
  config,
  lib,
  pkgs,
  ...
}:

let
  hassDir = config.services.home-assistant.configDir;
  lanInterfaces = [
    "enp0s13f0u1u1" # Ethernet
    "wlp0s20f3" # Wi-Fi
  ];
in
{
  services.home-assistant = {
    enable = true;

    # Replaces module defaults; keep onboarding components alongside extras.
    extraComponents = [
      "default_config"
      "met"
      "esphome" # for reflashed BK7231 strips
      "isal" # avoids aiohttp missing-isal warning
      "google_translate"
      "radio_browser"
      # Pre-install deps for LAN/BLE discovery domains so HA (--skip-pip) instantiates
      # their config flows cleanly instead of crashing with UnknownHandler tracebacks
      # (allowing them to be ignored once in the UI).
      "apple_tv"
      "freebox"
      "xiaomi_ble"
    ];

    customComponents = with pkgs.home-assistant-custom-components; [
      tuya_local
    ];

    # Omit `homeassistant` block so name, location, and time zone stay editable in the UI.
    config = {
      default_config = { };

      # UI-managed automations, scenes, and scripts
      "automation ui" = "!include automations.yaml";
      "scene ui" = "!include scenes.yaml";
      "script ui" = "!include scripts.yaml";

      # Reduce SSD writes (default: 10)
      recorder.purge_keep_days = 7;
    };
  };

  # Pre-create UI include files required before startup
  systemd.tmpfiles.rules = [
    "f ${hassDir}/automations.yaml 0644 hass hass -"
    "f ${hassDir}/scenes.yaml 0644 hass hass -"
    "f ${hassDir}/scripts.yaml 0644 hass hass -"
  ];

  # Deprioritize below the gaming session (user-1100 slice uses CPUWeight = 200)
  systemd.services.home-assistant.serviceConfig = {
    CPUWeight = 50;
    IOWeight = 50;
  };

  # Restrict web UI and discovery to LAN (tailscale0 is trusted; control uses outbound TCP 6668)
  networking.firewall.interfaces = lib.genAttrs lanInterfaces (_: {
    allowedTCPPorts = [
      8123 # Home Assistant UI / companion app
    ];
    allowedUDPPorts = [
      5353 # mDNS / Zeroconf
      6666 # Tuya discovery (legacy, unencrypted)
      6667 # Tuya discovery (protocol 3.3 / 3.4)
      7000 # Tuya discovery (protocol 3.5)
    ];
  });

  resticSqliteBackups.home-assistant = "${hassDir}/home-assistant_v2.db";
  services.restic.backups.daily = {
    paths = [ hassDir ];
    exclude = [
      "${hassDir}/home-assistant_v2.db"
      "${hassDir}/home-assistant_v2.db-*"
    ];
  };
}
