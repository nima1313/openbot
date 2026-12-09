#!/bin/bash
# Installs ManaBot into a Mana sandbox: scripts, gateway, control API and their daemons.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
MANABOT=/workspace/manabot
mkdir -p "$MANABOT"/{bin,gateway,control,config,logs,overlay,pi}
cp "$HERE"/sandbox/*.sh "$HERE"/sandbox/*.py "$MANABOT/bin/"
cp "$HERE"/gateway/*.py "$MANABOT/gateway/"
cp "$HERE"/pi/*.js "$MANABOT/pi/"
cp "$HERE/control/control.py" "$MANABOT/control/"
cp "$HERE/sandbox/packages.txt" "$MANABOT/config/packages.txt"
chmod +x "$MANABOT"/bin/*
/workspace/.venv/bin/python "$HERE/sandbox/install_services.py"
