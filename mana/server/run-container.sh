#!/bin/bash
# (Re)creates the ManaBot container on the trace server. Every docker run option lives here; never run docker by hand.
# Host-side files live in /opt/manabot-host (root only; the container cannot change them).
# Usage: run-container.sh            (uses overlay/current and the image in /opt/manabot-host/image)
set -euo pipefail
H=/opt/manabot-host
M=/opt/manabot
IMG=$(cat $H/image)
OV=$(readlink -f $H/overlay/current)
bash $H/check-overlay.sh "$OV"
docker rm -f manabot >/dev/null 2>&1 || true
docker run -d --name manabot --restart unless-stopped --network host \
  --security-opt seccomp=$H/seccomp.json --security-opt no-new-privileges:true \
  --shm-size 1g --stop-timeout 60 --memory 10g --memory-swap 10g --cpus 6 \
  -e HTTPS_PROXY=http://127.0.0.1:10808 -e HTTP_PROXY=http://127.0.0.1:10808 -e https_proxy=http://127.0.0.1:10808 \
  -e http_proxy=http://127.0.0.1:10808 -e NO_PROXY=127.0.0.1,localhost,::1 -e no_proxy=127.0.0.1,localhost,::1 \
  -e NODE_USE_ENV_PROXY=1 -e TZ=Asia/Tehran \
  -e MANABOT_ICE_SERVERS_FILE=/workspace/manabot/gateway-state/cf-ice-servers.json \
  -e MANABOT_ICE_TRANSPORT_POLICY=relay \
  -e MANABOT_WEBRTC_MODE_FILE=/workspace/manabot/gateway-state/webrtc-mode \
  -e MANABOT_WEBRTC_PROXY=http://127.0.0.1:10808 \
  -v "$OV/app.asar":/opt/OpenBot/app/resources/app.asar:ro \
  -v "$OV/app.asar.unpacked":/opt/OpenBot/app/resources/app.asar.unpacked:ro \
  -v $M:/workspace/manabot "$IMG" >/dev/null
echo "started $IMG with overlay $(basename "$OV")"
