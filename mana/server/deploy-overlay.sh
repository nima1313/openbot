#!/bin/bash
# Deploys a new ManaBot app overlay on the trace server without losing the connection setup.
# Usage: deploy-overlay.sh <overlay.tgz>  [--now]
#   overlay.tgz holds app.asar, app.asar.unpacked and VERSION (built by the sync in Mana: mana/sandbox/sync.sh).
# Checks the overlay (WebRTC patch present, matching OpenBot version), waits until no agent is working (--now skips),
# switches overlay/current, recreates the container with run-container.sh and runs verify.sh. If verify fails it
# switches back to the previous overlay and recreates the container again.
set -euo pipefail
H=/opt/manabot-host
TGZ=${1:?overlay.tgz}; NOW=${2:-}
new=$H/overlay/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$new"; tar -xzf "$TGZ" -C "$new"; chmod -R a+rX "$new"
bash $H/check-overlay.sh "$new" || { rm -rf "$new"; exit 1; }
if [ "$NOW" != "--now" ]; then
  for i in $(seq 1 120); do
    busy=$(python3 -c "import sqlite3;print(sqlite3.connect('file:/opt/manabot/home/.config/OpenBot/openbot.db?mode=ro',uri=True,timeout=5).execute('select count(*) from projection_threads where active_turn_id is not null').fetchone()[0])" 2>/dev/null || echo 0)
    [ "$busy" = 0 ] && break
    [ $i = 1 ] && echo "waiting for $busy agent turn(s) to finish"
    sleep 15
  done
fi
prev=$(readlink -f $H/overlay/current)
ln -sfn "$new" $H/overlay/current
ln -sfn "$prev" $H/overlay/previous
bash $H/run-container.sh
if bash $H/verify.sh; then echo "deployed $(basename "$new")"; exit 0; fi
echo "verification failed: going back to $(basename "$prev")"
ln -sfn "$prev" $H/overlay/current
bash $H/run-container.sh; VERIFY_WAIT=24 bash $H/verify.sh || true
exit 1
