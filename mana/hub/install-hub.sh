#!/usr/bin/env bash
# Install or update the ManaBot hub on a Linux server (run as root from a checkout of the fork).
#   sudo mana/hub/install-hub.sh            # install/update code, venv and the systemd service, then restart it
# Settings go in /opt/manahub/env (created once), e.g. HTTPS_PROXY=http://127.0.0.1:10809 when the server
# cannot reach server-prod.mana.space directly. Expose ONLY /api/helper/ publicly (reverse proxy);
# the admin API stays on 127.0.0.1.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"          # .../mana
ROOT=/opt/manahub
PY="${PYTHON:-python3}"
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), "python 3.10+ needed"'
id manahub >/dev/null 2>&1 || useradd --system --home "$ROOT" --shell /bin/bash manahub
# The manahub user may update its own code and restart only its own services, nothing else.
cat > /etc/sudoers.d/manahub <<'SUDO'
manahub ALL=(root) NOPASSWD: /usr/bin/systemctl restart manahub, /usr/bin/systemctl status manahub, /usr/bin/systemctl restart manahub-tunnel, /usr/bin/systemctl status manahub-tunnel, /usr/bin/journalctl -u manahub *, /usr/bin/journalctl -u manahub-tunnel *
SUDO
chmod 440 /etc/sudoers.d/manahub; visudo -cf /etc/sudoers.d/manahub >/dev/null
mkdir -p "$ROOT"
rm -rf "$ROOT/code.new" && mkdir "$ROOT/code.new"
cp -r "$SRC/hub" "$SRC/gateway" "$SRC/helper" "$ROOT/code.new/"
rm -rf "$ROOT/code.old"; if [ -e "$ROOT/code" ]; then mv "$ROOT/code" "$ROOT/code.old"; fi; mv "$ROOT/code.new" "$ROOT/code"
[ -x "$ROOT/venv/bin/python" ] || "$PY" -m venv "$ROOT/venv"
"$ROOT/venv/bin/pip" install -q --upgrade "aiohttp>=3.9"
[ -f "$ROOT/env" ] || cat > "$ROOT/env" <<'ENV'
HUB_HOME=/opt/manahub
HUB_HOST=127.0.0.1
HUB_PORT=8790
HUB_GATEWAY_BASE_PORT=8800
# HTTPS_PROXY=http://127.0.0.1:10809
# When Mana refuses this host, send pass calls through mana/hub/relay/worker.js:
# HUB_MANA_RELAY=https://manahub-relay.<subdomain>.workers.dev
# HUB_MANA_RELAY_KEY=...
# When helpers cannot reach this host, they call mana/hub/relay/door.js and the hub collects from it:
# HUB_DOOR_URL=https://manahub-door.<subdomain>.workers.dev
ENV
chmod 600 "$ROOT/env"
chown -R manahub:manahub "$ROOT"; chmod 700 "$ROOT"; chown root:manahub "$ROOT/env"; chmod 640 "$ROOT/env"
cat > /etc/systemd/system/manahub.service <<UNIT
[Unit]
Description=ManaBot hub (Mana accounts, passes, Studio mirror, orders)
After=network-online.target
[Service]
User=manahub
EnvironmentFile=$ROOT/env
Environment=HUB_PYTHON=$ROOT/venv/bin/python
ExecStart=$ROOT/venv/bin/python $ROOT/code/hub/hub.py
Restart=always
RestartSec=3
# Shares the host with live voice calls: stay small and yield CPU.
MemoryHigh=250M
MemoryMax=300M
MemorySwapMax=0
CPUWeight=20
Nice=10
[Install]
WantedBy=multi-user.target
UNIT
cat > /usr/local/bin/manahub <<'CLI'
#!/bin/sh
exec /opt/manahub/venv/bin/python /opt/manahub/code/hub/manahub "$@"
CLI
chmod 755 /usr/local/bin/manahub
systemctl daemon-reload
systemctl enable --now manahub >/dev/null
systemctl restart manahub
for i in $(seq 1 20); do curl -fsS "http://127.0.0.1:$(grep -oP '^HUB_PORT=\K\d+' "$ROOT/env")/healthz" >/dev/null 2>&1 && { echo "manahub is up"; exit 0; }; sleep 1; done
echo "manahub did not come up; see: journalctl -u manahub -n 50" >&2; exit 1
