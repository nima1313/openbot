#!/usr/bin/env python3
"""Pushes the manabot branch to the fork with the GitHub account connected in Mana.

Only works inside a Mana chat or MPM run (the connection token is injected there).
Exit code 0 when the remote branch equals the local HEAD afterwards.
"""
import os, subprocess, sys, tempfile

src, branch = sys.argv[1], sys.argv[2]
head = subprocess.run(["git", "-C", src, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
remote = subprocess.run(["git", "-C", src, "ls-remote", "origin", "refs/heads/" + branch], capture_output=True, text=True).stdout.split()
if remote and remote[0] == head:
    print("[push] fork already at", head[:7])
    sys.exit(0)
try:
    from mana_oauth import Connection
    token = Connection("github").bind()
except Exception as exc:
    print("[push] no GitHub connection here:", exc)
    sys.exit(2)
with tempfile.NamedTemporaryFile("w", delete=False, suffix=".sh") as f:
    f.write('#!/bin/sh\ncase "$1" in Username*) echo x-access-token;; *) echo "$MANABOT_GIT_TOKEN";; esac\n')
    askpass = f.name
os.chmod(askpass, 0o700)
try:
    env = {**os.environ, "GIT_ASKPASS": askpass, "MANABOT_GIT_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(["git", "-C", src, "push", "origin", f"HEAD:refs/heads/{branch}"], env=env, capture_output=True, text=True)
    print("[push]", (r.stdout + r.stderr).replace(token, "***")[-800:])
finally:
    os.unlink(askpass)
remote = subprocess.run(["git", "-C", src, "ls-remote", "origin", "refs/heads/" + branch], capture_output=True, text=True).stdout.split()
sys.exit(0 if remote and remote[0] == head else 1)
