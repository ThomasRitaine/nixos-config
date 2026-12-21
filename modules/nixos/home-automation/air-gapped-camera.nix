{ pkgs, ... }:
{
  # ---------------------------------------------------------------------------
  # 1. NETWORK CONFIGURATION FOR enp1s0
  # ---------------------------------------------------------------------------
  networking.networkmanager.unmanaged = [
    "enp1s0"
    "interface-name:enp1s0"
  ];
  networking.firewall.interfaces.enp1s0.allowedUDPPorts = [ 67 ];

  # Enforce air-gap forwarding block in an inet nftables hook at priority -10
  # so tailscale's ts-forward chain (priority 0) can never bypass it on restart.
  systemd.services.camera-airgap-firewall = {
    description = "Enforce enp1s0 air-gap FORWARD drop rules before iptables/ts-forward";
    wantedBy = [ "sysinit.target" ];
    wants = [ "network-pre.target" ];
    after = [ "systemd-modules-load.service" ];
    before = [
      "network-pre.target"
      "firewall.service"
      "tailscaled.service"
      "shutdown.target"
    ];
    conflicts = [ "shutdown.target" ];
    unitConfig.DefaultDependencies = false;
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      ExecStart = pkgs.writeShellScript "camera-airgap-nft-apply" ''
        set -eu
        ${pkgs.nftables}/bin/nft -f - <<'EOF'
        table inet camera_airgap
        delete table inet camera_airgap
        table inet camera_airgap {
          chain forward {
            type filter hook forward priority -10; policy accept;
            iifname "enp1s0" drop
            oifname "enp1s0" drop
          }
        }
        EOF
      '';
      ExecStop = pkgs.writeShellScript "camera-airgap-nft-stop" ''
        ${pkgs.nftables}/bin/nft delete table inet camera_airgap 2>/dev/null || true
      '';
    };
  };

  systemd.network.enable = true;
  systemd.network.wait-online.enable = false;

  systemd.network.networks."10-camera-enp1s0" = {
    matchConfig.Name = "enp1s0";
    address = [ "192.168.20.1/24" ];
    networkConfig = {
      LinkLocalAddressing = "ipv6";
      ConfigureWithoutCarrier = true;
    };
    linkConfig.RequiredForOnline = "no";
  };

  networking.hosts = {
    "192.168.20.50" = [
      "camera-entrance.home.arpa"
      "camera-entrance"
    ];
  };

  # ---------------------------------------------------------------------------
  # 2. ISOLATED DHCP SERVER (dnsmasq)
  # ---------------------------------------------------------------------------
  services.dnsmasq = {
    enable = true;
    settings = {
      port = 0; # Pure DHCP mode
      interface = "enp1s0";
      bind-dynamic = true;

      # Pinned static lease
      dhcp-host = "d0:3b:f4:06:af:a0,192.168.20.50,camera-entrance,24h";
      dhcp-range = [ "192.168.20.50,192.168.20.100,255.255.255.0,24h" ];
      domain = "home.arpa";
      local = "/home.arpa/";

      # Provide standard subnet mask & gateway (point to Mini PC).
      # FORWARD drop rules above enforce air-gap isolation even with Tailscale forwarding enabled.
      dhcp-option = [
        "option:netmask,255.255.255.0"
        "option:router,192.168.20.1"
      ];
    };
  };

  systemd.services.dnsmasq.after = [
    "network.target"
    "systemd-networkd.service"
  ];
}
