let
  # --- Deployment keys ---
  thomas = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOFDBWxSC0X5OEFoc+DK8ZmWrDERNQwGzUNG8261IedI Thomas Ritaine";
  age = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICkbqjNa9DfiJbkIpBFCEpIAho54pU6SrA4x4YQxEnWT";

  admins = [
    thomas
    age
  ];

  # --- Hosts keys ---
  vps-8karm = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAID+uyYaOKnjmKqZ8Mi+eYgfEsLi7wYnxcHi7z6xb4b1z";
  phoenix86 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIS+yO1Hkid/PDkYibhe1TtCVL11MzQkMIaP9ThpeDzK";
  antoinette = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPD5xO2Kus9IQqTzJEc73S9wk9brnfrr19+usb8aqC6A";
  box-office = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBYRzUAsiBlIgd6+MKN/Y4oO2YVQw3s4NyekciCCUgLD";
  oracleHosts = {
    orarm = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAID+Y7b+rqdmp99Y6IBnrfs5I9WvAuGbz3pfrsg7A0J+A";
    pharaoh = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJL6MIeBTmTbS6rUFPQ0T1QW0E/TFzD9/g3k+fAXCneO";
    koola = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHcDHGT++TE1b2puzdsFZ3COtca/NudBDzkAM9mqjfPx";
    despo = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEnqFnRsBHrLBxNz5ijujo58S4BpXkConso1m8nssOsp";
    grisou = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIO8gn/7FRr6/hDXWhAKUJlcvlwlfOjduYkOmps8qYrE2";
    sushi = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMkwDkkMJMNYo/10OpEAydmm9eaqNCo7dmHASLpPtcxD";
    mc-estou = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBOni/6GK4fV8rGqCVLcF21x4IT6afHNtXgFzPOYI5sS";
    picsou = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHwk4r75LYPuFd50nxijOyrwuN6gDjfQqHhrfig89Nq8";
    joburg = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIB7daP2Mkqejm5YDiQOkY7hjwOA3Db/NDUgIkNFd0CKv";
    slayyy = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIA0ygKqvWRK0svpxruY+eiQawz/rC6cPVRBu2iTWB86A";
    tik-tac = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILjBcTw2mBwcnJ3THBK/WK3wGVX9/4DiAVutvsyhZaFE";
    sembat = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHyu2K6Vf1KzhYjUqWzvzQMcY4nXAWfv+O82oMs7orKw";
    waterlove = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDnTb5ofVBnpiY8QsesNmhfeV5134fAJdSvmR/uWSOmw";
  };

  servers = [
    vps-8karm
    phoenix86
    antoinette
    box-office
  ]
  ++ (builtins.attrValues oracleHosts);

  mkOracleSecrets = hostname: key: {
    "servers/${hostname}/thomas-password.age".publicKeys = admins ++ [ key ];
    "servers/${hostname}/root-password.age".publicKeys = admins ++ [ key ];
    "servers/${hostname}/restic-password.age".publicKeys = admins ++ [ key ];
  };

  oracleSecrets = builtins.foldl' (
    acc: hostname: acc // (mkOracleSecrets hostname oracleHosts.${hostname})
  ) { } (builtins.attrNames oracleHosts);

in
{
  # vps-8karm
  "servers/vps-8karm/thomas-password.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/root-password.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/app-manager-password.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/restic-password.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/grafana-secret-key.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/cinemistou-bot-channel.env.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/cinemistou-bot-jellyfin.env.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/cinemistou-tmdb.env.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/fleet-ops-ssh-key.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/ha-phoenix86-mcp.env.age".publicKeys = admins ++ [ vps-8karm ];
  "servers/vps-8karm/ha-phoenix86-mcp-path.age".publicKeys = admins ++ [ vps-8karm ];

  # phoenix86
  "servers/phoenix86/thomas-password.age".publicKeys = admins ++ [ phoenix86 ];
  "servers/phoenix86/root-password.age".publicKeys = admins ++ [ phoenix86 ];
  "servers/phoenix86/tissou-password.age".publicKeys = admins ++ [ phoenix86 ];
  "servers/phoenix86/restic-password.age".publicKeys = admins ++ [ phoenix86 ];
  "servers/phoenix86/cloudflare-origin-cert.age".publicKeys = admins ++ [ phoenix86 ];
  "servers/phoenix86/cloudflare-origin-cert-key.age".publicKeys = admins ++ [ phoenix86 ];
  "servers/phoenix86/cloudflared-tunnel-config.age".publicKeys = admins ++ [ phoenix86 ];

  # antoinette
  "servers/antoinette/thomas-password.age".publicKeys = admins ++ [ antoinette ];
  "servers/antoinette/root-password.age".publicKeys = admins ++ [ antoinette ];
  "servers/antoinette/restic-password.age".publicKeys = admins ++ [ antoinette ];

  # box-office
  "servers/box-office/thomas-password.age".publicKeys = admins ++ [ box-office ];
  "servers/box-office/root-password.age".publicKeys = admins ++ [ box-office ];
  "servers/box-office/restic-password.age".publicKeys = admins ++ [ box-office ];
  "servers/box-office/ha-secrets.age".publicKeys = admins ++ [ box-office ];
  "servers/box-office/zwave-secrets.age".publicKeys = admins ++ [ box-office ];
  "servers/box-office/frigate-env.age".publicKeys = admins ++ [ box-office ];
  "servers/box-office/mqtt-password.age".publicKeys = admins ++ [ box-office ];

  # rsync.net
  "servers/rsyncnet-ssh-key.age".publicKeys = admins ++ [ oracleHosts.orarm ];
  "servers/rsyncnet-user.age".publicKeys = admins ++ [ oracleHosts.orarm ];

  # Global
  "servers/foldingathome-token.age".publicKeys = admins ++ servers;
  "servers/tailscale-token.age".publicKeys = admins ++ servers;
  "servers/beszel-key-and-token.age".publicKeys = admins ++ servers;
  "servers/restic-s3-creds.age".publicKeys = admins ++ servers;
  "servers/restic-s3-endpoint.age".publicKeys = admins ++ servers;
  "servers/garage-rpc-secret.age".publicKeys = admins ++ servers;
  "servers/garage-bootstrap-peers.age".publicKeys = admins ++ servers;
  "servers/garage-metrics-token.age".publicKeys = admins ++ servers;
}
// oracleSecrets
