{ config, ... }:
{
  age.secrets."cloudflare-origin-cert" = {
    file = ../../secrets/servers/phoenix86/cloudflare-origin-cert.age;
    owner = "nginx";
    group = "nginx";
  };

  age.secrets."cloudflare-origin-cert-key" = {
    file = ../../secrets/servers/phoenix86/cloudflare-origin-cert-key.age;
    owner = "nginx";
    group = "nginx";
  };

  services.nginx = {
    enable = true;
    recommendedTlsSettings = true;
    virtualHosts."phoenix86-thomas.ritaine.com" = {
      forceSSL = true;
      sslCertificate = config.age.secrets."cloudflare-origin-cert".path;
      sslCertificateKey = config.age.secrets."cloudflare-origin-cert-key".path;
      root = "/var/www/phoenix86";

      locations."/" = {
        tryFiles = "$uri $uri/ =404";
      };
    };
  };

  systemd.tmpfiles.rules = [
    "d /var/www/phoenix86 0755 nginx nginx -"
  ];

  services.restic.backups.daily.paths = [ "/var/www/phoenix86" ];
}
