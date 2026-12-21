# Traefik, `acme.json`, WordPress Logs, Docker Memory Limits & Prometheus Hygiene (`vps-8karm`)

Status: **NixOS changes staged locally on branch `agy/infra-cleanups`; no live files, certificates, containers, or volumes modified.**

> [!CAUTION]
> **Kept unattached Docker volumes — NEVER delete:**
> `ai-art-tv_*`, `vinyle-art_*`, `nextcloud_aio_*`, `auto-midjourney_image`, `picsou_database_data`, `n8n_db_storage`.
> Never run `docker volume prune` or `docker compose down -v`.
> Also **never** remove seeding qBittorrent torrents in `/downloads/completed`.

## 1. Traefik `error-pages@file` & Catch-all ACME

Staged in `modules/nixos/traefik/static.nix` and `modules/nixos/traefik/dynamic/error-pages.yml`:
- Removed `error-pages@file` from `entryPoints.websecure.http.middlewares` so S3 XML (`garage-s3-api`), Headscale, Authentik, Vaultwarden, Shlink, `*arr`, and JSON APIs preserve their native error responses.
- HTML-only routers can opt back in individually via Docker label (if the router already has `middlewares`, **append** `,error-pages@file` rather than replacing the label):
  ```yaml
  - "traefik.http.routers.<router-name>.middlewares=error-pages@file"
  ```
- Added `tls: {}` on `error-pages-router` (`HostRegexp(\`.+\`)`) to override `websecure`'s default `certResolver` and prevent arbitrary unmatched SNI hosts from triggering Let's Encrypt ACME orders.

**Observed follow-up (`*.cinemistou.com` ACME noise):**
Eight routers under `*.cinemistou.com` behind Cloudflare proxy continuously fail `tls-alpn-01` (`403 Cannot negotiate ALPN protocol "acme-tls/1"`) and hit Let's Encrypt `429` rate limits, cluttering `journalctl -u traefik`. Consider switching `*.cinemistou.com` to a DNS-01 resolver or a Cloudflare Origin Certificate.

## 2. `acme.json` Cleanup Procedure

Verified live certificates in `/var/lib/traefik/certificates/acme.json` (via `http://127.0.0.1:8082/metrics`) to remove:

| Main domain (CN) | Serial | Expiry (UTC) | Reason |
| --- | --- | --- | --- |
| `vinyle-art.com` | `605612333683671104564189393492612357152553` | `2026-02-13` (`1770986980`) | Expired (~-310d); daily `NXDOMAIN` renewal failure |
| `api.console.dify.thomas.ritaine.com` | `506022335396979426449443099981772850674388` | `2027-03-17` (`1805306387`) | Duplicate/stale (5 SANs incl. `app.dify`; no `dify` container running) |
| `api.console.dify.thomas.ritaine.com` | `590143224059113189183308263251774860770703` | `2027-01-15` (`1800041062`) | Duplicate/stale (5 SANs incl. `app.dify`; no `dify` container running) |
| `api.console.dify.thomas.ritaine.com` | `517400036013776816271153361282525594156171` | `2027-01-15` (`1800041054`) | Duplicate/stale (4 SANs; no `dify` container running) |
| `api.console.dify.thomas.ritaine.com` | `573653980267858779992922943184557818848048` | `2027-03-17` (`1805306377`) | Duplicate/stale (4 SANs; no `dify` container running) |

Atomic cleanup steps (run as `root` on `vps-8karm`):

```bash
set -euo pipefail
umask 077
ACME="/var/lib/traefik/certificates/acme.json"
BACKUP="${ACME}.bak.$(date +%Y%m%d-%H%M%S)"
TMP="${ACME}.tmp"
cleanup() { rm -f "$TMP"; }
trap cleanup EXIT

systemctl stop traefik.service
# If any command below exits early, restart Traefik manually after inspecting $BACKUP:
#   systemctl start traefik.service
cp -a "$ACME" "$BACKUP"

# Inspect cert count and targets before filtering
BEFORE="$(jq '.letsencrypt.Certificates | length' "$ACME")"
echo "Before cert count: $BEFORE"
jq -r '.letsencrypt.Certificates[] | select(.domain.main == "vinyle-art.com" or .domain.main == "api.console.dify.thomas.ritaine.com") | "\(.domain.main)\t\(.domain.sans // [])"' "$ACME"

# Drop expired vinyle-art.com and all stale dify certs
jq '.letsencrypt.Certificates |= map(select(.domain.main != "vinyle-art.com" and .domain.main != "api.console.dify.thomas.ritaine.com"))' "$ACME" > "$TMP"

# Validate JSON & exact cert drop count (must drop by 5), then replace atomically
AFTER="$(jq -e '.letsencrypt.Certificates | length' "$TMP")"
echo "After cert count: $AFTER"
(( BEFORE - AFTER == 5 )) || { echo "ERROR: expected drop of 5 certs, got $((BEFORE - AFTER)); aborting" >&2; exit 1; }

chown traefik:traefik "$TMP"
chmod 0600 "$TMP"
mv -f "$TMP" "$ACME"

systemctl start traefik.service
sleep 5
METRICS="$(curl -fsS http://127.0.0.1:8082/metrics)"
if grep -E 'vinyle-art\.com|dify\.thomas' <<<"$METRICS"; then
  echo "WARNING: removed certs still present in Traefik metrics" >&2
  exit 1
fi
echo "Clean: removed certs absent"
journalctl -u traefik -n 30 --no-pager
```

*(Variant if you still want to keep the single newest 5-SAN `dify` cert instead of dropping all 4: filter out `vinyle-art.com`, inspect each `api.console.dify.thomas.ritaine.com` cert's SAN count and expiry via `openssl x509 -noout -enddate`, and exclude the 3 older/4-SAN serials explicitly — SAN count alone matches two certs per group.)*

## 3. `wordpress-asmane-avocat` 5xx / 499 Log Audit

7-day Traefik + Apache + MariaDB findings (verified 2026-12-21):
- **>99% of site traffic is `POST /xmlrpc.php` botnet noise**: **84,709** `200`, **562** `499`, **74** `502`. Spoofed `WordPress.com` / `Jetpack` User-Agents originating from non-Automattic IPs (`212.86.76.66`, `59.152.102.239`, `112.134.140.137`, `183.82.135.167`, `102.221.56.39`, `207.191.255.82`).
- **100% of `502` responses** (`2–14/day` normally, plus `21` during the `2026-12-21 08:54–08:56` Docker restart) were `POST /xmlrpc.php`.
- **`499` responses** were `POST /xmlrpc.php` client disconnects, plus ~40 `/.env.*` scanner requests on `2026-12-21 05:43 UTC` (`45.138.12.74`) rewritten through `error-pages@file`, plus 1 normal async `wp-cron.php` self-call.
- **5 `500` responses** on `2026-12-20 15:18–15:21 UTC` came from scanner `129.150.61.187` hitting internal PHP files directly (`wp-config-sample.php`, `wp-settings.php`, `wp-includes/blocks/{latest-posts,rss,search}.php`).
- **Zero 5xx errors on legitimate visitor traffic.** MariaDB `12.1.2` logs are clean (normal shutdown/startup only).

Recommended remediation (after confirming Thomas does not use Jetpack or the WordPress mobile app):
1. Block `/xmlrpc.php` in WordPress `.htaccess`:
   ```apache
   <Files xmlrpc.php>
     Require all denied
   </Files>
   ```
   *(Or block via a higher-priority Traefik middleware/route returning `403`.)*
2. Block direct HTTP access to `wp-config-sample.php` and `wp-includes/*.php` (except required front-end assets) in `.htaccess`.

## 4. Memory Limits for All 38 Uncapped Docker Containers

Host RAM baseline: **`62.64 GiB`** (and commit `491f42f` on `origin/main` removes `/swapfile`, making memory caps more important).

Already capped (**4 containers**, `3.625 GiB` total):
- `tracearr`: `3072m` (`3g`)
- `ha-mcp-phoenix86`: `384m`
- `banque-v1`: `128m`
- `banque-v2`: `128m`

Proposed `mem_limit:` values for the **38 uncapped containers** across **17 compose projects** (matching `banque-fortuna`'s `mem_limit:` convention):

| Project dir | Service | Container | State | Live RAM | Proposed `mem_limit:` | Rationale |
| --- | --- | --- | --- | --- | --- | --- |
| `analytics` | `db` | `analytics-db-1` | running | `34 MiB` | `512m` | PG 18 headroom |
| `analytics` | `umami` | `analytics-umami-1` | running | `182 MiB` | `512m` | Next.js runtime |
| `asmane-avocat` | `database-asmane-avocat` | `asmane-avocat-database-asmane-avocat-1` | running | `97 MiB` | `512m` | MariaDB 12.1 (`128m` buffer pool) |
| `asmane-avocat` | `wordpress-asmane-avocat` | `asmane-avocat-wordpress-asmane-avocat-1` | running | `129 MiB` | `512m` | Apache prefork + PHP 8.3 |
| `authentik` | `database-authentik` | `authentik-database-authentik-1` | running | `40 MiB` | `512m` | PG 16 headroom + migrations |
| `authentik` | `redis` | `authentik-redis-1` | running | `10 MiB` | `256m` | Dropped at Authentik `2025.10` |
| `authentik` | `server` | `authentik` | running | `754 MiB` | `1536m` | ~2× live usage |
| `authentik` | `worker` | `authentik-worker-1` | running | `307 MiB` | `1024m` | Task / migration spikes |
| `auto-midjourney` | `app` | `auto-midjourney-app-1` | exited | — | `1024m` | Node app headroom if started |
| `auto-midjourney` | `database-auto-midjourney` | `auto-midjourney-database-auto-midjourney-1` | exited | — | `512m` | PG headroom if started |
| `blog` | `blog` | `blog-blog-1` | running | `12 MiB` | `128m` | Static server |
| `blog` | `tor` | `blog-tor-1` | running | `55 MiB` | `256m` | Tor onion service |
| `cinemistou` | `jellyfin` | `jellyfin` | running | `209 MiB` | `4g` | Library scan & transcode headroom |
| `cinemistou` | `sonarr` | `sonarr` | running | `189 MiB` | `768m` | .NET GC headroom |
| `cinemistou` | `radarr` | `radarr` | running | `172 MiB` | `768m` | .NET GC headroom |
| `cinemistou` | `bazarr` | `bazarr` | running | `211 MiB` | `768m` | Python + subtitle tasks |
| `cinemistou` | `prowlarr` | `prowlarr` | running | `208 MiB` | `512m` | Indexer proxy |
| `cinemistou` | `qbittorrent` | `qbittorrent` | running | `66 MiB` | `1g` | Low post-`SimplePreadPwrite` + burst headroom |
| `cinemistou` | `gluetun` | `gluetun` | running | `51 MiB` | `256m` | WireGuard/VPN daemon |
| `cinemistou` | `rclone` | `rclone` | running | `147 MiB` | `1g` | VFS write cache buffers |
| `cinemistou` | `jfa-go` | `jfa-go` | running | `30 MiB` | `256m` | Go service |
| `cryptea` | `cryptea` | `cryptea-cryptea-1` | running | `17 MiB` | `128m` | Nginx static |
| `foldingathome` | `foldingathome` | `foldingathome` | exited | — | `4g` | F@H work units if enabled |
| `ines-et-thomas` | `auth-gate` | `auth-gate` | exited | — | `128m` | Small Python gate |
| `ines-et-thomas-mariage` | `photoprism` | `mariage-photoprism` | running | `327 MiB` | `4g` | Photo indexing / thumbnail spikes |
| `ines-et-thomas-mariage` | `mariadb` | `mariage-mariadb` | running | `132 MiB` | `768m` | MariaDB 11 headroom |
| `ines-et-thomas-mariage` | `dumbdrop` | `mariage-dumbdrop` | running | `69 MiB` | `256m` | Upload UI |
| `ines-et-thomas-mariage` | `auth` | `mariage-auth` | running | `11 MiB` | `128m` | Python 3.13 forward-auth |
| `ines-et-thomas-mariage` | `mover` | `mariage-mover` | running | `0.6 MiB` | `128m` | Alpine shell loop |
| `mtls` | `mtls` | `mtls` | running | `49 MiB` | `256m` | Small mTLS service |
| `ntfy` | `ntfy` | `ntfy-ntfy-1` | running | `20 MiB` | `256m` | Go push server |
| `portfolio` | `portfolio` | `portfolio-portfolio-1` | exited | — | `256m` | Web app if started |
| `qrcode-redirect` | `database-qrcode-redirect` | `qrcode-redirect-database-qrcode-redirect-1` | running | `27 MiB` | `512m` | PG 17 headroom |
| `qrcode-redirect` | `shlink` | `qrcode-redirect-shlink-1` | running | `790 MiB` | `1536m` | RoadRunner PHP workers |
| `qrcode-redirect` | `shlink-web-client` | `qrcode-redirect-shlink-web-client-1` | running | `15 MiB` | `128m` | Nginx static |
| `s3manager` | `s3manager` | `s3manager-s3manager-1` | exited | — | `256m` | Go web UI if started |
| `vaultwarden` | `vaultwarden` | `vaultwarden` | running | `49 MiB` | `256m` | Rust password server |
| `wayback-search` | `frontend` | `wayback-search-frontend-1` | exited | — | `128m` | Nginx static |

**Sum check:**
- 31 running uncapped containers: `23,680 MiB` (`23.125 GiB`)
- 4 already-capped running containers: `3,712 MiB` (`3.625 GiB`)
- **Total running caps: `26.75 GiB` (`42.7%` of `62.64 GiB` RAM)**, leaving `~35.9 GiB` for NixOS host services and page cache.
- 7 exited containers (if all started later): `+6,400 MiB` (`6.25 GiB`), bringing total potential caps to **`33.0 GiB` (`52.7%` of `62.64 GiB` RAM)**.

### Applying Safely (As `app-manager`)

Apply one project at a time (e.g., via `sudo -u app-manager`):
```bash
cd /home/app-manager/applications/<project>
cp -a docker-compose.yml docker-compose.yml.bak
# Add `mem_limit: <value>` under each service
docker compose config --quiet
docker compose up -d
```

> [!NOTE]
> **`cinemistou` ordering:** `qbittorrent` shares `gluetun`'s network namespace (`network_mode: service:gluetun`).
> Apply `gluetun` and `qbittorrent` together with `docker compose up -d` inside `cinemistou/` so `qbittorrent`
> recreates cleanly against the new `gluetun` namespace without leaving stale network references.
> Check `qbittorrent`'s `stop_grace_period` (Docker defaults to 10s) so fastresume flushes cleanly while seeding.
> This preserves `/downloads/completed` and all seeding torrents untouched.

## 5. Prometheus Scrape Decision (`antoinette`, `box-office`)

Decision: **stop scraping both** (committed in `modules/nixos/monitoring/prometheus.nix`).
- `antoinette`: offline in Headscale since `2026-07-19` (`154d`); absent from live Garage cluster.
- `box-office`: offline in Headscale since `2026-08-28` (`114d`).
- Removing them eliminates all 5 permanently-down targets out of 49 (`garage`, `node_exporter`, `restic` for `antoinette`; `node_exporter`, `restic` for `box-office`). Both remain commented in `additionalHosts` for a 1-line restore if either host returns online.
