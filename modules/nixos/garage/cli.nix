{
  config,
  lib,
  pkgs,
  ...
}:

let
  garageCliInner = pkgs.writeShellScriptBin "garage-cli-inner" ''
    set -euo pipefail
    unset GARAGE_CONFIG_FILE GARAGE_RPC_SECRET GARAGE_RPC_SECRET_FILE \
      GARAGE_ADMIN_TOKEN GARAGE_ADMIN_TOKEN_FILE \
      GARAGE_METRICS_TOKEN GARAGE_METRICS_TOKEN_FILE \
      GARAGE_ALLOW_WORLD_READABLE_SECRETS

    # Inspect only global options (before the subcommand) so subcommand flags
    # like `garage layout assign -c 1.2T` remain unaffected.
    subcmd=""
    skip_next=0
    for arg in "$@"; do
      if [[ "$skip_next" -eq 1 ]]; then
        skip_next=0
        continue
      fi
      case "$arg" in
        -c|--config|--config=*|-s|--rpc-secret|--rpc-secret=*|--rpc-secret-file|--rpc-secret-file=*|--admin-token|--admin-token=*|--admin-token-file|--admin-token-file=*|--metrics-token|--metrics-token=*|--metrics-token-file|--metrics-token-file=*|--allow-world-readable-secrets|--allow-world-readable-secrets=*)
          echo "Denied: global option '$arg' cannot be overridden" >&2
          exit 1
          ;;
        -h|--rpc-host)
          skip_next=1
          ;;
        --rpc-host=*|--help|-V|--version)
          ;;
        -*)
          echo "Denied: unrecognized global option '$arg'" >&2
          exit 1
          ;;
        *)
          subcmd="$arg"
          break
          ;;
      esac
    done

    case "$subcmd" in
      server|offline-repair|convert-db)
        echo "Denied: local daemon/offline command '$subcmd' requires root" >&2
        exit 1
        ;;
    esac

    exec ${config.services.garage.package}/bin/garage -c /etc/garage.toml "$@"
  '';

  garageCli = lib.hiPrio (
    pkgs.writeShellScriptBin "garage" ''
      if [[ "$(${pkgs.coreutils}/bin/id -u)" -eq 0 ]]; then
        exec ${config.services.garage.package}/bin/garage "$@"
      fi
      exec /run/wrappers/bin/sudo -n -u garage ${garageCliInner}/bin/garage-cli-inner "$@"
    ''
  );
in
{
  environment.systemPackages = [ garageCli ];

  security.sudo.extraRules = [
    {
      users = [ "thomas" ];
      runAs = "garage:garage";
      commands = [
        {
          command = "${garageCliInner}/bin/garage-cli-inner";
          options = [ "NOPASSWD" ];
        }
      ];
    }
  ];
}
