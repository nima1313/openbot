// ManaBot hub door (Cloudflare Worker + Durable Object): a reverse HTTP tunnel over plain HTTPS.
// For a hub whose host cannot accept inbound connections or keep a Cloudflare Tunnel up (e.g. filtered networks).
//   Helpers (Mana sandboxes) call  https://<door>/hub/api/helper/...   exactly as they would call the hub.
//   The hub long-polls            POST /door/pull  (x-relay-key)  -> [{id, method, path, headers, body(b64)}]
//   and answers each with         POST /door/push  (x-relay-key)  {id, status, headers, body(b64)}
// Requests wait in the Durable Object's memory until the hub answers (90 s at most). Nothing is stored on disk.
// Only /hub/api/helper/*, /hub/api/admin/* and /hub/healthz are forwarded; the hub checks every caller's key.
const HOLD_MS = 90000, PULL_MS = 15000, BATCH = 20, RESEND_MS = 10000;
const FWD = ["authorization", "content-type", "accept", "x-helper-version", "x-actor"];

function b64(buf) {
  let s = ""; const a = new Uint8Array(buf);
  for (let i = 0; i < a.length; i += 0x8000) s += String.fromCharCode.apply(null, a.subarray(i, i + 0x8000));
  return btoa(s);
}
function unb64(s) { const b = atob(s || ""); const a = new Uint8Array(b.length); for (let i = 0; i < b.length; i++) a[i] = b.charCodeAt(i); return a; }
const json = (x, status = 200) => new Response(JSON.stringify(x), { status, headers: { "content-type": "application/json" } });

export class Door {
  constructor(state, env) { this.pending = []; this.waiters = new Map(); this.pullers = []; this.inflight = new Map(); this.lastPull = 0; }

  // Items handed to the hub stay in flight until it pushes the answer; unanswered ones go out again after RESEND_MS
  // (a pull response can be lost on a bad network; the hub skips ids it is already handling).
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
    while (this.pullers.length && this.pending.length) { const p = this.pullers.shift(); clearTimeout(p.t); p.res(json(this.take())); }
  }

  async fetch(request) {
    const url = new URL(request.url);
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
    if (url.pathname === "/door/push") {
      const r = await request.json();
      const w = this.waiters.get(r.id);
      this.inflight.delete(r.id);
      if (w) { this.waiters.delete(r.id); clearTimeout(w.t); w.res(new Response(unb64(r.body), { status: r.status, headers: r.headers || {} })); }
      return json({ ok: !!w });
    }
    if (url.pathname === "/door/status") return json({ pending: this.pending.length, waiting: this.waiters.size, pullers: this.pullers.length, inflight: this.inflight.size, lastPull: this.lastPull });
    // a helper request
    if (Date.now() - this.lastPull > 60000 && !this.pullers.length) return json({ error: "hub offline" }, 503);
    const id = crypto.randomUUID();
    const headers = {}; for (const h of FWD) { const v = request.headers.get(h); if (v) headers[h] = v; }
    const body = ["GET", "HEAD"].includes(request.method) ? "" : b64(await request.arrayBuffer());
    const p = new Promise((res) => {
      const t = setTimeout(() => { this.inflight.delete(id); if (this.waiters.delete(id)) res(json({ error: "hub did not answer" }, 504)); }, HOLD_MS);
      this.waiters.set(id, { res, t });
    });
    this.pending.push({ id, method: request.method, path: url.pathname.replace(/^\/hub/, "") + url.search, headers, body });
    this.wake();
    return p;
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const stub = env.DOOR.get(env.DOOR.idFromName("hub"));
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
