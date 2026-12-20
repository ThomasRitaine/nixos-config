{
  config,
  lib,
  pkgs,
  ...
}:
{
  imports = [
    ./disko-wd-elements.nix
    ./hardware-configuration.nix
    # ./remote-desktop.nix
    ./users.nix
    ./nginx.nix
    ./thermal.nix
    ./home-assistant.nix
    ./stability.nix
    ../../modules/nixos/server/common.nix
    ../../modules/nixos/cloudflared.nix
    ../../modules/nixos/docker.nix
    ../../modules/nixos/beszel-agent.nix
    ../../modules/nixos/adguardhome.nix
    ../../modules/nixos/fleet-agent
    ../../modules/nixos/nintendo-switch
    (import ../../modules/nixos/tailscale.nix {
      bypassHeadscaleDns = true;
      tags = [ "tag:home" ];
    })
    (import ../../modules/nixos/garage { })
    ./garage-external-drive.nix
    (import ../../modules/nixos/restic { inherit config lib pkgs; })
  ];

  services.fleetAgent = {
    enable = true;
    hubPublicKeyFile = ../../secrets/servers/fleet-ops.pub;
    allowedUnits = [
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
    allowedDockerContainers = [ "dispatcharr" ];
    enableNintendoSwitch = true;
    enableTelemetryChecks = true;
    monitoredMounts = [
      "/"
      "/mnt/wd-elements"
      "/sys/firmware/efi/efivars"
    ];
  };

  system.stateVersion = "24.11";
  boot = {
    loader.timeout = 5;
    loader.systemd-boot.enable = true;
    loader.efi.canTouchEfiVariables = true;
    kernelParams = [
      "consoleblank=30"
      "i8042.nokbd"
    ];
    kernel.sysctl."net.ipv4.ip_nonlocal_bind" = 1;
  };

  swapDevices = [
    {
      device = "/swapfile";
      size = 8192;
    }
  ];

  networking.hostName = "phoenix86";
  networking.networkmanager.enable = true;
  networking.networkmanager.ethernet.macAddress = "8c:3b:4a:68:f9:d4";

  services.logind.settings.Login.HandleLidSwitch = "ignore";
  services.logind.settings.Login.HandleLidSwitchExternalPower = "ignore";

  systemd.targets = {
    sleep.enable = false;
    suspend.enable = false;
    hibernate.enable = false;
    hybrid-sleep.enable = false;
  };
}
