#!/bin/bash
# Installs the Ubuntu packages OpenBot's server needs. The sandbox loses apt packages on restart.
set -uo pipefail
need=0
for bin in Xvfb dbus-launch gnome-keyring-daemon xdpyinfo xsetroot openbox socat bwrap; do command -v "$bin" >/dev/null || need=1; done
[ "$need" -eq 0 ] && exit 0
list=/workspace/manabot/config/packages.txt
echo "[manabot] installing server packages" >&2
sudo apt-get update -qq >/dev/null 2>&1 || true
sudo apt-get install -y -qq --no-install-recommends $(sed -e '/^#/d' -e '/^$/d' -e '/^apparmor$/d' "$list") >/tmp/manabot-apt.log 2>&1 || { echo "[manabot] apt failed; see /tmp/manabot-apt.log" >&2; exit 1; }
