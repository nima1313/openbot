#!/bin/bash
# ManaBot server launcher for the Mana sandbox (adapted from resources/hosting/openbot-container).
set -euo pipefail
umask 077
MANABOT=${MANABOT_HOME:-/workspace/manabot}
CONFIG="$MANABOT/config/app.json"
APPS=/tmp/manabot/app
export HOME="$MANABOT/home"
export XDG_RUNTIME_DIR="$HOME/.run"
export LANG=C.UTF-8
log() { echo "[manabot] $*" >&2; }
# ManaBot now runs on the trace server: never start a second copy here (it would run the same agents and routines twice).
if [ -e "$MANABOT/MOVED" ]; then log "ManaBot moved to the trace server ($MANABOT/MOVED); not starting here."; sleep 3600; exit 0; fi

bash "$MANABOT/bin/ensure-packages.sh"
version=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["version"])' "$CONFIG")
APP=$(python3 -c 'import json,sys;c=json.load(open(sys.argv[1]));print(c.get("dir") or "")' "$CONFIG")
[ -n "$APP" ] || APP="$APPS/$version"
if [ ! -x "$APP/openbot" ]; then
  log "Preparing OpenBot $version in $APP"
  python3 "$MANABOT/bin/prepare-app.py" "$CONFIG" "$APP"
fi

mkdir -p "$HOME" "$XDG_RUNTIME_DIR"; chmod 0700 "$XDG_RUNTIME_DIR"
rm -f "$XDG_RUNTIME_DIR/control.sock"
python3 "$MANABOT/bin/seed-config.py" || log "seed-config failed; continuing"

session=$(dbus-launch --sh-syntax); eval "$session"
D0=${MANABOT_DISPLAY:-70}; D1=$((D0+1))
pkill -f "Xvfb :$D0 " 2>/dev/null || true; pkill -f "Xvfb :$D1 " 2>/dev/null || true
rm -f /tmp/.X${D0}-lock /tmp/.X11-unix/X${D0} /tmp/.X${D1}-lock /tmp/.X11-unix/X${D1}
(Xvfb :$D0 -screen 0 1280x800x24 -nolisten tcp >/dev/null 2>&1 &)
(Xvfb :$D1 -screen 0 1280x800x24 -nolisten tcp -wr -noreset >/dev/null 2>&1 &)
export DISPLAY=:$D0 OPENBOT_AGENT_DISPLAY=:$D1
for display in :$D0 :$D1; do
  for _ in $(seq 1 100); do xdpyinfo -display "$display" >/dev/null 2>&1 && break; sleep 0.1; done
done
xsetroot -display :$D1 -cursor_name left_ptr || true
(DISPLAY=:$D1 bash "$APP/resources/hosting/openbot-desktop" </dev/null >/dev/null 2>&1 &) || true

state="$HOME/.config/openbot-container"; keyrings="$HOME/.local/share/keyrings"
mkdir -p "$state" "$keyrings"
if [ ! -s "$state/keyring-password" ]; then head -c 32 /dev/urandom | base64 | tr -d '\n' >"$state/keyring-password"; fi
printf login >"$keyrings/default"
unlocked=$(gnome-keyring-daemon --unlock --components=secrets <"$state/keyring-password"); eval "$unlocked"
started=$(gnome-keyring-daemon --start --components=secrets); eval "$started"
export GNOME_KEYRING_CONTROL

export OPENBOT_SERVER=1
export OPENBOT_MANA_GATEWAY_URL="http://127.0.0.1:$(cat "$MANABOT/gateway-state/port")/v1"
echo "$$" >"$XDG_RUNTIME_DIR/openbot.pid"
log "Starting OpenBot $version (Electron sandbox off: the Mana sandbox has no user namespaces)"
debug=()
[ -s "$MANABOT/config/debug-port" ] && debug=(--remote-debugging-address=127.0.0.1 "--remote-debugging-port=$(cat "$MANABOT/config/debug-port")")
exec "$APP/openbot" "${debug[@]}" --no-sandbox --password-store=gnome-libsecret --disable-dev-shm-usage --disable-gpu
