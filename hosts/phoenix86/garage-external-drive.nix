{ lib, pkgs, ... }:
{
  garageAutoCapacity = "1.3T";
  services.garage.settings.data_dir = lib.mkForce [
    {
      path = "/var/lib/garage/data";
      capacity = "300G";
    }
    {
      path = "/mnt/wd-elements/garage-data";
      capacity = "1T";
    }
  ];

  systemd.services.garage = {
    unitConfig.RequiresMountsFor = [ "/mnt/wd-elements" ];
    serviceConfig.ExecStartPre = "+${pkgs.writeShellScript "ensure-wd-elements-garage" ''
      set -eu
      ${pkgs.util-linux}/bin/mountpoint -q /mnt/wd-elements
      ${pkgs.coreutils}/bin/install -d -m 0700 -o garage -g garage /mnt/wd-elements/garage-data
    ''}";
  };

  services.beszel.agent.environment.EXTRA_FILESYSTEMS = "/mnt/wd-elements";
}
