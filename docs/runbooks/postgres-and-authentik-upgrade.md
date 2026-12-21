# Staged Upgrade Runbook: PostgreSQL 12 EOL & Authentik (`vps-8karm`)

Status: **Plan only — no live changes applied.**
Target host: `vps-8karm` (all compose stacks live under `/home/app-manager/applications/`).

> [!CAUTION]
> Always leave existing PG 12 Docker volumes intact for at least 7 days after cutover so rollback is instant.
> Never run `docker volume prune` or `docker compose down -v`. Keep all excluded volumes untouched
> (`ai-art-tv_*`, `vinyle-art_*`, `nextcloud_aio_*`, `auto-midjourney_image`, `picsou_database_data`, `n8n_db_storage`).

## 1. Verified Inventory (2026-12-21)

| App dir | DB container | Image / PG | Volume | Database / Size / User | Extensions | App / Notes |
| --- | --- | --- | --- | --- | --- | --- |
| `qrcode-redirect` | `qrcode-redirect-database-qrcode-redirect-1` | `postgres:12-alpine` (`12.21`) | `qrcode-redirect_database` | `qrcode-redirect` / `110 MB` / `webapp` | `plpgsql 1.0` | `shlinkio/shlink:stable` (`5.1.8`, supports PG 16 & 17) + `shlink-web-client` |
| `auto-midjourney` | `auto-midjourney-database-auto-midjourney-1` | `postgres:12-alpine` (`12.21`) | `auto-midjourney_database-data` | `auto-midjourney` / stopped / `webapp` | N/A (stopped) | `Exited` 2 weeks ago; keep `auto-midjourney_image` untouched; skipped by `docker-sql-databases-dump.sh` |
| `authentik` | `authentik-database-authentik-1` | `docker.io/library/postgres:12-alpine` (`12.21`) | `authentik_database` | `authentik` / `23 MB` / `authentik` | `plpgsql 1.0` | `ghcr.io/goauthentik/server:2024.2.2` (`authentik` + `authentik-worker-1`) + `redis:alpine` (`7.4.1`, volume `authentik_redis`) |

Authentik database audit:
- Outposts: **1** (`authentik Embedded Outpost`, `type: proxy`, `managed: goauthentik.io/outposts/embedded`)
- Applications / Providers: **7** / **7**
- Users / Groups: **3** / **2**
- Custom property mappings: **0**
- Expression policies: **8** (all built-in `default-*`; none custom)

## 2. Recommended Order

1. **`qrcode-redirect`** -> `postgres:17-alpine` (low-risk dry run; Shlink `5.1.8` supports PG 16 & 17).
2. **`auto-midjourney`** -> cold logical `pg_dump` archive (and optionally upgrade to `postgres:17-alpine` only if restarting the app).
3. **`authentik` Phase A** -> `postgres:16-alpine` **while still on `2024.2.2`** (matches official Authentik compose templates across the entire `2024.2 -> 2026.x` bridge and avoids PG 17 risks with `2024.2.2`).
4. **`authentik` Phase B** -> incremental Authentik release upgrades (`2024.2.2 -> 2026.11`).

## 3. Safe Volume-Swap Procedure (PG 12 -> PG 16/17)

Repeat per stack (use `PG_TARGET=postgres:17-alpine` for `qrcode-redirect`/`auto-midjourney`, `PG_TARGET=postgres:16-alpine` for `authentik`).
Keep the original PG 12 named volume mounted nowhere (preserved) and point the upgraded DB service at a new named volume (e.g., `database_pg16` or `database_pg17`).

1. Run a fresh Restic backup first:
   ```bash
   sudo systemctl start --wait restic-backups-daily.service
   ```
2. Dump both custom-format (`-Fc`) and plain SQL from the running PG 12 container into `/home/app-manager/applications/<app>/backups/` (under `umask 077` because Restic backs up `/home/app-manager/applications/`):
   ```bash
   # Run as app-manager (or via root sudo -u app-manager)
   umask 077
   APP=<app>
   DB_CONT=<pg12-container>
   mkdir -p "/home/app-manager/applications/$APP/backups"
   docker exec "$DB_CONT" sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
     > "/home/app-manager/applications/$APP/backups/pre-pg-upgrade.dump"
   docker exec "$DB_CONT" sh -c 'pg_dumpall -U "$POSTGRES_USER" --globals-only' \
     > "/home/app-manager/applications/$APP/backups/pre-pg-globals.sql"
   docker exec "$DB_CONT" sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
     > "/home/app-manager/applications/$APP/backups/pre-pg-upgrade.sql"
   ls -lh "/home/app-manager/applications/$APP/backups/"
   ```
   (For stopped `auto-midjourney`, `cd /home/app-manager/applications/auto-midjourney && docker compose start database-auto-midjourney`, take the dumps above, then stop it again.)
3. Stop the compose stack cleanly (safe now that dumps are complete):
   ```bash
   cd "/home/app-manager/applications/$APP"
   docker compose stop
   ```
4. Edit `docker-compose.yml`:
   - Change DB `image:` to `postgres:16-alpine` (`authentik`) or `postgres:17-alpine` (`qrcode-redirect`).
   - Point the DB mount `/var/lib/postgresql/data` to a **new** named volume (e.g. `database_pg16` / `database_pg17`) and declare it under top-level `volumes:`. Leave the old volume definition or external volume intact so Docker does not delete it.
   - Verify `POSTGRES_USER`, `POSTGRES_DB`, `POSTGRES_PASSWORD` remain identical.
5. Start **only** the new DB container and wait until PostgreSQL finishes `initdb` and accepts connections:
   ```bash
   docker compose up -d <db-service>
   until docker exec "$DB_CONT" sh -c 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'; do sleep 2; done
   docker compose ps
   ```
6. Inspect `pre-pg-globals.sql` before restoring (PG 12 emits `ALTER ROLE ... PASSWORD 'md5...'` which would overwrite the fresh PG 16/17 `scram-sha-256` hash on `$POSTGRES_USER` — only restore non-bootstrap extra roles if any exist, or re-run `ALTER ROLE ... WITH PASSWORD` with `password_encryption = 'scram-sha-256'`), then restore the database:
   ```bash
   grep -v '^ALTER ROLE ' "/home/app-manager/applications/$APP/backups/pre-pg-globals.sql"
   docker exec -i "$DB_CONT" sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error' \
     < "/home/app-manager/applications/$APP/backups/pre-pg-upgrade.dump"
   docker exec "$DB_CONT" sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "REINDEX DATABASE \"$POSTGRES_DB\";" -c "ANALYZE;"'
   ```
   (Notice: `docker-sql-databases-dump.sh` runs `pg_dumpall --clean --if-exists -U "$DB_USER"` as `-u postgres`, which works identically on PG 16 and PG 17 Alpine images.)
7. Start the application services and verify:
   ```bash
   docker compose up -d
   docker compose logs --tail 100
   sudo systemctl start --wait docker-sql-databases-dump.service
   ```
8. **Rollback (if needed within 7 days):** stop stack, revert DB `image:` to `postgres:12-alpine` and volume mount back to the original PG 12 volume name, then `docker compose up -d`.

## 4. Incremental Authentik Upgrade Path (`2024.2.2 -> 2026.11`)

> [!IMPORTANT]
> Authentik does **not** support skipping minor releases or downgrading. Never use `:latest` (frozen after `2025.2`).
> Check GHCR (`ghcr.io/goauthentik/server`) for the latest patch tag of each release line before pulling (e.g., `2024.4.x`).
> Take a `pg_dump -Fc` snapshot into `backups/authentik-<from>.dump` before **every** hop.

| Hop | Target line | Key changes / actions required |
| --- | --- | --- |
| 0 | `2024.2.2` (on `postgres:16-alpine`) | Complete Phase A first; confirm healthy & login works |
| 1 | `2024.4.x` | WebAuthn restrictions, token expirations; update `server` + `worker` together |
| 2 | `2024.6.x` | PG 14+ required (already on 16); enforces unique group names |
| 3 | `2024.8.x` | LDAP property mappings simplified (not used unless LDAP added) |
| 4 | `2024.10.x` | Light release; no notable breaking changes |
| 5 | `2024.12.x` | `USE_PGBOUNCER`/`USE_PGPOOL` deprecated; impersonation requires reason |
| 6 | `2025.2.x` | Last release updating `:latest`; email OTP / impossible travel added |
| 7 | `2025.4.x` | PG 16+ strictly required (already on 16); **sessions move to DB** (expect one-time re-login) |
| 8 | `2025.6.x` | Dependency refresh (Redis 8 / PG 17 defaults); inspect any custom CSS/templates |
| 9 | `2025.8.x` | **Background task engine reworked** — run during quiet window; check active Celery tasks before stopping |
| 10 | `2025.10.x` | **Redis removed!** Remove `redis` service, `AUTHENTIK_REDIS__HOST`, and `depends_on: redis` from `docker-compose.yml`; apply with `docker compose up -d --remove-orphans` (expect ~50% higher PG connections) |
| 11 | `2025.12.x` | **Storage overhaul (`/media` -> `/data/media`)!** Stop stack, `mkdir -p ./data && mv ./media ./data/media`, update **both** `server` and `worker` mounts from `./media:/media` to `./data:/data` (files now served under `/files`; mobile UI / passkey autofill / CSV export updates) |
| 12 | `2026.2.x` | Python 3.14; `User.ak_groups` deprecated for `User.groups` (0 custom expression policies here) |
| 13 | `2026.5.x` | 3-month release cadence; account lockdown controls; default bind changed `0.0.0.0` -> `[::]` (verify `127.0.0.1:9000` forward-auth works) |
| 14 | `2026.8.x` | Compliance metrics & connector refinements; `AUTHENTIK_WEB__BASE_URL` introduced (preview of mandatory requirement) |
| 15 | `2026.11.x` | **Mandatory `AUTHENTIK_WEB__BASE_URL`!** Set `AUTHENTIK_WEB__BASE_URL=https://sso.thomas.ritaine.com` on `server` and `worker` (refuses to start if empty); diff local `docker-compose.yml` against upstream template |

### Per-Hop Loop

```bash
cd /home/app-manager/applications/authentik
umask 077
PREV=<current-tag>
NEXT=<target-tag>

docker exec authentik-database-authentik-1 sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "backups/authentik-${PREV}.dump"

# Update server + worker image tags to ghcr.io/goauthentik/server:${NEXT}
# At 2025.10.x: also remove redis service / AUTHENTIK_REDIS__HOST / depends_on: redis
# At 2025.12.x: docker compose down, mkdir -p ./data && mv ./media ./data/media, change /media -> /data mounts
# At 2026.11.x: ensure AUTHENTIK_WEB__BASE_URL=https://sso.thomas.ritaine.com is set
docker compose pull
docker compose up -d --remove-orphans
# Confirm actual service names in docker-compose.yml (server vs authentik)
docker compose logs -f --tail 100 server worker
```

### Verification Gate (Required After Every Hop)

1. `docker compose ps` shows `authentik`, `authentik-worker-1`, and `authentik-database-authentik-1` all `Up` / `healthy` (verify healthchecks exist in `docker-compose.yml`).
2. Health endpoint returns `200`:
   ```bash
   curl -sSI https://sso.thomas.ritaine.com/-/health/live/
   ```
3. Verify Traefik forward-auth still works end-to-end on:
   - `https://traefik.vps-8karm.thomas.ritaine.com`
   - `https://admin.qrcode.thomas.ritaine.com`
4. At `2025.10.x+`, confirm `authentik-redis-1` is gone (`docker ps -a | grep authentik-redis`). Wait 7+ days before removing the `authentik_redis` volume.
5. After `2026.11.x` settles, optionally upgrade `authentik` DB from PG 16 to PG 17/18 using the same volume-swap procedure in Section 3 (or stay on PG 16 until EOL).
