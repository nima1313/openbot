#!/bin/bash
# Refuses an overlay that would break ManaBot on this server: the WebRTC patch must be in it, and it must be built
# for the OpenBot version of the image (Electron and native modules come from the image).
# Usage: check-overlay.sh <overlay dir>   (env IMAGE overrides the image in /opt/manabot-host/image)
set -euo pipefail
OV=${1:?overlay dir}
H=/opt/manabot-host
[ -f "$OV/app.asar" ] && [ -d "$OV/app.asar.unpacked" ] || { echo "overlay $OV is incomplete" >&2; exit 1; }
for marker in MANABOT_ICE_SERVERS_FILE MANABOT_WEBRTC_MODE_FILE MANABOT_ICE_TRANSPORT_POLICY set-ice-override; do
  grep -aq "$marker" "$OV/app.asar" || { echo "overlay $OV lacks the ManaBot WebRTC patch ($marker); ManaBot would lose its connection here. Refusing." >&2; exit 1; }
done
img=${IMAGE:-$(cat $H/image)}; img_version=${img#*:}; img_version=${img_version%%-*}
if [ -f "$OV/VERSION" ] && [ "$(cat "$OV/VERSION")" != "$img_version" ]; then
  echo "overlay is for OpenBot $(cat "$OV/VERSION") but the image $img is $img_version: build the image first (see README)." >&2; exit 1
fi
echo "overlay $(basename "$OV") ok"
