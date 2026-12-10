#!/usr/bin/env python3
"""ManaBot hub helper: runs inside one Mana account's sandbox and connects OUT to the ManaBot hub.

  mana_helper.py enroll --hub https://HUB --code mh-...                  # one-time invite code; writes the config (0600)
  MANA_HUB_TOKEN=... mana_helper.py enroll --hub https://HUB --account ID  # or with a token
  mana_helper.py run                                                    # the loop (supervisord / Studio runs it)
  mana_helper.py status

What it does (all outbound HTTPS to the hub; nothing listens):
  1. passes  - mints this account's Mana passes (model router + saved-key connections) for 30 days and
               pushes them to the hub; renews any with under RENEW_DAYS left. Without this the hub's
               agent for this account stops when the passes expire.
  2. studio  - if Mana Studio is installed, pushes session metadata (title, status, summary, receipt,
               todos, group, project, model, times) and each session's work counters every few seconds.
               Chat message text is NOT mirrored; the hub asks for it with a studio.messages order.
  3. orders  - long-polls the hub and runs orders as this account's owner:
               ping | shell {cmd, timeout, cwd} | fs.read {path, max} | fs.write {path, text}
               | data.read {path, shallow} | data.update {path, data} | data.push {path, data}
               | studio.api {method, path, body} | studio.messages {chatId|sessionId, last}
               | studio.stop {sessionId} | helper.update {url, sha256}
               Mana data paths must be inside this account (start with its uid). No delete order exists.
Uses only the sandbox libraries in /opt/sandbox_libs and requests.
"""
import argparse, hashlib, json, os, subprocess, sys, threading, time, traceback
from pathlib import Path

for p in ("/opt/sandbox_libs", "/workspace"):
    if p not in sys.path:
        sys.path.append(p)
import requests

VERSION = "1.0.3"
HOME = Path(os.environ.get("MANA_HUB_HOME", "/workspace/.mana-hub"))
CONFIG = HOME / "config.json"
STATE = HOME / "state.json"
STUDIO = Path(os.environ.get("MANA_STUDIO_HOME", "/workspace/mana-studio"))
TTL = 30 * 86400
RENEW_DAYS = 10
SYNC_EVERY = 5
FULL_SYNC_EVERY = 600
MAX_OUT = 200_000
SESSION_FIELDS = ("title", "status", "summary", "receipt", "todos", "group", "folder", "dir", "model", "effort",
                  "chatId", "createdAt", "updatedAt", "startedBy", "readAt")
WORK_FIELDS = ("state", "active", "agents", "jobs", "approvals", "unconfirmed")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def save(path, obj, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    tmp.chmod(mode)
    tmp.replace(path)


class Hub:
    def __init__(self, cfg):
        self.base = cfg["hub"].rstrip("/")
        self.s = requests.Session()
        self.s.headers.update({"Authorization": "Bearer " + cfg["token"], "X-Helper-Version": VERSION})

    def post(self, path, body, timeout=60):
        r = self.s.post(self.base + path, json=body, timeout=timeout)
        r.raise_for_status()
        return r.json()

    def get(self, path, timeout=60):
        r = self.s.get(self.base + path, timeout=timeout)
        r.raise_for_status()
        return r.json()


def uid():
    from env import get_user_id
    return get_user_id() or ""


# ------------------------------------------------------------------ passes

def mint(body):
    import symbolic_proxy
    p = symbolic_proxy.ProxyUrl(body, ttl_seconds=TTL)
    p._mint()
    return {"url": p._url, "key": p._key, "expires_at": int(p._expires_at)}


def passes_once(hub, state):
    hello = hub.post("/api/helper/hello", {"uid": uid(), "info": info()})
    have, wanted = hello.get("passes") or {}, hello.get("wanted") or {}
    failed = state.setdefault("mint_failed", {})
    fresh, now = {}, time.time()
    for name, body in wanted.items():
        if have.get(name, 0) - now > RENEW_DAYS * 86400:
            continue
        if failed.get(name, 0) > now - 86400:      # e.g. a saved key this account does not have; retry daily
            continue
        try:
            fresh[name] = mint(body)
            failed.pop(name, None)
        except Exception as exc:
            failed[name] = now
            log("pass", name, "not minted:", str(exc)[:160])
    if fresh:
        hub.post("/api/helper/passes", {"passes": fresh})
        log("pushed passes:", ", ".join(sorted(fresh)))
    save(STATE, state)


def info():
    cfg = load(STUDIO / "config.json", {})
    return {"helper": VERSION, "studio": bool(cfg), "device": cfg.get("device_label"),
            "studio_version": (load(Path(cfg.get("install_root") or "/nonexistent") / "update.json", {}) or {}).get("installed")}


# ------------------------------------------------------------------ studio

def studio_cfg():
    return load(STUDIO / "config.json", None)


def studio_api(method, path, body=None, timeout=60):
    cfg = studio_cfg()
    if not cfg:
        return {"ok": False, "error": "Mana Studio is not installed in this account"}
    port = load(STUDIO / "state" / "port.json", {}).get("port")
    if not port:
        return {"ok": False, "error": "Studio bridge port unknown (is it running?)"}
    try:
        r = requests.request(method, f"http://127.0.0.1:{port}{path}", json=body, timeout=timeout,
                             headers={"X-Sender-Uid": cfg["owner_uid"]})
        try:
            return r.json()
        except ValueError:
            return {"ok": r.ok, "status": r.status_code, "text": r.text[:2000]}
    except Exception as exc:
        return {"ok": False, "error": f"Studio not reachable: {exc}"}


def compact(v):
    if isinstance(v, str):
        return v[:4000]
    return v


def studio_snapshot():
    from firebase_helper import firebase
    cfg = studio_cfg()
    if not cfg:
        return None, None
    rows = firebase.read(cfg["studio_path"] + "/data/sessions") or {}
    sessions = {sid: {k: compact(r.get(k)) for k in SESSION_FIELDS if r.get(k) is not None}
                for sid, r in rows.items() if isinstance(r, dict)}
    w = studio_api("GET", "/work", timeout=20)
    work = None
    if isinstance(w, dict) and "sessions" in w:
        work = {"terminalConnected": w.get("terminalConnected"),
                "sessions": {sid: {k: s.get(k) for k in WORK_FIELDS} for sid, s in (w.get("sessions") or {}).items()}}
    return sessions, work


def digest(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def studio_loop(hub, stop):
    sent, sent_work, last_full = {}, None, 0
    while not stop.is_set():
        try:
            sessions, work = studio_snapshot()
            if sessions is not None:
                full = time.time() - last_full > FULL_SYNC_EVERY
                changed = {sid: m for sid, m in sessions.items() if full or sent.get(sid) != digest(m)}
                removed = [sid for sid in sent if sid not in sessions]
                wd = digest(work) if work is not None else None
                if changed or removed or wd != sent_work or full:
                    hub.post("/api/helper/sync", {"sessions": changed, "removed": removed,
                                                  "work": work if (wd != sent_work or full) else None,
                                                  "full": full, "all_ids": list(sessions)})
                    sent = {sid: digest(m) for sid, m in sessions.items()}
                    sent_work = wd
                    if full:
                        last_full = time.time()
        except Exception as exc:
            log("studio sync:", str(exc)[:200])
            stop.wait(30)
        stop.wait(SYNC_EVERY)


# ------------------------------------------------------------------ orders

def own_path(path):
    me = uid()
    path = path.strip("/")
    if not me or not (path == me or path.startswith(me + "/")):
        raise ValueError(f"Mana data path must start with this account's uid ({me})")
    return path


def chat_messages(chat, n):
    from firebase_helper import firebase
    m = firebase.read(uid() + "/chats/" + chat + "/messages") or {}
    rows = sorted((v for k, v in m.items() if k != "__root__" and isinstance(v, dict)),
                  key=lambda v: int(v.get("timestamp") or 0))
    out = []
    for v in rows[-n:]:
        text = v.get("content") or "".join(e.get("content", "") for e in (v.get("streamEvents") or [])
                                           if isinstance(e, dict) and e.get("type") == "content")
        out.append({"from": v.get("sender"), "generating": v.get("isGenerating"), "at": v.get("timestamp"),
                    "text": text[:4000]})
    return out


def run_order(kind, a):
    from firebase_helper import firebase
    if kind == "ping":
        return {"pong": True, "uid": uid(), "info": info()}
    if kind == "shell":
        p = subprocess.run(["bash", "-lc", a["cmd"]], capture_output=True, text=True,
                           timeout=int(a.get("timeout", 600)), cwd=a.get("cwd") or "/workspace")
        return {"code": p.returncode, "stdout": p.stdout[-MAX_OUT:], "stderr": p.stderr[-MAX_OUT:]}
    if kind == "fs.read":
        data = Path(a["path"]).read_bytes()[: int(a.get("max", MAX_OUT))]
        return {"text": data.decode("utf-8", "replace")}
    if kind == "fs.write":
        Path(a["path"]).parent.mkdir(parents=True, exist_ok=True)
        Path(a["path"]).write_text(a["text"])
        return {"written": len(a["text"])}
    if kind == "data.read":
        return {"data": firebase.read(own_path(a["path"]), shallow=bool(a.get("shallow")))}
    if kind == "data.update":
        firebase.update(own_path(a["path"]), a["data"])
        return {"updated": True}
    if kind == "data.push":
        return {"key": firebase.push(own_path(a["path"]), a["data"])}
    if kind == "studio.api":
        return studio_api(a.get("method", "GET"), a["path"], a.get("body"), timeout=int(a.get("timeout", 60)))
    if kind == "studio.messages":
        chat = a.get("chatId")
        if not chat and a.get("sessionId"):
            cfg = studio_cfg() or {}
            chat = (firebase.read(cfg.get("studio_path", "") + "/data/sessions/" + a["sessionId"]) or {}).get("chatId")
        if not chat:
            raise ValueError("no chatId for that session")
        return {"chatId": chat, "messages": chat_messages(chat, int(a.get("last", 5)))}
    if kind == "studio.stop":
        sid = a["sessionId"]
        w = (studio_api("GET", "/work").get("sessions") or {}).get(sid) or {}
        done = ("complete", "completed", "done", "failed", "cancelled", "aborted", "error")
        res = [{"item": iid, **studio_api("POST", "/work/stop", {"session": sid, "id": iid})}
               for iid, it in (w.get("items") or {}).items() if it.get("state") not in done]
        return {"stopped": res or "nothing running"}
    if kind == "helper.update":
        data = requests.get(a["url"], timeout=120).content
        if hashlib.sha256(data).hexdigest() != a["sha256"]:
            raise ValueError("sha256 mismatch; not installed")
        me = Path(__file__).resolve()
        tmp = me.with_suffix(".new")
        tmp.write_bytes(data)
        subprocess.run([sys.executable, "-m", "py_compile", str(tmp)], check=True)
        tmp.replace(me)
        threading.Timer(2, lambda: os._exit(0)).start()       # the supervisor starts the new version
        return {"installed": a["sha256"], "restarting": True}
    raise ValueError(f"unknown order kind {kind}")


def order_worker(hub, order):
    try:
        out = {"ok": True, **run_order(order["kind"], order["args"] or {})}
    except subprocess.TimeoutExpired as exc:
        out = {"ok": False, "error": f"timed out after {exc.timeout}s"}
    except Exception as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2000:]}
    try:
        hub.post(f"/api/helper/orders/{order['id']}/result", out, timeout=120)
    except Exception as exc:
        log("order", order["id"], "result not delivered:", exc)


def orders_loop(hub, stop):
    # The hub redelivers an order whose delivery looked lost; skip ids already run (kept across restarts).
    seen = load(HOME / "orders-seen.json", [])
    while not stop.is_set():
        try:
            for o in hub.get("/api/helper/orders?wait=25", timeout=60).get("orders", []):
                if o["id"] in seen:
                    continue
                seen = (seen + [o["id"]])[-500:]
                save(HOME / "orders-seen.json", seen)
                try:
                    hub.post(f"/api/helper/orders/{o['id']}/started", {}, timeout=30)   # never redelivered now
                except Exception as exc:
                    log("order", o["id"], "start not confirmed:", str(exc)[:100])
                log("order", o["id"], o["kind"])
                threading.Thread(target=order_worker, args=(hub, o), daemon=True).start()
        except Exception as exc:
            log("orders:", str(exc)[:200])
            stop.wait(10)


def passes_loop(hub, stop):
    state = load(STATE, {})
    while not stop.is_set():
        try:
            passes_once(hub, state)
            stop.wait(3600)
        except Exception as exc:
            log("passes:", str(exc)[:200])
            stop.wait(120)


# ------------------------------------------------------------------ cli

def cmd_enroll(a):
    hub_url = a.hub.rstrip("/")
    if a.code:
        r = requests.post(hub_url + "/api/helper/enroll", json={"code": a.code.strip()}, timeout=60,
                          headers={"User-Agent": "mana_helper/" + VERSION})
        if r.status_code != 200:
            sys.exit(f"enroll failed: {r.status_code} {r.text[:200]}")
        account, token = r.json()["account"], r.json()["token"]
    else:
        if not a.account:
            sys.exit("--account is needed with a token")
        account = a.account
        token = a.token or os.environ.get("MANA_HUB_TOKEN") or sys.stdin.readline().strip()
    save(CONFIG, {"hub": hub_url, "account": account, "token": token})
    hello = Hub(load(CONFIG, {})).post("/api/helper/hello", {"uid": uid(), "info": info()})
    print(json.dumps({"ok": True, "account": hello["account"], "config": str(CONFIG)}))


def cmd_run(a):
    cfg = load(CONFIG, None)
    if not cfg:
        sys.exit(f"not enrolled: {CONFIG} missing")
    import fcntl
    lock = open(HOME / "helper.lock", "w")           # one helper per account: a second copy waits here
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another helper is running; waiting until it stops")
        fcntl.flock(lock, fcntl.LOCK_EX)
    hub, stop = Hub(cfg), threading.Event()
    log("mana_helper", VERSION, "for account", cfg["account"], "->", cfg["hub"])
    threads = [threading.Thread(target=f, args=(Hub(cfg), stop), daemon=True, name=f.__name__)
               for f in (passes_loop, studio_loop, orders_loop)]
    for t in threads:
        t.start()
    try:
        while all(t.is_alive() for t in threads):
            time.sleep(5)
    finally:
        stop.set()
    sys.exit("a helper loop died")


def cmd_status(a):
    cfg = load(CONFIG, {})
    print(json.dumps({"enrolled": bool(cfg), "hub": cfg.get("hub"), "account": cfg.get("account"),
                      "version": VERSION, "state": load(STATE, {})}, indent=1))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--hub", required=True)
    e.add_argument("--code", help="one-time invite code from `manahub invite` (preferred)")
    e.add_argument("--account", help="with a token only")
    e.add_argument("--token", help="or set MANA_HUB_TOKEN, or pipe it on stdin")
    sub.add_parser("run")
    sub.add_parser("status")
    a = ap.parse_args()
    {"enroll": cmd_enroll, "run": cmd_run, "status": cmd_status}[a.cmd](a)


if __name__ == "__main__":
    main()
