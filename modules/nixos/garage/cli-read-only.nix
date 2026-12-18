{
  config,
  pkgs,
  ...
}:

let
  garageRoInner = pkgs.writeShellScriptBin "garage-ro-inner" ''
    set -euo pipefail
    GARAGE="${config.services.garage.package}/bin/garage"

    case "''${1:-}" in
      status|stats)
        exec "$GARAGE" -c /etc/garage.toml "$1"
        ;;
      layout)
        [[ "''${2:-}" == "show" ]] || { echo "Denied: only 'layout show' is allowed" >&2; exit 1; }
        exec "$GARAGE" -c /etc/garage.toml layout show
        ;;
      bucket)
        case "''${2:-}" in
          list) exec "$GARAGE" -c /etc/garage.toml bucket list ;;
          info) exec "$GARAGE" -c /etc/garage.toml bucket info "''${3:?bucket name required}" ;;
          *) echo "Denied: only 'bucket list|info' is allowed" >&2; exit 1 ;;
        esac
        ;;
      key)
        [[ "''${2:-}" == "list" ]] || { echo "Denied: only 'key list' is allowed" >&2; exit 1; }
        exec "$GARAGE" -c /etc/garage.toml key list
        ;;
      node)
        [[ "''${2:-}" == "id" ]] || { echo "Denied: only 'node id' is allowed" >&2; exit 1; }
        exec "$GARAGE" -c /etc/garage.toml node id
        ;;
      block)
        [[ "''${2:-}" == "list-errors" ]] || { echo "Denied: only 'block list-errors' is allowed" >&2; exit 1; }
        exec "$GARAGE" -c /etc/garage.toml block list-errors
        ;;
      *)
        echo "Allowed: status | stats | layout show | bucket list | bucket info <name> | key list | node id | block list-errors" >&2
        exit 1
        ;;
    esac
  '';

  garageRo = pkgs.writeShellScriptBin "garage-ro" ''
    exec /run/wrappers/bin/sudo -n ${garageRoInner}/bin/garage-ro-inner "$@"
  '';
in
{
  environment.systemPackages = [ garageRo ];

  security.sudo.extraRules = [
    {
      users = [ "thomas" ];
      commands = [
        {
          command = "${garageRoInner}/bin/garage-ro-inner";
          options = [ "NOPASSWD" ];
        }
      ];
    }
  ];
}
