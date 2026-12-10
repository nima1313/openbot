#!/bin/bash
# Deploys a new ManaBot app overlay on the trace server without losing the connection setup.
# Usage: deploy-overlay.sh <overlay.tgz | overlay-dir> [--now | --skip-if-busy] [--image IMAGE]
#   The overlay holds app.asar, app.asar.unpacked and VERSION (built by auto-update.sh's builder, or by hand).
#   --image switches the container to another image too (a new OpenBot version); a failed check switches it back.
# Checks the overlay (WebRTC patch present, matching OpenBot version), waits until no agent is working (--now skips the
# wait; --skip-if-busy gives up with exit 75 after 15 minutes instead of restarting busy agents), switches
# overlay/current, recreates the container with run-container.sh and runs verify.sh. If verify fails it switches back
# to the previous overlay (and image) and recreates the container again.
set -euo pipefail
H=/opt/manabot-host
SRC=${1:?overlay.tgz or overlay dir}; shift
WAIT=wait; NEWIMG=
while [ $# -gt 0 ]; do
  case $1 in
    --now) WAIT=no ;;
    --skip-if-busy) WAIT=skip ;;
    --image) NEWIMG=${2:?image}; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
oldimg=$(cat $H/image); img=${NEWIMG:-$oldimg}
docker image inspect "$img" >/dev/null 2>&1 || { echo "image $img does not exist" >&2; exit 1; }
new=$H/overlay/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$new"
# Only regular files and directories are taken over (no links or devices), owned by root.
if [ -d "$SRC" ]; then
  bad=$(find "$SRC/app.asar" "$SRC/app.asar.unpacked" ! -type f ! -type d 2>&1 | head -1)
  [ -z "$bad" ] || { echo "refusing $SRC: it holds a link or special file ($bad)" >&2; rm -rf "$new"; exit 1; }
  cp -r --no-preserve=ownership,mode "$SRC/app.asar" "$SRC/app.asar.unpacked" "$new/"
  [ -f "$SRC/VERSION" ] && cp "$SRC/VERSION" "$new/VERSION"
else
  bad=$(tar -tvzf "$SRC" | grep -v '^[-d]' | head -1 || true)
  [ -z "$bad" ] || { echo "refusing $SRC: it holds a link or special file ($bad)" >&2; rm -rf "$new"; exit 1; }
  tar -xzf "$SRC" -C "$new" --no-same-owner --no-same-permissions
fi
chown -R root:root "$new"; chmod -R u+rwX,go+rX,go-w "$new"
IMAGE="$img" bash $H/check-overlay.sh "$new" || { rm -rf "$new"; exit 1; }
busy() { python3 -c "import sqlite3;print(sqlite3.connect('file:/opt/manabot/home/.config/OpenBot/openbot.db?mode=ro',uri=True,timeout=5).execute('select count(*) from projection_threads where active_turn_id is not null').fetchone()[0])" 2>/dev/null || echo 0; }
if [ "$WAIT" != no ]; then
  tries=120; [ "$WAIT" = skip ] && tries=60
  for i in $(seq 1 $tries); do
    n=$(busy); [ "$n" = 0 ] && break
    [ $i = 1 ] && echo "waiting for $n agent turn(s) to finish"
    if [ $i = $tries ] && [ "$WAIT" = skip ]; then echo "agents still working after 15 minutes; not deploying now"; rm -rf "$new"; exit 75; fi
    sleep 15
  done
fi
prev=$(readlink -f $H/overlay/current)
ln -sfn "$new" $H/overlay/current
ln -sfn "$prev" $H/overlay/previous
if [ "$img" != "$oldimg" ]; then echo "$oldimg" > $H/image.previous; echo "$img" > $H/image.tmp && mv $H/image.tmp $H/image; fi
bash $H/run-container.sh
if bash $H/verify.sh; then echo "deployed $(basename "$new") on $img"; exit 0; fi
echo "verification failed: going back to $(basename "$prev") on $oldimg"
ln -sfn "$prev" $H/overlay/current
echo "$oldimg" > $H/image.tmp && mv $H/image.tmp $H/image
bash $H/run-container.sh; VERIFY_WAIT=24 bash $H/verify.sh || true
exit 1
