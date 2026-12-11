#!/bin/bash
# Builds the ManaBot app overlay. Runs inside a throwaway container started by auto-update.sh (image = the current
# manabot image, user 1500, no access to ManaBot's data). /build holds src (git), cache + tools (bun), base/app.asar
# (the upstream app of the target version) and out (the result, read by the host).
# Usage: builder.sh build   (env TARGET_VERSION, FORK_HEAD)  -> /build/out/{app.asar,app.asar.unpacked,VERSION,COMMIT,FORK_HEAD,MERGED,docker/}
#        builder.sh push    (env MANABOT_GITHUB_API)          -> pushes /build/src HEAD to the fork's manabot branch
# Exit 0 ok, 3 merge conflict (message in /build/result.txt), other = failure.
set -euo pipefail
B=/build
FORK=https://github.com/nima1313/openbot.git
UPSTREAM=https://github.com/nightly-labs/openbot.git
BRANCH=manabot
export HOME=$B/home XDG_CACHE_HOME=$B/home/.cache BUN_INSTALL_CACHE_DIR=$B/cache
export ELECTRON_SKIP_BINARY_DOWNLOAD=1 PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 GIT_TERMINAL_PROMPT=0
mkdir -p "$HOME" "$B/cache" "$B/tools"
rm -f "$B/result.txt"
G() { git -C "$B/src" -c core.hooksPath=/dev/null -c user.name="ManaBot auto-update" -c user.email="manabot@users.noreply.github.com" "$@"; }

if [ "${1:-build}" = push ]; then
  python3 "$B/src/mana/sandbox/push-fork.py" "$B/src" "$BRANCH"
  exit $?
fi

: "${TARGET_VERSION:?}" "${FORK_HEAD:?}"
if [ ! -d "$B/src/.git" ]; then
  rm -rf "$B/src"
  git clone -q --filter=blob:none --no-checkout "$FORK" "$B/src"
  G remote add upstream "$UPSTREAM"
fi
G fetch -q origin "$BRANCH"
# "+": a re-published release moves its tag (OpenBot re-published v0.88.0 on rewritten history, Dec 2026)
G fetch -q --no-tags upstream "+refs/tags/v$TARGET_VERSION:refs/tags/v$TARGET_VERSION"
G checkout -q -f -B "$BRANCH" "$FORK_HEAD"
G clean -fdxq -e node_modules
merged=no
if ! G merge-base --is-ancestor "v$TARGET_VERSION" HEAD; then
  G merge --no-edit -q "v$TARGET_VERSION" >/dev/null 2>&1 || true
  if G ls-files -u | grep -q .; then
    conflicts=$(G diff --name-only --diff-filter=U)
    other=$(echo "$conflicts" | grep -v '^\.github/workflows/' || true)
    if [ -n "$other" ]; then
      G merge --abort
      echo "Merging OpenBot v$TARGET_VERSION into the fork conflicts in: $(echo $other)" > "$B/result.txt"
      exit 3
    fi
    echo "$conflicts" | (cd "$B/src" && xargs -r git rm -q --)
    G commit -q --no-edit
  fi
  merged=yes
fi
if [ -d "$B/src/.github/workflows" ]; then
  G rm -r -q .github/workflows && G commit -q -m "Keep upstream CI workflows out of the manabot branch" && merged=yes
fi
head=$(G rev-parse HEAD)
echo "[builder] OpenBot v$TARGET_VERSION, fork ${FORK_HEAD:0:7}, building ${head:0:7} (merged upstream: $merged)"

cd "$B/src"
want=$(python3 -c 'import json;print(json.load(open("package.json"))["packageManager"].split("@")[1])')
BUN=$B/tools/bun-$want
if [ ! -x "$BUN/bin/bun" ]; then
  curl -fsSL https://bun.sh/install | BUN_INSTALL=$BUN bash -s "bun-v$want" >/dev/null
fi
export PATH=$BUN/bin:$PATH
echo "[builder] bun $(bun --version): installing dependencies"
ok=0
for t in 1 2 3; do  # a download through the proxy sometimes hangs: retry
  timeout 900 bun install --frozen-lockfile > "$B/bun-install.log" 2>&1 && { ok=1; break; }
  echo "[builder] bun install attempt $t failed"
done
[ $ok = 1 ] || { tail -30 "$B/bun-install.log"; exit 1; }
echo "[builder] building"
rm -rf out
timeout 1800 bun run build > "$B/bun-build.log" 2>&1 || { tail -40 "$B/bun-build.log"; exit 1; }

[ -f "$B/base/app.asar" ] || { echo "[builder] base app missing"; exit 1; }
ASAR="bun x @electron/asar@4"
rm -rf "$B/stage" "$B/out.tmp" && mkdir -p "$B/stage" "$B/out.tmp/docker"
$ASAR extract "$B/base/app.asar" "$B/stage/app"
rm -rf "$B/stage/app/out" && cp -a "$B/src/out" "$B/stage/app/out"
$ASAR pack "$B/stage/app" "$B/out.tmp/app.asar" \
  --unpack "{agent-database-host.js,voice-transcription-host.js,voice-speech-host.js,process-launcher-host.js,*.node}" \
  --unpack-dir "{node_modules/effect,node_modules/@koromix/koffi-*,node_modules/@lydell/node-pty*}"
rm -rf "$B/stage"
cp mana/server/docker/Dockerfile mana/server/docker/entry.sh "$B/out.tmp/docker/"
echo "$TARGET_VERSION" > "$B/out.tmp/VERSION"
echo "$head" > "$B/out.tmp/COMMIT"
echo "$FORK_HEAD" > "$B/out.tmp/FORK_HEAD"
echo "$merged" > "$B/out.tmp/MERGED"
rm -rf "$B/out" && mv "$B/out.tmp" "$B/out"
du -sh "$B/out"/app.asar*
echo "[builder] overlay ready"
