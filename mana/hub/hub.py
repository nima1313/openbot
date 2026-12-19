#!/usr/bin/env python3
"""ManaBot hub: one server that serves several Mana accounts.

Each Mana account runs mana/helper/mana_helper.py inside its own sandbox. The helper connects
out to this hub (it is never called from outside) and:
  - pushes that account's Mana passes (model router + saved-key connections, up to 30 days each),
  - pushes a metadata snapshot of its Mana Studio sessions,
  - long-polls this hub for orders (shell, Mana data, Studio API) and posts their results.

The hub runs one ManaBot model gateway (mana/gateway/gateway.py) per account, with shims that
read that account's passes, so an OpenBot agent per account talks to http://127.0.0.1:<port>/v1.

State lives in HUB_HOME (default /opt/manahub): hub.db (SQLite), admin-key, accounts/<id>/.
Helper API (Bearer <account token>):   /api/helper/...
Admin API  (Bearer <admin key>, local): /api/admin/...   (see mana/hub/manahub for the CLI)
"""
import asyncio, hashlib, json, os, secrets, signal, sqlite3, subprocess, sys, time
from pathlib import Path

from aiohttp import web

HOME = Path(os.environ.get("HUB_HOME", "/opt/manahub"))
CODE = Path(__file__).resolve().parent
GATEWAY = Path(os.environ.get("HUB_GATEWAY", CODE.parent / "gateway" / "gateway.py"))
PORT = int(os.environ.get("HUB_PORT", "8790"))
HOST = os.environ.get("HUB_HOST", "127.0.0.1")
GW_BASE_PORT = int(os.environ.get("HUB_GATEWAY_BASE_PORT", "8800"))
PYTHON = os.environ.get("HUB_PYTHON", sys.executable)
ORDER_TTL = 24 * 3600
BATCH_BYTES = 48_000      # max order args per answer to a helper (always at least one order)
REDELIVER = 75             # seconds; longer than one helper long-poll round trip
MIN_ORDER_HELPER = os.environ.get("HUB_MIN_ORDER_HELPER", "1.0.3")   # older helpers sync but get no orders


def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)
PASS_ORIGIN = os.environ.get("HUB_PASS_ORIGIN", "https://server-prod.mana.space/")  # passes may only point here
HOME.mkdir(parents=True, exist_ok=True)
(HOME / "accounts").mkdir(exist_ok=True)

ADMIN_FILE = HOME / "admin-key"
if not ADMIN_FILE.exists():
    ADMIN_FILE.write_text(secrets.token_urlsafe(32))
    ADMIN_FILE.chmod(0o600)
ADMIN_KEY = ADMIN_FILE.read_text().strip()


def now():
    return int(time.time())


def h(token):
    return hashlib.sha256(token.encode()).hexdigest()


def db():
    c = sqlite3.connect(HOME / "hub.db", timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, name TEXT, token_hash TEXT, gw_port INTEGER,
  uid TEXT, created INTEGER, last_seen INTEGER, helper_version TEXT, info TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS passes (account TEXT, name TEXT, url TEXT, key TEXT, expires_at INTEGER, updated INTEGER,
  PRIMARY KEY (account, name));
CREATE TABLE IF NOT EXISTS sessions (account TEXT, sid TEXT, data TEXT, updated INTEGER, PRIMARY KEY (account, sid));
CREATE TABLE IF NOT EXISTS work (account TEXT PRIMARY KEY, data TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT, kind TEXT, args TEXT,
  status TEXT, result TEXT, requested_by TEXT, created INTEGER, taken INTEGER, done INTEGER);
CREATE TABLE IF NOT EXISTS invites (code_hash TEXT PRIMARY KEY, account TEXT, expires INTEGER, used INTEGER,
  created_by TEXT);
CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER, account TEXT, actor TEXT,
  action TEXT, detail TEXT);
"""
with db() as c:
    c.executescript(SCHEMA)


def audit(c, account, actor, action, detail=""):
    c.execute("INSERT INTO audit (at, account, actor, action, detail) VALUES (?,?,?,?,?)",
              (now(), account, actor, action, detail[:2000]))


# ---------------------------------------------------------------- per-account gateways

GATEWAYS = {}  # account id -> Popen


def account_dir(acct):
    d = HOME / "accounts" / acct
    (d / "gateway-state").mkdir(parents=True, exist_ok=True)
    return d


def write_passes(c, acct):
    """The per-account gateway reads its passes from this file (see shim/)."""
    rows = c.execute("SELECT name, url, key, expires_at FROM passes WHERE account=?", (acct,)).fetchall()
    data = {r["name"]: {"url": r["url"], "key": r["key"], "expires_at": r["expires_at"]} for r in rows}
    f = account_dir(acct) / "passes.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.chmod(0o600)
    tmp.replace(f)


def port_alive(port):
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def start_gateway(acct, port, uid=""):
    p = GATEWAYS.get(acct)
    if p and p.poll() is None:
        return
    if port_alive(port):          # still running from before a hub restart: keep it (it re-reads passes.json)
        return
    d = account_dir(acct)
    (d / "gateway-state" / "port").write_text(str(port))
    env = {**os.environ, "MANABOT_HOME": str(d), "MANABOT_GATEWAY_PORT": str(port), "MANABOT_OWNER_UID": "",
           "MANABOT_LOCAL_ACCOUNT": acct,
           "HUB_PASSES": str(d / "passes.json"),
           "MANABOT_FRESH_CONNECTIONS": os.environ.get("MANABOT_FRESH_CONNECTIONS", "1" if os.environ.get("HUB_MANA_RELAY") else "0"),
           "PYTHONPATH": os.pathsep.join([str(CODE / "shim"), str(GATEWAY.parent)])}
    log = open(d / "gateway.log", "ab")
    GATEWAYS[acct] = subprocess.Popen([PYTHON, str(GATEWAY)], env=env, stdout=log, stderr=log,
                                      start_new_session=True)


async def gateway_watch(app):
    async def loop():
        while True:
            with db() as c:
                for r in c.execute("SELECT id, gw_port, uid FROM accounts").fetchall():
                    await asyncio.to_thread(start_gateway, r["id"], r["gw_port"], r["uid"] or "")
            await asyncio.sleep(10)
    task = asyncio.create_task(loop())
    yield
    task.cancel()
    for p in GATEWAYS.values():
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)


# ---------------------------------------------------------------- auth

def bearer(request):
    a = request.headers.get("Authorization", "")
    return a[7:].strip() if a.startswith("Bearer ") else ""


def helper_account(request):
    tok = bearer(request)
    if not tok:
        raise web.HTTPUnauthorized(text="no token")
    with db() as c:
        r = c.execute("SELECT id FROM accounts WHERE token_hash=?", (h(tok),)).fetchone()
        if not r:
            raise web.HTTPUnauthorized(text="unknown token")
        c.execute("UPDATE accounts SET last_seen=?, helper_version=COALESCE(?, helper_version) WHERE id=?",
                  (now(), request.headers.get("X-Helper-Version"), r["id"]))
        return r["id"]


def admin(request):
    if not secrets.compare_digest(bearer(request), ADMIN_KEY):
        raise web.HTTPUnauthorized(text="admin key required")
    return request.headers.get("X-Actor", "admin")


# ---------------------------------------------------------------- helper API

ROUTER_PROVIDERS = [p for p in os.environ.get("HUB_ROUTER_PROVIDERS", "anthropic,openai,cloudflare,gemini").split(",") if p]


def wanted_passes():
    """Mint bodies the helper should keep fresh: model router providers + the gateway's saved-key connections."""
    out = {f"router:{p}": {"name": p, "router": {"provider": p}} for p in ROUTER_PROVIDERS}
    try:
        sys.path[:0] = [str(CODE / "shim"), str(GATEWAY.parent)]
        import connections
        for service, spec in connections.SERVICES.items():
            for method in connections.METHODS:
                name = f"manabot-{service}-{method.lower()}"
                out[name] = {"name": name, "url": spec["url"], "method": method, "allow_subpaths": True,
                             "headers": {**connections.PASS, **spec["headers"]}}
    except Exception as exc:  # the gateway's connections are optional
        print("connections templates unavailable:", exc, file=sys.stderr)
    return out


WANTED = wanted_passes()


async def helper_hello(request):
    acct = helper_account(request)
    body = await request.json()
    with db() as c:
        c.execute("UPDATE accounts SET uid=?, info=? WHERE id=?",
                  (body.get("uid", ""), json.dumps(body.get("info") or {}), acct))
        audit(c, acct, "helper", "hello", json.dumps(body.get("info") or {}))
        need = {r["name"]: r["expires_at"] for r in c.execute(
            "SELECT name, expires_at FROM passes WHERE account=?", (acct,))}
    return web.json_response({"account": acct, "passes": need, "wanted": WANTED, "server_time": now()})


async def helper_passes(request):
    acct = helper_account(request)
    body = await request.json()
    with db() as c:
        for name, p in (body.get("passes") or {}).items():
            if not str(p.get("url", "")).startswith(PASS_ORIGIN):
                raise web.HTTPBadRequest(text=f"pass {name} must point to {PASS_ORIGIN}")
            c.execute("INSERT OR REPLACE INTO passes (account, name, url, key, expires_at, updated) VALUES (?,?,?,?,?,?)",
                      (acct, name, p["url"], p["key"], int(p["expires_at"]), now()))
        write_passes(c, acct)
        audit(c, acct, "helper", "passes", ", ".join(sorted(body.get("passes") or {})))
    return web.json_response({"ok": True})


async def helper_sync(request):
    """Studio snapshot: {sessions: {sid: meta}, removed: [sid], work: {...} | null}. Changes only."""
    acct = helper_account(request)
    body = await request.json()
    with db() as c:
        for sid, meta in (body.get("sessions") or {}).items():
            c.execute("INSERT OR REPLACE INTO sessions (account, sid, data, updated) VALUES (?,?,?,?)",
                      (acct, sid, json.dumps(meta, ensure_ascii=False), now()))
        for sid in body.get("removed") or []:
            c.execute("DELETE FROM sessions WHERE account=? AND sid=?", (acct, sid))
        if body.get("full"):
            keep = set(body.get("all_ids") or [])
            for r in c.execute("SELECT sid FROM sessions WHERE account=?", (acct,)).fetchall():
                if r["sid"] not in keep:
                    c.execute("DELETE FROM sessions WHERE account=? AND sid=?", (acct, r["sid"]))
        if body.get("work") is not None:
            c.execute("INSERT OR REPLACE INTO work (account, data, updated) VALUES (?,?,?)",
                      (acct, json.dumps(body["work"], ensure_ascii=False), now()))
    return web.json_response({"ok": True})


ORDER_EVENTS = {}  # account -> asyncio.Event


POLL_GEN = {}                       # account -> generation of its newest long-poll


def order_event(acct):
    return ORDER_EVENTS.setdefault(acct, asyncio.Event())


async def helper_orders(request):
    """Long-poll: returns queued orders (marks them taken), waiting up to ?wait= seconds (max 85; the door holds 90).
    ?ack=1,2,3 confirms orders from earlier answers as started (instead of one /started call per order)."""
    acct = helper_account(request)
    wait = min(float(request.query.get("wait", "25")), 85)
    acks = [int(x) for x in request.query.get("ack", "").split(",") if x.strip().isdigit()][:100]
    if acks:
        with db() as c:
            c.executemany("UPDATE orders SET status='running' WHERE id=? AND account=? AND status='taken'",
                          [(i, acct) for i in acks])
    deadline = time.time() + wait
    if vtuple(request.headers.get("X-Helper-Version", "0")) < vtuple(MIN_ORDER_HELPER):
        # an outdated copy (e.g. one bundled in an older Studio) next to a current helper: it may sync, not run orders
        await asyncio.sleep(wait)
        return web.json_response({"orders": [], "note": f"helper too old for orders (need {MIN_ORDER_HELPER})"})
    gen = POLL_GEN[acct] = POLL_GEN.get(acct, 0) + 1
    order_event(acct).set()             # wake an older poll of this account: it sees the new generation and leaves
    await asyncio.sleep(0)
    while True:
        if POLL_GEN.get(acct) != gen:
            return web.json_response({"orders": [], "note": "replaced by a newer poll"})
        ev = order_event(acct)
        ev.clear()                      # before the check, so an order queued meanwhile still wakes us
        with db() as c:
            c.execute("UPDATE orders SET status='expired' WHERE status IN ('queued','taken','running') AND created < ?",
                      (now() - ORDER_TTL,))
            # 'taken' without a result for REDELIVER s: the answer to the helper was probably lost; send it again
            # (the helper skips ids it has already run).
            rows = c.execute("SELECT id, kind, args FROM orders WHERE account=? AND (status='queued' OR "
                             "(status='taken' AND taken < ?)) ORDER BY id LIMIT 10",
                             (acct, now() - REDELIVER)).fetchall()
            # Keep one answer small: through the door (Cloudflare) a batch of several large orders (e.g. ten 30 KB
            # file writes) never reached the helper, was redelivered forever and blocked every later order.
            budget, kept = BATCH_BYTES, []
            for r in rows:
                if kept and budget - len(r["args"] or "") < 0:
                    break
                budget -= len(r["args"] or "")
                kept.append(r)
            rows = kept
            for r in rows:
                c.execute("UPDATE orders SET status='taken', taken=? WHERE id=?", (now(), r["id"]))
        if rows:
            return web.json_response({"orders": [{"id": r["id"], "kind": r["kind"], "args": json.loads(r["args"])}
                                                 for r in rows]})
        left = deadline - time.time()
        if left <= 0:
            return web.json_response({"orders": []})
        try:
            await asyncio.wait_for(ev.wait(), timeout=left)
        except asyncio.TimeoutError:
            pass


async def helper_started(request):
    """The helper confirms it began an order: from then on it is never redelivered."""
    acct = helper_account(request)
    with db() as c:
        c.execute("UPDATE orders SET status='running' WHERE id=? AND account=? AND status='taken'",
                  (int(request.match_info["id"]), acct))
    return web.json_response({"ok": True})


async def helper_result(request):
    acct = helper_account(request)
    oid = int(request.match_info["id"])
    body = await request.json()
    with db() as c:
        c.execute("UPDATE orders SET status=?, result=?, done=? WHERE id=? AND account=?",
                  ("done" if body.get("ok") else "failed", json.dumps(body, ensure_ascii=False), now(), oid, acct))
    ev = ORDER_EVENTS.get(f"result:{oid}")
    if ev:
        ev.set()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- admin API

async def admin_accounts(request):
    admin(request)
    out = []
    with db() as c:
        for r in c.execute("SELECT * FROM accounts ORDER BY created").fetchall():
            passes = {p["name"]: p["expires_at"] for p in c.execute(
                "SELECT name, expires_at FROM passes WHERE account=?", (r["id"],))}
            n = c.execute("SELECT COUNT(*) FROM sessions WHERE account=?", (r["id"],)).fetchone()[0]
            gw = GATEWAYS.get(r["id"])
            running = bool(gw and gw.poll() is None) or port_alive(r["gw_port"])
            out.append({"id": r["id"], "name": r["name"], "uid": r["uid"], "last_seen": r["last_seen"],
                        "helper_version": r["helper_version"], "gateway": f"http://127.0.0.1:{r['gw_port']}/v1",
                        "gateway_running": running,
                        "gateway_key_file": str(account_dir(r["id"]) / "gateway-state" / "key"),
                        "passes": passes, "sessions": n, "info": json.loads(r["info"] or "{}")})
    return web.json_response({"accounts": out, "server_time": now()})


async def admin_add_account(request):
    actor = admin(request)
    body = await request.json()
    acct = body["id"].strip().lower()
    if not acct.replace("-", "").isalnum():
        raise web.HTTPBadRequest(text="id: letters, digits and - only")
    token = secrets.token_urlsafe(32)
    with db() as c:
        if c.execute("SELECT 1 FROM accounts WHERE id=?", (acct,)).fetchone():
            if not body.get("rotate"):
                raise web.HTTPConflict(text="account exists; pass rotate to issue a new token")
            c.execute("UPDATE accounts SET token_hash=? WHERE id=?", (h(token), acct))
        else:
            used = {r[0] for r in c.execute("SELECT gw_port FROM accounts")}
            port = next(p for p in range(GW_BASE_PORT, GW_BASE_PORT + 500) if p not in used)
            c.execute("INSERT INTO accounts (id, name, token_hash, gw_port, created) VALUES (?,?,?,?,?)",
                      (acct, body.get("name") or acct, h(token), port, now()))
        audit(c, acct, actor, "account-token", "rotate" if body.get("rotate") else "create")
    account_dir(acct)
    return web.json_response({"id": acct, "token": token})


async def admin_invite(request):
    """A one-time enrollment code for an account (created if new). Safer to paste into a chat than a token."""
    actor = admin(request)
    body = await request.json()
    acct = body["account"].strip().lower()
    if not acct.replace("-", "").isalnum():
        raise web.HTTPBadRequest(text="account: letters, digits and - only")
    hours = min(float(body.get("hours") or 72), 24 * 14)
    code = "mh-" + secrets.token_urlsafe(18)
    with db() as c:
        if not c.execute("SELECT 1 FROM accounts WHERE id=?", (acct,)).fetchone():
            used = {r[0] for r in c.execute("SELECT gw_port FROM accounts")}
            port = next(p for p in range(GW_BASE_PORT, GW_BASE_PORT + 500) if p not in used)
            c.execute("INSERT INTO accounts (id, name, token_hash, gw_port, created) VALUES (?,?,?,?,?)",
                      (acct, body.get("name") or acct, None, port, now()))
        c.execute("INSERT INTO invites VALUES (?,?,?,?,?)", (h(code), acct, now() + int(hours * 3600), None, actor))
        audit(c, acct, actor, "invite", f"{hours:g}h")
    account_dir(acct)
    return web.json_response({"account": acct, "code": code, "expires_in_hours": hours})


async def helper_enroll(request):
    """Trade a one-time invite code for the account's helper token (replaces any earlier token)."""
    body = await request.json()
    code = str(body.get("code") or "")
    token = secrets.token_urlsafe(32)
    with db() as c:
        r = c.execute("SELECT account, expires, used FROM invites WHERE code_hash=?", (h(code),)).fetchone()
        if not r or r["used"] or r["expires"] < now():
            await asyncio.sleep(2)
            raise web.HTTPForbidden(text="invite code unknown, used or expired: ask for a new one")
        c.execute("UPDATE invites SET used=? WHERE code_hash=?", (now(), h(code)))
        c.execute("UPDATE accounts SET token_hash=? WHERE id=?", (h(token), r["account"]))
        audit(c, r["account"], "helper", "enroll", "invite used")
    return web.json_response({"account": r["account"], "token": token})


async def helper_code(request):
    """The current helper script, for new accounts (public: it holds no secrets)."""
    f = Path(__file__).resolve().parent.parent / "helper" / "mana_helper.py"
    return web.Response(body=f.read_bytes(), content_type="text/x-python",
                        headers={"x-sha256": hashlib.sha256(f.read_bytes()).hexdigest()})


async def admin_passes(request):
    """Passes per account (url, key, expiry), for a ManaBot gateway that spends these accounts' credits."""
    actor = admin(request)
    prefix = request.query.get("prefix", "")
    out = {}
    with db() as c:
        names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM accounts")}
        for r in c.execute("SELECT account, name, url, key, expires_at FROM passes WHERE expires_at > ?", (now(),)):
            if r["name"].startswith(prefix):
                out.setdefault(r["account"], {"name": names.get(r["account"]), "passes": {}})["passes"][r["name"]] = {
                    "url": r["url"], "key": r["key"], "expires_at": r["expires_at"]}
    return web.json_response({"accounts": out})


async def admin_remove_account(request):
    actor = admin(request)
    acct = request.match_info["acct"]
    p = GATEWAYS.pop(acct, None)
    if p and p.poll() is None:
        p.terminate()
    with db() as c:
        for t in ("accounts", "passes", "sessions", "work"):
            c.execute(f"DELETE FROM {t} WHERE {'id' if t == 'accounts' else 'account'}=?", (acct,))
        c.execute("UPDATE orders SET status='cancelled' WHERE account=? AND status='queued'", (acct,))
        audit(c, acct, actor, "account-removed")
    return web.json_response({"ok": True})


async def admin_sessions(request):
    admin(request)
    acct = request.match_info.get("acct")
    with db() as c:
        q = "SELECT account, sid, data, updated FROM sessions" + (" WHERE account=?" if acct else "")
        rows = c.execute(q, (acct,) if acct else ()).fetchall()
        work = {r["account"]: {"updated": r["updated"], **json.loads(r["data"])}
                for r in c.execute("SELECT * FROM work" + (" WHERE account=?" if acct else ""), (acct,) if acct else ())}
    return web.json_response({"sessions": [{"account": r["account"], "sid": r["sid"], "updated": r["updated"],
                                            **json.loads(r["data"])} for r in rows], "work": work})


async def admin_order(request):
    actor = admin(request)
    body = await request.json()
    acct, kind = body["account"], body["kind"]
    with db() as c:
        if not c.execute("SELECT 1 FROM accounts WHERE id=?", (acct,)).fetchone():
            raise web.HTTPNotFound(text="unknown account")
        cur = c.execute("INSERT INTO orders (account, kind, args, status, requested_by, created) VALUES (?,?,?,?,?,?)",
                        (acct, kind, json.dumps(body.get("args") or {}, ensure_ascii=False), "queued", actor, now()))
        oid = cur.lastrowid
        audit(c, acct, actor, "order:" + kind, json.dumps(body.get("args") or {}, ensure_ascii=False))
    order_event(acct).set()
    wait = float(body.get("wait") or 0)
    if wait > 0:
        ev = ORDER_EVENTS.setdefault(f"result:{oid}", asyncio.Event())
        try:
            await asyncio.wait_for(ev.wait(), timeout=min(wait, 900))
        except asyncio.TimeoutError:
            pass
        ORDER_EVENTS.pop(f"result:{oid}", None)
    return await order_view(oid)


async def order_view(oid):
    with db() as c:
        r = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not r:
        raise web.HTTPNotFound(text="unknown order")
    return web.json_response({"id": r["id"], "account": r["account"], "kind": r["kind"], "status": r["status"],
                              "args": json.loads(r["args"]), "result": json.loads(r["result"]) if r["result"] else None,
                              "created": r["created"], "done": r["done"]})


async def admin_order_get(request):
    admin(request)
    return await order_view(int(request.match_info["id"]))


async def admin_audit(request):
    admin(request)
    n = min(int(request.query.get("n", "50")), 1000)
    with db() as c:
        rows = c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    return web.json_response({"audit": [dict(r) for r in rows]})


async def health(request):
    return web.json_response({"ok": True, "time": now()})


# ---------------------------------------------------------------- door (reverse tunnel through relay/door.js)

DOOR = os.environ.get("HUB_DOOR_URL", "").rstrip("/")          # e.g. https://manahub-door.<sub>.workers.dev
DOOR_KEY = os.environ.get("HUB_DOOR_KEY") or os.environ.get("HUB_MANA_RELAY_KEY", "")
DOOR_WS = os.environ.get("HUB_DOOR_WS", "1") != "0"      # 0 = old long-poll pull/push only (the switch back)
WS_CHUNK, WS_PING = 256 * 1024, 15


async def door_client(app):
    """Long-polls the door for helper requests, answers them from this hub's own API. Outbound HTTPS only."""
    import base64
    from aiohttp import ClientSession, ClientTimeout, WSMsgType
    if not DOOR:
        yield
        return
    hdr = {"x-relay-key": DOOR_KEY}
    local = f"http://127.0.0.1:{PORT}"
    busy, done = set(), {}            # the door resends items whose answer looked lost: skip running ones,
                                      # re-push finished ones from this small cache

    async def push(s, out):
        for attempt in range(3):
            try:
                async with s.post(DOOR + "/door/push", json=out, headers=hdr, timeout=ClientTimeout(total=20)) as r:
                    await r.read()
                    return
            except Exception:
                await asyncio.sleep(1 + attempt)

    async def answer(s, item, send):
        if item["id"] in busy:
            return
        if item["id"] in done:
            return await send(done[item["id"]])
        busy.add(item["id"])
        try:
            body = base64.b64decode(item.get("body") or "")
            async with s.request(item["method"], local + item["path"], headers=item.get("headers") or {},
                                 data=body or None, timeout=ClientTimeout(total=120)) as r:
                out = {"id": item["id"], "status": r.status, "body": base64.b64encode(await r.read()).decode(),
                       "headers": {"content-type": r.headers.get("content-type", "application/json")}}
        except Exception as exc:
            out = {"id": item["id"], "status": 502, "headers": {"content-type": "text/plain"},
                   "body": base64.b64encode(f"hub error: {exc}".encode()).decode()}
        busy.discard(item["id"])
        done[item["id"]] = out
        while len(done) > 200:
            done.pop(next(iter(done)))
        await send(out)

    async def pull_once(s):
        async with s.post(DOOR + "/door/pull", headers=hdr, timeout=ClientTimeout(total=40)) as r:
            if r.status != 200:
                raise RuntimeError(f"door said {r.status}: {(await r.text())[:200]}")
            items = await r.json()
        for item in items:
            asyncio.create_task(answer(s, item, lambda out: push(s, out)))

    async def ws_session(s):
        """One WebSocket to the door: items come down, answers go up. Cloudflare bills 20 incoming messages as one
        request (and pings not at all), instead of one request per pull and per push."""
        url = DOOR.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/door/ws"
        # aiohttp does not apply HTTPS_PROXY to WebSockets by itself; a direct link stalls on large frames here
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
        async with s.ws_connect(url, headers=hdr, timeout=20, autoping=False, max_msg_size=0, proxy=proxy) as ws:
            print("door: websocket open", file=sys.stderr, flush=True)
            alive, parts = [time.time()], {}

            async def send(out):
                if ws.closed:
                    return                  # the door sends the item again on the next connection; done[] answers it
                text = json.dumps(out)
                if len(text) <= WS_CHUNK:
                    return await ws.send_str(text)
                n = -(-len(text) // WS_CHUNK)
                for i in range(n):
                    await ws.send_str(json.dumps({"chunk": out["id"], "i": i, "n": n,
                                                  "d": text[i * WS_CHUNK:(i + 1) * WS_CHUNK]}))

            async def pinger():
                while not ws.closed:
                    await asyncio.sleep(WS_PING)
                    if time.time() - alive[0] > 3 * WS_PING:      # filtered networks drop idle links silently
                        print("door: websocket silent, reconnecting", file=sys.stderr, flush=True)
                        await ws.close()
                        return
                    await ws.send_str("ping")                     # the door auto-answers "pong" (not billed)

            pt = asyncio.create_task(pinger())
            try:
                async for msg in ws:
                    if msg.type != WSMsgType.TEXT:
                        if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                            break
                        continue
                    alive[0] = time.time()
                    if msg.data == "pong":
                        continue
                    item = json.loads(msg.data)
                    if "chunk" in item:
                        cid = item["chunk"]
                        p = parts.setdefault(cid, {})
                        p[item["i"]] = item["d"]
                        if len(p) < item["n"]:
                            continue
                        item = json.loads("".join(p[i] for i in range(item["n"])))
                        parts.pop(cid, None)
                    asyncio.create_task(answer(s, item, send))
            finally:
                pt.cancel()

    async def loop():
        # A fresh connection per call: on filtered networks idle keep-alive connections die silently and a request
        # sent on one hangs until its timeout. The WebSocket is kept alive by pings and replaced when it goes quiet.
        from aiohttp import TCPConnector
        async with ClientSession(trust_env=True, connector=TCPConnector(force_close=True)) as s:
            while True:
                t0 = time.time()
                if DOOR_WS:
                    try:
                        await ws_session(s)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print("door websocket:", str(exc)[:200], file=sys.stderr, flush=True)
                    if time.time() - t0 > 60:
                        continue                                  # it worked for a while: reconnect at once
                # no WebSocket (or it keeps failing): long-poll for two minutes, then try it again
                until = time.time() + (120 if DOOR_WS else 10 ** 9)
                while time.time() < until:
                    try:
                        await pull_once(s)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print("door:", exc, file=sys.stderr, flush=True)
                        await asyncio.sleep(3)

    task = asyncio.create_task(loop())
    yield
    task.cancel()


def main():
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app.cleanup_ctx.append(gateway_watch)
    app.cleanup_ctx.append(door_client)
    r = app.router
    r.add_get("/healthz", health)
    r.add_post("/api/helper/hello", helper_hello)
    r.add_post("/api/helper/enroll", helper_enroll)
    r.add_get("/api/helper/mana_helper.py", helper_code)
    r.add_post("/api/helper/passes", helper_passes)
    r.add_post("/api/helper/sync", helper_sync)
    r.add_get("/api/helper/orders", helper_orders)
    r.add_post("/api/helper/orders/{id}/started", helper_started)
    r.add_post("/api/helper/orders/{id}/result", helper_result)
    r.add_get("/api/admin/accounts", admin_accounts)
    r.add_post("/api/admin/accounts", admin_add_account)
    r.add_delete("/api/admin/accounts/{acct}", admin_remove_account)
    r.add_post("/api/admin/invites", admin_invite)
    r.add_get("/api/admin/passes", admin_passes)
    r.add_get("/api/admin/sessions", admin_sessions)
    r.add_get("/api/admin/sessions/{acct}", admin_sessions)
    r.add_post("/api/admin/orders", admin_order)
    r.add_get("/api/admin/orders/{id}", admin_order_get)
    r.add_get("/api/admin/audit", admin_audit)
    web.run_app(app, host=HOST, port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
