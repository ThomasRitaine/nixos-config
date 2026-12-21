{
  fileSystems."/var/lib/frigate/recordings" = {
    device = "/dev/disk/by-uuid/75bb1581-d10d-4ba9-9b3b-d92e2569e793";
    fsType = "ext4";
    options = [
      "defaults"
      "noatime"
      "nofail"
      "x-systemd.device-timeout=15s"
    ];
  };

  systemd.services.frigate.unitConfig.RequiresMountsFor = [ "/var/lib/frigate/recordings" ];

  services.beszel.agent.environment.EXTRA_FILESYSTEMS = "/var/lib/frigate/recordings";
}
