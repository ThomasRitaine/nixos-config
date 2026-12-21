{ config, pkgs, ... }:
{
  # Enable node_exporter specifically for the textfile collector
  services.prometheus.exporters.node = {
    enable = true;
    enabledCollectors = [
      "textfile"
      "systemd"
    ];
    extraFlags = [
      "--collector.textfile.directory=/var/lib/node_exporter/textfile"
      "--collector.systemd.unit-include=.*\\.(service|timer|mount)$"
      "--collector.systemd.unit-exclude=^(.+\\.(automount|device|scope|slice)|(run-docker-netns-|run-credentials-|var-lib-docker-overlay2-|run-user-|sys-|proc-|dev-).*\\.mount)$"
    ];
  };

  # Create the directory for the textfile collector
  systemd.tmpfiles.rules = [
    "d /var/lib/node_exporter/textfile 0755 node-exporter node-exporter -"
  ];

  # Run a script on boot to fetch the server's geographic location
  systemd.services.generate-geo-metric = {
    description = "Generate GeoIP Prometheus Metric";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    requires = [ "network-online.target" ];
    path = [
      pkgs.curl
      pkgs.jq
    ];
    script = ''
      set -euo pipefail
      GEO="$(curl -fsS --max-time 10 "http://ip-api.com/json/?fields=status,lat,lon,city")"

      STATUS="$(printf '%s' "$GEO" | jq -r '.status // empty')"
      LAT="$(printf '%s' "$GEO" | jq -r '.lat // empty')"
      LON="$(printf '%s' "$GEO" | jq -r '.lon // empty')"
      CITY="$(printf '%s' "$GEO" | jq -r '(.city // "") | tostring | gsub("\\\\"; "\\\\") | gsub("\""; "\\\"") | gsub("[\\r\\n]"; " ")')"
      HOSTNAME="${config.networking.hostName}"

      if [[ "$STATUS" != "success" ]] \
        || [[ ! "$LAT" =~ ^-?[0-9]+(\.[0-9]+)?$ ]] \
        || [[ ! "$LON" =~ ^-?[0-9]+(\.[0-9]+)?$ ]]; then
        echo "Invalid GeoIP response; refusing to overwrite geo.prom" >&2
        exit 1
      fi

      # Format as a Prometheus metric and write atomically to the textfile directory
      printf 'server_location{hostname="%s",city="%s",lat="%s",lon="%s"} 1\n' \
        "$HOSTNAME" "$CITY" "$LAT" "$LON" > /var/lib/node_exporter/textfile/geo.prom.tmp
      mv /var/lib/node_exporter/textfile/geo.prom.tmp /var/lib/node_exporter/textfile/geo.prom
    '';
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
  };
}
