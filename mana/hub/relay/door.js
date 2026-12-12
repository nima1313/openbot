// ManaBot hub door (Cloudflare Worker + Durable Object): a reverse HTTP tunnel over plain HTTPS.
// For a hub whose host cannot accept inbound connections or keep a Cloudflare Tunnel up (e.g. filtered networks).
//   Helpers (Mana sandboxes) call  https://<door>/hub/api/helper/...   exactly as they would call the hub.
//   The hub keeps one WebSocket   GET  /door/ws    (x-relay-key): items {id, method, path, headers, body(b64)} come
//                                 down, answers {id, status, headers, body(b64)} go up (chunked above 256 KB).
//   Fallback (no WebSocket):      POST /door/pull  (x-relay-key)  -> [items]   and   POST /door/push  {answer}
// Helpers (v3) may keep a WebSocket too: GET /hub/api/helper/ws (their usual Authorization header). They send
//   {rid, method, path, body(b64)} and get {rid, status, headers, body(b64)} back; the hub sees an ordinary request.
// Billing (v2, 12 Dec 2026): over the WebSocket, 20 incoming messages count as one request and "ping" is answered by
// Cloudflare without waking the object, so the hub side costs almost nothing; each helper call is one request.
// Requests wait in the Durable Object's memory until the hub answers (90 s at most). Nothing is stored on disk.
// Only /hub/api/helper/*, /hub/api/admin/* and /hub/healthz are forwarded; the hub checks every caller's key.
const HOLD_MS = 90000, PULL_MS = 25000, BATCH = 20, RESEND_MS = 10000, CHUNK = 256 * 1024;
const DOOR_NAME = "hub";             // change it (e.g. "hub-v4") when a deploy must take over at once
const FWD = ["authorization", "content-type", "accept", "x-helper-version", "x-actor"];

function b64(buf) {
  let s = ""; const a = new Uint8Array(buf);
  for (let i = 0; i < a.length; i += 0x8000) s += String.fromCharCode.apply(null, a.subarray(i, i + 0x8000));
  return btoa(s);
}
function unb64(s) { const b = atob(s || ""); const a = new Uint8Array(b.length); for (let i = 0; i < b.length; i++) a[i] = b.charCodeAt(i); return a; }
const json = (x, status = 200) => new Response(JSON.stringify(x), { status, headers: { "content-type": "application/json" } });

export class Door {
  constructor(state, env) {
    this.state = state; this.pending = []; this.waiters = new Map(); this.pullers = []; this.inflight = new Map();
    this.lastPull = 0; this.parts = new Map();
    state.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  hub() {                                           // the newest open hub WebSocket, if any
    let best = null, at = -1;
    for (const ws of this.state.getWebSockets("hub")) {
      if (ws.readyState !== 1) continue;
      const a = (ws.deserializeAttachment() || {}).at || 0;
      if (a > at) { at = a; best = ws; }
    }
    return best;
  }
  send(ws, item, key = "id") {
    const t = JSON.stringify(item);
    if (t.length <= CHUNK) return ws.send(t);
    const n = Math.ceil(t.length / CHUNK);
    for (let i = 0; i < n; i++) ws.send(JSON.stringify({ chunk: item[key], i, n, d: t.slice(i * CHUNK, (i + 1) * CHUNK) }));
  }
  answer(r) {
    const w = this.waiters.get(r.id);
    this.inflight.delete(r.id);
    if (!w) return false;
    this.waiters.delete(r.id); clearTimeout(w.t);
    if (w.ws) { try { this.send(w.ws, { rid: w.rid, status: r.status, headers: r.headers || {}, body: r.body || "" }, "rid"); } catch (e) { } }
    else w.res(new Response(unb64(r.body), { status: r.status, headers: r.headers || {} }));
    return true;
  }
  hubOnline() { return !!this.hub() || Date.now() - this.lastPull <= 60000 || this.pullers.length > 0; }
  // one request (HTTP from a helper, or a message on a helper's WebSocket) for the hub
  enqueue(method, path, headers, body, target) {
    const id = crypto.randomUUID();
    const p = target ? null : new Promise((res) => { target = { res }; });
    target.t = setTimeout(() => {
      this.inflight.delete(id);
      if (!this.waiters.delete(id)) return;
      const err = { error: "hub did not answer" };
      if (target.ws) { try { this.send(target.ws, { rid: target.rid, status: 504, headers: { "content-type": "application/json" }, body: btoa(JSON.stringify(err)) }, "rid"); } catch (e) { } }
      else target.res(json(err, 504));
    }, HOLD_MS);
    this.waiters.set(id, target);
    this.pending.push({ id, method, path, headers, body });
    this.wake();
    return p;
  }

  // Items handed to the hub stay in flight until it answers; over pull, unanswered ones go out again after RESEND_MS
  // (a pull response can be lost on a bad network); over the WebSocket, they go out again on the next connection.
  // The hub skips ids it is already handling and re-sends answers it already has.
  take() {
    const now = Date.now(), out = this.pending.splice(0, BATCH);
    for (const [id, f] of this.inflight) {
      if (out.length >= BATCH) break;
      if (!this.waiters.has(id)) { this.inflight.delete(id); continue; }
      if (now - f.at > RESEND_MS) { f.at = now; out.push(f.item); }
    }
    for (const it of out) if (!this.inflight.has(it.id)) this.inflight.set(it.id, { item: it, at: now });
    return out;
  }
  wake() {
    const ws = this.hub();
    if (ws) {
      const now = Date.now();
      for (const it of this.pending.splice(0)) {
        this.inflight.set(it.id, { item: it, at: now });
        try { this.send(ws, it); } catch (e) { /* the next connection gets it again */ }
      }
      return;
    }
    while (this.pullers.length && this.pending.length) { const p = this.pullers.shift(); clearTimeout(p.t); p.res(json(this.take())); }
  }

  async webSocketMessage(ws, msg) {
    if (typeof msg !== "string") return;
    let m;
    try { m = JSON.parse(msg); } catch (e) { return; }
    const helper = this.state.getTags(ws).includes("helper");
    if (m.chunk) {
      const key = (helper ? "h:" : "u:") + m.chunk;
      const p = this.parts.get(key) || { got: 0, d: [] };
      if (p.d[m.i] === undefined) p.got++;
      p.d[m.i] = m.d; this.parts.set(key, p);
      if (p.got < m.n) return;
      this.parts.delete(key);
      try { m = JSON.parse(p.d.join("")); } catch (e) { return; }
    }
    if (!helper) { if (m.id) this.answer(m); return; }
    // a helper's request
    if (!m.rid || typeof m.path !== "string" || !m.path.startsWith("/api/helper/")) return;
    if (!this.hubOnline()) {
      try { this.send(ws, { rid: m.rid, status: 503, headers: { "content-type": "application/json" }, body: btoa('{"error": "hub offline"}') }, "rid"); } catch (e) { }
      return;
    }
    const a = ws.deserializeAttachment() || {};
    const headers = { "content-type": "application/json" };
    if (a.auth) headers["authorization"] = a.auth;
    if (a.ver) headers["x-helper-version"] = a.ver;
    this.enqueue(m.method || "GET", m.path, headers, m.body || "", { ws, rid: m.rid });
  }
  async webSocketClose(ws, code) { try { ws.close(code === 1005 ? 1000 : code, "bye"); } catch (e) { } }
  async webSocketError(ws) { try { ws.close(1011, "error"); } catch (e) { } }

  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/door/ws") {
      if (request.headers.get("Upgrade") !== "websocket") return new Response("expected a websocket", { status: 426 });
      const [client, server] = Object.values(new WebSocketPair());
      for (const old of this.state.getWebSockets("hub")) { try { old.close(1012, "replaced"); } catch (e) { } }
      this.state.acceptWebSocket(server, ["hub"]);
      server.serializeAttachment({ at: Date.now() });
      for (const p of this.pullers.splice(0)) { clearTimeout(p.t); p.res(json([])); }
      const now = Date.now();                       // everything still waiting goes down this new connection
      for (const [id, f] of this.inflight) {
        if (!this.waiters.has(id)) { this.inflight.delete(id); continue; }
        f.at = now; try { this.send(server, f.item); } catch (e) { }
      }
      for (const it of this.pending.splice(0)) { this.inflight.set(it.id, { item: it, at: now }); try { this.send(server, it); } catch (e) { } }
      return new Response(null, { status: 101, webSocket: client });
    }
    if (url.pathname === "/hub/api/helper/ws") {
      if (request.headers.get("Upgrade") !== "websocket") return new Response("expected a websocket", { status: 426 });
      const [client, server] = Object.values(new WebSocketPair());
      this.state.acceptWebSocket(server, ["helper"]);
      server.serializeAttachment({ auth: request.headers.get("authorization") || "", ver: request.headers.get("x-helper-version") || "", at: Date.now() });
      return new Response(null, { status: 101, webSocket: client });
    }
    if (url.pathname === "/door/pull") {
      this.lastPull = Date.now();
      // one hub: an older pull still waiting here belongs to a connection that is gone or being replaced
      for (const p of this.pullers.splice(0)) { clearTimeout(p.t); p.res(json([])); }
      const ready = this.take();
      if (ready.length) return json(ready);
      let wait = PULL_MS;                       // wake early when an in-flight item is due to go out again
      for (const f of this.inflight.values()) wait = Math.min(wait, Math.max(500, RESEND_MS - (Date.now() - f.at) + 50));
      return new Promise((res) => {
        const entry = { res, t: setTimeout(() => { this.pullers = this.pullers.filter((p) => p !== entry); res(json(this.take())); }, wait) };
        this.pullers.push(entry);
      });
    }
    if (url.pathname === "/door/push") return json({ ok: this.answer(await request.json()) });
    if (url.pathname === "/door/status") return json({ pending: this.pending.length, waiting: this.waiters.size, pullers: this.pullers.length, inflight: this.inflight.size, lastPull: this.lastPull, websocket: !!this.hub(), helpers: this.state.getWebSockets("helper").length });
    // a helper request over HTTP
    if (!this.hubOnline()) return json({ error: "hub offline" }, 503);
    const headers = {}; for (const h of FWD) { const v = request.headers.get(h); if (v) headers[h] = v; }
    const body = ["GET", "HEAD"].includes(request.method) ? "" : b64(await request.arrayBuffer());
    return this.enqueue(request.method, url.pathname.replace(/^\/hub/, "") + url.search, headers, body, null);
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    // A fresh instance name per protocol change: a busy Durable Object keeps running its old code after a deploy
    // (it never goes idle), so a new name is how new code takes over. v3 = helper WebSockets (12 Dec 2026).
    const stub = env.DOOR.get(env.DOOR.idFromName(DOOR_NAME));
    if (url.pathname.startsWith("/door/")) {
      if (!env.RELAY_KEY || request.headers.get("x-relay-key") !== env.RELAY_KEY) return new Response("forbidden", { status: 403 });
      return stub.fetch(request);
    }
    // helpers, and the admin API for agents elsewhere (the hub itself checks the helper token / admin key)
    if (url.pathname.startsWith("/hub/api/helper/") || url.pathname.startsWith("/hub/api/admin/") || url.pathname === "/hub/healthz")
      return stub.fetch(request);
    return new Response("not found", { status: 404 });
  },
};
