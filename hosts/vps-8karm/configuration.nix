{
  config,
  lib,
  pkgs,
  ...
}:
{
  imports = [
    ./hardware-configuration.nix
    ../../modules/nixos/monitoring
    ../../modules/nixos/server/common.nix
    ../../modules/nixos/antigravity
    ../../modules/nixos/beszel-agent.nix
    ../../modules/nixos/beszel-hub.nix
    ../../modules/nixos/fish.nix
    ../../modules/nixos/docker.nix
    (import ../../modules/nixos/garage { traefikEnable = true; })
    ../../modules/nixos/garage/cli.nix
    ../../modules/nixos/headscale.nix
    (import ../../modules/nixos/restic {
      inherit config lib pkgs;
      enableAppBackup = true;
    })
    (import ../../modules/nixos/tailscale.nix {
      isHeadscaleServer = true;
      operator = "thomas";
      tags = [
        "tag:server"
        "tag:exit"
      ];
    })
    ../../modules/nixos/tor.nix
    ../../modules/nixos/traefik
    ./operator-access.nix
    ./users.nix
  ];

  garageAutoCapacity = "1.2T";

  system.stateVersion = "24.05";

  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = false;

  swapDevices = [{
    device = "/swapfile";
    size = 8192;
  }];

  networking.hostName = "vps-8karm";
}
