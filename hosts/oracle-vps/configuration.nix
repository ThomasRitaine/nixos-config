{
  config,
  lib,
  pkgs,
  ...
}:
{
  imports = [
    ./disk-config.nix
    ./hardware-configuration.nix
    ../../modules/nixos/server/common.nix
    ../../modules/nixos/beszel-agent.nix
    ../../modules/nixos/foldingathome.nix
    (import ../../modules/nixos/restic { inherit config lib pkgs; })
    (import ../../modules/nixos/garage { })
    ../../modules/nixos/garage/rsyncnet.nix
    (import ../../modules/nixos/tailscale.nix {
      tags = [
        "tag:server"
        "tag:exit"
      ];
    })
    ./users.nix
  ];

  system.stateVersion = "24.11";
  garageAutoZone = lib.mkDefault "oracle";

  boot = {
    loader = {
      systemd-boot.enable = true;
      efi = {
        canTouchEfiVariables = true;
        efiSysMountPoint = "/boot";
      };
    };
  };

  swapDevices = [{
    device = "/swapfile";
    size = 4096;
  }];
}
