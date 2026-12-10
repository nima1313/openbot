#!/bin/bash
# Checks that ManaBot is up and its connection setup is intact. Exit 0 = healthy.
set -uo pipefail
H=/opt/manabot-host; M=/opt/manabot; fail=0
bad() { echo "FAIL: $*"; fail=1; }
ok() { echo "ok:   $*"; }
[ "$(docker inspect -f '{{.State.Status}}' manabot 2>/dev/null)" = running ] && ok "container running" || bad "container not running"
st=""
for _ in $(seq 1 ${VERIFY_WAIT:-24}); do
  st=$(docker exec manabot curl -s -m 5 --unix-socket /run/openbot/control.sock http://openbot/v1/status 2>/dev/null)
  echo "$st" | grep -q '^server=online' && break; sleep 5
done
echo "$st" | grep -q '^account=signed_in' && ok "signed in" || bad "not signed in"
echo "$st" | grep -q '^server=online' && ok "online at openbot.run" || bad "not online"
env=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' manabot)
for v in MANABOT_ICE_SERVERS_FILE MANABOT_ICE_TRANSPORT_POLICY=relay MANABOT_WEBRTC_MODE_FILE MANABOT_WEBRTC_PROXY; do
  echo "$env" | grep -q "^$v" && ok "env $v" || bad "env $v missing"
done
docker logs manabot 2>&1 | grep -q 'ManaBot WebRTC mode:' && ok "patched WebRTC bridge loaded" || bad "no 'ManaBot WebRTC mode' log line (patch not loaded?)"
systemctl is-active -q manabot-webrtc-keeper.timer && ok "keeper timer active" || bad "keeper timer not active"
ice=$M/gateway-state/cf-ice-servers.json
if [ -s $ice ] && [ $(( $(date +%s) - $(stat -c %Y $ice) )) -lt 25200 ]; then ok "TURN credentials fresh"; else bad "TURN credentials missing or older than 7 h"; fi
[ -s $M/gateway-state/webrtc-mode ] && ok "mode $(cat $M/gateway-state/webrtc-mode)" || bad "mode file missing"
python3 - <<'PY' || fail=1
import json, time
s = json.load(open("/opt/manabot-host/webrtc-keeper.json"))
r, m = s.get("renewal", {}), s.get("mode", {})
if r.get("lastError"): print("FAIL: renewal error:", r["lastError"][:200]); raise SystemExit(1)
if time.time() - s.get("ranAt", 0) > 300: print("FAIL: keeper has not run for 5 min"); raise SystemExit(1)
if not (m.get("udpOk") or m.get("proxyOk")): print("FAIL: neither UDP nor proxy path works"); raise SystemExit(1)
print("ok:   keeper ran; udp", m.get("udpOk"), "proxy", m.get("proxyOk"))
PY
[ $fail = 0 ] && echo HEALTHY || echo UNHEALTHY
exit $fail
