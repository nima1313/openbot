"""Hub shim: Mana passes pushed by an account's helper, read from $HUB_PASSES (JSON, re-read on change)."""
import json, os, time

MANA = "https://server-prod.mana.space"
RELAY = os.environ.get("HUB_MANA_RELAY", "").rstrip("/")        # e.g. https://manahub-relay.<sub>.workers.dev
RELAY_KEY = os.environ.get("HUB_MANA_RELAY_KEY", "")

_cache = {"mtime": None, "data": {}}


def passes():
    path = os.environ.get("HUB_PASSES", "")
    try:
        m = os.stat(path).st_mtime
    except OSError:
        return {}
    if m != _cache["mtime"]:
        with open(path) as f:
            _cache["data"] = json.load(f)
        _cache["mtime"] = m
    return _cache["data"]


class PassUrl:
    """Same surface as sandbox_libs.symbolic_proxy.ProxyUrl (url, ws_url, headers, expires_at)."""

    def __init__(self, name):
        self.name = name

    def _get(self):
        p = passes().get(self.name)
        if not p:
            raise RuntimeError(f"no Mana pass '{self.name}' yet: the account's helper has not pushed it")
        if p["expires_at"] < time.time():
            raise RuntimeError(f"the Mana pass '{self.name}' expired: the account's helper must renew it")
        return p

    @property
    def url(self):
        u = self._get()["url"]
        return RELAY + u[len(MANA):] if RELAY and u.startswith(MANA) else u

    @property
    def ws_url(self):
        u = self.url.replace("/api/symbolic-proxy-for/", "/api/symbolic-proxy-ws-for/", 1)
        return "ws" + u[len("http"):] if u.startswith("http") else u

    @property
    def headers(self):
        h = {"X-Mana-Authorization": f"Bearer {self._get()['key']}"}
        if RELAY and RELAY_KEY:
            h["x-relay-key"] = RELAY_KEY
        return h

    @property
    def expires_at(self):
        return self._get()["expires_at"]

    def __str__(self):
        return self.url
