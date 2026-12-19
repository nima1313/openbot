"""Several Mana accounts behind one ManaBot gateway.

The account this sandbox belongs to (MANABOT_LOCAL_ACCOUNT, default "nima") uses the sandbox's own Mana router.
Other accounts connected to the ManaBot hub use the 30-day router passes their helpers push; this gateway fetches
them from the hub's admin API every few minutes (MANABOT_HUB_URL + MANABOT_HUB_ADMIN_KEY_FILE, or the files
gateway-state/hub-url and gateway-state/hub-admin-key). Without a hub it serves only the local account. Calls go from
this sandbox straight to Mana, so streaming works as usual.

Routes: /v1/...           spread: accounts in order; on an out-of-credits (or missing/expired pass) answer the
                          call is retried on the next account before anything reaches the client, and that
                          account rests for a while.
        /a/<account>/v1/  pinned to one account, no retry.
Order and rest times: gateway-state/accounts.json {"order": [...], "rest_minutes": {"credits": 60, "other": 5}}.
"""
import asyncio, contextvars, json, os, sys, time
from pathlib import Path

import mana_router

STATE = Path(os.environ.get("MANABOT_HOME", "/workspace/manabot")) / "gateway-state"
SETTINGS = STATE / "accounts.json"
PASSES_FILE = STATE / "account-passes.json"
LOCAL = os.environ.get("MANABOT_LOCAL_ACCOUNT", "nima")
def _file(name):
    try:
        return (STATE / name).read_text().strip()
    except OSError:
        return ""


# The hub: env, else gateway-state/hub-url and gateway-state/hub-admin-key (0600, never in the repo).
HUB_URL = (os.environ.get("MANABOT_HUB_URL") or _file("hub-url")).rstrip("/")
HUB_KEY_FILE = os.environ.get("MANABOT_HUB_ADMIN_KEY_FILE") or (str(STATE / "hub-admin-key") if _file("hub-admin-key") else "")
SYNC_EVERY = 300
ACCOUNT = contextvars.ContextVar("mana_account", default=None)

_rest = {}            # account -> (until, reason)
_accounts = {}        # account -> {"name": .., "passes": {name: {url, key, expires_at}}}


_mtime = [None]


def _load():
    """(Re)read the passes file when it changed."""
    global _accounts
    try:
        m = PASSES_FILE.stat().st_mtime
        if m != _mtime[0]:
            _accounts, _mtime[0] = json.loads(PASSES_FILE.read_text()), m
    except Exception:
        pass


_load()


def settings():
    try:
        return json.loads(SETTINGS.read_text())
    except Exception:
        return {}


class Pass:
    """Same surface as symbolic_proxy.ProxyUrl (url, headers, expires_at) for a pass from another account."""

    def __init__(self, acct, name):
        p = (_accounts.get(acct) or {}).get("passes", {}).get(name)
        if not p:
            raise LookupError(f"account '{acct}' has no Mana pass '{name}' yet (is its helper running?)")
        if p["expires_at"] < time.time():
            raise LookupError(f"account '{acct}': the Mana pass '{name}' expired")
        self.url, self.expires_at = p["url"], p["expires_at"]
        self.headers = {"X-Mana-Authorization": "Bearer " + p["key"]}


def provider(name):
    _load()
    acct = ACCOUNT.get() or LOCAL
    return mana_router.provider(name) if acct == LOCAL else Pass(acct, "router:" + name)


def disabled():
    """Accounts switched off in accounts.json {"disabled": [...]} (Nima, 14 Dec 2026): no model calls at all, also not
    as failover; a call pinned to one goes through the spread instead."""
    return set(settings().get("disabled") or [])


def known():
    """Accounts that can take model calls, in spread order."""
    _load()
    have = [LOCAL] + [a for a, d in _accounts.items() if a != LOCAL and any(k.startswith("router:") for k in d.get("passes", {}))]
    have = [a for a in have if a not in disabled()]
    order = [a for a in settings().get("order", []) if a in have]
    return order + [a for a in have if a not in order]


def names():
    return {a: (_accounts.get(a) or {}).get("name") or a for a in known()}


def has_provider(acct, name):
    """True when this account can reach router provider <name> (its helper pushed the pass 'router:<name>')."""
    _load()
    if acct == LOCAL:
        try:
            mana_router.provider(name).url
            return True
        except Exception:
            return False
    p = (_accounts.get(acct) or {}).get("passes", {}).get("router:" + name)
    return bool(p) and p["expires_at"] > time.time()


def candidates(pinned=None, provider_name=None):
    """Accounts to try, in order. With provider_name, only accounts that hold that router pass (Gemini is newer than
    the other passes, so an account without it is skipped instead of failing over and resting for every model)."""
    if pinned:
        return [pinned]
    pool = [a for a in known() if not provider_name or has_provider(a, provider_name)]
    now = time.time()
    awake = [a for a in pool if _rest.get(a, (0,))[0] <= now]
    return awake or pool             # everyone resting: try them all anyway


def transient(status, text):
    """A refusal that a second try usually fixes: Mana's symbolic proxy sometimes answers 403 "Proxying to
    local/private addresses is not allowed" for a moment, and 502/503/504 come from a busy proxy or relay."""
    return status in (502, 503, 504) or (status == 403 and "local/private addresses" in (text or "")[:4000].lower())


def failover_reason(status, text):
    """Why another account should take this call, or None. Only before anything was sent to the client."""
    t = (text or "")[:4000].lower()
    if status == 402 or any(w in t for w in ("credit", "insufficient", "balance", "billing", "payment required")):
        return "credits"
    if "mana pass" in t or status in (401, 407):
        return "pass"
    if transient(status, text):
        return "other"
    return None


def rest(acct, reason):
    minutes = (settings().get("rest_minutes") or {}).get("credits" if reason == "credits" else "other",
                                                         60 if reason == "credits" else 5)
    _rest[acct] = (time.time() + minutes * 60, reason)
    print(f"accounts: {acct} rests {minutes} min ({reason})", file=sys.stderr, flush=True)


def status():
    now = time.time()
    return {"local": LOCAL, "order": known(), "disabled": sorted(disabled()), "names": names(), "hub": bool(HUB_URL),
            "resting": {a: {"until": int(u), "reason": r} for a, (u, r) in _rest.items() if u > now},
            "passes_expire": {a: min((p["expires_at"] for k, p in d.get("passes", {}).items() if k.startswith("router:")),
                                     default=None) for a, d in _accounts.items()}}


async def sync_loop(session):
    """Keep other accounts' router passes fresh from the hub."""
    if not (HUB_URL and HUB_KEY_FILE):
        return
    while True:
        try:
            key = Path(HUB_KEY_FILE).read_text().strip()
            async with session.get(HUB_URL + "/api/admin/passes?prefix=router:",
                                   headers={"Authorization": "Bearer " + key, "User-Agent": "manabot-gateway",
                                            "X-Actor": "manabot-gateway"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"hub said {r.status}: {(await r.text())[:200]}")
                data = (await r.json())["accounts"]
            data[LOCAL] = {"name": (data.get(LOCAL) or {}).get("name"), "passes": {}}   # local: own router
            tmp = PASSES_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.chmod(0o600)
            tmp.replace(PASSES_FILE)
            _load()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print("accounts: hub sync failed:", exc, file=sys.stderr, flush=True)
        await asyncio.sleep(SYNC_EVERY)
