# ManaBot: OpenBot for Mana

ManaBot is a fork of [OpenBot](https://github.com/nightly-labs/openbot) that runs as a server inside a
[Mana](https://mana.space) sandbox and uses Mana's models. No model provider account or API key is
needed: every agent talks to a small gateway that forwards to Mana's model router, and Mana credits pay
for the calls. The OpenBot UI stays the same: use the OpenBot desktop app or `openbot.run/app`, and pick
the server named in the Mana app.

Personal, noncommercial use under the [PolyForm Noncommercial License 1.0.0](../LICENSE), like upstream.

## How it fits together

```
Mana workspace                      Mana sandbox (always on)
apps/manabot  ── ingress ──▶  manabot-control (control/control.py)
 (Mana app)                        │  status, sign-in, logs, restart, update
                                   ▼
                        OpenBot server (Electron, headless, Xvfb)
                          agents ── Pi harness ── custom endpoint "mana"
                                                      │
                                                      ▼
                                   manabot-gateway (gateway/gateway.py) on 127.0.0.1
                                     GPT    /v1/chat/completions ─▶ Mana router (OpenAI)
                                     Claude /v1/messages ─▶ Mana router (Anthropic, as sent)
```

- `gateway/gateway.py`: OpenAI-compatible `/v1/models` and `/v1/chat/completions`, plus Anthropic
  `/v1/messages`. GPT models pass through. Claude models sent to `/v1/messages` pass through untouched;
  Claude models sent to `/v1/chat/completions` (OpenCode, or Pi without the extension below) are
  translated, with streaming, tools, images, prompt caching, effort, and thinking blocks kept across tool
  calls. GPT models run tool turns without reasoning: OpenAI allows function tools with reasoning only on
  `/v1/responses`, which Mana's router does not offer (so GPT models that always reason, such as
  gpt-6.x Astra, are not offered). Gemini models (3.1 Pro, 3.8 Flash, 3.5 Flash Lite) are translated to
  Google's `generateContent`/`streamGenerateContent`, with tools, images, thinking levels and thought
  signatures kept across tool calls. A model shows in `/v1/models` only while some account holds its router
  pass; Gemini needs `router:gemini`, which helpers mint once the hub lists `gemini` in `HUB_ROUTER_PROVIDERS`.
- `pi/manabot-claude.js`: a global Pi extension. OpenBot registers every custom endpoint with Pi as
  OpenAI Chat Completions; Pi loads global extensions after OpenBot's, so this one re-registers the `mana`
  provider with Claude models on `anthropic-messages` (adaptive thinking, signed thinking blocks, cache
  markers, all native). GPT models keep OpenBot's registration. When OpenBot's endpoint data looks
  different, it does nothing and Claude falls back to the translation.
- `sandbox/run-server.sh`: starts OpenBot like the upstream Docker image does (`resources/hosting/openbot-container`),
  with `--no-sandbox`: the Mana sandbox has no user namespaces, and the sandbox itself is the boundary.
- `sandbox/seed-config.py`: before each start, adds the `mana` custom endpoint (Pi harness), installs
  `pi/manabot-claude.js` in `~/.pi/agent/extensions/`, and, on the first start, makes
  `mana/claude-sonnet-5-5` the default model and marks onboarding done.
- `sandbox/prepare-app.py`: downloads the upstream release AppImage, checks its SHA-256, extracts it,
  and copies the fork's `app.asar` over it.
- `sandbox/build-overlay.sh`: builds this fork (`bun install`, `bun run build`) and packs `out/` into the
  release's `app.asar`. A build of an unchanged release tag is byte-identical to the release's `out/`.
- `sandbox/sync.sh`: follows upstream releases (see below).
- `control/control.py`: the API behind the Mana app. Only the workspace owner can call it.
- `app/manabot.jsx`: the Mana app (a `user_div`).

## Code changes outside `mana/`

Kept as small as possible, so that upstream releases merge without conflicts:

- `src/main/mana-edition.ts` and one call in `src/main/application-services.ts`: at start, download the
  runtime (Pi or OpenCode) of each saved custom endpoint, so a seeded endpoint works with no click.
- `src/main/mana/` (new files), `surfaceServerUiBlock`/`closeServerUiBlock` in `src/backend/agent/attention-registry.ts`,
  three small methods in `src/backend/agent-service.ts`, one call in `src/main/application-services.ts`, and the
  `mana_studio` tool (one definition line in `src/backend/openbot-tools.ts`, one dispatch call in
  `src/backend/agent/openbot-tool-router.ts`): the Mana Studio bridge below.
- `src/backend/pi-mcp.ts`: Pi's MCP extension inlines header and env values instead of leaving them in
  `OPENBOT_PI_MCP_VALUE_*` variables, which every command an agent ran inherited (bridge tokens included).
  Drop this change once upstream fixes it.
- `.github/workflows/` is removed on this branch, so upstream CI does not run in the fork.

## Mana Studio bridge (native cards and wake-ups)

`src/main/mana/` runs inside the ManaBot server (only when `OPENBOT_MANA_GATEWAY_URL` is set and the hub key exists;
`MANABOT_STUDIO_BRIDGE=off` turns it off). It watches Mana Studio in every account through the hub, with no agent or
model in between:

- **Permission cards** (Mana Terminal) and **Studio questions / decision pages** of a session an agent owns show as
  OpenBot cards in that agent's chat (`postServerCard`, a small hook in `attention-registry.ts`). Only the server owner
  or an admin can approve; the press goes straight to Mana (`mana/studio/bridge_remote.py answer-card|answer-ask`).
  A card with no session (an agent's own Mana Terminal command) goes to the account's agent ("Mana: Nima", ...).
  Sessions Nima runs himself in Studio are left alone.
- **Wake-ups**: when an owned session finishes or needs a human, the owner's routine "Mana Studio events" (made on
  first use, paused, never scheduled) runs with the event.
- **Built-in tool `mana_studio`** (`src/backend/agent/mana-studio-tool.ts`, work in `src/main/mana/studio-tool.ts`):
  projects, start, send, status, stop, list, link, move. Start picks the account with the most credits (the model
  gateway's order) and the project with the same name and machine there; messages show under the calling agent's
  own name; only the starting agent may send, stop or move (OpenBot knows the caller); a 24 h query budget per
  agent (`home/OpenBot/Shared/studio/budgets.json`). Owners and accounts: `/workspace/manabot/mana-bridge/owners.json`
  (`session-accounts.json` of the older crew tool is kept in step).
- `mana/studio/bridge_remote.py` is bundled into the app and uploaded to `/workspace/.manabot-bridge/` in each account.
- State and switches in `/workspace/manabot/mana-bridge/`: `mode` (`live`; anything else = shadow, only logs),
  `PAUSED`, `state.json`, `bridge.log`. Tests: `src/main/mana/studio-bridge.test.ts`, `scripts/mana-server-cards-e2e.ts`.

## Staying up to date

The `manabot` branch is upstream's latest **release tag** plus the commits above. `sandbox/sync.sh` runs
from a scheduled OpenBot routine on the ManaBot server itself (its check script starts the sync in the
background, so nothing depends on a laptop), from the Mana task, or from the app's "Update now" button:

1. Read the latest upstream release.
2. Push local commits on `manabot` that the fork does not have yet; if that fails, stop and notify instead
   of dropping them.
3. Merge the release tag into `manabot`. A conflict only in `.github/workflows/` is resolved by keeping the
   files deleted; any other conflict stops the sync, notifies, and keeps the running version.
4. Build the fork and pack it over that release's AppImage.
5. Install the fork's `mana/` pieces (scripts, gateway, control API, Pi extension) in `/workspace/manabot`.
6. Wait until no agent is in a turn (up to `MANABOT_IDLE_WAIT` seconds, default 1800), since a restart
   cuts off running turns. Then restart the changed daemons and the server and wait for it to report the
   new version; roll back if it does not.
7. Push `manabot` to the fork: with the GitHub account connected in Mana when the sync runs in a Mana chat
   or task, otherwise through the gateway's GitHub connection (REST git data API). Both need the Mana
   GitHub app to have access to the fork.

Release tags are used instead of `main` because the base AppImage (native modules, Electron) must match
the JavaScript bundle, and because OpenBot migrations are irreversible.

## Install in a new Mana sandbox

```sh
bash mana/sandbox/install.sh
```

Then open the ManaBot app in Mana and sign the server in with your OpenBot account email.
