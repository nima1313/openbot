#!/usr/bin/env python3
"""ManaBot WebRTC keeper (runs on the trace server as root, every minute from manabot-webrtc-keeper.timer).

1. Renewal: keeps Cloudflare TURN credentials in /opt/manabot/gateway-state/cf-ice-servers.json fresh. It mints them
   through the Mana router's Cloudflare provider with the account's 'router:cloudflare' pass (from the ManaBot hub,
   valid ~30 days and renewed by the account's helper), directly or through trace-xray. ManaBot reads the file
   within a minute of a change (MANABOT_ICE_SERVERS_FILE) without dropping connections.
2. Failover: probes UDP to Cloudflare TURN and the TCP/TLS path through trace-xray, and writes
   /opt/manabot/gateway-state/webrtc-mode: "udp" (direct UDP relay) or "proxy" (TURN over TCP/TLS through
   trace-xray only). ManaBot applies it to new connections within a minute (MANABOT_WEBRTC_MODE_FILE).
   Policy (MODE=auto in /opt/manabot-host/webrtc.conf): two failed UDP probes in a row -> proxy; back to udp after
   30 minutes of passing probes. MODE=udp or MODE=proxy pins it.
Status: /opt/manabot-host/webrtc-keeper.json; log: journalctl -u manabot-webrtc-keeper.
"""
import json, os, socket, ssl, struct, time, urllib.request, select

GS = "/opt/manabot/gateway-state"
ICE_FILE = GS + "/cf-ice-servers.json"
MODE_FILE = GS + "/webrtc-mode"
STATE_FILE = "/opt/manabot-host/webrtc-keeper.json"
CONF_FILE = "/opt/manabot-host/webrtc.conf"
PASS_FILES = ["/opt/manahub/accounts/nima/passes.json", "/opt/manahub/accounts/nima2/passes.json"]
PROXY = "http://127.0.0.1:10808"
TTL = 48 * 3600
RENEW_AFTER = 6 * 3600          # mint new credentials every 6 hours (they last 48)
TURN_HOST = "turn.cloudflare.com"
OWNER = 1500
FAIL_TO_PROXY = 2
PASS_TO_UDP = 30


def log(*a):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), *a, flush=True)


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def write_atomic(path, text, mode):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.chown(tmp, OWNER, OWNER)
    os.replace(tmp, path)


def conf():
    out = {"MODE": "auto"}
    try:
        for line in open(CONF_FILE):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    except FileNotFoundError:
        pass
    return out


# ---------------------------------------------------------------- renewal
def router_pass():
    now = time.time()
    for path in PASS_FILES:
        p = load(path, {}).get("router:cloudflare")
        if p and p.get("expires_at", 0) > now + 600:
            return p, path
    return None, None


def mint():
    p, source = router_pass()
    if not p:
        raise RuntimeError("no valid router:cloudflare pass yet (the account's helper pushes it to the hub)")
    url = p["url"].rstrip("/") + "/credentials/generate-ice-servers"
    body = json.dumps({"ttl": TTL}).encode()
    errors = []
    for proxy in (None, PROXY):
        handler = urllib.request.ProxyHandler({"https": proxy, "http": proxy} if proxy else {})
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "X-Mana-Authorization": "Bearer " + p["key"], "Content-Type": "application/json",
            "User-Agent": "manabot-webrtc-keeper/1"})
        try:
            with urllib.request.build_opener(handler).open(req, timeout=30) as r:
                servers = json.loads(r.read()).get("iceServers")
            if not servers:
                raise RuntimeError("the answer had no iceServers")
            return servers, source, ("proxy" if proxy else "direct"), p["expires_at"]
        except Exception as exc:
            errors.append(("proxy" if proxy else "direct") + ": " + str(exc)[:160])
    raise RuntimeError("; ".join(errors))


def renew(state):
    r = state.setdefault("renewal", {})
    age = time.time() - r.get("mintedAt", 0)
    if os.path.exists(ICE_FILE) and age < RENEW_AFTER and not r.get("lastError"):
        return
    if r.get("lastError") and time.time() - r.get("lastAttemptAt", 0) < 300:
        return      # retry failures every 5 minutes
    r["lastAttemptAt"] = time.time()
    try:
        servers, source, path, pass_expires = mint()
    except Exception as exc:
        r["lastError"] = str(exc)[:400]
        log("renewal failed:", r["lastError"])
        return
    write_atomic(ICE_FILE, json.dumps(servers), 0o600)
    r.update({"mintedAt": time.time(), "expiresAt": time.time() + TTL, "via": path,
              "passFile": source, "passExpiresAt": pass_expires, "lastError": None})
    log(f"renewed Cloudflare TURN credentials via {path} ({len(servers)} entries; pass valid "
        f"{(pass_expires - time.time()) / 86400:.1f} more days)")


# ---------------------------------------------------------------- probes
def udp_probe(n=25, pps=5):
    """STUN binding requests to Cloudflare TURN over UDP. The path that died before answered the first ~10-15
    packets and then nothing, so this needs a sustained run, and judges the second half."""
    addr = (socket.gethostbyname(TURN_HOST), 3478)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setblocking(False)
    sent, got = [], set()
    t0 = time.time()
    while time.time() - t0 < n / pps + 2:
        if len(sent) < n and time.time() - t0 >= len(sent) / pps:
            tid = os.urandom(12)
            s.sendto(struct.pack("!HHI", 1, 0, 0x2112A442) + tid, addr)
            sent.append(tid)
        r, _, _ = select.select([s], [], [], 0.02)
        if r:
            try:
                d, _ = s.recvfrom(2048)
                got.add(d[8:20])
            except BlockingIOError:
                pass
    s.close()
    late = sent[len(sent) // 2:]
    ok_late = sum(1 for t in late if t in got)
    return ok_late >= 0.8 * len(late), f"{len(got)}/{len(sent)} answered, {ok_late}/{len(late)} in the second half"


def proxy_probe():
    t = time.time()
    s = socket.create_connection(("127.0.0.1", 10808), timeout=10)
    try:
        s.sendall(f"CONNECT {TURN_HOST}:443 HTTP/1.1\r\nHost: {TURN_HOST}:443\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = s.recv(1024)
            if not chunk:
                break
            head += chunk
        if b" 200" not in head.split(b"\r\n")[0]:
            return False, head.split(b"\r\n")[0].decode(errors="replace")
        c = ssl.create_default_context().wrap_socket(s, server_hostname=TURN_HOST)
        c.close()
        return True, f"TLS through trace-xray in {int((time.time() - t) * 1000)} ms"
    except Exception as exc:
        return False, str(exc)[:160]
    finally:
        s.close()


def choose_mode(state, cfg):
    m = state.setdefault("mode", {"current": "udp", "udpFails": 0, "udpPasses": 0})
    try:
        udp_ok, udp_detail = udp_probe()
    except Exception as exc:
        udp_ok, udp_detail = False, str(exc)[:160]
    try:
        px_ok, px_detail = proxy_probe()
    except Exception as exc:
        px_ok, px_detail = False, str(exc)[:160]
    m.update({"udpOk": udp_ok, "udpDetail": udp_detail, "proxyOk": px_ok, "proxyDetail": px_detail,
              "checkedAt": time.time()})
    m["udpFails"] = 0 if udp_ok else m.get("udpFails", 0) + 1
    m["udpPasses"] = m.get("udpPasses", 0) + 1 if udp_ok else 0
    want = cfg.get("MODE", "auto")
    cur = m.get("current", "udp")
    if want in ("udp", "proxy"):
        new = want
    elif cur == "udp" and m["udpFails"] >= FAIL_TO_PROXY and px_ok:
        new = "proxy"
    elif cur == "proxy" and m["udpPasses"] >= PASS_TO_UDP:
        new = "udp"
    else:
        new = cur
    if new != cur:
        log(f"switching WebRTC mode {cur} -> {new} (udp: {udp_detail}; proxy: {px_detail})")
        m["switchedAt"] = time.time()
    if not udp_ok and not px_ok:
        log(f"both paths failing (udp: {udp_detail}; proxy: {px_detail})")
    m["current"] = new
    m["pinned"] = want if want in ("udp", "proxy") else None
    if load_text(MODE_FILE) != new:
        write_atomic(MODE_FILE, new + "\n", 0o644)


def load_text(path):
    try:
        return open(path).read().strip()
    except Exception:
        return None


def main():
    state = load(STATE_FILE, {})
    cfg = conf()
    renew(state)
    choose_mode(state, cfg)
    state["ranAt"] = time.time()
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATE_FILE)


if __name__ == "__main__":
    main()
