{
  lib,
  pkgs,
  ...
}:

let
  runtimePath = lib.makeBinPath [
    pkgs.coreutils
    pkgs.findutils
    pkgs.gnugrep
    pkgs.gnused
    pkgs.rsync
    pkgs.util-linux
    pkgs.ffmpeg-headless
    pkgs.unar
    pkgs.jq
  ];

  cinemistouMediaInner = pkgs.writeShellScriptBin "cinemistou-media-inner" ''
    export PATH="${runtimePath}"
    cd /home/app-manager || exit 1
    exec ${pkgs.bash}/bin/bash ${./cinemistou-media.sh} "$@"
  '';

  cinemistouMedia = pkgs.writeShellScriptBin "cinemistou-media" ''
    if [[ "$(${pkgs.coreutils}/bin/id -un)" == "app-manager" ]]; then
      exec ${cinemistouMediaInner}/bin/cinemistou-media-inner "$@"
    fi
    exec /run/wrappers/bin/sudo -n -u app-manager ${cinemistouMediaInner}/bin/cinemistou-media-inner "$@"
  '';
in
{
  environment.systemPackages = [ cinemistouMedia ];

  security.sudo.extraRules = [
    {
      users = [ "thomas" ];
      runAs = "app-manager:users";
      commands = [
        {
          command = "${cinemistouMediaInner}/bin/cinemistou-media-inner";
          options = [ "NOPASSWD" ];
        }
      ];
    }
  ];
}
