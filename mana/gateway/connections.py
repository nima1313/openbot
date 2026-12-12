import asyncio, json, os, posixpath, re, sys, time

from aiohttp import web, ClientSession, ClientTimeout

sys.path[:0] = ["/workspace"]
import symbolic_proxy

PASS = {"content-type": "${override}", "accept": "${override}"}

SERVICES = {
    "github": {
        "url": "https://api.github.com",
        "headers": {"authorization": "Bearer ${secrets.GITHUB_OAUTH_TOKEN}", "x-github-api-version": "${override}"},
        "about": "GitHub REST API as nima1313 (Mana GitHub connection). Writes act as Nima.",
    },
    "cloudflare": {
        "url": "https://api.cloudflare.com/client/v4",
        "headers": {"authorization": "Bearer ${secrets.CLOUDFLARE_API_TOKEN}"},
        "about": "Cloudflare API v4 with Nima's saved token.",
    },
    "soniox": {
        "url": "https://api.soniox.com/v1",
        "headers": {"authorization": "Bearer ${secrets.SONIOX_API_KEY}"},
        "about": "Soniox REST API (speech to text, TTS, files) with Nima's saved key.",
    },
    "soniox-tts": {
        "url": "https://tts-rt.soniox.com",
        "headers": {"authorization": "Bearer ${secrets.SONIOX_API_KEY}"},
        "about": "Soniox text to speech (REST POST /tts) with Nima's saved Soniox key. The realtime WebSocket is not proxied.",
    },
    "typesafe": {
        "url": "https://api.typesafe.ai",
        "headers": {"authorization": "Bearer ${secrets.TYPESAFE_API_KEY}"},
        "about": "TypeSafe API with Nima's saved key.",
    },
    "instagram": {
        "url": "https://www.instagram.com",
        "headers": {"cookie": "sessionid=${secrets.INSTAGRAM_SESSIONID}", "x-ig-app-id": "${override}",
                    "x-csrftoken": "${override}", "user-agent": "${override}", "x-requested-with": "${override}"},
        "about": "instagram.com logged in with Nima's saved session cookie. Acts as his Instagram account.",
    },
}
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
HOP = {"content-length", "transfer-encoding", "connection", "content-encoding", "keep-alive"}

_proxies = {}
_locks = {}
_log = []


def _proxy(service, method):
    key = (service, method)
    if key not in _proxies:
        spec = SERVICES[service]
        _proxies[key] = symbolic_proxy.private({
            "name": f"manabot-{service}-{method.lower()}",
            "url": spec["url"], "method": method, "allow_subpaths": True,
            "headers": {**PASS, **spec["headers"]},
        })
    p = _proxies[key]
    return p.url, dict(p.headers)


async def index(request):
    return web.json_response({
        "usage": "METHOD http://127.0.0.1:<gateway port>/connect/<service>/<path>?<query> ; the key is added by Mana, never visible here.",
        "services": {k: {"base": v["url"], "about": v["about"]} for k, v in SERVICES.items()},
        "recent": _log[-20:],
    })


def github_refused(method, tail, body):
    """Nima's rule: agents may do anything on GitHub except delete a repository or delete commits (deleting a branch or
    tag, or force-moving one, which drops commits). Returns the reason, or None when the call may pass."""
    t = posixpath.normpath("/" + re.sub(r"/+", "/", tail)).strip("/").lower()  # "a/b/.." is sent as "a" too
    if method == "DELETE" and re.fullmatch(r"repos/[^/]+/[^/]+", t):
        return "deleting a repository"
    if method == "DELETE" and re.match(r"repos/[^/]+/[^/]+/git/refs(/|$)", t):
        return "deleting a branch or tag (its commits would be lost)"
    if method in ("PATCH", "POST", "PUT") and re.match(r"repos/[^/]+/[^/]+/git/refs/", t):
        try:
            force = json.loads(body or b"{}").get("force")
        except Exception:
            return "an unreadable branch update (force-updates are not allowed)"
        if force not in (None, False):
            return "force-updating a branch or tag (it rewrites history and drops commits)"
    if t == "graphql":
        if re.search(rb"\b(deleteRef|deleteRepository|deleteBranch)\b", body or b""):
            return "deleting a branch, tag or repository through GraphQL"
        if re.search(rb"\bupdateRefs?\b", body or b"") and re.search(rb"\bforce\b", body or b""):
            return "force-updating a branch through GraphQL"
    return None


async def forward(request, authorized):
    if not authorized(request):
        return web.json_response({"error": "not authorized"}, status=401)
    service = request.match_info["service"]
    if service not in SERVICES:
        return web.json_response({"error": f"unknown service {service}", "services": sorted(SERVICES)}, status=404)
    method = request.method.upper()
    if method not in METHODS:
        return web.json_response({"error": f"method {method} not supported"}, status=405)
    lock = _locks.setdefault((service, method), asyncio.Lock())
    async with lock:
        url, headers = await asyncio.to_thread(_proxy, service, method)
    tail = request.match_info.get("tail", "")
    target = url + ("/" + tail if tail else "")
    if request.query_string:
        target += "?" + request.query_string
    for h in ("content-type", "accept", "x-github-api-version", "x-ig-app-id", "x-csrftoken", "user-agent", "x-requested-with"):
        if h in request.headers:
            headers[h] = request.headers[h]
    body = await request.read()
    if service == "github":
        reason = github_refused(method, tail, body)
        if reason:
            _log.append({"at": int(time.time() * 1000), "service": service, "method": method, "path": "/" + tail,
                         "status": 403, "refused": reason})
            return web.json_response({"error": f"Not allowed through ManaBot: {reason}. Nima does not allow agents to "
                                               "delete repositories or commits."}, status=403)
    started = time.time()
    async with ClientSession(timeout=ClientTimeout(total=600), trust_env=True) as s:
        async with s.request(method, target, headers=headers, data=body or None, allow_redirects=False) as r:
            out = web.StreamResponse(status=r.status)
            for k, v in r.headers.items():
                if k.lower() not in HOP and not k.lower().startswith("access-control"):
                    out.headers[k] = v
            await out.prepare(request)
            async for chunk in r.content.iter_chunked(65536):
                await out.write(chunk)
            await out.write_eof()
    _log.append({"at": int(started * 1000), "service": service, "method": method, "path": "/" + tail, "status": r.status})
    del _log[:-200]
    return out


def install(app, authorized):
    app.router.add_get("/connect", index)
    app.router.add_route("*", "/connect/{service}", lambda r: forward(r, authorized))
    app.router.add_route("*", "/connect/{service}/{tail:.*}", lambda r: forward(r, authorized))
