{ lib, pkgs, ... }:
let
  prepareWdElementsGarage = pkgs.writeShellApplication {
    name = "prepare-wd-elements-garage";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.util-linux
    ];
    text = builtins.readFile ./prepare-wd-elements-garage.sh;
  };
in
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
    serviceConfig.ExecStartPre = lib.mkAfter [
      "+${prepareWdElementsGarage}/bin/prepare-wd-elements-garage"
    ];
  };

  services.beszel.agent.environment.EXTRA_FILESYSTEMS = "/mnt/wd-elements";
}
