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
id manahub >/dev/null 2>&1 || useradd --system --home "$ROOT" --shell /usr/sbin/nologin manahub
mkdir -p "$ROOT/code"
rm -rf "$ROOT/code.new" && mkdir "$ROOT/code.new"
cp -r "$SRC/hub" "$SRC/gateway" "$SRC/helper" "$ROOT/code.new/"
rm -rf "$ROOT/code.old"; [ -d "$ROOT/code/hub" ] && mv "$ROOT/code" "$ROOT/code.old"; mv "$ROOT/code.new" "$ROOT/code"
[ -x "$ROOT/venv/bin/python" ] || "$PY" -m venv "$ROOT/venv"
"$ROOT/venv/bin/pip" install -q --upgrade "aiohttp>=3.9"
[ -f "$ROOT/env" ] || cat > "$ROOT/env" <<'ENV'
HUB_HOME=/opt/manahub
HUB_HOST=127.0.0.1
HUB_PORT=8790
HUB_GATEWAY_BASE_PORT=8800
# HTTPS_PROXY=http://127.0.0.1:10809
ENV
chown -R manahub:manahub "$ROOT"; chmod 700 "$ROOT"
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
