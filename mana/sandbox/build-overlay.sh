#!/bin/bash
# Builds the ManaBot fork's JavaScript bundle and packs it over the upstream release's app.asar.
# Usage: build-overlay.sh <src-dir> <release-version> <output-dir>
set -euo pipefail
SRC=$1 VERSION=$2 OUT=$3
WORK=/tmp/manabot
export HOME=$WORK/buildhome XDG_CACHE_HOME=$WORK/buildhome/.cache BUN_INSTALL_CACHE_DIR=$WORK/cache/bun
export ELECTRON_SKIP_BINARY_DOWNLOAD=1 PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
mkdir -p "$HOME" "$XDG_CACHE_HOME" "$BUN_INSTALL_CACHE_DIR"
export PATH=$WORK/tools/bun/bin:$PATH
want=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["packageManager"].split("@")[1])' "$SRC/package.json")
if ! command -v bun >/dev/null || [ "$(bun --version)" != "$want" ]; then
  curl -fsSL https://bun.sh/install | BUN_INSTALL=$WORK/tools/bun bash -s "bun-v$want" >/dev/null
fi
cd "$SRC"
echo "[build] bun $(bun --version), installing dependencies"
bun install --frozen-lockfile >"$WORK/bun-install.log" 2>&1 || { tail -30 "$WORK/bun-install.log"; exit 1; }
echo "[build] building the Electron bundle"
rm -rf out
bun run build >"$WORK/bun-build.log" 2>&1 || { tail -40 "$WORK/bun-build.log"; exit 1; }
BASE="$WORK/app/$VERSION"
[ -f "$BASE/resources/app.asar" ] || { echo "[build] base app $BASE is missing"; exit 1; }
STAGE="$WORK/stage-$VERSION"
rm -rf "$STAGE" && mkdir -p "$STAGE"
ASAR="npx --yes @electron/asar@4"
$ASAR extract "$BASE/resources/app.asar" "$STAGE/app"
rm -rf "$STAGE/app/out" && cp -a "$SRC/out" "$STAGE/app/out"
mkdir -p "$OUT.tmp"
$ASAR pack "$STAGE/app" "$OUT.tmp/app.asar" \
  --unpack "{agent-database-host.js,voice-transcription-host.js,voice-speech-host.js,process-launcher-host.js,*.node}" \
  --unpack-dir "{node_modules/effect,node_modules/@koromix/koffi-*,node_modules/@lydell/node-pty*}"
rm -rf "$OUT" && mv "$OUT.tmp" "$OUT"
rm -rf "$STAGE"
du -sh "$OUT"/*
echo "[build] overlay ready in $OUT"
