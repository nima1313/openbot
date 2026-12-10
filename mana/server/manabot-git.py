#!/usr/bin/env python3
"""ManaBot git gateway (runs on the trace server host, outside the ManaBot container).

ManaBot's agents use plain git against GitHub as Nima (nima1313) without ever seeing his token:
their git config rewrites https://github.com/ to http://127.0.0.1:50480/, and this service answers.

- Clone / fetch / pull: each request syncs a bare mirror of the repo from GitHub (with the token),
  then `git http-backend` serves it.
- Push: `git http-backend` receives into the mirror; the pre-receive hook (this file, mode "pre-receive")
  refuses deleting a branch or tag, moving a tag and any non-fast-forward (force) update, then pushes the
  new commits to GitHub with a normal (never forced) push. When GitHub refuses, the agent's push fails.
  Nima's rule: agents never delete a repository or commits.

The token lives in /etc/manabot-git/token (owner manabot-git, mode 600); the container cannot read it.
Only ManaBot's user (uid 1500) and root may connect (nft rule in /opt/manabot-host/port-guard.nft).
"""
import base64, os, re, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.environ.get("STATE_DIRECTORY", "/var/lib/manabot-git")
REPOS = os.path.join(ROOT, "repos")
UPSTREAM = os.environ.get("MANABOT_GIT_UPSTREAM", "https://github.com").rstrip("/")
TOKEN_FILE = os.environ.get("MANABOT_GIT_TOKEN_FILE", "/etc/manabot-git/token")
PORT = int(os.environ.get("MANABOT_GIT_PORT", "50480"))
SELF = os.path.abspath(__file__)
ZERO = "0" * 40
NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
OPS = ("/info/refs", "/git-upload-pack", "/git-receive-pack")
_locks, _locks_guard = {}, threading.Lock()


def log(*parts):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), *parts, flush=True)


def auth_args():
    try:
        token = open(TOKEN_FILE).read().strip()
    except OSError:
        token = ""
    if not token:
        return []
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]


def git(*args, cwd=None, timeout=900, stdin=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, input=stdin, capture_output=True, timeout=timeout)


def lock_for(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def sync(owner, repo, path):
    """Create the bare mirror when missing, then fetch branches and tags from GitHub. Returns an error text or None."""
    if not os.path.isdir(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        r = git("init", "-q", "--bare", path)
        if r.returncode:
            return r.stderr.decode(errors="replace")
        for k, v in (("http.receivepack", "true"), ("http.uploadpack", "true"), ("uploadpack.allowFilter", "true"),
                     ("receive.denyDeletes", "true"), ("receive.denyNonFastForwards", "true"),
                     ("core.hooksPath", os.path.join(ROOT, "hooks")), ("manabot.upstream", f"{UPSTREAM}/{owner}/{repo}.git")):
            git("-C", path, "config", k, v)
    url = git("-C", path, "config", "manabot.upstream").stdout.decode().strip()
    r = git(*auth_args(), "-C", path, "fetch", "-q", "--prune", url, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")
    if r.returncode:
        text = r.stderr.decode(errors="replace").strip()
        if not git("-C", path, "for-each-ref", "--count=1").stdout.strip():
            subprocess.run(["rm", "-rf", path])  # never fetched: do not keep an empty mirror around
        return text or "fetch failed"
    head = git(*auth_args(), "ls-remote", "--symref", url, "HEAD", timeout=120).stdout.decode()
    m = re.search(r"ref: (refs/heads/\S+)\s+HEAD", head)
    if m:
        git("-C", path, "symbolic-ref", "HEAD", m.group(1))
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "manabot-git"

    def do_GET(self):
        self.serve()

    def do_POST(self):
        self.serve()

    def fail(self, status, text):
        body = (text.rstrip() + "\n").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_chunks(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    return
                yield self.rfile.read(size)
                self.rfile.readline()
        else:
            left = int(self.headers.get("Content-Length") or 0)
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 16))
                if not chunk:
                    return
                left -= len(chunk)
                yield chunk

    def serve(self):
        path, _, query = self.path.partition("?")
        op = next((o for o in OPS if path.endswith(o)), None)
        parts = path[: -len(op)].strip("/").split("/") if op else []
        if len(parts) != 2:
            return self.fail(404, "manabot-git: use http://127.0.0.1:50480/<owner>/<repo>.git")
        owner, repo = parts[0], re.sub(r"\.git$", "", parts[1])
        if not (NAME.fullmatch(owner) and NAME.fullmatch(repo)) or owner.startswith(".") or repo.startswith("."):
            return self.fail(404, "manabot-git: bad repository name")
        service = re.search(r"(?:^|&)service=([a-z-]+)", query).group(1) if op == "/info/refs" and "service=" in query else op.strip("/")
        if service not in ("git-upload-pack", "git-receive-pack"):
            return self.fail(403, "manabot-git: only the smart HTTP protocol is supported")
        rel = f"{owner.lower()}/{repo.lower()}.git"
        mirror = os.path.join(REPOS, rel)
        with lock_for(rel):
            if op == "/info/refs":
                err = sync(owner, repo, mirror)
                if err:
                    log("sync", rel, "failed:", err[:300])
                    status = 404 if re.search(r"not found|404|403|Authentication failed|does not appear to be a git repository", err, re.I) else 502
                    return self.fail(status, f"manabot-git: GitHub refused {owner}/{repo}: {err[:500]}")
            elif not os.path.isdir(mirror):
                return self.fail(404, "manabot-git: unknown repository")
            self.backend(rel + op, query, mirror)

    def backend(self, path_info, query, mirror):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": ROOT, "GIT_PROJECT_ROOT": REPOS,
               "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": "/" + path_info, "REQUEST_METHOD": self.command,
               "QUERY_STRING": query, "REMOTE_USER": "manabot", "REMOTE_ADDR": self.client_address[0],
               "CONTENT_TYPE": self.headers.get("Content-Type", ""), "GIT_TERMINAL_PROMPT": "0",
               "MANABOT_GIT_SELF": SELF}
        for k in ("https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY", "STATE_DIRECTORY", "MANABOT_GIT_TOKEN_FILE",
                  "MANABOT_GIT_UPSTREAM"):
            if k in os.environ:
                env[k] = os.environ[k]
        if self.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
        if self.headers.get("Git-Protocol"):
            env["HTTP_GIT_PROTOCOL"] = self.headers["Git-Protocol"]
        if self.headers.get("Content-Length") and self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            env["CONTENT_LENGTH"] = self.headers["Content-Length"]
        proc = subprocess.Popen(["git", "http-backend"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)

        def feed():
            try:
                for chunk in self.body_chunks():
                    proc.stdin.write(chunk)
            except (BrokenPipeError, ValueError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        errors = []
        writer = threading.Thread(target=feed, daemon=True)
        reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
        writer.start()
        reader.start()
        status, headers = 200, []
        while True:
            line = proc.stdout.readline()
            if not line or line in (b"\r\n", b"\n"):
                break
            k, _, v = line.decode(errors="replace").partition(":")
            if k.lower() == "status":
                status = int(v.strip().split()[0])
            else:
                headers.append((k.strip(), v.strip()))
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        while True:
            chunk = proc.stdout.read(1 << 16)
            if not chunk:
                break
            self.wfile.write(chunk)
        writer.join(timeout=5)
        proc.wait()
        reader.join(timeout=5)
        log(self.command, path_info, status, (errors[0] if errors else b"").decode(errors="replace").strip()[:300])


def pre_receive():
    """Hook: stdin has '<old> <new> <ref>' lines. Check every update, then push all of them to GitHub (no force)."""
    updates = [line.split() for line in sys.stdin.read().splitlines() if line.strip()]
    specs = []
    for old, new, ref in updates:
        if new == ZERO:
            print(f"manabot-git: deleting {ref} is not allowed (Nima's rule: agents never delete repositories or commits).")
            return 1
        if not (ref.startswith("refs/heads/") or ref.startswith("refs/tags/")):
            print(f"manabot-git: only branches and tags can be pushed, not {ref}.")
            return 1
        if old != ZERO and ref.startswith("refs/tags/"):
            print(f"manabot-git: moving the existing tag {ref} is not allowed.")
            return 1
        if old != ZERO and git("merge-base", "--is-ancestor", old, new).returncode != 0:
            print(f"manabot-git: {ref}: force push refused (not a fast-forward; it would drop commits). "
                  "Pull, merge or rebase onto the current branch, then push again.")
            return 1
        specs.append(f"{new}:{ref}")
    if not specs:
        return 0
    url = git("config", "manabot.upstream").stdout.decode().strip()
    # A push to a URL (not a named remote) updates no local refs, which the quarantine of a pre-receive hook forbids.
    r = git(*auth_args(), "push", "--no-verify", url, *specs, timeout=1800)
    out = (r.stdout + r.stderr).decode(errors="replace")
    for line in out.splitlines():
        if line.strip():
            print("github: " + line)
    return r.returncode


def install_hook():
    hooks = os.path.join(ROOT, "hooks")
    os.makedirs(hooks, exist_ok=True)
    hook = os.path.join(hooks, "pre-receive")
    text = f"#!/bin/sh\nexec /usr/bin/python3 {SELF} pre-receive\n"
    if not os.path.exists(hook) or open(hook).read() != text:
        with open(hook, "w") as f:
            f.write(text)
        os.chmod(hook, 0o755)


def main():
    if sys.argv[1:] == ["pre-receive"]:
        sys.exit(pre_receive())
    os.makedirs(REPOS, exist_ok=True)
    install_hook()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    log(f"manabot-git on 127.0.0.1:{PORT}, upstream {UPSTREAM}, token {'set' if auth_args() else 'missing'}")
    server.serve_forever()


if __name__ == "__main__":
    main()
