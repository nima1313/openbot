# ManaBot on the trace server

ManaBot (this fork's OpenBot build) runs in Docker container `manabot` on Nima's trace server, data in `/opt/manabot`
(mounted at `/workspace/manabot`). The server is in Iran: its direct UDP to most foreign hosts dies after a few
packets, so OpenBot's own TURN relay does not work there. The fork's `MANABOT_*` WebRTC options fix that:

- `MANABOT_ICE_SERVERS_FILE`: ICE servers that replace the signal server's list (Cloudflare TURN). Re-read every
  minute; a changed file is handed to live peers without dropping them.
- `MANABOT_ICE_TRANSPORT_POLICY=relay`: only relayed paths (a direct path passes ICE checks, then dies).
- `MANABOT_WEBRTC_MODE_FILE` (`udp` | `proxy`) with `MANABOT_WEBRTC_PROXY`: proxy mode restricts WebRTC to TCP through the
  proxy (TURN over TLS through trace-xray, 127.0.0.1:10808).

## Host files (`/opt/manabot-host`, root only, outside the container's reach)
- `run-container.sh`: the only way to (re)create the container; every docker option is here. Image name in `image`.
- `check-overlay.sh`: refuses overlays without the WebRTC patch or built for another OpenBot version.
- `deploy-overlay.sh <overlay.tgz|dir> [--now|--skip-if-busy] [--image IMG]`: install a new build (and image); waits for
  idle agents, verifies, rolls back overlay and image.
- `auto-update.sh` + `manabot-auto-update.timer` (hourly) + `auto-update.conf` (`ENABLED=0` pauses): the automatic
  update, see below. `builder.sh` runs inside its throwaway build container. Status `auto-update.json` (agents read the
  copy `/opt/manabot/server-update.json`), logs `build.log`, `deploy.log`, `journalctl -u manabot-auto-update`.
- `verify.sh`: health check (signed in, online, patch loaded, env, keeper, fresh credentials).
- `webrtc-keeper.py` + `manabot-webrtc-keeper.timer` (every minute): renews Cloudflare TURN credentials (48 h, every
  6 h) through the Mana router pass `router:cloudflare` from the ManaBot hub, and switches `udp`/`proxy` mode:
  two failed UDP probes -> proxy; 30 passing -> udp. Pin in `webrtc.conf` (`MODE=auto|udp|proxy`).
  Status `webrtc-keeper.json`; log `journalctl -u manabot-webrtc-keeper`.
- `port-guard.nft` + `manabot-port-guard.service` (at boot): firewall rule so that only ManaBot's user (uid 1500: the
  container and its build container) and root may connect to the gateway on 127.0.0.1:50455; every other program on
  the server (trace-agent, other users) gets refused. Off: `systemctl disable --now manabot-port-guard`.
- Laptop relay login (Studio's relay on 127.0.0.1:50470): host user `relay` (no shell), whose only key
  (`/home/relay/.ssh/authorized_keys`: `restrict,port-forwarding,permitopen="127.0.0.1:50470"`) is Nima's laptop key
  `~/.ssh/manabot_relay_ed25519`. The laptop runs `ssh -N -L 127.0.0.1:50470:127.0.0.1:50470 -p 2222 relay@94.184.47.53`.
- `manabot-git.py` + `manabot-git.service` (user `manabot-git`, 127.0.0.1:50480): git gateway. Agents' git config
  rewrites `https://github.com/` (and `git@github.com:`) to it, so plain `git clone/pull/push` works as nima1313 without
  the token reaching the container (token: `/etc/manabot-git/token`, classic PAT with `repo` + `workflow`). Bare mirrors in
  `/var/lib/manabot-git/repos`; a push is checked by the pre-receive hook (no deleting branches or tags, no moving tags,
  no force pushes) and then pushed to GitHub without force. Log: `journalctl -u manabot-git`.
- `overlay/<stamp>/` builds, `overlay/current` and `overlay/previous` symlinks; `seccomp.json` (= docker/seccomp.json).

## Changing ManaBot (automatic)
1. Change the fork (keep changes outside `mana/` minimal) and push to `manabot`. Nothing else: within the hour
   `auto-update.sh` notices the new fork head or a new OpenBot release and:
   - pulls `ghcr.io/nightly-labs/openbot:<latest>` (directly; dockerd needs no proxy for ghcr) and takes its app.asar;
   - builds in a throwaway container (current manabot image, uid 1500, 3 cores / 6 GB, no ManaBot data mounted):
     merges the release tag into the fork if needed, `bun install` + `bun run build`, packs the overlay;
   - for a new OpenBot version builds `manabot:<version>-<commit>` from the fork's `mana/server/docker/Dockerfile`;
   - deploys with `deploy-overlay.sh --skip-if-busy` (patch check, waits up to 15 min for idle agents else retries
     next hour, verify, rollback of overlay and image);
   - pushes an upstream merge to the fork (gateway GitHub connection), notifies Nima in Mana, updates Mana's
     `config/server-app.json`, keeps only the current and previous overlay and image.
   A fork commit that only changes files under `mana/` (same OpenBot version) needs no rebuild: it is recorded, and
   ManaBot is not restarted. Host scripts in `mana/server/` still have to be installed by hand (point 4).
   A failed target (release + fork head) is not retried until one of them changes; `auto-update.sh --force` retries.
   Logs for agents: `/opt/manabot/logs/auto-update-build.log` and `auto-update-deploy.log`.
   `--now` skips the idle wait.
2. The Mana sync (`mana/sandbox/sync.sh`) does nothing while `/workspace/manabot/MOVED` exists.
3. Never `docker run` by hand and never mount an overlay without the patch: clients would connect and then time out.
4. Host files are copied from this folder by hand (root): `install -m 755 *.sh /opt/manabot-host/`, units to
   `/etc/systemd/system/`. The Dockerfile and entry.sh reach the server only through a new image (new OpenBot version).

Recreating the container drops open connections for about 30 s (clients reconnect by themselves).
The sandbox copy must never run at the same time (`run-server.sh` refuses while `MOVED` exists).
