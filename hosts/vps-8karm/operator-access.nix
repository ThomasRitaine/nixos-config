{
  users.users.thomas.extraGroups = [
    "headscale"
    "restic"
    "fail2ban"
    "systemd-journal"
  ];

  security.polkit = {
    enable = true;
    # Polkit rules execute in Duktape (ES5): stick to `var` and `indexOf`.
    extraConfig = ''
      polkit.addRule(function(action, subject) {
        if (action.id !== "org.freedesktop.systemd1.manage-units" || subject.user !== "thomas") {
          return polkit.Result.NOT_HANDLED;
        }

        var allowedUnits = [
          "garage.service",
          "garage-auto-provision.service",
          "headscale.service",
          "tailscaled.service",
          "tailscaled-set.service",
          "restic-backups-daily.service",
          "docker-sql-databases-dump.service",
          "prometheus-restic-exporter.service",
          "traefik.service",
          "error-pages.service",
          "fail2ban.service",
          "docker.service",
          "grafana.service",
          "prometheus.service",
          "prometheus-node-exporter.service",
          "beszel-agent.service",
          "beszel-hub.service",
          "tor.service",
          "systemd-resolved.service",
          "cinemistou-reqd.service",
          "cinemistou-worker.service",
          "cinemistou-bot-gateway.service",
          "fleet-opsd.service",
          "docker-ha-mcp-phoenix86.service"
        ];
        var allowedVerbs = [
          "start",
          "stop",
          "restart",
          "reload"
        ];

        var unit = action.lookup("unit");
        var verb = action.lookup("verb");
        if (allowedUnits.indexOf(unit) !== -1 && allowedVerbs.indexOf(verb) !== -1) {
          return polkit.Result.YES;
        }

        return polkit.Result.NOT_HANDLED;
      });
    '';
  };
}
