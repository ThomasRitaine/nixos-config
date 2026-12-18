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
    ../../modules/nixos/nintendo-switch
    (import ../../modules/nixos/tailscale.nix {
      bypassHeadscaleDns = true;
      tags = [ "tag:home" ];
    })
    (import ../../modules/nixos/garage.nix { })
    ./garage-external-drive.nix
    (import ../../modules/nixos/restic { inherit config lib pkgs; })
  ];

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
