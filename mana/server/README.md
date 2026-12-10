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
- `deploy-overlay.sh <overlay.tgz> [--now]`: install a new build; waits for idle agents, verifies, rolls back.
- `verify.sh`: health check (signed in, online, patch loaded, env, keeper, fresh credentials).
- `webrtc-keeper.py` + `manabot-webrtc-keeper.timer` (every minute): renews Cloudflare TURN credentials (48 h, every
  6 h) through the Mana router pass `router:cloudflare` from the ManaBot hub, and switches `udp`/`proxy` mode:
  two failed UDP probes -> proxy; 30 passing -> udp. Pin in `webrtc.conf` (`MODE=auto|udp|proxy`).
  Status `webrtc-keeper.json`; log `journalctl -u manabot-webrtc-keeper`.
- `overlay/<stamp>/` builds, `overlay/current` and `overlay/previous` symlinks; `seccomp.json` (= docker/seccomp.json).

## Changing ManaBot
1. Change the fork (keep changes outside `mana/` minimal), push to `manabot`.
2. The sync in Mana (`mana/sandbox/sync.sh`, every 6 h or "Update now") builds the overlay. While
   `/workspace/manabot/MOVED` exists it does not run anything in the sandbox: it leaves
   `/tmp/manabot/server-overlay/manabot-overlay-<version>-<commit>.tgz` and reports "server update ready".
3. Copy that file to the server and run `deploy-overlay.sh`. Never `docker run` by hand and never mount an overlay
   without the patch: clients would connect and then time out.
4. A new upstream OpenBot version also needs a new image (`docker/Dockerfile`, `FROM ghcr.io/nightly-labs/openbot:<v>`,
   built through the proxy) and its name in `/opt/manabot-host/image` before deploying the overlay.

Recreating the container drops open connections for about 30 s (clients reconnect by themselves).
The sandbox copy must never run at the same time (`run-server.sh` refuses while `MOVED` exists).
