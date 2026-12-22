{
  config,
  lib,
  pkgs,
  ...
}:
let
  cleanupStaleMediaS3 = pkgs.writeShellScript "cleanup-stale-media-s3" ''
    export PATH="${lib.makeBinPath [ pkgs.coreutils pkgs.gawk pkgs.util-linux ]}"
    exec ${pkgs.bash}/bin/bash ${./cleanup-stale-media-s3.sh}
  '';
in
{
  imports = [
    ./hardware-configuration.nix
    ../../modules/nixos/monitoring
    ../../modules/nixos/server/common.nix
    ../../modules/nixos/antigravity
    ../../modules/nixos/app-manager-apps
    ../../modules/nixos/beszel-agent.nix
    ../../modules/nixos/beszel-hub.nix
    ../../modules/nixos/cinemistou
    ../../modules/nixos/cinemistou-bot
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
  garageAutoZone = "netcup";

  # Netcup virtio-blk defaults to 8192 KB readahead (64x Linux's 128 KB default),
  # causing 10-14x random-read amplification across qBittorrent, Garage, and DBs.
  services.udev.extraRules = ''
    ACTION=="add|change", SUBSYSTEM=="block", KERNEL=="vda", ATTR{queue/read_ahead_kb}="256"
  '';
  systemd.tmpfiles.rules = [
    "w /sys/block/vda/queue/read_ahead_kb - - - - 256"
  ];

  system.stateVersion = "24.05";

  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = false;

  boot.kernel.sysctl = {
    "vm.swappiness" = 10;
    # Cap host-wide dirty page cache to absolute bytes rather than Linux's
    # default 10%/20% ratios (~6.3 GiB / ~12.5 GiB on 64 GiB RAM). Otherwise a
    # container with an io.max write cap (e.g. qBittorrent at 10 MB/s) can queue
    # ~9 GiB of dirty pages and wedge syncfs("/nix/store") during nixos-rebuild
    # switch for 15-30+ minutes. Setting *_bytes zeroes *_ratio automatically;
    # do not configure vm.dirty_ratio or vm.dirty_background_ratio alongside these.
    "vm.dirty_background_bytes" = 67108864; # 64 MiB
    "vm.dirty_bytes" = 268435456; # 256 MiB
  };

  # rclone runs inside Docker (liveRestore = false) and can fail fusermount3 with
  # EBUSY while jellyfin/sonarr/radarr/bazarr are stopping, leaving media-s3 in
  # ENOTCONN and breaking all 5 containers on the next docker.service start.
  assertions = [
    {
      assertion = !config.virtualisation.docker.liveRestore;
      message = "vps-8karm: cleanup-stale-media-s3 assumes virtualisation.docker.liveRestore = false.";
    }
  ];

  systemd.services.docker.serviceConfig = {
    ExecStartPre = [ "${cleanupStaleMediaS3}" ];
    ExecStopPost = [ "${cleanupStaleMediaS3}" ];
  };

  networking.hostName = "vps-8karm";
}
