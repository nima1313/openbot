#!/usr/bin/env python3
"""Adds the Mana endpoint to OpenBot's custom providers before OpenBot starts.

It keeps every other saved endpoint. The Mana endpoint needs no key: the gateway listens
only on 127.0.0.1 in the Mana sandbox and adds Mana's own credentials itself.
"""
import json, os, urllib.request
from pathlib import Path

MANABOT = Path(os.environ.get("MANABOT_HOME", "/workspace/manabot"))
port = (MANABOT / "gateway-state" / "port").read_text().strip()
base = f"http://127.0.0.1:{port}/v1"
cache = MANABOT / "gateway-state" / "models.json"
try:
    with urllib.request.urlopen(base + "/models", timeout=5) as response:
        listed = json.load(response)["data"]
    cache.write_text(json.dumps(listed))
except Exception:
    listed = json.loads(cache.read_text()) if cache.exists() else []

models = []
for m in listed:
    entry = {"id": m["id"], "name": m["name"], "contextWindow": m["context_length"], "maxOutput": m["max_output_tokens"]}
    if m.get("reasoning_efforts"):
        entry["reasoningEfforts"] = m["reasoning_efforts"]
    if "image" in m.get("input_modalities", []):
        entry["inputs"] = ["image"]
    models.append(entry)

user_data = Path(os.environ["HOME"]) / ".config" / "OpenBot"
user_data.mkdir(parents=True, exist_ok=True)
path = user_data / "openbot-custom-providers-v1.json"
try:
    data = json.loads(path.read_text())
    assert data.get("version") == 1
except Exception:
    data = {"version": 1, "providers": []}
# "Mana" spreads calls over every connected Mana account (the next one takes over when one runs out of credits);
# "Mana (<account>)" pins one account, so that account's credits pay. Accounts come from the gateway (hub).
mana = [{"id": "mana", "name": "Mana", "baseUrl": base, "models": models, "secret": None, "harness": "pi"}]
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/admin/accounts", timeout=5) as response:
        names = json.load(response).get("names", {})
except Exception:
    names = {}
for acct, name in names.items():
    mana.append({"id": f"mana-{acct}", "name": f"Mana ({name})", "baseUrl": f"http://127.0.0.1:{port}/a/{acct}/v1",
                 "models": models, "secret": None, "harness": "pi"})
others = [p for p in data["providers"] if p.get("id") != "mana" and not str(p.get("id", "")).startswith("mana-")]
current = [p for p in data["providers"] if p.get("id") == "mana" or str(p.get("id", "")).startswith("mana-")]
if models and current != mana:
    data["providers"] = mana + others
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data) + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)
    print(f"seeded {len(mana)} Mana endpoints with {len(models)} models")

setup = user_data / "openbot-setup-v2.json"
if models and not setup.exists():
    import datetime
    default = "claude-sonnet-5-5" if any(m["id"] == "claude-sonnet-5-5" for m in models) else models[0]["id"]
    setup.write_text(json.dumps({"version": 2, "preferredProvider": "pi", "preferredModel": "mana/" + default,
                                 "completedAt": datetime.datetime.now(datetime.timezone.utc).isoformat()}) + "\n")
    setup.chmod(0o600)
    print("set Mana as the default model: mana/" + default)

# Pi loads global extensions after OpenBot's own, so this one can send Claude models in Anthropic's format.
extension = MANABOT / "pi" / "manabot-claude.js"
installed = Path(os.environ["HOME"]) / ".pi" / "agent" / "extensions" / "manabot-claude.js"
if extension.exists() and (not installed.exists() or installed.read_bytes() != extension.read_bytes()):
    installed.parent.mkdir(parents=True, exist_ok=True)
    installed.write_bytes(extension.read_bytes())
    print("installed the ManaBot Claude extension for Pi")
