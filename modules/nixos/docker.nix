{ pkgs, ... }:
{
  environment.systemPackages = with pkgs; [ docker ];

  virtualisation.docker.enable = true;

  # Stop containers cleanly at shutdown instead of leaving them for
  # systemd-shutdown to kill
  virtualisation.docker.liveRestore = false;

  # Prevent coredump storms from amplifying disk I/O stalls
  # (supersedes systemd.coredump.extraConfig in NixOS 26.05+)
  systemd.coredump.settings.Coredump = {
    Storage = "none";
    ProcessSizeMax = "0";
  };
}
