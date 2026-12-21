{ email }:

{
  api = {
    dashboard = true;
  };

  log = {
    level = "ERROR";
    format = "common";
  };

  accessLog = { format = "common"; };

  entryPoints = {
    web = {
      address = ":80";
      http = {
        redirections = {
          entryPoint = {
            to = "websecure";
            scheme = "https";
          };
        };
      };
    };

    websecure = {
      address = ":443";
      asDefault = true;
      http = {
        # error-pages@file is opt-in per HTML router so S3 XML (garage-s3-api),
        # Headscale, Authentik, Vaultwarden, Shlink, *arr, and JSON APIs preserve
        # their native error payloads.
        middlewares = [
          "nofloc@file"
          "secureHeaders@file"
        ];
        tls = { certResolver = "letsencrypt"; };
      };
    };

    metrics = {
      address = "127.0.0.1:8082";
    };
  };

  metrics = {
    prometheus = {
      addEntryPointsLabels = true;
      addRoutersLabels = true;
      addServicesLabels = true;
      entryPoint = "metrics";
    };
  };

  providers = {
    docker = {
      endpoint = "unix:///var/run/docker.sock";
      exposedByDefault = false;
      network = "traefik";
    };

    file = {
      directory = "/etc/traefik/dynamic";
      watch = true;
    };
  };

  certificatesResolvers = {
    letsencrypt = {
      acme = {
        email = email;
        storage = "/var/lib/traefik/certificates/acme.json";
        tlsChallenge = true;
      };
    };
  };

  experimental = {
    plugins = {
      checkheadersplugin = {
        moduleName = "github.com/dkijkuit/checkheadersplugin";
        version = "v0.3.1";
      };
      cloudflarewarp = {
        moduleName = "github.com/fma965/cloudflarewarp";
        version = "v1.0.0";
      };
    };
  };
}
