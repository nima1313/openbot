#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
path = Path("/workspace/manabot/sync-state.json")
try:
    state = json.loads(path.read_text())
except Exception:
    state = {}
update = dict(a.split("=", 1) for a in sys.argv[1:])
state.update(update)
state["at"] = int(time.time() * 1000)
if update.get("result") in ("updated", "up-to-date"):
    state.pop("message", None)
    state["lastSuccessAt"] = state["at"]
history = state.setdefault("history", [])
history.append({k: state.get(k) for k in ("at", "result", "latestUpstream", "commit", "message")})
state["history"] = history[-20:]
path.write_text(json.dumps(state))
