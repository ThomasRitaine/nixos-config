{
  traefikEnable ? false,
  domain ? "s3.thomas.ritaine.com",
}:
{
  config,
  pkgs,
  lib,
  ...
}:
let
  domainEscaped = lib.replaceStrings [ "." ] [ "\\." ] domain;
  garageMigrateOwnership = pkgs.writeShellApplication {
    name = "garage-migrate-ownership";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.util-linux
    ];
    text = builtins.readFile ./migrate-ownership.sh;
  };
  garageAutoProvision = pkgs.writeShellApplication {
    name = "garage-auto-provision";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.jq
      config.services.garage.package
    ];
    text = builtins.readFile ./auto-provision.sh;
  };
in
{
  options.garageAutoCapacity = lib.mkOption {
    type = lib.types.str;
    default = "175G";
    description = "Default capacity assigned to Garage nodes by the auto-provision script.";
  };

  options.garageAutoZone = lib.mkOption {
    type = lib.types.str;
    default = "default";
    description = "Default zone assigned to unassigned Garage nodes by the auto-provision script.";
  };

  config = {
    age.secrets.garage-rpc-secret = {
      file = ../../../secrets/servers/garage-rpc-secret.age;
      owner = "garage";
      group = "garage";
    };

    age.secrets.garage-bootstrap-peers = {
      file = ../../../secrets/servers/garage-bootstrap-peers.age;
      owner = "garage";
      group = "garage";
    };

    age.secrets.garage-metrics-token = {
      file = ../../../secrets/servers/garage-metrics-token.age;
      owner = "garage";
      group = "garage";
    };

    users.users.garage = {
      isSystemUser = true;
      group = "garage";
      description = "Garage Object Storage User";
    };
    users.groups.garage = { };

    services.garage = {
      enable = true;
      package = pkgs.garage_2;

      settings = {
        metadata_dir = "/var/lib/garage/meta";
        data_dir = "/var/lib/garage/data";
        db_engine = "sqlite";

        metadata_auto_snapshot_interval = "6h";
        replication_factor = 2;
        consistency_mode = "consistent";
        compression_level = 1;

        # RPC (Inter-node communication)
        rpc_bind_addr = "[::]:3901";
        rpc_public_addr = "${config.networking.hostName}.internal:3901";
        rpc_secret_file = config.age.secrets.garage-rpc-secret.path;

        # S3 API
        s3_api = {
          s3_region = "eu-west-1";
          api_bind_addr = "[::]:3900";
          root_domain = ".${domain}";
        };

        # Web Static Hosting
        s3_web = {
          bind_addr = "[::]:3902";
          root_domain = ".web.${domain}";
          add_host_to_metrics = false;
        };

        # Admin API
        admin = {
          api_bind_addr = "[::]:3903";
        };
      };
    };

    systemd.services.garage.environment = {
      GARAGE_METRICS_TOKEN_FILE = config.age.secrets.garage-metrics-token.path;
    };

    systemd.services.garage.serviceConfig = {
      DynamicUser = false;
      User = "garage";
      Group = "garage";
      Restart = "always";
      RestartSec = "5s";
      TimeoutStartSec = "15min";
      ExecStartPre = [
        "+${garageMigrateOwnership}/bin/garage-migrate-ownership"
      ];
    };

    # Automatically register the node to the cluster when unassigned
    systemd.services.garage-auto-provision = {
      description = "Garage Capacity Assignment";
      wantedBy = [ "multi-user.target" ];
      after = [ "garage.service" ];
      requires = [ "garage.service" ];
      environment = {
        GARAGE_HOSTNAME = config.networking.hostName;
        GARAGE_CAPACITY = config.garageAutoCapacity;
        GARAGE_ZONE = config.garageAutoZone;
        BOOTSTRAP_PEERS_FILE = config.age.secrets.garage-bootstrap-peers.path;
      };
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        User = "garage";
        Group = "garage";
        ExecStart = "${garageAutoProvision}/bin/garage-auto-provision";
      };
    };

    # RPC (3901) and Admin/Metrics (3903) traverse tailscale0 (trustedInterfaces).
    # API ports are accessed via Traefik (localhost) or Tailscale (internal).

    # Traefik exposing
    environment.etc."traefik/dynamic/garage.yml" = lib.mkIf traefikEnable {
      text = ''
        http:
          routers:
            garage-s3-api:
              rule: 'Host(`${domain}`) || HostRegexp(`^.+\.${domainEscaped}$`)'
              entryPoints:
                - "websecure"
              service: "garage-s3-api"

            garage-s3-web:
              rule: 'Host(`web.${domain}`) || HostRegexp(`^.+\.web\.${domainEscaped}$`)'
              entryPoints:
                - "websecure"
              service: "garage-s3-web"

          services:
            garage-s3-api:
              loadBalancer:
                servers:
                  - url: "http://127.0.0.1:3900"

            garage-s3-web:
              loadBalancer:
                servers:
                  - url: "http://127.0.0.1:3902"
      '';
    };

    # Backup: only the cluster layout (tiny, identical on all nodes, safe to copy live).
    # The metadata DB itself is NOT backed up with restic:
    # - Node loss is covered by replication_factor = 2 (rebuild via layout --replace).
    # - Local DB corruption is covered by metadata_auto_snapshot_interval above,
    #   or by deleting the DB and running a full table repair from replicas.
    services.restic.backups.daily.paths = [ "/var/lib/garage/meta/cluster_layout" ];
  };
}
