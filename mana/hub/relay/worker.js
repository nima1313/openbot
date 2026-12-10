// ManaBot hub relay (Cloudflare Worker). A hub on a host that Mana's server refuses (e.g. an Iranian IP) sends its
// Mana pass calls here; they are forwarded unchanged to Mana. Only pass paths are forwarded, and only with the
// relay key (secret RELAY_KEY), so this is not an open proxy. The pass itself (X-Mana-Authorization) is checked by Mana.
const MANA = "https://server-prod.mana.space";
const PATHS = ["/api/symbolic-proxy-for/", "/api/symbolic-proxy-ws-for/"];
export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/health") return new Response("ok");
    if (!env.RELAY_KEY || request.headers.get("x-relay-key") !== env.RELAY_KEY) return new Response("forbidden", { status: 403 });
    if (!PATHS.some((p) => url.pathname.startsWith(p))) return new Response("not found", { status: 404 });
    const headers = new Headers(request.headers);
    for (const h of ["x-relay-key", "host", "cf-connecting-ip", "x-forwarded-for", "x-real-ip"]) headers.delete(h);
    return fetch(MANA + url.pathname + url.search, {
      method: request.method, headers, redirect: "manual",
      body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
    });
  },
};
