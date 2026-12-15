import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import type { UiBlockSpec } from "@openbot/contracts/ui-blocks";
import { z } from "zod";
import REMOTE_SOURCE from "../../../mana/studio/bridge_remote.py?raw";
import { CAPTAIN_ACTS, jevAsk, STUDIO_TURN } from "./jev";
import type { ManaHub } from "./mana-hub";
import {
  ASK_NO,
  ASK_SEND,
  ASK_YES,
  blockIdFor,
  CARD_APPROVE,
  CARD_REJECT,
  decisionCardSpec,
  permissionCardSpec,
  questionCardSpec,
  readCardAnswer,
  studioAskSchema,
  studioCardSchema,
} from "./studio-cards";

/**
 * ManaBot: Mana Studio, natively. Watches Studio in every Mana account and, with no model turn in between:
 * - shows Mana Terminal permission cards and Studio questions as cards in the chat of the agent that owns the session
 *   (a card with no session goes to that account's own agent, e.g. "Mana: Nima"); Nima's press goes straight to Mana;
 * - wakes the owning agent through its "Mana Studio events" routine when its session finishes or needs a human.
 * Sessions Nima runs himself in Studio are left alone (their cards and questions stay in Studio).
 *
 * Files (in MANABOT_HOME, default /workspace/manabot): mana-bridge/state.json (what was seen and shown),
 * mana-bridge/mode ("live", or "shadow" = only log; the default is shadow), mana-bridge/PAUSED (stop),
 * mana-bridge/bridge.log. Session routing: home/OpenBot/Shared/studio/session-accounts.json (default nima).
 */

export const MANA_ACCOUNTS = ["nima", "nima2", "sajad", "sajad2"] as const;
export type ManaAccount = (typeof MANA_ACCOUNTS)[number];
export const ACCOUNT_AGENT_NAMES: Record<ManaAccount, string> = {
  nima: "Mana: Nima",
  nima2: "Mana: Nima 2",
  sajad: "Mana: Sajad",
  sajad2: "Mana: Sajad 2",
};
export const EVENTS_ROUTINE_NAME = "Mana Studio events";
const EVENTS_ROUTINE_INSTRUCTION = [
  "A Mana Studio session you own changed. OpenBot's Mana bridge sent this; no agent relayed it.",
  "Read the event below. finished: the event carries the session's result (summary, receipt and its last message);",
  "report it to Nima the way your task asked, or continue your plan. Call mana_studio status only when something you",
  "need is not in the event (it also carries the session's open todos, model and effort). needs-attention: tell Nima",
  "what the session needs, in one or two lines. approval: Nima answered your model or effort card; the event says",
  "whether the call ran and its result.",
  "Questions and permission cards for Nima already show as cards in your chat: never answer them yourself.",
  "Do not poll or sleep; you are woken again when something changes.",
].join(" ");
const REMOTE_DIR = "/workspace/.manabot-bridge";
const WATCH_SECONDS = 240;
const STUCK_MS = 15 * 60_000;
/**
 * Cost (14 Dec 2026, nima2 spent $18 in 32 h; 325 wakes, most for nothing): a wake waits until the session has kept the
 * same state for SETTLE_MS (a question card that follows "blocked" a few seconds later makes it moot; a new turn
 * replaces a "finished" with a newer result), and one session wakes its owner at most once per GAP_MS. A change never
 * waits longer than MAX_WAIT_MS.
 */
const SETTLE_MS = 2 * 60_000;
/** Jev must be this sure that the captain would do nothing before a wake is dropped (replay of 13-14 Dec). */
const JEV_SKIP_AT = 0.9;
const GAP_MS = 10 * 60_000;
const MAX_WAIT_MS = 30 * 60_000;
/** An answered question is never shown again for this long, even when Studio reports it once more. */
const ANSWERED_KEEP_MS = 24 * 60 * 60_000;

export interface BridgeAgent {
  id: string;
  name: string;
}

export interface ServerCard {
  blockId: string;
  spec: UiBlockSpec;
  confirmed?: { actionId: string; run: () => Promise<Record<string, string>> };
}

export interface StudioBridgeHost {
  agents(): BridgeAgent[];
  postCard(agentId: string, key: string, card: ServerCard, respond: (result: unknown) => void): boolean;
  closeCard(key: string, outcome: string): void;
  wake(agentId: string, routineName: string, instruction: string, payload: string): Promise<void>;
}

const sessionStateSchema = z.object({
  title: z.string().nullish(),
  status: z.string().nullish(),
  summary: z.string().nullish(),
  starter: z.string().nullish(),
  updatedAt: z.number().nullish(),
  createdAt: z.number().nullish(),
  archived: z.boolean().optional(),
  receipt: z.string().nullish(),
  work: z
    .object({
      state: z.string().nullish(),
      active: z.number().nullish(),
      agents: z.number().nullish(),
      jobs: z.number().nullish(),
      approvals: z.number().nullish(),
      /** Quiet jobs (Studio 1.0.6) whose result is still to come: "finished" waits for them. */
      pendingResults: z.number().nullish(),
    })
    .optional(),
  todos: z
    .array(z.object({ content: z.string().catch(""), status: z.string().nullish() }))
    .nullish()
    .catch(null),
  model: z.string().nullish(),
  effort: z.string().nullish(),
  lastQuiet: z.record(z.string(), z.unknown()).nullish().catch(null),
});
export type SessionState = z.infer<typeof sessionStateSchema>;

/** What bridge_remote.py watch prints (one account). Unknown fields are dropped; a bad item fails the whole read. */
export const snapshotSchema = z.object({
  sig: z.string().catch("-"),
  cards: z.array(studioCardSchema).catch([]),
  asks: z.array(studioAskSchema).catch([]),
  sessions: z.record(z.string(), sessionStateSchema).catch({}),
  owners: z.record(z.string(), z.array(z.string())).catch({}),
  /** Studio's "does this green job result need a model turn?" questions (asked only of a live bridge). */
  jev: z
    .array(
      z.object({
        id: z.string(),
        session: z.string().catch(""),
        result: z.string().catch(""),
        sessionTitle: z.string().catch(""),
        sessionStatus: z.string().catch(""),
        sessionSummary: z.string().catch(""),
      }),
    )
    .optional()
    .catch(undefined),
});
export type Snapshot = z.infer<typeof snapshotSchema>;

const remoteResultSchema = z.looseObject({
  result: z.string().optional(),
  error: z.string().optional(),
  detail: z.string().optional(),
});
type RemoteResult = z.infer<typeof remoteResultSchema>;

const routingSchema = z.record(z.string(), z.string());

/** Sessions started or watched through the mana_studio tool: who owns them and where they run. */
const ownerSchema = z.object({
  agentId: z.string(),
  agent: z.string(),
  account: z.enum(MANA_ACCOUNTS),
  title: z.string().optional(),
  project: z.string().optional(),
  createdAt: z.number().optional(),
  linked: z.array(z.string()).optional(),
  /** The model and effort mana_studio last set (start, set_model, handoff or a Jev pick on send). */
  model: z.string().optional(),
  effort: z.string().optional(),
});
export type SessionOwner = z.infer<typeof ownerSchema>;
const ownersSchema = z.record(z.string(), ownerSchema);
export type SessionOwners = z.infer<typeof ownersSchema>;

const shownSchema = z.object({
  key: z.string(),
  account: z.enum(MANA_ACCOUNTS),
  agentId: z.string(),
  kind: z.enum(["card", "ask"]),
  id: z.string(),
  at: z.number(),
  live: z.boolean(),
  answered: z.boolean().optional(),
});

const bridgeStateSchema = z.object({
  boot: z.number().catch(0),
  /** Per session: the fingerprint (receipt, summary) of the last finished state it woke its owner for. */
  finished: z.record(z.string(), z.union([z.number(), z.string()])).catch({}),
  attention: z.record(z.string(), z.string()).catch({}),
  shown: z.record(z.string(), shownSchema).catch({}),
  /** Per session: a wake that waits to settle (see SETTLE_MS) and when the session last woke its owner. */
  pending: z
    .record(
      z.string(),
      z.object({
        event: z.enum(["finished", "needs-attention"]),
        mark: z.string(),
        since: z.number(),
        first: z.number(),
      }),
    )
    .catch({}),
  lastWake: z.record(z.string(), z.number()).catch({}),
  /** Per session: the last event its owner saw or Jev judged (for Jev's "repeats what it saw"). */
  told: z.record(z.string(), z.string()).catch({}),
  /** Ask id -> when it was answered here; kept ANSWERED_KEEP_MS and across restarts. */
  answeredAsks: z.record(z.string(), z.number()).catch({}),
});
type BridgeState = z.infer<typeof bridgeStateSchema>;

export interface StudioBridgeOptions {
  hub: ManaHub;
  host: StudioBridgeHost;
  home?: string;
  log?: (line: string) => void;
  now?: () => number;
  /** P(the captain will do nothing with this event), or null when unknown. Default: Jev (jev.ts). */
  nothingChance?: (state: Record<string, string>) => Promise<number | null>;
  /** P(a Studio session will do nothing with a green job result), or null. Default: Jev (STUDIO_TURN in jev.ts). */
  studioTurnNothing?: (state: Record<string, string>) => Promise<number | null>;
}

const statusResultSchema = z.object({
  ok: z.boolean().catch(false),
  receipt: z.unknown().optional(),
  receiptMissing: z.boolean().catch(false),
  waitingForApproval: z.boolean().catch(false),
  work: z.record(z.string(), z.unknown()).catch({}),
  recent: z.array(z.object({ text: z.string().catch("") })).catch([]),
});

interface SessionResult {
  receipt: unknown;
  receiptMissing: boolean;
  waitingForApproval: boolean;
  work: z.infer<typeof statusResultSchema>["work"];
  lastMessage?: string;
}

const FINISHED = new Set(["idle", "review", "done"]);

/** Short stable hash of a text (FNV-1a), for change marks kept in state.json. */
function hashText(text: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < text.length; i += 1) h = Math.imul(h ^ text.charCodeAt(i), 0x01000193) >>> 0;
  return h.toString(36);
}

/** A finished session wakes its owner once per (receipt, summary): review -> idle with nothing new is no news. */
function finishedPrint(state: SessionState): string {
  // No summary (15 Dec: 12 of 22 sessions ended idle without one): the turn's last write marks the result.
  if (!state.summary && !state.receipt) return `|t${state.updatedAt ?? 0}`;
  return `${state.receipt ?? ""}|${hashText(state.summary ?? "")}`;
}
/** A turn that ended without writing a summary still finished, once it ran this long and is recent. */
const NO_SUMMARY_MIN_MS = 60_000;
const NO_SUMMARY_MAX_AGE_MS = 24 * 60 * 60_000;
const NEEDS_YOU = new Set(["needs-you", "blocked"]);

export class StudioBridge {
  readonly #hub: ManaHub;
  readonly #host: StudioBridgeHost;
  readonly #dir: string;
  readonly #routing: string;
  readonly #ownersFile: string;
  readonly #seen = new Map<string, SessionState & { account: ManaAccount; owners: string[] }>();
  readonly #now: () => number;
  readonly #log: (line: string) => void;
  readonly #nothingChance: (state: Record<string, string>) => Promise<number | null>;
  readonly #studioTurnNothing: (state: Record<string, string>) => Promise<number | null>;
  /** Studio Jev questions already taken (answered or being answered) by this process. */
  readonly #jevTaken = new Set<string>();
  readonly #uploaded = new Map<ManaAccount, string>();
  readonly #remoteHash = createHash("sha1").update(REMOTE_SOURCE).digest("hex").slice(0, 12);
  #state: BridgeState;
  #stopped = false;

  constructor(options: StudioBridgeOptions) {
    const home = options.home ?? process.env.MANABOT_HOME ?? "/workspace/manabot";
    this.#hub = options.hub;
    this.#host = options.host;
    this.#dir = join(home, "mana-bridge");
    this.#routing = join(home, "home/OpenBot/Shared/studio/session-accounts.json");
    this.#ownersFile = join(this.#dir, "owners.json");
    this.#now = options.now ?? Date.now;
    this.#nothingChance =
      options.nothingChance ?? (async (state) => (await jevAsk(home, state, CAPTAIN_ACTS))?.nothing ?? null);
    this.#studioTurnNothing =
      options.studioTurnNothing ?? (async (state) => (await jevAsk(home, state, STUDIO_TURN))?.nothing ?? null);
    mkdirSync(this.#dir, { recursive: true });
    const file = join(this.#dir, "bridge.log");
    this.#log =
      options.log ??
      ((line) => {
        try {
          writeFileSync(file, `${new Date().toISOString()} ${line}\n`, { flag: "a" });
        } catch {}
      });
    this.#state = this.#load();
    // Cards from an earlier start were expired by OpenBot's restart recovery: show the ones still waiting again.
    this.#state.boot = this.#now();
    this.#state.shown = {};
    this.#save();
  }

  get live(): boolean {
    try {
      return readFileSync(join(this.#dir, "mode"), "utf8").trim() === "live";
    } catch {
      return false;
    }
  }

  get paused(): boolean {
    return existsSync(join(this.#dir, "PAUSED"));
  }

  start(): void {
    this.#log(`start (remote ${this.#remoteHash}, ${this.live ? "live" : "shadow"})`);
    for (const account of MANA_ACCOUNTS) void this.#loop(account);
  }

  stop(): void {
    this.#stopped = true;
  }

  async #loop(account: ManaAccount): Promise<void> {
    let since = "-";
    let failures = 0;
    while (!this.#stopped) {
      if (this.paused) {
        await sleep(15_000);
        continue;
      }
      try {
        const snap = await this.watch(account, since);
        since = snap.sig;
        failures = 0;
        await this.handle(account, snap);
      } catch (error) {
        failures += 1;
        this.#log(`${account}: ${error instanceof Error ? error.message : String(error)}`.slice(0, 400));
        if (failures > 2) this.#uploaded.delete(account);
        await sleep(Math.min(15_000 * failures, 120_000));
      }
    }
  }

  async #remote(account: ManaAccount, command: string, args: unknown, timeoutSeconds: number): Promise<unknown> {
    await this.#ensureRemote(account);
    const arg = Buffer.from(JSON.stringify(args)).toString("base64");
    const result = await this.#hub.shell(
      account,
      `cd /workspace && .venv/bin/python ${REMOTE_DIR}/bridge_remote.py ${command} ${arg}`,
      timeoutSeconds,
    );
    const line = result.stdout
      .split("\n")
      .reverse()
      .find((candidate) => candidate.startsWith("{"));
    if (!line) {
      this.#uploaded.delete(account);
      throw new Error(`${command}: no answer (${result.code}) ${result.stderr.slice(-300)}`);
    }
    return JSON.parse(line);
  }

  async #run(account: ManaAccount, command: string, args: unknown, timeoutSeconds: number): Promise<RemoteResult> {
    return remoteResultSchema.parse(await this.#remote(account, command, args, timeoutSeconds));
  }

  /** Run a bridge_remote.py command in an account (the mana_studio tool); the caller parses the answer. */
  remote(account: ManaAccount, command: string, args: unknown, timeoutSeconds = 180): Promise<unknown> {
    return this.#remote(account, command, args, timeoutSeconds);
  }

  async #ensureRemote(account: ManaAccount): Promise<void> {
    if (this.#uploaded.get(account) === this.#remoteHash) return;
    const file = `${REMOTE_DIR}/bridge_remote.py`;
    const check = await this.#hub.shell(account, `cat ${REMOTE_DIR}/version 2>/dev/null`, 60);
    if (check.stdout.trim() !== this.#remoteHash) {
      const body = Buffer.from(REMOTE_SOURCE).toString("base64");
      const put = await this.#hub.shell(
        account,
        `mkdir -p ${REMOTE_DIR} && echo ${body} | base64 -d > ${file}.tmp && mv ${file}.tmp ${file} && echo ${this.#remoteHash} > ${REMOTE_DIR}/version && echo ok`,
        60,
      );
      if (!put.stdout.includes("ok")) throw new Error(`upload failed: ${put.stderr.slice(-200)}`);
      this.#log(`${account}: bridge ${this.#remoteHash} uploaded`);
    }
    this.#uploaded.set(account, this.#remoteHash);
  }

  async watch(account: ManaAccount, since: string): Promise<Snapshot> {
    const routed = Object.entries(this.routing())
      .filter(([, value]) => value === account)
      .map(([sid]) => sid);
    const owners = Object.fromEntries(
      Object.entries(this.owners()).map(([sid, owner]) => [sid, [owner.agent, ...(owner.linked ?? [])]]),
    );
    const snap = await this.#remote(
      account,
      "watch",
      { since, max: WATCH_SECONDS, sessions: routed, owners, ...(this.live ? { jev: true } : {}) },
      WATCH_SECONDS + 90,
    );
    return snapshotSchema.parse(snap);
  }

  /** Session -> account: the tool's own record first, then the router file of earlier versions; default nima. */
  routing(): Record<string, string> {
    let legacy: Record<string, string> = {};
    try {
      legacy = routingSchema.parse(JSON.parse(readFileSync(this.#routing, "utf8")));
    } catch {}
    const own = Object.fromEntries(Object.entries(this.owners()).map(([sid, owner]) => [sid, owner.account]));
    return { ...legacy, ...own };
  }

  accountOf(sid: string): ManaAccount {
    const account = this.routing()[sid];
    return MANA_ACCOUNTS.find((candidate) => candidate === account) ?? "nima";
  }

  owners(): SessionOwners {
    try {
      return ownersSchema.parse(JSON.parse(readFileSync(this.#ownersFile, "utf8")));
    } catch {
      return {};
    }
  }

  /** Change the owners record; the legacy router file follows, so studio.py users keep the same account. */
  updateOwners(change: (owners: SessionOwners) => void): SessionOwners {
    const owners = this.owners();
    change(owners);
    writeFileSync(`${this.#ownersFile}.tmp`, JSON.stringify(owners, null, 1));
    renameSync(`${this.#ownersFile}.tmp`, this.#ownersFile);
    try {
      let legacy: Record<string, string> = {};
      try {
        legacy = routingSchema.parse(JSON.parse(readFileSync(this.#routing, "utf8")));
      } catch {}
      for (const [sid, owner] of Object.entries(owners))
        if (owner.account !== "nima" || legacy[sid]) legacy[sid] = owner.account;
      writeFileSync(`${this.#routing}.tmp`, JSON.stringify(legacy, null, 1));
      renameSync(`${this.#routing}.tmp`, this.#routing);
    } catch {}
    return owners;
  }

  /** What the last watch saw of a session (where it runs): state, starter, agent names linked to it. */
  seen(sid: string): (SessionState & { account: ManaAccount; owners: string[] }) | undefined {
    return this.#seen.get(sid);
  }

  seenSessions(): [string, SessionState & { account: ManaAccount; owners: string[] }][] {
    return [...this.#seen.entries()];
  }

  #agentFor(names: readonly string[] | undefined): BridgeAgent | null {
    if (!names?.length) return null;
    const agents = this.#host.agents();
    for (const name of names) {
      const found = agents.find((agent) => agent.name === name);
      if (found) return found;
    }
    return null;
  }

  async handle(account: ManaAccount, snap: Snapshot): Promise<void> {
    const live = this.live;
    const routing = this.routing();
    const seenKeys = new Set<string>();

    if (live)
      for (const question of snap.jev ?? []) {
        const key = `${account}:${question.id}`;
        if (this.#jevTaken.has(key)) continue;
        if (this.#jevTaken.size > 2000) this.#jevTaken.clear();
        this.#jevTaken.add(key);
        void this.#answerStudioTurn(account, question);
      }

    for (const card of snap.cards) {
      const key = `card:${account}:${card.card}`;
      seenKeys.add(key);
      if (this.#done(key, live)) continue;
      // A session with no agent = Nima's own Studio session: the card stays in Studio. No session = an agent's own
      // command through Mana Terminal: the account's agent shows it.
      const agent = card.session ? this.#agentFor(card.owners) : this.#agentFor([ACCOUNT_AGENT_NAMES[account]]);
      if (!agent) continue;
      if (card.expiresAt && card.expiresAt - this.#now() < 30_000) continue;
      const spec = permissionCardSpec(card, account);
      if (!spec) continue;
      this.#log(
        `${account}: card ${card.card} (${card.session ?? "no session"}) -> ${agent.name}${live ? "" : " [shadow]"}`,
      );
      if (!live) {
        this.#state.shown[key] = {
          key,
          account,
          agentId: agent.id,
          kind: "card",
          id: card.card,
          at: this.#now(),
          live,
        };
        continue;
      }
      const answer = (decision: string) => this.#run(account, "answer-card", { card: card.card, decision }, 120);
      const posted = this.#host.postCard(
        agent.id,
        `${key}:${this.#state.boot}`,
        {
          blockId: blockIdFor("mana-card", card.card),
          spec,
          confirmed: {
            actionId: CARD_APPROVE,
            run: async () => {
              const result = await answer("approve");
              this.#log(`${account}: card ${card.card} approve -> ${String(result.result ?? "")}`);
              if (result.result === "error") throw new Error(`Mana did not take the answer: ${result.error ?? ""}`);
              this.#markAnswered(key);
              return { result: String(result.result ?? "") };
            },
          },
        },
        (result) => {
          const read = readCardAnswer(result);
          if (read?.actionId !== CARD_REJECT) return;
          this.#markAnswered(key);
          answer("reject").then(
            (done) => this.#log(`${account}: card ${card.card} reject -> ${String(done.result ?? "")}`),
            (error: unknown) => this.#log(`${account}: card ${card.card} reject failed: ${String(error)}`),
          );
        },
      );
      if (posted)
        this.#state.shown[key] = {
          key,
          account,
          agentId: agent.id,
          kind: "card",
          id: card.card,
          at: this.#now(),
          live,
        };
    }

    for (const ask of snap.asks) {
      const key = `ask:${ask.ask}`;
      seenKeys.add(key);
      if (this.#done(key, live)) continue;
      const answeredAt = this.#state.answeredAsks?.[ask.ask];
      if (answeredAt !== undefined && this.#now() - answeredAt < ANSWERED_KEEP_MS) continue;
      const agent = this.#agentFor(ask.owners);
      if (!agent) continue;
      const decision = ask.kind === "decision" ? decisionCardSpec(ask) : null;
      const spec = decision ? decision.spec : questionCardSpec(ask, account);
      if (!spec) continue;
      this.#log(`${account}: ask ${ask.ask} (${ask.session}, ${ask.kind}) -> ${agent.name}${live ? "" : " [shadow]"}`);
      if (!live) {
        this.#state.shown[key] = { key, account, agentId: agent.id, kind: "ask", id: ask.ask, at: this.#now(), live };
        continue;
      }
      const relay = (action: string, text: string, values: Record<string, string | string[]>) =>
        this.#run(account, "answer-ask", { ask: ask.ask, session: ask.session, action, text, values }, 150);
      const primary = decision ? ASK_SEND : ASK_YES;
      const posted = this.#host.postCard(
        agent.id,
        `${key}:${this.#state.boot}`,
        {
          blockId: blockIdFor("mana-ask", ask.ask),
          spec,
          confirmed: {
            actionId: primary,
            run: async () => {
              const result = await relay(decision ? "send" : ASK_YES, "", {});
              this.#log(`${account}: ask ${ask.ask} ${primary} -> ${String(result.result ?? "")}`);
              if (result.result === "error" || result.result === "refused")
                throw new Error(`Studio did not take the answer: ${result.detail ?? ""}`);
              this.#markAnswered(key);
              return { result: String(result.result ?? "") };
            },
          },
        },
        (result) => {
          const read = readCardAnswer(result);
          if (!read || read.actionId === primary) return;
          const action = read.actionId === ASK_NO ? "reject" : read.actionId === "_text" ? "_text" : null;
          if (!action) return;
          this.#markAnswered(key);
          relay(action, read.text, {}).then(
            (done) => this.#log(`${account}: ask ${ask.ask} ${action} -> ${String(done.result ?? "")}`),
            (error: unknown) => this.#log(`${account}: ask ${ask.ask} ${action} failed: ${String(error)}`),
          );
        },
      );
      if (posted)
        this.#state.shown[key] = { key, account, agentId: agent.id, kind: "ask", id: ask.ask, at: this.#now(), live };
    }

    // Cards and questions of this account that no longer wait: close them in chat.
    for (const shown of Object.values(this.#state.shown)) {
      if (shown.account !== account || seenKeys.has(shown.key)) continue;
      delete this.#state.shown[shown.key];
      if (shown.live && !shown.answered)
        this.#host.closeCard(
          `${shown.key}:${this.#state.boot}`,
          shown.kind === "card" ? "No longer waiting: answered in Studio, or expired." : "Answered in Studio.",
        );
    }

    // Session changes: only where the session runs (the Studio sync copies rows into every account).
    const asked = new Set(snap.asks.map((ask) => ask.session));
    const carded = new Set(snap.cards.map((card) => card.session).filter(Boolean));
    for (const [sid, state] of Object.entries(snap.sessions)) {
      if ((routing[sid] ?? "nima") !== account) continue;
      this.#seen.set(sid, { ...state, account, owners: snap.owners[sid] ?? [] });
      if (state.archived) continue;
      const own = this.owners()[sid];
      const agent =
        (own && this.#host.agents().find((candidate) => candidate.id === own.agentId)) ??
        this.#agentFor([...(state.starter ? [state.starter] : []), ...(snap.owners[sid] ?? [])]);
      if (!agent) continue;
      const updated = state.updatedAt ?? 0;
      const running = state.work?.state === "running" || (state.work?.active ?? 0) > 0;
      // The session's own turn. Background jobs (a CI watcher) don't hold back "finished": the turn ended and wrote
      // its result; the job's outcome comes as a later change. Older remotes don't report agents: any running work.
      const turnRunning = state.work?.agents == null ? running : state.work.agents > 0;
      // Quiet jobs still due (CI waits that end without a turn): the final result comes with them, so wait for it.
      // A turn that wrote no summary also ended (15 Dec: TosanAgent, Trace Engineer and Trace Researcher sessions
      // went idle with only their final answer and their owners were never told).
      const noSummary =
        !state.summary &&
        updated > (state.createdAt ?? 0) + NO_SUMMARY_MIN_MS &&
        this.#now() - updated < NO_SUMMARY_MAX_AGE_MS;
      const finished =
        !turnRunning &&
        FINISHED.has(String(state.status)) &&
        (Boolean(state.summary) || noSummary) &&
        !(state.work?.pendingResults ?? 0);
      const print = finishedPrint(state);
      const known = this.#state.finished[sid];
      if (known === undefined || typeof known === "number") {
        // First sight (or a state file from before fingerprints): a result already there is old news; a session
        // still at work has no finished result yet, so its first one wakes the owner.
        this.#state.finished[sid] = finished ? print : "";
        const changed = typeof known === "number" && updated > known;
        if (!(finished && changed)) continue;
        this.#state.finished[sid] = ""; // a new result since the old state file: wake for it (after it settles)
      }
      if (finished) {
        if (this.#state.finished[sid] !== print || typeof known === "number") {
          if (!(updated > (state.createdAt ?? 0) + 5000)) {
            this.#state.finished[sid] = print;
            continue;
          }
          if (!this.#settled(sid, "finished", print)) continue;
          this.#state.finished[sid] = print;
          delete this.#state.attention[sid];
          if (!state.summary) this.#log(`${account}: no-summary ${sid} -> finished`);
          await this.#wake(agent, account, sid, "finished", state, live);
        } else if (this.#state.pending?.[sid]?.event === "finished") delete this.#state.pending[sid];
        continue;
      }
      const why: string[] = [];
      if (NEEDS_YOU.has(String(state.status)) && !asked.has(sid) && !carded.has(sid))
        why.push(`status ${state.status}`);
      if (running && !(state.work?.jobs ?? 0) && updated && this.#now() - updated > STUCK_MS)
        why.push("no progress for 15+ min");
      // Once per real change: the reason and the session's summary, not its update time (it changes on every write).
      const mark = why.length ? `${why.join("|")}#${hashText(state.summary ?? "")}` : "";
      if (mark && this.#state.attention[sid] !== mark) {
        if (this.#settled(sid, "needs-attention", mark)) {
          await this.#wake(agent, account, sid, "needs-attention", state, live, why);
          this.#state.attention[sid] = mark;
        }
      } else if (this.#state.pending?.[sid]?.event === "needs-attention") delete this.#state.pending[sid];
      if (!mark) delete this.#state.attention[sid];
    }
    this.#save();
  }

  /**
   * True when a wake for this change may go now: the same change was seen SETTLE_MS ago and the session's last wake is
   * GAP_MS old; or the first change of this kind has waited MAX_WAIT_MS. Otherwise it stays pending (kept in state).
   */
  #settled(sid: string, event: "finished" | "needs-attention", mark: string): boolean {
    const now = this.#now();
    this.#state.pending ??= {};
    this.#state.lastWake ??= {};
    const was = this.#state.pending[sid];
    const first = was && was.event === event ? was.first : now;
    const since = was && was.event === event && was.mark === mark ? was.since : now;
    this.#state.pending[sid] = { event, mark, since, first };
    const calm = now - since >= SETTLE_MS && now - (this.#state.lastWake[sid] ?? 0) >= GAP_MS;
    if (!calm && now - first < MAX_WAIT_MS) return false;
    delete this.#state.pending[sid];
    this.#state.lastWake[sid] = now;
    return true;
  }

  /**
   * Jev's cheap check before an expensive captain turn (14 Dec 2026): skip only when Jev is >= 90% sure the captain
   * would do nothing. Never for a session waiting on a person (needs-you, blocked) or a summary about approvals,
   * decisions, Nima, failures or errors; any Jev error or timeout wakes as before. Logged as "jev-skip".
   */
  async #nothingToDo(
    account: ManaAccount,
    sid: string,
    event: "finished" | "needs-attention",
    state: SessionState,
    why: string[],
    told: string,
  ): Promise<boolean> {
    const summary = state.summary ?? "";
    if (NEEDS_YOU.has(String(state.status))) return false;
    if (/approv|decision|decide|nima|your ok|merge ok|fail|error|refused|denied|blocked/i.test(summary)) return false;
    const p = await this.#nothingChance({
      event,
      status: String(state.status ?? ""),
      reason: why.join(", "),
      summary,
      receipt: String(state.receipt ?? ""),
      previous_event_the_captain_saw: told,
    }).catch(() => null);
    if (p === null || p < JEV_SKIP_AT) return false;
    this.#log(`${account}: jev-skip ${event} ${sid} p=${p.toFixed(2)}`);
    return true;
  }

  /**
   * Studio asked whether a green job result needs a model turn: Jev's P(nothing) >= JEV_SKIP_AT -> skip, else (also when
   * Jev cannot answer) turn. Studio wakes the session anyway if no verdict arrives in time.
   */
  async #answerStudioTurn(account: ManaAccount, question: NonNullable<Snapshot["jev"]>[number]): Promise<void> {
    let p: number | null = null;
    try {
      p = await this.#studioTurnNothing({
        session_title: question.sessionTitle,
        session_status: question.sessionStatus,
        session_summary: question.sessionSummary,
        job_result: question.result,
      });
    } catch {}
    const verdict = p !== null && p >= JEV_SKIP_AT ? "skip" : "turn";
    this.#log(`${account}: studio turn ${question.id} (${question.session}) -> ${verdict} p=${p ?? "-"}`);
    try {
      await this.#remote(account, "jev-verdict", { id: question.id, verdict, p }, 60);
    } catch (error) {
      this.#log(
        `${account}: jev-verdict failed: ${error instanceof Error ? error.message : String(error)}`.slice(0, 300),
      );
    }
  }

  /** Shown already: live cards always count; a card only logged in shadow mode is shown for real once live. */
  #done(key: string, live: boolean): boolean {
    const shown = this.#state.shown[key];
    return shown !== undefined && (shown.live || !live);
  }

  #markAnswered(key: string): void {
    const shown = this.#state.shown[key];
    if (shown) shown.answered = true;
    if (shown?.kind === "ask") {
      const now = this.#now();
      this.#state.answeredAsks ??= {};
      this.#state.answeredAsks[shown.id] = now;
      for (const [id, at] of Object.entries(this.#state.answeredAsks))
        if (now - at >= ANSWERED_KEEP_MS) delete this.#state.answeredAsks[id];
    }
    this.#save();
  }

  /**
   * A card for Nima in an agent's chat (the mana_studio model gate): his press of approve runs `run` and wakes the
   * agent with its result; reject wakes it with "no". Nothing runs before his answer.
   */
  requestApproval(
    agentId: string,
    key: string,
    spec: UiBlockSpec,
    action: string,
    run: () => Promise<unknown>,
  ): boolean {
    const wakeWith = async (body: { decision: "yes" | "no"; result?: unknown; note?: string }) => {
      try {
        await this.#host.wake(
          agentId,
          EVENTS_ROUTINE_NAME,
          EVENTS_ROUTINE_INSTRUCTION,
          JSON.stringify({ event: "approval", action, ...body }),
        );
      } catch (error) {
        this.#log(`approval wake failed: ${error instanceof Error ? error.message : String(error)}`);
      }
    };
    return this.#host.postCard(
      agentId,
      `approval:${key}`,
      {
        blockId: blockIdFor("mana-gate", key),
        spec,
        confirmed: {
          actionId: CARD_APPROVE,
          run: async () => {
            const result = await run();
            this.#log(`approval ${key} yes -> ${JSON.stringify(result).slice(0, 200)}`);
            await wakeWith({ decision: "yes", result });
            return { result: "ran" };
          },
        },
      },
      (answer) => {
        const read = readCardAnswer(answer);
        if (!read || read.actionId === CARD_APPROVE) return;
        this.#log(`approval ${key} ${read.actionId}`);
        void wakeWith({ decision: "no", note: read.text || "Nima said no; nothing ran." });
      },
    );
  }

  async #wake(
    agent: BridgeAgent,
    account: ManaAccount,
    sid: string,
    event: "finished" | "needs-attention",
    state: SessionState,
    live: boolean,
    why: string[] = [],
  ): Promise<void> {
    const told = this.#state.told?.[sid] ?? "none";
    const seen = `${event} / ${String(state.status)}: ${state.summary ?? ""}`;
    this.#state.told ??= {};
    this.#state.told[sid] = seen;
    if (await this.#nothingToDo(account, sid, event, state, why, told)) return;
    this.#log(`${account}: ${event} ${sid} -> ${agent.name}${live ? "" : " [shadow]"}`);
    if (!live) return;
    const result = event === "finished" ? await this.#result(account, sid) : null;
    const payload = JSON.stringify({
      event,
      session: sid,
      account,
      title: state.title,
      status: state.status,
      ...(why.length ? { why } : {}),
      summary: state.summary,
      receipt: state.receipt ?? null,
      ...(state.todos?.length ? { todos: state.todos } : {}),
      ...(state.model ? { model: state.model } : {}),
      ...(state.effort ? { effort: state.effort } : {}),
      ...(state.lastQuiet ? { lastQuiet: state.lastQuiet } : {}),
      ...(state.work?.pendingResults ? { pendingResults: state.work.pendingResults } : {}),
      ...(result ? { result } : {}),
    });
    try {
      await this.#host.wake(agent.id, EVENTS_ROUTINE_NAME, EVENTS_ROUTINE_INSTRUCTION, payload);
    } catch (error) {
      this.#log(`${account}: wake ${agent.name} failed: ${error instanceof Error ? error.message : String(error)}`);
    }
  }

  /**
   * What `mana_studio status` would show (full receipt, last message, open approvals), fetched once here so the woken
   * captain does not spend a model round trip on it (14 Dec 2026: 353 status calls for 325 wakes). Null on any error.
   */
  async #result(account: ManaAccount, sid: string): Promise<SessionResult | null> {
    try {
      const raw = await this.#remote(account, "status", { session: sid, last: 1 }, 60);
      const status = statusResultSchema.parse(raw);
      if (!status.ok) return null;
      const last = status.recent.at(-1);
      return {
        receipt: status.receipt ?? null,
        receiptMissing: status.receiptMissing,
        waitingForApproval: status.waitingForApproval,
        work: status.work,
        ...(last?.text ? { lastMessage: last.text.slice(-1500) } : {}),
      };
    } catch {
      return null;
    }
  }

  #load(): BridgeState {
    try {
      return bridgeStateSchema.parse(JSON.parse(readFileSync(join(this.#dir, "state.json"), "utf8")));
    } catch {
      return { boot: 0, finished: {}, attention: {}, shown: {}, pending: {}, lastWake: {}, told: {}, answeredAsks: {} };
    }
  }

  #save(): void {
    const file = join(this.#dir, "state.json");
    try {
      mkdirSync(dirname(file), { recursive: true });
      writeFileSync(`${file}.tmp`, JSON.stringify(this.#state));
      renameSync(`${file}.tmp`, file);
    } catch (error) {
      this.#log(`state not saved: ${String(error)}`);
    }
  }
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
