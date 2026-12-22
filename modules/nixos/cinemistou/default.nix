{
  config,
  lib,
  pkgs,
  ...
}:

let
  tmdbSecretFile = ../../../secrets/servers/vps-8karm/cinemistou-tmdb.env.age;
  hasTmdbSecret = builtins.pathExists tmdbSecretFile;
  hasJellyfinSecret = config.age.secrets ? cinemistou-bot-jellyfin;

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

  cinemistouRatingsInner = pkgs.writeShellScriptBin "cinemistou-ratings-inner" ''
    set -euo pipefail
    export PATH="${lib.makeBinPath [ pkgs.coreutils ]}"
    cd /home/app-manager || exit 1

    load_env_file() {
      local file="$1"
      local line key val
      if [ ! -r "$file" ]; then
        echo "WARNING: Secret file not readable: $file" >&2
        return 0
      fi
      while IFS= read -r line || [ -n "$line" ]; do
        line="''${line%$'\r'}"
        case "$line" in
          ""|\#*) continue ;;
        esac
        if [[ "$line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
          key="''${BASH_REMATCH[1]}"
          val="''${BASH_REMATCH[2]}"
          if [[ "$val" =~ ^\"(.*)\"$ || "$val" =~ ^\'(.*)\'$ ]]; then
            val="''${BASH_REMATCH[1]}"
          fi
          export "$key=$val"
        fi
      done < "$file"
    }

    ${lib.optionalString hasTmdbSecret ''
      load_env_file ${lib.escapeShellArg config.age.secrets.cinemistou-tmdb.path}
    ''}
    ${lib.optionalString hasJellyfinSecret ''
      load_env_file ${lib.escapeShellArg config.age.secrets.cinemistou-bot-jellyfin.path}
    ''}
    export CINEMISTOU_RATINGS_OVERRIDES="${./ratings-overrides.json}"
    export PYTHONDONTWRITEBYTECODE=1
    exec ${pkgs.python3}/bin/python3 ${./ratings.py} "$@"
  '';

  cinemistouRatings = pkgs.writeShellScriptBin "cinemistou-ratings" ''
    if [[ "$(${pkgs.coreutils}/bin/id -un)" == "app-manager" ]]; then
      exec ${cinemistouRatingsInner}/bin/cinemistou-ratings-inner "$@"
    fi
    exec /run/wrappers/bin/sudo -n -u app-manager ${cinemistouRatingsInner}/bin/cinemistou-ratings-inner "$@"
  '';
in
{
  age.secrets = lib.optionalAttrs hasTmdbSecret {
    cinemistou-tmdb = {
      file = tmdbSecretFile;
      owner = "app-manager";
      group = "users";
      mode = "0400";
    };
  };

  environment.systemPackages = [
    cinemistouMedia
    cinemistouRatings
  ];

  systemd.services = lib.optionalAttrs hasTmdbSecret {
    cinemistou-ratings-sync = {
      description = "Sync TMDB parental age ratings for newly added Cinemistou media";
      after = [ "network-online.target" "docker.service" ];
      wants = [ "network-online.target" ];
      serviceConfig = {
        Type = "oneshot";
        User = "app-manager";
        Group = "users";
        SupplementaryGroups = [ "docker" ];
        ExecStart = "${cinemistouRatingsInner}/bin/cinemistou-ratings-inner sync --source api --only-missing --apply";
        MemoryMax = "256M";
      };
    };
  };

  systemd.timers = lib.optionalAttrs hasTmdbSecret {
    cinemistou-ratings-sync = {
      description = "Hourly TMDB parental age-rating sync for new Cinemistou media";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "hourly";
        RandomizedDelaySec = "5m";
        Persistent = true;
      };
    };
  };

  security.sudo.extraRules = [
    {
      users = [ "thomas" ];
      runAs = "app-manager:users";
      commands = [
        {
          command = "${cinemistouMediaInner}/bin/cinemistou-media-inner";
          options = [ "NOPASSWD" ];
        }
        {
          command = "${cinemistouRatingsInner}/bin/cinemistou-ratings-inner";
          options = [ "NOPASSWD" ];
        }
      ];
    }
  ];
}
