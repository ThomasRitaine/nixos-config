{
  config,
  lib,
  pkgs,
  ...
}:

lib.mkIf (config.networking.hostName == "orarm") {
  age.secrets = {
    rsyncnet-ssh-key = {
      file = ../../../secrets/servers/rsyncnet-ssh-key.age;
      owner = "root";
    };
    rsyncnet-user = {
      file = ../../../secrets/servers/rsyncnet-user.age;
    };
  };

  services.garage.settings.data_dir = lib.mkForce "/mnt/garage-rsyncnet-data";
  garageAutoCapacity = "1T";
  garageAutoZone = "rsyncnet";

  environment.systemPackages = [
    pkgs.rclone
    pkgs.fuse3
  ];

  systemd.services.rclone-rsyncnet-garage = {
    description = "Rclone VFS Mount for Garage Data";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    wants = [
      "network-online.target"
      "garage.service"
    ];
    serviceConfig = {
      Type = "simple";
      ExecStart = pkgs.writeShellScript "rclone-mount" ''
        set -eu
        umask 077
        USER=$(cat ${config.age.secrets.rsyncnet-user.path})
        GARAGE_UID="$(${pkgs.coreutils}/bin/id -u garage)"
        GARAGE_GID="$(${pkgs.coreutils}/bin/id -g garage)"
        mkdir -p /mnt/garage-rsyncnet-data /run/rclone

        cat <<EOF > /run/rclone/rclone.conf
        [rsyncnet]
        type = sftp
        host = $USER.rsync.net
        user = $USER
        key_file = ${config.age.secrets.rsyncnet-ssh-key.path}
        use_insecure_cipher = false
        EOF

        exec ${pkgs.rclone}/bin/rclone mount "rsyncnet:garage_data" /mnt/garage-rsyncnet-data \
          --config=/run/rclone/rclone.conf \
          --vfs-cache-mode=full \
          --vfs-cache-max-size=100G \
          --vfs-cache-max-age=48h \
          --allow-other \
          --uid="$GARAGE_UID" \
          --gid="$GARAGE_GID" \
          --dir-perms=0700 \
          --file-perms=0600 \
          --no-modtime \
          --no-checksum
      '';
      ExecStartPost = pkgs.writeShellScript "wait-rsyncnet-mount" ''
        for _ in $(${pkgs.coreutils}/bin/seq 60); do
          if ${pkgs.util-linux}/bin/mountpoint -q /mnt/garage-rsyncnet-data; then
            exit 0
          fi
          ${pkgs.coreutils}/bin/sleep 1
        done
        echo "Timed out waiting for /mnt/garage-rsyncnet-data mount" >&2
        exit 1
      '';
      ExecStop = pkgs.writeShellScript "unmount-rsyncnet-garage" ''
        if ${pkgs.util-linux}/bin/mountpoint -q /mnt/garage-rsyncnet-data; then
          ${pkgs.fuse3}/bin/fusermount3 -u /mnt/garage-rsyncnet-data
        fi
      '';
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services.garage = {
    after = [ "rclone-rsyncnet-garage.service" ];
    bindsTo = [ "rclone-rsyncnet-garage.service" ];
  };

  systemd.tmpfiles.rules = [
    "d /mnt/garage-rsyncnet-data 0700 garage garage -"
  ];
}
