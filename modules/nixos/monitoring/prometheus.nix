{
  config,
  lib,
  oracleHosts ? [ ],
  ...
}:

let
  additionalHosts = [
    "phoenix86"
    # Disabled while long-offline; uncomment to resume scraping if brought back online:
    # "antoinette" # Offline in Headscale since 2026-07-19 (154d); not in Garage cluster
    # "box-office" # Offline in Headscale since 2026-08-28 (114d)
  ];
  allHosts = lib.unique ([ config.networking.hostName ] ++ additionalHosts ++ oracleHosts);
  garageHosts = lib.remove "box-office" allHosts;

  garageTargets = builtins.map (host: "${host}.internal:3903") garageHosts;
  resticTargets = builtins.map (host: "${host}.internal:9753") allHosts;
  nodeTargets = builtins.map (host: "${host}.internal:9100") allHosts;
in
{
  systemd.services.prometheus.serviceConfig.LoadCredential = [
    "garage-token:${config.age.secrets.garage-metrics-token.path}"
  ];

  services.prometheus = {
    enable = true;
    listenAddress = "127.0.0.1";
    port = 9090;
    retentionTime = "30d";
    extraFlags = [ "--storage.tsdb.retention.size=5GB" ];
    checkConfig = false;

    scrapeConfigs = [
      {
        job_name = "traefik";
        static_configs = [
          {
            targets = [ "127.0.0.1:8082" ];
          }
        ];
      }
      {
        job_name = "garage";
        scrape_interval = "30s";
        bearer_token_file = "/run/credentials/prometheus.service/garage-token";
        static_configs = [
          {
            targets = garageTargets;
          }
        ];
      }
      {
        job_name = "restic";
        scrape_interval = "5m";
        static_configs = [
          {
            targets = resticTargets;
          }
        ];
      }
      {
        job_name = "node_exporter";
        static_configs = [
          {
            targets = nodeTargets;
          }
        ];
      }
      {
        job_name = "prometheus";
        static_configs = [
          {
            targets = [ "127.0.0.1:${toString config.services.prometheus.port}" ];
          }
        ];
      }
    ];
  };
}
