let
  domain = "beszel.thomas.ritaine.com";
in
{
  services.beszel.hub = {
    enable = true;
    host = "0.0.0.0";
    port = 8090;
    environment = {
      APP_URL = "https://${domain}";
    };
  };

  environment.etc."traefik/dynamic/beszel.yml" = {
    text = ''
      http:
        routers:
          beszel:
            rule: "Host(`${domain}`)"
            entryPoints:
              - "websecure"
            service: "beszel"

        services:
          beszel:
            loadBalancer:
              servers:
                - url: "http://127.0.0.1:8090"
    '';
  };

  # DynamicUser=true stores state in /var/lib/private/beszel-hub (/var/lib/beszel-hub is a
  # symlink that Restic does not dereference). Snapshot data.db online and exclude live/ephemeral DBs.
  resticSqliteBackups.beszel-hub = "/var/lib/private/beszel-hub/beszel_data/data.db";
  services.restic.backups.daily = {
    paths = [ "/var/lib/private/beszel-hub" ];
    exclude = [
      "/var/lib/private/beszel-hub/beszel_data/*.db"
      "/var/lib/private/beszel-hub/beszel_data/*.db-*"
    ];
  };
}
