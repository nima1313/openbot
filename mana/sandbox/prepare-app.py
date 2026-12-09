#!/usr/bin/env python3
"""Downloads the OpenBot AppImage named in app.json, checks it, extracts it, and applies the ManaBot overlay."""
import hashlib, json, os, shutil, subprocess, sys, urllib.request
from pathlib import Path

config = json.load(open(sys.argv[1]))
target = Path(sys.argv[2])
work = target.parent / (target.name + ".work")
shutil.rmtree(work, ignore_errors=True)
work.mkdir(parents=True)
image = work / "OpenBot.AppImage"
cache = Path("/tmp/manabot/downloads") / Path(config["url"]).name
cache.parent.mkdir(parents=True, exist_ok=True)
if not cache.exists() or hashlib.sha256(cache.read_bytes()).hexdigest() != config["sha256"]:
    urllib.request.urlretrieve(config["url"], cache)
digest = hashlib.sha256(cache.read_bytes()).hexdigest()
if digest != config["sha256"]:
    sys.exit(f"checksum mismatch for {config['url']}: {digest}")
shutil.copy(cache, image)
image.chmod(0o700)
subprocess.run([str(image), "--appimage-extract"], cwd=work, check=True, stdout=subprocess.DEVNULL)
root = work / "squashfs-root"
overlay = config.get("overlay")
if overlay:
    asar = Path(overlay)
    if not asar.exists():
        sys.exit(f"overlay {asar} is missing")
    shutil.copy(asar, root / "resources" / "app.asar")
    unpacked = asar.with_name(asar.name + ".unpacked")
    if unpacked.exists():
        shutil.rmtree(root / "resources" / "app.asar.unpacked", ignore_errors=True)
        shutil.copytree(unpacked, root / "resources" / "app.asar.unpacked", symlinks=True)
shutil.rmtree(target, ignore_errors=True)
root.rename(target)
shutil.rmtree(work, ignore_errors=True)
print(f"prepared {target}")
