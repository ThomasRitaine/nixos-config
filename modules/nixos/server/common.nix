{ pkgs, inputs, ... }:
{
  imports = [
    inputs.agenix.nixosModules.default
    ../monitoring/exporters/geo.nix
    ../garbage-collector.nix
    ./firewall.nix
    ./openssh.nix
    ./fail2ban.nix
    ./sudo.nix
  ];

  programs.nix-ld.enable = true;

  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];

  time.timeZone = "Europe/Paris";
  i18n.defaultLocale = "en_US.UTF-8";
  console.keyMap = "fr";

  # Prevent copy fail exploit
  boot.blacklistedKernelModules = [ "algif_aead" ];

  # Prevent coredump storms from amplifying disk I/O stalls
  # (supersedes systemd.coredump.extraConfig in NixOS 26.05+)
  systemd.coredump.settings.Coredump = {
    Storage = "none";
    ProcessSizeMax = "0";
  };

  environment.systemPackages = with pkgs; [ git ];
}
