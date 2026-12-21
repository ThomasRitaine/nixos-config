# Staged Migration Runbook: Garage Unprivileged User & Provider Zones

Status: **NixOS configs staged locally on branch `agy/infra-cleanups`; no nodes deployed and no layout changes applied.**

## Overview

Two sequential phases migrate the 15-node Garage v2.6.0 cluster safely with `replication_factor = 2` (`RF=2`) and `Zone redundancy: maximum`:

1. **Phase 1 — Rolling deploy** of `User = "garage"` / `Group = "garage"` + `garage-auto-provision` skip-when-assigned fix to **all 15 nodes**.
2. **Phase 2 — Two-wave provider zone migration** from `default` to `netcup`, `home`, `oracle`, and `rsyncnet` (keeping every zone `< 50%` in both waves).

> [!IMPORTANT]
> **Deploy Phase 1 to ALL 15 nodes BEFORE changing any cluster zone in Phase 2.**
> The old `garage-auto-provision` script blindly ran `layout assign -z default` on every boot/restart.

## 1. Pre-Checks (Run on `vps-8karm`)

```bash
garage status
garage layout show
garage block list-errors
```

Confirm:
- All **15** nodes appear under `HEALTHY NODES` with `ResyncQueue = 0`.
- `garage block list-errors` is empty.
- Current cluster layout version is `20` (adjust `--version` in Phase 2 if it incremented).
- On `phoenix86` (via SSH — not exposed via `fleet-ops`), confirm `/mnt/wd-elements` allows traversal by `garage`:
  ```bash
  stat -c '%a %U:%G' /mnt/wd-elements
  # Expected: 755 root:root
  ```

## 2. Phase 1 — Rolling Deploy (`User = "garage"` + `auto-provision` Fix)

Because `RF=2`, **never restart 2+ Garage nodes simultaneously** while one-time `chown -R` runs (even though `TimeoutStartSec = "15min"` prevents premature SIGKILL).

1. **Canary Oracle node (`pharaoh`)**:
   ```bash
   colmena apply --on pharaoh
   ssh pharaoh-thomas 'systemctl show -p User,Group,ActiveState garage.service && ls -la /var/lib/garage-migrations/chown-garage-v1 && systemctl status garage-auto-provision.service --no-pager && journalctl -u garage-auto-provision.service -n 20 --no-pager'
   ```
   Verify `ExecStartPre=+garage-migrate-ownership` ran cleanly (check `journalctl -u garage.service -n 30 --no-pager` to confirm `StateDirectory=garage` did not preempt `ionice -c 3 chown -R -P` before rollout to `vps-8karm`!), confirm `garage-auto-provision` logs `already assigned in current layout; skipping staging`, and on `vps-8karm` verify `garage status` shows all 15 healthy and `ResyncQueue = 0`.

2. **Remaining 11 non-`orarm` Oracle nodes** (1–2 nodes per wave, wait for `ResyncQueue = 0` between waves):
   ```bash
   colmena apply --on koola
   colmena apply --on sushi
   colmena apply --on slayyy
   colmena apply --on picsou
   colmena apply --on despo
   colmena apply --on waterlove
   colmena apply --on joburg
   colmena apply --on sembat
   colmena apply --on tik-tac
   colmena apply --on grisou
   colmena apply --on mc-estou
   ```

3. **`orarm` (rsync.net FUSE mount)**:
   ```bash
   colmena apply --on orarm
   ssh orarm-thomas 'systemctl status rclone-rsyncnet-garage.service garage.service --no-pager && stat -c "%a %U:%G" /mnt/garage-rsyncnet-data && systemctl show -p User,Group,BindsTo garage.service && systemctl show -p Wants rclone-rsyncnet-garage.service'
   ```
   Confirm `/mnt/garage-rsyncnet-data` reports `700 garage:garage` and `garage.service` runs as `garage:garage` with `BindsTo=rclone-rsyncnet-garage.service` (and `rclone-rsyncnet-garage.service` has `Wants=garage.service` so crash-restart brings `garage` back up). Note: on first apply, `systemd-tmpfiles` may warn if the old root-owned FUSE mount is still active during activation; verify ownership after `rclone-rsyncnet-garage.service` restarts. Test recovery with `sudo systemctl restart rclone-rsyncnet-garage.service` and verify `garage.service` restarts automatically.

4. **`phoenix86` (WD Elements USB HDD)**:
   - Run `sudo nixos-rebuild switch` on `phoenix86` (first start runs `ionice -c 3 chown -R -P garage:garage` on `/mnt/wd-elements/garage-data`; expect ~2–5 min on USB HDD, well within `15min` timeout).
   - Verify via SSH:
     ```bash
     systemctl show -p User,Group,ActiveState garage.service
     ls -la /var/lib/garage-migrations/chown-garage-v1 /var/lib/garage-migrations/chown-wd-elements-v1
     stat -c '%a %U:%G' /mnt/wd-elements/garage-data
     ```
   - Confirm `garage status` shows all 15 healthy and `ResyncQueue = 0`.

5. **`vps-8karm`**:
   - Run `sudo nixos-rebuild switch` on `vps-8karm` (one-time `ionice -c 3 chown -R -P` over ~629k blocks under Netcup `<30 MB/s` I/O budget; if Netcup IOPS approaches `TimeoutStartSec = "15min"`, `Restart=always` retries before sentinel creation — pre-running `sudo ionice -c 3 chown -R -P garage:garage /var/lib/garage` offline avoids retrying mid-pass).
   - Verify:
     ```bash
     systemctl show -p User,Group,ActiveState garage.service
     ls -la /var/lib/garage-migrations/chown-garage-v1
     garage status
     sudo systemctl start --wait garage-auto-provision.service
     journalctl -u garage-auto-provision.service -n 20 --no-pager
     ```
     Confirm `garage-auto-provision` logs `already assigned in current layout; skipping staging` and `garage layout show` has **no** staged changes.

## 3. Node Inventory & Target Zones (5,215.4 GiB total, 512 partitions)

| Node ID | Hostname | Capacity (assign flag) | Effective / Partitions | Target Zone | Wave | Share of Cluster |
| --- | --- | --- | --- | --- | --- | --- |
| `e56c3d1b17b64ccc` | `vps-8karm` | `1.2T` | `1.1 TiB` (110) | `netcup` | 1 | `21.4%` |
| `375716325aa5d1f3` | `phoenix86` | `1.3T` | `1.2 TiB` (119) | `home` | 1 | `23.2%` |
| `935c691d6724c7ef` | `orarm` | `1T` | `931.3 GiB` (91) | `rsyncnet` | 1 | `17.9%` |
| `097660c3c7759096` | `koola` | `175G` | `163.0 GiB` (16) | `oracle` | 1 | `3.1%` |
| `282e76f2cba21f6d` | `sushi` | `175G` | `163.0 GiB` (16) | `oracle` | 1 | `3.1%` |
| `30c1e74bc0918b26` | `slayyy` | `175G` | `163.0 GiB` (16) | `oracle` | 1 | `3.1%` |
| `374141973e9cb93d` | `picsou` | `175G` | `163.0 GiB` (16) | `oracle` | 1 | `3.1%` |
| `4b719b3e519c4d24` | `despo` | `175G` | `163.0 GiB` (16) | `oracle` | 1 | `3.1%` |
| `79c3314fd4251872` | `waterlove` | `175G` | `163.0 GiB` (16) | `oracle` | 1 | `3.1%` |
| `9b1a9c05fe61dc96` | `joburg` | `175G` | `163.0 GiB` (16) | `oracle` | 2 | `3.1%` |
| `b5eca8ec4628dbf8` | `sembat` | `175G` | `163.0 GiB` (16) | `oracle` | 2 | `3.1%` |
| `b69cc03044d72636` | `pharaoh` | `175G` | `163.0 GiB` (16) | `oracle` | 2 | `3.1%` |
| `b7df887d14336150` | `tik-tac` | `175G` | `163.0 GiB` (16) | `oracle` | 2 | `3.1%` |
| `c6f12b194be32f23` | `grisou` | `175G` | `163.0 GiB` (16) | `oracle` | 2 | `3.1%` |
| `cd3fd69e98ef64e3` | `mc-estou` | `175G` | `163.0 GiB` (16) | `oracle` | 2 | `3.1%` |

*(12 Oracle nodes total = `1,956 GiB`, 192 partitions, `37.5%` of cluster. Stored objects: `1.4 TiB`.)*

> [!WARNING]
> **Why you MUST NOT move only a few nodes and leave `default > 50%`:**
> With `Zone redundancy: maximum` and `RF=2`, once at least 2 zones exist Garage refuses to place two
> replicas of any partition in the same zone. Any zone holding `> 50%` of total capacity is truncated
> to `Total - cap(zone)`, which would collapse usable capacity below the `1.4 TiB` stored.
> The 2-wave plan below keeps every zone `<= 37.5%` in **both** waves, preserving ~100% usable capacity
> while halving peak resync load.

## 4. Phase 2 — Two-Wave Zone Migration

Optional prep: pause `foldingathome` on Oracle/vps-8karm if running during heavy resync, and monitor `vps-8karm` disk I/O (`< 30 MB/s`) and `orarm` 100G rclone VFS cache usage (`df -h`).

### Wave 1 (Layout v21)

Zone shares after Wave 1: `home 23.2%`, `netcup 21.4%`, `oracle 18.75%`, `default 18.75%`, `rsyncnet 17.9%` (all `<< 50%`).

```bash
# Non-Oracle provider zones
garage layout assign -c 1.2T -z netcup e56c3d1b17b64ccc   # vps-8karm
garage layout assign -c 1.3T -z home 375716325aa5d1f3     # phoenix86
garage layout assign -c 1T -z rsyncnet 935c691d6724c7ef   # orarm

# First 6 Oracle nodes (Wave 1)
garage layout assign -c 175G -z oracle 097660c3c7759096   # koola
garage layout assign -c 175G -z oracle 282e76f2cba21f6d   # sushi
garage layout assign -c 175G -z oracle 30c1e74bc0918b26   # slayyy
garage layout assign -c 175G -z oracle 374141973e9cb93d   # picsou
garage layout assign -c 175G -z oracle 4b719b3e519c4d24   # despo
garage layout assign -c 175G -z oracle 79c3314fd4251872   # waterlove

# Inspect staged plan & usable capacity BEFORE applying (revert with `garage layout revert`)
garage layout show
```

Once `garage layout show` confirms ~100% usable capacity and expected zone assignments:

```bash
garage layout apply --version 21
```

Wait until **all 15 nodes** drain to `ResyncQueue = 0` and `garage block list-errors` is empty before starting Wave 2.

### Wave 2 (Layout v22)

Zone shares after Wave 2: `oracle 37.5%`, `home 23.2%`, `netcup 21.4%`, `rsyncnet 17.9%` (all `< 50%`; `default` zone gone; zero `(oracle, oracle)` replica pairs).

```bash
# Remaining 6 Oracle nodes (Wave 2)
garage layout assign -c 175G -z oracle 9b1a9c05fe61dc96   # joburg
garage layout assign -c 175G -z oracle b5eca8ec4628dbf8   # sembat
garage layout assign -c 175G -z oracle b69cc03044d72636   # pharaoh
garage layout assign -c 175G -z oracle b7df887d14336150   # tik-tac
garage layout assign -c 175G -z oracle c6f12b194be32f23   # grisou
garage layout assign -c 175G -z oracle cd3fd69e98ef64e3   # mc-estou

garage layout show
garage layout apply --version 22
```

Wait until all 15 nodes return to `ResyncQueue = 0` and `garage block list-errors` is empty.

## 5. Residual Risk Note: `orarm` / `rsyncnet`

Although `orarm`'s **data blocks** are stored off-Oracle on `rsync.net` (surviving an Oracle Cloud account termination), its **compute and metadata DB** still run on an Oracle VM. If Oracle terminated the entire account simultaneously, any partition placed on `(oracle, rsyncnet)` would lose both live nodes until `rsyncnet:garage_data` is remounted on a non-Oracle host and repaired/recovered.

Future improvement: move the `rclone-rsyncnet-garage` mount off Oracle (e.g., to `vps-8karm` or a separate non-Oracle host) if `orarm` needs true Oracle-independence.
