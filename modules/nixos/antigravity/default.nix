{
  inputs,
  pkgs,
  ...
}:

{
  imports = [
    ./fleet
    ./memory
    ./review
  ];

  environment.systemPackages = [
    inputs.antigravity-nix.packages.${pkgs.stdenv.hostPlatform.system}.google-antigravity-cli
  ];

  # Keep user daemons (antigravity-cli-daemon & personal-memory-daemon) alive across SSH logouts/reboots
  users.users.thomas.linger = true;

  programs.nix-ld.libraries = with pkgs; [
    stdenv.cc.cc.lib
    zlib
    openssl
    glib
  ];
}
