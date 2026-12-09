#!/usr/bin/env python3
"""Registers the ManaBot daemons and the control ingress route in a Mana sandbox."""
import json, urllib.request
from pathlib import Path

from env import get_user_id
from daemon.utils import update_daemon
from ingress.utils import free_port, register_ingress

MANABOT = Path("/workspace/manabot")
uid = get_user_id()
for name in ("gateway-state/port", "control-port"):
    path = MANABOT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(str(free_port()))
config = MANABOT / "config" / "app.json"
if not config.exists():
    release = json.load(urllib.request.urlopen("https://api.github.com/repos/nightly-labs/openbot/releases/latest"))
    version = release["tag_name"].lstrip("v")
    asset = f"OpenBot-{version}-x86_64.AppImage"
    sums = urllib.request.urlopen(f"https://github.com/nightly-labs/openbot/releases/download/v{version}/SHA256SUMS-linux.txt").read().decode()
    sha = next(line.split()[0] for line in sums.splitlines() if line.split()[1] == asset)
    config.write_text(json.dumps({"version": version, "source": "upstream", "sha256": sha, "overlay": None,
                                  "url": f"https://github.com/nightly-labs/openbot/releases/download/v{version}/{asset}"}, indent=2))
update_daemon("manabot-gateway", f"MANABOT_OWNER_UID={uid} python {MANABOT}/gateway/gateway.py")
update_daemon("manabot-control", f"MANABOT_OWNER_UID={uid} python {MANABOT}/control/control.py")
update_daemon("manabot-server", f"bash {MANABOT}/bin/run-server.sh")
register_ingress("manabot-control", int((MANABOT / "control-port").read_text()))
print("ManaBot services are installed. Open the ManaBot app in Mana to sign in.")
