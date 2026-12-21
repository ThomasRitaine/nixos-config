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
    serviceConfig.ExecStartPre = "+${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root /mnt/wd-elements/garage-data";
  };

  services.beszel.agent.environment.EXTRA_FILESYSTEMS = "/mnt/wd-elements";
}
