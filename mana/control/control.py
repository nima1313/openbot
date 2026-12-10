#!/usr/bin/env python3
"""ManaBot control API, reached by the Mana app through Mana ingress.

Only the workspace owner (X-Sender-Uid set by Mana's forward-auth) may call it.
It speaks to OpenBot's local control socket for status and sign-in, and to supervisord.
"""
import asyncio, json, os, re, shutil, subprocess, time
from pathlib import Path
from urllib.parse import urlencode, parse_qsl

from aiohttp import web, ClientSession, UnixConnector, ClientTimeout

MANABOT = Path(os.environ.get("MANABOT_HOME", "/workspace/manabot"))
OWNER = os.environ["MANABOT_OWNER_UID"]
SOCKET = MANABOT / "home" / ".run" / "control.sock"
LOGS = Path("/workspace/.mana/supervisord/logs")
SYNC_STATE = MANABOT / "sync-state.json"
ALLOWED_CONTROL = {("GET", "/v1/status"), ("POST", "/v1/login/start"), ("POST", "/v1/login/verify"),
                   ("POST", "/v1/logout"), ("POST", "/v1/name"), ("GET", "/v1/mobile-connect")}
SECRET_PATTERN = re.compile(r"(?i)(bearer\s+[a-z0-9._-]{12,}|sk-[a-z0-9_-]{12,}|ghp_[a-z0-9]{20,}|gho_[a-z0-9]{20,})")


@web.middleware
async def owner_only(request, handler):
    if request.path == "/healthz":
        return await handler(request)
    if request.headers.get("X-Sender-Uid") != OWNER or request.headers.get("X-Sender-Anonymous") != "false":
        return web.json_response({"error": "Only the owner of this Mana workspace can use ManaBot's controls."}, status=403)
    return await handler(request)


async def control(method, path, fields=None):
    if (method, path) not in ALLOWED_CONTROL:
        raise web.HTTPForbidden()
    if not SOCKET.exists():
        return {"status": "0", "error": "not_running"}
    connector = UnixConnector(path=str(SOCKET))
    async with ClientSession(connector=connector, timeout=ClientTimeout(total=120)) as session:
        data = urlencode(fields or {}) if fields else None
        headers = {"content-type": "application/x-www-form-urlencoded"} if data else {}
        async with session.request(method, "http://openbot" + path, data=data, headers=headers) as response:
            text = await response.text()
            values = {}
            for line in text.splitlines():
                key, sep, value = line.partition("=")
                if sep and key not in values:
                    values[key] = value
            values["status"] = str(response.status)
            return values


def supervisor_state():
    out = subprocess.run(["supervisorctl", "status", "manabot-server", "manabot-gateway", "manabot-control"],
                         capture_output=True, text=True).stdout
    states = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            states[parts[0]] = {"state": parts[1], "detail": " ".join(parts[2:])}
    return states


def gateway_stats():
    try:
        return json.loads((MANABOT / "gateway-state" / "stats.json").read_text())
    except Exception:
        return {}


def disk():
    usage = shutil.disk_usage("/workspace")
    used = subprocess.run(["du", "-sb", str(MANABOT)], capture_output=True, text=True).stdout.split()
    return {"free": usage.free, "total": usage.total, "manabot": int(used[0]) if used else None}


async def status(request):
    try:
        openbot = await control("GET", "/v1/status")
    except Exception as exc:
        openbot = {"error": "not_answering", "message": str(exc)[:200]}
    openbot.pop("challenge", None)
    app_config = json.loads((MANABOT / "config" / "app.json").read_text())
    try:
        sync = json.loads(SYNC_STATE.read_text())
    except Exception:
        sync = None
    return web.json_response({"openbot": openbot, "daemons": supervisor_state(), "gateway": gateway_stats(),
                              "app": app_config, "sync": sync, "disk": disk(), "at": int(time.time() * 1000),
                              "moved": (MANABOT / "MOVED").exists()})


async def login_start(request):
    body = await request.json()
    fields = {"email": str(body.get("email", "")).strip()}
    if body.get("name"):
        fields["name"] = str(body["name"]).strip()
    return web.json_response(await control("POST", "/v1/login/start", fields))


async def login_verify(request):
    body = await request.json()
    fields = {"challenge": str(body.get("challenge", "")), "code": str(body.get("code", "")).strip()}
    if body.get("name"):
        fields["name"] = str(body["name"]).strip()
    return web.json_response(await control("POST", "/v1/login/verify", fields))


async def logout(request):
    return web.json_response(await control("POST", "/v1/logout"))


async def rename(request):
    body = await request.json()
    return web.json_response(await control("POST", "/v1/name", {"name": str(body.get("name", "")).strip()}))


async def restart(request):
    body = await request.json() if request.can_read_body else {}
    target = body.get("service", "manabot-server")
    if target not in ("manabot-server", "manabot-gateway"):
        raise web.HTTPBadRequest()
    if (MANABOT / "MOVED").exists():
        return web.json_response({"error": "ManaBot runs on the trace server now; restarting the sandbox copy would run it twice."}, status=409)
    proc = await asyncio.create_subprocess_exec("supervisorctl", "restart", target,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return web.json_response({"ok": proc.returncode == 0, "output": out.decode()[-500:]})


async def logs(request):
    name = request.query.get("service", "manabot-server")
    if name not in ("manabot-server", "manabot-gateway", "manabot-control", "manabot-sync"):
        raise web.HTTPBadRequest()
    lines = min(int(request.query.get("lines", "200")), 1000)
    collected = []
    for suffix in ("out", "err"):
        path = LOGS / f"{name}.{suffix}.log"
        if name == "manabot-sync":
            path = MANABOT / "logs" / f"sync.{suffix}.log"
        if path.exists():
            with open(path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 200_000))
                chunk = f.read().decode("utf-8", "replace").splitlines()[-lines:]
            collected += [l for l in chunk if "dbus/bus.cc" not in l and "zygote_host" not in l]
    collected = [SECRET_PATTERN.sub("[redacted]", l) for l in collected][-lines:]
    return web.json_response({"service": name, "lines": collected})


async def update(request):
    script = MANABOT / "bin" / "sync.sh"
    if not script.exists():
        return web.json_response({"error": "The sync job is not set up yet."}, status=409)
    lock = MANABOT / "sync.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime < 3 * 3600:
        return web.json_response({"ok": True, "running": True})
    subprocess.Popen(["bash", "-c", f"nohup bash {script} --now >> {MANABOT}/logs/sync.out.log 2>> {MANABOT}/logs/sync.err.log &"],
                     start_new_session=True)
    return web.json_response({"ok": True, "started": True})


async def health(request):
    return web.json_response({"ok": True})


def main():
    (MANABOT / "logs").mkdir(exist_ok=True)
    port = int((MANABOT / "control-port").read_text().strip())
    app = web.Application(middlewares=[owner_only])
    app.router.add_get("/healthz", health)
    app.router.add_get("/status", status)
    app.router.add_post("/login/start", login_start)
    app.router.add_post("/login/verify", login_verify)
    app.router.add_post("/logout", logout)
    app.router.add_post("/name", rename)
    app.router.add_post("/restart", restart)
    app.router.add_get("/logs", logs)
    app.router.add_post("/update", update)
    web.run_app(app, host="127.0.0.1", port=port, access_log=None, print=None)


if __name__ == "__main__":
    main()
