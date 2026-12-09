#!/bin/bash
# ManaBot sync: follow upstream OpenBot releases, merge them into the manabot branch of the fork,
# build the fork, install it in the Mana sandbox, and push the branch.
# Runs from the MPM task (Apps/manabot/app/sync) or the app's "Update now" button.
set -uo pipefail
MANABOT=${MANABOT_HOME:-/workspace/manabot}
WORK=/tmp/manabot
SRC=$WORK/src
STATE=$MANABOT/sync-state.json
LOCK=$MANABOT/sync.lock
FORK=${MANABOT_FORK:-https://github.com/nima1313/openbot.git}
UPSTREAM=https://github.com/nightly-labs/openbot.git
BRANCH=manabot
mkdir -p "$WORK" "$MANABOT/logs" "$MANABOT/overlay"
exec 9>"$LOCK"
flock -n 9 || { echo "[sync] another sync is running"; exit 0; }
touch "$LOCK"
now() { date +%s%3N; }
record() { python3 "$MANABOT/bin/sync-state.py" "$@"; }

latest=$(curl -fsSL https://api.github.com/repos/nightly-labs/openbot/releases/latest | python3 -c 'import json,sys;print(json.load(sys.stdin)["tag_name"].lstrip("v"))') || { record result=error message="GitHub release check failed"; exit 1; }
current=$(python3 -c 'import json;c=json.load(open("'"$MANABOT"'/config/app.json"));print(c["version"]+" "+c.get("source","upstream")+" "+(c.get("forkCommit") or ""))')
read -r cur_version cur_source cur_commit <<<"$current"
echo "[sync] upstream v$latest; running v$cur_version ($cur_source ${cur_commit:0:7})"

if [ ! -d "$SRC/.git" ]; then
  git clone -q --filter=blob:none --branch "$BRANCH" "$FORK" "$SRC" || { record result=error message="clone failed"; exit 1; }
  git -C "$SRC" remote add upstream "$UPSTREAM"
fi
cd "$SRC"
git fetch -q origin "$BRANCH" && git fetch -q upstream --tags || { record result=error message="fetch failed"; exit 1; }
git checkout -q -B "$BRANCH" "origin/$BRANCH"
git reset -q --hard "origin/$BRANCH"
git -c user.name="ManaBot sync" -c user.email="manabot@users.noreply.github.com" \
  merge --no-edit -q "v$latest" >/dev/null 2>&1 || true
if git ls-files -u | grep -q .; then
  conflicts=$(git diff --name-only --diff-filter=U)
  nonworkflow=$(echo "$conflicts" | grep -v '^\.github/workflows/' || true)
  if [ -z "$nonworkflow" ]; then
    echo "$conflicts" | xargs -r git rm -q --
    git -c user.name="ManaBot sync" -c user.email="manabot@users.noreply.github.com" commit -q --no-edit
  else
    git merge --abort
    record result=conflict latestUpstream="$latest" message="Merging v$latest conflicts in: $(echo $nonworkflow | tr '\n' ' ')"
    python3 "$MANABOT/bin/notify.py" "ManaBot could not merge OpenBot v$latest" "The Mana patches conflict with upstream in: $nonworkflow. ManaBot keeps running v$cur_version."
    exit 1
  fi
fi
git rm -r -q --ignore-unmatch .github/workflows >/dev/null 2>&1 && git diff --cached --quiet || \
  git -c user.name="ManaBot sync" -c user.email="manabot@users.noreply.github.com" commit -q -m "Keep upstream CI workflows out of the manabot branch"
head=$(git rev-parse HEAD)
if [ "$cur_source" = fork ] && [ "$cur_version" = "$latest" ] && [ "$cur_commit" = "$head" ] && [ "${1:-}" != "--force" ]; then
  echo "[sync] already running v$latest at ${head:0:7}"
  python3 "$MANABOT/bin/push-fork.py" "$SRC" "$BRANCH" || true
  record result=up-to-date latestUpstream="$latest" commit="$head"
  exit 0
fi

record result=building latestUpstream="$latest" commit="$head"
asset="OpenBot-$latest-x86_64.AppImage"
url="https://github.com/nightly-labs/openbot/releases/download/v$latest/$asset"
sha=$(curl -fsSL "https://github.com/nightly-labs/openbot/releases/download/v$latest/SHA256SUMS-linux.txt" | awk -v a="$asset" '$2==a{print $1}')
[ -n "$sha" ] || { record result=error message="no checksum for $asset"; exit 1; }
if [ ! -x "$WORK/app/$latest/openbot" ]; then
  python3 - "$latest" "$url" "$sha" <<'PY' || { record result=error message="download of v$latest failed"; exit 1; }
import json, subprocess, sys
version, url, sha = sys.argv[1:4]
cfg = {"version": version, "url": url, "sha256": sha, "overlay": None}
path = f"/tmp/manabot/base-{version}.json"
json.dump(cfg, open(path, "w"))
subprocess.run(["python3", "/workspace/manabot/bin/prepare-app.py", path, f"/tmp/manabot/app/{version}"], check=True)
PY
fi
overlay="$MANABOT/overlay/$latest-${head:0:12}"
if ! bash "$MANABOT/bin/build-overlay.sh" "$SRC" "$latest" "$overlay"; then
  record result=build-failed latestUpstream="$latest" commit="$head" message="The fork did not build; see the sync log"
  python3 "$MANABOT/bin/notify.py" "ManaBot build failed" "Building the fork at v$latest failed. ManaBot keeps running v$cur_version."
  exit 1
fi

cp "$MANABOT/config/app.json" "$MANABOT/config/app.previous.json"
python3 - "$latest" "$url" "$sha" "$overlay/app.asar" "$head" <<'PY'
import json, sys
version, url, sha, overlay, commit = sys.argv[1:6]
json.dump({"version": version, "url": url, "sha256": sha, "overlay": overlay, "source": "fork", "forkCommit": commit},
          open("/workspace/manabot/config/app.json", "w"), indent=2)
PY
rm -rf "$WORK/app/$latest-fork"
python3 "$MANABOT/bin/prepare-app.py" "$MANABOT/config/app.json" "$WORK/app/$latest-fork" || { cp "$MANABOT/config/app.previous.json" "$MANABOT/config/app.json"; record result=error message="install failed"; exit 1; }
python3 - "$latest" <<'PY'
import json, sys
p = "/workspace/manabot/config/app.json"
c = json.load(open(p)); c["dir"] = f"/tmp/manabot/app/{sys.argv[1]}-fork"; json.dump(c, open(p, "w"), indent=2)
PY
# A restart ends every running agent turn, so wait until no agent is working (up to MANABOT_IDLE_WAIT seconds).
busy_turns() {
  python3 - "$MANABOT/home/.config/OpenBot/openbot.db" <<'PY' 2>/dev/null || echo 0
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=5)
print(db.execute("select count(*) from projection_threads where active_turn_id is not null").fetchone()[0])
PY
}
waited=0
idle_limit=${MANABOT_IDLE_WAIT:-1800}
while [ "$(busy_turns)" -gt 0 ] && [ "$waited" -lt "$idle_limit" ]; do
  [ "$waited" -eq 0 ] && { echo "[sync] agents are working; waiting before the restart"; record result=waiting-for-agents latestUpstream="$latest" commit="$head"; }
  sleep 15; waited=$((waited + 15))
done
[ "$waited" -ge "$idle_limit" ] && echo "[sync] agents still working after ${idle_limit}s; restarting anyway"
supervisorctl restart manabot-server >/dev/null
ok=0
for _ in $(seq 1 45); do
  sleep 4
  if curl -s --max-time 5 --unix-socket "$MANABOT/home/.run/control.sock" http://openbot/v1/status | grep -q "^version=$latest"; then ok=1; break; fi
done
if [ "$ok" != 1 ]; then
  echo "[sync] the new build did not answer; rolling back"
  cp "$MANABOT/config/app.previous.json" "$MANABOT/config/app.json"
  supervisorctl restart manabot-server >/dev/null
  record result=rolled-back latestUpstream="$latest" commit="$head" message="v$latest with the fork did not start; rolled back to v$cur_version"
  python3 "$MANABOT/bin/notify.py" "ManaBot update rolled back" "v$latest did not start. ManaBot runs v$cur_version again."
  exit 1
fi
find "$MANABOT/overlay" -mindepth 1 -maxdepth 1 -type d ! -path "$overlay" -exec rm -rf {} +
find "$WORK/app" -mindepth 1 -maxdepth 1 -type d ! -name "$latest" ! -name "$latest-fork" -exec rm -rf {} +
pushed=no
python3 "$MANABOT/bin/push-fork.py" "$SRC" "$BRANCH" && pushed=yes
record result=updated latestUpstream="$latest" commit="$head" version="$latest" pushed="$pushed"
[ "$cur_version" = "$latest" ] || python3 "$MANABOT/bin/notify.py" "ManaBot updated to OpenBot v$latest" "The Mana fork was merged, built and installed."
echo "[sync] done: v$latest at ${head:0:7}"
