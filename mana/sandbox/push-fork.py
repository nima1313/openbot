#!/usr/bin/env python3
"""Pushes the manabot branch to the fork.

Tries the GitHub account connected in Mana first (git push; the token is injected only in a Mana chat
or MPM run). Otherwise it pushes through the ManaBot gateway's GitHub connection with the REST git
data API, recreating each commit byte for byte, so the remote commit ids equal the local ones. That
path needs the Mana GitHub app to have access to the fork.
Exit code 0 when the remote branch equals the local HEAD afterwards.
"""
import base64, json, os, subprocess, sys, tempfile, urllib.error, urllib.request

src, branch = sys.argv[1], sys.argv[2]
FORK = os.environ.get("MANABOT_FORK_REPO", "nima1313/openbot")
GATEWAY = os.environ.get("MANABOT_GITHUB_API") or "http://127.0.0.1:{}/connect/github".format(
    open(os.path.join(os.environ.get("MANABOT_HOME", "/workspace/manabot"), "gateway-state", "port")).read().strip())


def git(*args, check=True):
    return subprocess.run(["git", "-C", src, *args], capture_output=True, check=check).stdout


def remote_head():
    out = git("ls-remote", "origin", "refs/heads/" + branch, check=False).split()
    return out[0].decode() if out else None


head = git("rev-parse", "HEAD").decode().strip()
if remote_head() == head:
    print("[push] fork already at", head[:7])
    sys.exit(0)


def push_with_mana_connection():
    try:
        from mana_oauth import Connection
        token = Connection("github").bind()
    except Exception as exc:
        print("[push] no Mana GitHub connection here:", exc)
        return False
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".sh") as f:
        f.write('#!/bin/sh\ncase "$1" in Username*) echo x-access-token;; *) echo "$MANABOT_GIT_TOKEN";; esac\n')
        askpass = f.name
    os.chmod(askpass, 0o700)
    try:
        env = {**os.environ, "GIT_ASKPASS": askpass, "MANABOT_GIT_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"}
        r = subprocess.run(["git", "-C", src, "push", "origin", f"HEAD:refs/heads/{branch}"], env=env,
                           capture_output=True, text=True)
        print("[push]", (r.stdout + r.stderr).replace(token, "***")[-800:])
    finally:
        os.unlink(askpass)
    return remote_head() == head


def api(method, path, body=None):
    req = urllib.request.Request(f"{GATEWAY}/repos/{FORK}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as response:
        return json.load(response)


def push_with_rest():
    try:
        remote = api("GET", f"/git/ref/heads/{branch}")["object"]["sha"]
    except Exception as exc:
        print("[push] GitHub REST through the gateway failed:", exc)
        return False
    if subprocess.run(["git", "-C", src, "merge-base", "--is-ancestor", remote, head]).returncode != 0:
        print(f"[push] the fork's {branch} ({remote[:7]}) is not an ancestor of HEAD; not pushing")
        return False
    try:
        for commit in git("rev-list", "--reverse", "--topo-order", f"{remote}..{head}").decode().split():
            raw = git("cat-file", "commit", commit).decode()
            parents = git("rev-list", "--parents", "-n", "1", commit).decode().split()[1:]
            tree = git("rev-parse", f"{commit}^{{tree}}").decode().strip()
            if not tree_exists(tree):
                build_tree(commit, parents[0] if parents else None, tree)
            fields = lambda f: git("log", "-1", f"--format={f}", commit).decode().rstrip("\n")
            made = api("POST", "/git/commits", {
                "message": raw.split("\n\n", 1)[1], "tree": tree, "parents": parents,
                "author": {"name": fields("%an"), "email": fields("%ae"), "date": fields("%aI")},
                "committer": {"name": fields("%cn"), "email": fields("%ce"), "date": fields("%cI")}})
            if made["sha"] != commit:
                print(f"[push] GitHub made {made['sha'][:7]} for {commit[:7]}; not moving the branch")
                return False
        api("PATCH", f"/git/refs/heads/{branch}", {"sha": head, "force": False})
    except urllib.error.HTTPError as exc:
        print("[push] GitHub REST failed:", exc.code, exc.read().decode()[:300])
        return False
    return remote_head() == head


def tree_exists(sha):
    try:
        api("GET", f"/git/trees/{sha}")
        return True
    except urllib.error.HTTPError:
        return False


def build_tree(commit, parent, expected):
    """Creates the commit's tree on GitHub from its first parent's tree plus the changed files."""
    entries = []
    for line in git("diff-tree", "-r", "--no-renames", parent or "--root", commit).decode().splitlines():
        if "\t" not in line:
            continue
        meta, path = line.split("\t", 1)
        _, mode, _, sha, status = meta.split()
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": None} if status == "D"
                       else {"path": path, "mode": mode, "type": "commit" if mode == "160000" else "blob", "sha": sha})
    base = api("GET", f"/git/commits/{parent}")["tree"]["sha"] if parent else None
    body = {"tree": entries, **({"base_tree": base} if base else {})}
    try:
        made = api("POST", "/git/trees", body)
    except urllib.error.HTTPError:
        for entry in entries:
            if entry["sha"] and entry["type"] == "blob":
                data = git("cat-file", "blob", entry["sha"])
                api("POST", "/git/blobs", {"content": base64.b64encode(data).decode(), "encoding": "base64"})
        made = api("POST", "/git/trees", body)
    if made["sha"] != expected:
        raise RuntimeError(f"tree {made['sha'][:7]} differs from {expected[:7]}")


ok = push_with_mana_connection() or push_with_rest()
sys.exit(0 if ok and remote_head() == head else 1)
