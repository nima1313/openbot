#!/bin/bash
# ManaBot auto-update on the trace server. Runs as root from manabot-auto-update.timer (hourly); needs nothing in Mana.
#  1. Looks up the latest OpenBot release and the head of the fork's manabot branch (nima1313/openbot).
#  2. If that pair is not deployed yet: pulls the upstream image, builds the overlay in a throwaway container
#     (builder.sh: merges the release into the fork, bun build, packs app.asar), and for a new OpenBot version also
#     builds a new manabot image.
#  3. Deploys with deploy-overlay.sh --skip-if-busy (patch check, waits for idle agents, verify, automatic rollback).
#  4. Pushes an upstream merge to the fork, notifies Nima in Mana, records the result.
# A pair that failed is not retried until the fork or the release changes (or --force).
# Usage: auto-update.sh [--force] [--now] [--build-only]    Pause: ENABLED=0 in /opt/manabot-host/auto-update.conf
# Status: /opt/manabot-host/auto-update.json (copy readable by agents: /opt/manabot/server-update.json; logs in /opt/manabot/logs/auto-update-*.log)
set -uo pipefail
H=/opt/manabot-host; B=$H/build; M=/opt/manabot; P=http://127.0.0.1:10808
STATE=$H/auto-update.json
FORK=https://github.com/nima1313/openbot.git
exec 9>$H/auto-update.lock
flock -n 9 || { echo "another auto-update run is active"; exit 0; }
ENABLED=1; [ -f $H/auto-update.conf ] && . $H/auto-update.conf
force=; now=--skip-if-busy
build_only=
for a in "$@"; do case $a in --force) force=1 ;; --now) now=--now ;; --build-only) build_only=1; force=1 ;; esac; done
[ "$ENABLED" = 1 ] || [ -n "$force" ] || { echo "auto-update is paused (ENABLED=0 in $H/auto-update.conf)"; exit 0; }

# record key=value ... : updates $STATE (dotted keys for nested objects) and keeps a short history.
record() {
  python3 - "$STATE" "$@" <<'PY'
import json, os, sys, time
path, pairs = sys.argv[1], sys.argv[2:]
try: s = json.load(open(path))
except Exception: s = {}
now = int(time.time())
for p in pairs:
    k, v = p.split("=", 1)
    d = s
    *parents, leaf = k.split(".")
    for x in parents: d = d.setdefault(x, {})
    d[leaf] = None if v == "" else v
if any(p.startswith("result=") for p in pairs):
    s["at"] = now
    h = s.setdefault("history", [])
    if not (h and h[-1].get("result") == s.get("result") == "up-to-date"):
      h.append({"at": now, "result": s.get("result"), "target": s.get("target"), "message": s.get("message")})
    del h[:-30]
tmp = path + ".tmp"; json.dump(s, open(tmp, "w"), indent=2); os.replace(tmp, path)
pub = "/opt/manabot/server-update.json"
try:
    tmp = pub + ".tmp"; json.dump(s, open(tmp, "w"), indent=2); os.chmod(tmp, 0o644); os.replace(tmp, pub)
except Exception: pass
PY
}
get() { python3 -c "import json,sys;s=json.load(open('$STATE'));v=s
for k in sys.argv[1].split('.'): v=(v or {}).get(k)
print(v if v is not None else '')" "$1" 2>/dev/null; }
# notify 'title' 'text': a Mana notification for Nima, sent from inside the manabot container (unprivileged).
notify() {
  docker exec -u 1500 manabot mana-run --timeout 60 \
    "cd /workspace && /workspace/.venv/bin/python /workspace/manabot/bin/notify.py '$1' '$2'" >/dev/null 2>&1 || true
}
# Copies of the logs for agents (no secrets in them): /opt/manabot/logs/auto-update-{build,deploy}.log
publish_logs() {
  for f in build deploy-last; do [ -f $H/$f.log ] && tail -c 200000 $H/$f.log > $M/logs/auto-update-${f%-last}.log 2>/dev/null; done
  chmod 644 $M/logs/auto-update-*.log 2>/dev/null; true
}
fail() { publish_logs; record result="$1" message="$2" failed.target="$target" failed.message="$2"; notify "$3" "$4"; echo "[auto-update] $1: $2"; exit 1; }

latest=$(curl -fsS -m 30 -x $P https://api.github.com/repos/nightly-labs/openbot/releases/latest |
  python3 -c 'import json,sys;print(json.load(sys.stdin)["tag_name"].lstrip("v"))') ||
  { record result=error message="OpenBot release check failed"; exit 1; }
fork=$(https_proxy=$P git ls-remote "$FORK" refs/heads/manabot | cut -f1)
[ -n "$fork" ] || { record result=error message="fork check failed"; exit 1; }
target="$latest@${fork:0:12}"
record checkedAt="$(date +%s)" latestUpstream="$latest" forkHead="$fork"

# An upstream merge that was deployed but not pushed yet: push it now.
if [ "$(get pushPending)" = yes ] && [ "$(git -C $B/src rev-parse HEAD 2>/dev/null)" = "$(get deployed.commit)" ]; then
  if docker run --rm --network host --user 1500:1500 --security-opt no-new-privileges:true \
       -e HTTPS_PROXY=$P -e https_proxy=$P -e NO_PROXY=127.0.0.1,localhost -e no_proxy=127.0.0.1,localhost \
       -e MANABOT_GITHUB_API=http://127.0.0.1:50455/connect/github -v $B:/build -v $H/builder.sh:/builder.sh:ro \
       --entrypoint /bin/bash "$(cat $H/image)" /builder.sh push; then
    record pushPending=no deployed.forkHead="$(get deployed.commit)"
    fork=$(https_proxy=$P git ls-remote "$FORK" refs/heads/manabot | cut -f1); target="$latest@${fork:0:12}"
  fi
fi

dep_target="$(get deployed.version)@$(get deployed.forkHead | cut -c1-12)"
if [ -z "$force" ] && [ "$dep_target" = "$target" ]; then
  record result=up-to-date target="$target" message=""
  echo "[auto-update] up to date: OpenBot $latest, fork ${fork:0:7}"; exit 0
fi
if [ -z "$force" ] && [ "$(get failed.target)" = "$target" ]; then
  echo "[auto-update] $target failed before ($(get failed.message)); waiting for a new fork commit or release (or --force)"
  exit 0
fi
# Same OpenBot version and only files under mana/ changed in the fork (scripts, docs): the app is the same, so no
# rebuild or restart. Asked through the gateway's GitHub connection; on any doubt it builds.
dep_fork=$(get deployed.forkHead)
if [ -z "$force" ] && [ "$(get deployed.version)" = "$latest" ] && [ -n "$dep_fork" ]; then
  only_mana=$(curl -fsS -m 30 "http://127.0.0.1:50455/connect/github/repos/nima1313/openbot/compare/$dep_fork...$fork" |
    python3 -c 'import json,sys
d=json.load(sys.stdin); f=[x["filename"] for x in d.get("files",[])]
print("yes" if d.get("status")=="ahead" and f and len(f)<300 and all(n.startswith("mana/") for n in f) else "no")' 2>/dev/null)
  if [ "$only_mana" = yes ]; then
    record result=up-to-date target="$target" deployed.forkHead="$fork" message="fork ${fork:0:7} changes only mana/ files; app unchanged, no restart"
    echo "[auto-update] fork ${fork:0:7} changes only mana/ files; nothing to deploy"; exit 0
  fi
fi
echo "[auto-update] deployed $dep_target, target $target"
record result=building target="$target" message=""

cur_img=$(cat $H/image); cur_ver=${cur_img#*:}; cur_ver=${cur_ver%%-*}
base=ghcr.io/nightly-labs/openbot:$latest
docker image inspect "$base" >/dev/null 2>&1 || docker pull -q "$base" >/dev/null ||
  fail error "could not pull $base" "ManaBot update failed" "Downloading OpenBot $latest failed. ManaBot keeps running as it is."

# Build the overlay (reuse a finished build of the same target, e.g. after waiting for busy agents).
mkdir -p $B
if ! { [ "$(cat $B/out/VERSION 2>/dev/null)" = "$latest" ] && [ "$(cat $B/out/FORK_HEAD 2>/dev/null)" = "$fork" ]; }; then
  rm -rf $B/base && mkdir -p $B/base
  cid=$(docker create "$base") && docker cp "$cid:/opt/OpenBot/app/resources/app.asar" $B/base/app.asar >/dev/null &&
    docker cp "$cid:/opt/OpenBot/app/resources/app.asar.unpacked" $B/base/ >/dev/null; docker rm "$cid" >/dev/null 2>&1
  [ -f $B/base/app.asar ] || fail error "could not take the app out of $base" "ManaBot update failed" "Reading OpenBot $latest failed. ManaBot keeps running as it is."
  chown -R 1500:1500 $B
  docker rm -f manabot-builder >/dev/null 2>&1
  docker run --rm --name manabot-builder --network host --user 1500:1500 --cpus 3 --memory 6g --memory-swap 6g \
    --security-opt no-new-privileges:true \
    -e HTTPS_PROXY=$P -e HTTP_PROXY=$P -e https_proxy=$P -e http_proxy=$P -e NO_PROXY=127.0.0.1,localhost -e no_proxy=127.0.0.1,localhost \
    -e TARGET_VERSION="$latest" -e FORK_HEAD="$fork" -v $B:/build -v $H/builder.sh:/builder.sh:ro \
    --entrypoint /bin/bash "$cur_img" /builder.sh build > $H/build.log 2>&1
  rc=$?
  if [ $rc = 3 ]; then
    msg=$(cat $B/result.txt)
    fail conflict "$msg" "ManaBot could not merge OpenBot $latest" "$msg. ManaBot keeps running as it is."
  elif [ $rc != 0 ]; then
    fail build-failed "build of $target failed (see $H/build.log)" "ManaBot update failed" "Building OpenBot $latest with the fork at ${fork:0:7} failed. ManaBot keeps running as it is."
  fi
fi
commit=$(cat $B/out/COMMIT); merged=$(cat $B/out/MERGED)

# A new OpenBot version needs a new image built from the fork's Dockerfile.
img=$cur_img
if [ "$latest" != "$cur_ver" ]; then
  img=manabot:$latest-${commit:0:12}
  if ! docker image inspect "$img" >/dev/null 2>&1; then
    ctx=$H/imgctx; rm -rf $ctx; mkdir -p $ctx/overlay
    find $B/out ! -type f ! -type d | grep -q . && fail build-failed "build output holds links" "ManaBot update failed" "The build output was refused."
    cp $B/out/docker/Dockerfile $B/out/docker/entry.sh $ctx/
    cp -r --no-preserve=ownership $B/out/app.asar $B/out/app.asar.unpacked $ctx/overlay/
    sed -i "s#^FROM ghcr.io/nightly-labs/openbot:.*#FROM $base#" $ctx/Dockerfile
    grep -qx "FROM $base" $ctx/Dockerfile || fail build-failed "the fork's Dockerfile has no upstream FROM line" "ManaBot update failed" "The Dockerfile in the fork is not as expected."
    record message="building image $img"
    docker build -q --network host --build-arg PROXY=$P -t "$img" $ctx > $H/image-build.log 2>&1 ||
      fail build-failed "image build for $latest failed (see $H/image-build.log)" "ManaBot update failed" "Building the ManaBot image for OpenBot $latest failed. ManaBot keeps running as it is."
    rm -rf $ctx
  fi
fi

if [ -n "$build_only" ]; then
  publish_logs
  record result=built message="built $target as ${commit:0:7} (--build-only: not deployed)"
  echo "[auto-update] built $target as ${commit:0:7} on $img; not deployed (--build-only)"; exit 0
fi
record result=deploying message="deploying $target on $img"
bash $H/deploy-overlay.sh $B/out $now --image "$img" > $H/deploy-last.log 2>&1
rc=$?
cat $H/deploy-last.log >> $H/deploy.log
if [ $rc = 75 ]; then
  publish_logs
  record result=waiting-for-agents message="built; agents were busy for 15 minutes, retrying next hour"
  echo "[auto-update] agents busy; retry next run"; exit 0
elif [ $rc != 0 ]; then
  fail rolled-back "deploy of $target failed and was rolled back ($(tail -3 $H/deploy-last.log | tr '\n' ' '))" \
    "ManaBot update rolled back" "OpenBot $latest with the fork at ${commit:0:7} did not pass its health check. ManaBot runs the previous build again."
fi
record result=updated message="" deployed.version="$latest" deployed.forkHead="$fork" deployed.commit="$commit" \
  deployed.image="$img" deployed.at="$(date +%s)" failed.target="" pushPending="$merged"

# Push the upstream merge to the fork (the next run retries if this fails).
if [ "$merged" = yes ]; then
  if docker run --rm --network host --user 1500:1500 --security-opt no-new-privileges:true \
       -e HTTPS_PROXY=$P -e https_proxy=$P -e NO_PROXY=127.0.0.1,localhost -e no_proxy=127.0.0.1,localhost \
       -e MANABOT_GITHUB_API=http://127.0.0.1:50455/connect/github -v $B:/build -v $H/builder.sh:/builder.sh:ro \
       --entrypoint /bin/bash "$img" /builder.sh push >> $H/build.log 2>&1; then
    record pushPending=no deployed.forkHead="$commit"
  fi
fi

# Keep overlay/current + previous and the images in use; drop older ones.
cur=$(readlink -f $H/overlay/current); prv=$(readlink -f $H/overlay/previous)
for d in $H/overlay/*/; do d=${d%/}; [ -L "$d" ] && continue
  [ "$d" = "$cur" ] || [ "$d" = "$prv" ] || rm -rf "$d"; done
keep_prev=$(cat $H/image.previous 2>/dev/null)
docker images --format '{{.Repository}}:{{.Tag}}' | grep '^manabot:' | while read -r i; do
  [ "$i" = "$img" ] || [ "$i" = "$keep_prev" ] || docker image rm "$i" >/dev/null 2>&1 || true; done

# Keep Mana's ManaBot dashboard in step.
docker exec -u 1500 manabot mana-run --timeout 60 "python3 - <<'PY'
import json, time
p = '/workspace/manabot/config/server-app.json'
try: c = json.load(open(p))
except Exception: c = {}
c.update({'version': '$latest', 'deployedCommit': '$commit', 'deployedAt': int(time.time() * 1000), 'image': '$img', 'updatedBy': 'trace-server auto-update'})
for k in ('readyCommit', 'readyTarball', 'readyVersion', 'readyAt'): c.pop(k, None)
json.dump(c, open(p, 'w'), indent=2)
PY" >/dev/null 2>&1 || true
if [ "$latest" != "$cur_ver" ]; then
  notify "ManaBot updated to OpenBot $latest" "The trace server merged, built and deployed it with the fork at ${commit:0:7}; health check passed."
else
  notify "ManaBot updated" "The trace server deployed the fork at ${commit:0:7} (OpenBot $latest); health check passed."
fi
publish_logs
echo "[auto-update] deployed $target as ${commit:0:7} on $img"
