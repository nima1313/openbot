#!/bin/bash
# ManaBot container start: the Mana model gateway (restarted if it dies), the seeded config, then upstream OpenBot.
set -uo pipefail
M=/workspace/manabot
mkdir -p "$M/logs"
(
  while true; do
    env PYTHONPATH="$M/shims" HUB_PASSES="$M/gateway-state/nima-passes.json" MANABOT_LOCAL_ACCOUNT=nima \
      MANABOT_OWNER_UID=pmW1BAplTCPho5hHELiRmE8Cu2h1 python3 "$M/gateway/gateway.py" >>"$M/logs/gateway.log" 2>&1
    echo "[entry] gateway exited $?, restarting in 3 s" >>"$M/logs/gateway.log"; sleep 3
  done
) &
for _ in $(seq 1 50); do curl -s -m 1 "http://127.0.0.1:$(cat $M/gateway-state/port)/healthz" >/dev/null && break; sleep 0.2; done
export OPENBOT_MANA_GATEWAY_URL="http://127.0.0.1:$(cat $M/gateway-state/port)/v1"
python3 "$M/bin/seed-config.py" || echo "[entry] seed-config failed; continuing" >&2
exec /opt/OpenBot/app/resources/hosting/openbot-container
