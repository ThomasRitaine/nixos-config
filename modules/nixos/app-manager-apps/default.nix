{
  lib,
  pkgs,
  ...
}:

# `app-manager-apps`: lets thomas (and agents running as thomas) create and
# operate docker compose apps in /home/app-manager/applications without opening
# /home/app-manager (0700) or granting a general `sudo -u app-manager`.
# Same scoped NOPASSWD pattern as `garage` and `cinemistou-media`.
let
  appsRoot = "/home/app-manager/applications";

  innerPath = lib.makeBinPath [
    pkgs.coreutils
    pkgs.findutils
    pkgs.gnutar
    pkgs.rsync
    pkgs.docker
  ];

  appManagerAppsInner = pkgs.writeShellScriptBin "app-manager-apps-inner" ''
    export PATH="${innerPath}"
    export HOME="/home/app-manager"
    export APPS_ROOT="${appsRoot}"
    umask 0027
    exec ${pkgs.bash}/bin/bash ${./app-manager-apps-inner.sh} "$@"
  '';

  appManagerApps = pkgs.writeShellScriptBin "app-manager-apps" ''
    export PATH="${lib.makeBinPath [ pkgs.coreutils pkgs.gnutar ]}:$PATH"
    export APPS_INNER="${appManagerAppsInner}/bin/app-manager-apps-inner"
    if [[ "$(${pkgs.coreutils}/bin/id -un)" == "app-manager" ]]; then
      export APPS_SUDO=""
    else
      export APPS_SUDO="/run/wrappers/bin/sudo"
    fi
    exec ${pkgs.bash}/bin/bash ${./app-manager-apps.sh} "$@"
  '';
in
{
  environment.systemPackages = [ appManagerApps ];

  security.sudo.extraRules = [
    {
      users = [ "thomas" ];
      runAs = "app-manager:users";
      commands = [
        {
          command = "${appManagerAppsInner}/bin/app-manager-apps-inner";
          options = [ "NOPASSWD" ];
        }
      ];
    }
  ];
}
