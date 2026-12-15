import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { request } from "node:http";
import { join } from "node:path";
import { normalizeUiBlockSpec } from "@openbot/contracts/ui-blocks";
import { z } from "zod";
import type { ManaStudioArgs, ManaStudioCall, ManaStudioResult } from "../../backend/agent/mana-studio-tool";
import { jevAsk, MODEL_TIER } from "./jev";
import { ACCOUNT_AGENT_NAMES, MANA_ACCOUNTS, type ManaAccount, type StudioBridge } from "./studio-bridge";

/**
 * ManaBot: the work behind the built-in mana_studio tool (src/backend/agent/mana-studio-tool.ts).
 * - start runs in the Mana account with the most credits (the model gateway's order; Nima's rule), with the project
 *   matched by name and machine in that account, and the message shown under the calling agent's own name;
 * - send, stop and move only for the agent that started the session (move also for a linked account agent of the
 *   source or target account); status and move dry runs also for agents that link to it;
 * - a rolling 24 h query budget per agent (home/OpenBot/Shared/studio/budgets.json, default 300);
 * - cloud by default (Nima, 12 Dec 2026): a laptop project with a cloud twin (`<slug>-cloud`, or `cloud` in
 *   Shared/studio/projects.json) starts as the twin unless the agent asks for machine "laptop";
 * - every brief carries the standing approvals (Shared/approval-policy.md), so sessions do not ask for them.
 */

const CAPTAIN_MODEL = "anthropic/claude-opus-5-5";
/** Jev's tier for a brief or message -> model and effort (when the captain names neither). */
export const TIERS = {
  small: { model: "anthropic/claude-haiku-5-5", effort: "low" },
  medium: { model: "anthropic/claude-sonnet-5-5", effort: "medium" },
  top: { model: "anthropic/claude-opus-5-5", effort: "high" },
} as const;
type Tier = keyof typeof TIERS;
/** Jev's answer is used only this sure; below it start takes the fallback and send keeps the session's model. */
const PICK_MIN_P = 0.5;
/** A send this short ("yes", "go on", "merge it") says nothing about the work, so it never switches the model. */
const SEND_PICK_MIN_CHARS = 80;
export type ModelPick = { tier: Tier; p: number | null; by: "jev" | "fallback"; model: string; effort: string };
export type TierAsk = (text: string, title?: string) => Promise<Record<string, number> | null>;
const MOVE_WAIT_MS = 200_000;
export const STANDING_APPROVALS = [
  "Standing approvals are in Shared/approval-policy.md (Nima, 12 Dec 2026). Do not ask for anything it allows.",
  "Decide and record the assumption. Allowed without asking: commit, push to a branch that does not deploy, open PRs,",
  "merge PRs that do not deploy, run tests, builds and read-only checks, delete your own finished worktrees and merged",
  "branches. Ask only before a deploy (or a merge or push that deploys), root, secrets, spending, deleting other",
  "people's data, or messaging real people.",
].join(" ");

const projectSchema = z.object({
  slug: z.string(),
  name: z.string(),
  dir: z.string().nullish(),
  machine: z.string().nullish(),
});
type Project = z.infer<typeof projectSchema>;
const projectsSchema = z.object({ device: z.string().nullish(), projects: z.array(projectSchema) });
const startSchema = z.looseObject({
  ok: z.boolean(),
  session: z.string().optional(),
  error: z.string().optional(),
  approval: z.string().optional(),
});
/** Nima's yes on a model gate card, passed to bridge_remote.py, which records it on the session. */
type Approval = { by: "nima"; ref: string };
type Me = { id: string; name: string };
const usageSchema = z.object({ used: z.number() });
const probeSchema = z.looseObject({
  exists: z.boolean(),
  archived: z.boolean().optional(),
  title: z.string().nullish(),
  folder: z.string().nullish(),
  machine: z.string().nullish(),
  device: z.string().nullish(),
  generating: z.boolean().optional(),
  messages: z.array(z.string()).optional(),
  policies: z.record(z.string(), z.string().nullish()).nullish(),
  work: z
    .object({
      state: z.string().nullish(),
      active: z.number().nullish(),
      jobs: z.number().nullish(),
      agents: z.number().nullish(),
      approvals: z.number().nullish(),
    })
    .optional(),
});
type Probe = z.infer<typeof probeSchema>;
const gatewayAccountsSchema = z.looseObject({
  order: z.array(z.string()).optional(),
  resting: z.record(z.string(), z.unknown()).optional(),
});
const creditsSchema = z.looseObject({ order: z.array(z.string()).optional() });
const budgetsSchema = z.record(z.string(), z.union([z.number(), z.string()]));
const groupsSchema = z.record(z.string(), z.string());
const notesSchema = z.record(z.string(), z.looseObject({ cloud: z.string().optional() }));

const fail = (error: string, extra: Record<string, string> = {}): ManaStudioResult => ({ ok: false, error, ...extra });

function machineClass(machine: string | null | undefined): "cloud" | "sajad" | "nima" {
  const value = String(machine ?? "");
  if (value === "cloud") return "cloud";
  return value.toLowerCase().includes("sajad") ? "sajad" : "nima";
}

function getGatewayAccounts(url: string, timeoutMs: number): Promise<z.infer<typeof gatewayAccountsSchema>> {
  return new Promise((resolve, reject) => {
    const req = request(url, { timeout: timeoutMs }, (res) => {
      const chunks: Buffer[] = [];
      res.on("data", (chunk: Buffer) => chunks.push(chunk));
      res.on("end", () => {
        try {
          resolve(gatewayAccountsSchema.parse(JSON.parse(Buffer.concat(chunks).toString("utf8"))));
        } catch (error) {
          reject(error);
        }
      });
    });
    req.on("timeout", () => req.destroy(new Error("timeout")));
    req.on("error", reject);
    req.end();
  });
}

const isAccount = (value: string): value is ManaAccount => MANA_ACCOUNTS.some((account) => account === value);

export class StudioTool {
  readonly #bridge: StudioBridge;
  readonly #home: string;
  readonly #now: () => number;

  readonly #askTier: TierAsk;

  constructor(bridge: StudioBridge, options: { home?: string; now?: () => number; askTier?: TierAsk } = {}) {
    this.#bridge = bridge;
    this.#home = options.home ?? process.env.MANABOT_HOME ?? "/workspace/manabot";
    this.#now = options.now ?? Date.now;
    this.#askTier =
      options.askTier ??
      ((text, title) =>
        jevAsk(this.#home, { ...(title ? { session_title: title } : {}), task: text.slice(0, 6000) }, MODEL_TIER));
  }

  async call({ agentId, agentName, args }: ManaStudioCall): Promise<ManaStudioResult> {
    const me = { id: agentId, name: agentName };
    switch (args.action) {
      case "projects":
        return this.#projects();
      case "start":
        return this.#start(me, args);
      case "list":
        return this.#list(me);
    }
    const sid = args.session;
    if (!sid) return fail(`${args.action} needs session.`);
    switch (args.action) {
      case "status":
        if (!this.#mayRead(me, sid)) return fail(`Session ${sid} is not yours. Use link first to watch it.`);
        return this.#remote(this.#bridge.accountOf(sid), "status", { session: sid, last: args.last ?? 3 });
      case "send":
        if (!this.#starts(me, sid)) return fail(`Session ${sid} was not started by ${agentName}; refusing.`);
        if (!args.text) return fail("send needs text.");
        {
          const over = await this.#overBudget(me);
          if (over) return over;
        }
        return this.#send(me, sid, args);
      case "stop":
        if (!this.#starts(me, sid)) return fail(`Session ${sid} was not started by ${agentName}; refusing.`);
        return this.#remote(this.#bridge.accountOf(sid), "stop", { session: sid });
      case "link":
        return this.#link(me, sid);
      case "move":
        if (!this.#mayMove(me, sid, args.account, args.dryRun === true))
          return fail(`Session ${sid} was not started by ${agentName}; refusing.`);
        return this.#move(sid, args.account, args.dryRun === true);
      case "set_model":
        if (!this.#starts(me, sid)) return fail(`Session ${sid} was not started by ${agentName}; refusing.`);
        if (!args.model && !args.effort) return fail("set_model needs model and/or effort.");
        return this.#setModel(me, sid, args);
      case "handoff":
        if (!this.#starts(me, sid)) return fail(`Session ${sid} was not started by ${agentName}; refusing.`);
        if (!args.text) return fail("handoff needs text (the new job).");
        {
          const over = await this.#overBudget(me);
          if (over) return over;
        }
        return this.#handoff(me, sid, args);
    }
    return fail("Unknown action.");
  }

  async #remote(account: ManaAccount, command: string, args: unknown): Promise<ManaStudioResult> {
    const value = z
      .looseObject({ ok: z.boolean().optional(), error: z.string().optional() })
      .parse(await this.#bridge.remote(account, command, args));
    return { ...value, account };
  }

  /** The agent that started the session: the tool's own record, else what Studio and older tools recorded. */
  #starts(me: { id: string; name: string }, sid: string): boolean {
    const own = this.#bridge.owners()[sid];
    if (own?.agentId) return own.agentId === me.id;
    return (own?.agent || this.#bridge.seen(sid)?.starter) === me.name;
  }

  /**
   * Move: the starter; or (15 Dec 2026, Nima: "everything should move into nima2") a linked account agent
   * ("Mana: Nima 2") for a move from or to its own account. A dry run only reads, so any reader may plan one.
   */
  #mayMove(me: { id: string; name: string }, sid: string, target: string | undefined, dryRun: boolean): boolean {
    if (this.#starts(me, sid)) return true;
    if (!this.#mayRead(me, sid)) return false;
    if (dryRun) return true;
    const from = this.#bridge.accountOf(sid);
    return (
      ACCOUNT_AGENT_NAMES[from] === me.name ||
      (target !== undefined && isAccount(target) && ACCOUNT_AGENT_NAMES[target] === me.name)
    );
  }

  #mayRead(me: { id: string; name: string }, sid: string): boolean {
    if (this.#starts(me, sid)) return true;
    const own = this.#bridge.owners()[sid];
    return (own?.linked ?? []).includes(me.name) || (this.#bridge.seen(sid)?.owners ?? []).includes(me.name);
  }

  async #projects(): Promise<ManaStudioResult> {
    const nima = await this.#projectList("nima");
    return {
      ok: true,
      projects: nima.projects.map((project) => ({
        slug: project.slug,
        name: project.name,
        machine: project.machine ?? nima.device ?? "own",
      })),
      use: "start with project = a slug",
    };
  }

  async #projectList(account: ManaAccount): Promise<z.infer<typeof projectsSchema>> {
    return projectsSchema.parse(await this.#bridge.remote(account, "projects", {}));
  }

  /** The account with the most credits that is not resting (the model gateway's order), else credits.json. */
  async richest(): Promise<ManaAccount> {
    const state = join(this.#home, "gateway-state");
    try {
      const port = readFileSync(join(state, "port"), "utf8").trim();
      const accounts = await getGatewayAccounts(`http://127.0.0.1:${port}/admin/accounts`, 5000);
      const resting = accounts.resting ?? {};
      const first = (accounts.order ?? []).find((account) => isAccount(account) && !(account in resting));
      if (first && isAccount(first)) return first;
    } catch {}
    try {
      const credits = creditsSchema.parse(JSON.parse(readFileSync(join(state, "credits.json"), "utf8")));
      const first = (credits.order ?? []).find(isAccount);
      if (first) return first;
    } catch {}
    return "nima";
  }

  #resolve(projects: Project[], wanted: string, laptop = false): Project | string {
    const exact = projects.find((project) => project.slug === wanted);
    if (exact) return exact;
    for (const match of [
      (project: Project) => project.name === wanted,
      (project: Project) =>
        project.name.toLowerCase() === wanted.toLowerCase() || project.slug === wanted.toLowerCase(),
    ]) {
      const hits = projects.filter(match);
      if (hits.length === 1 && hits[0]) return hits[0];
      // A name shared by a laptop project and its cloud twin: the cloud one, unless the agent asked for the laptop.
      const clouds = hits.filter((hit) => machineClass(hit.machine) === "cloud");
      if (!laptop && hits.length > 1 && clouds.length === 1 && clouds[0]) return clouds[0];
      if (hits.length > 1)
        return `Project ${wanted} is ambiguous. Use a slug: ${hits.map((hit) => `${hit.slug} (machine ${hit.machine ?? "own"})`).join(", ")}`;
    }
    return `Unknown project ${wanted}. Slugs: ${projects.map((project) => project.slug).join(", ")}`;
  }

  /** The cloud project that stands in for a laptop project: `cloud` in projects.json, else `<slug>-cloud`. */
  #cloudTwin(projects: Project[], found: Project, device: string | null | undefined): Project | null {
    if (machineClass(found.machine ?? device) === "cloud") return null;
    let named: string | undefined;
    try {
      const notes = notesSchema.parse(JSON.parse(readFileSync(join(this.#studioDir(), "projects.json"), "utf8")));
      named = notes[found.name]?.cloud ?? notes[found.slug]?.cloud;
    } catch {}
    for (const slug of [named, `${found.slug}-cloud`]) {
      const twin = projects.find((project) => project.slug === slug && machineClass(project.machine) === "cloud");
      if (twin) return twin;
    }
    return null;
  }

  async #start(me: Me, args: ManaStudioArgs, approval?: Approval): Promise<ManaStudioResult> {
    const { project, title, text: brief, account: choice, machine } = args;
    if (!project || !title || !brief) return fail("start needs project, title and text (the full brief).");
    const pick = args.model || args.effort ? null : await this.#pick(brief, title);
    const model = args.model ?? pick?.model ?? CAPTAIN_MODEL;
    const effort = args.effort ?? pick?.effort;
    const laptop = machine === "laptop";
    const over = await this.#overBudget(me);
    if (over) return over;
    const account = choice && isAccount(choice) ? choice : await this.richest();
    const nima = await this.#projectList("nima");
    const resolved = this.#resolve(nima.projects, project, laptop);
    if (typeof resolved === "string") return fail(resolved);
    const found = (!laptop && this.#cloudTwin(nima.projects, resolved, nima.device)) || resolved;
    let slug = found.slug;
    if (account !== "nima") {
      // A project with no machine runs on that Studio's own machine (Sajad's laptop in Sajad's account).
      const list = await this.#projectList(account);
      const there = list.projects.filter(
        (candidate) =>
          candidate.name === found.name &&
          machineClass(candidate.machine ?? list.device) === machineClass(found.machine ?? nima.device),
      );
      if (there.length !== 1 || !there[0])
        return fail(
          `Project ${found.name} (machine ${found.machine ?? "own"}) has no unique match in account ${account}.`,
        );
      slug = there[0].slug;
    }
    let group: string | null = null;
    try {
      group =
        groupsSchema.parse(JSON.parse(readFileSync(join(this.#studioDir(), "groups.json"), "utf8")))[found.name] ??
        null;
    } catch {}
    const started = startSchema.parse(
      await this.#bridge.remote(account, "start", {
        agent: me.name,
        project: slug,
        title,
        brief: brief.includes("approval-policy.md") ? brief : `${brief}\n\n${STANDING_APPROVALS}`,
        model,
        ...(effort ? { effort } : {}),
        ...(approval ? { approval } : {}),
        group,
      }),
    );
    if (started.approval === "needed" && !approval)
      return this.#gate(me, "start", started.error ?? "needs Nima's yes", { project: found.slug, title }, args, (yes) =>
        this.#start(me, args, yes),
      );
    if (started.ok && started.session) {
      const session = started.session;
      this.#bridge.updateOwners((owners) => {
        owners[session] = {
          agentId: me.id,
          agent: me.name,
          account,
          title,
          project: found.slug,
          createdAt: this.#now(),
          model,
          ...(effort ? { effort } : {}),
        };
      });
    }
    return {
      ...started,
      account,
      project: found.slug,
      machine: found.machine ?? nima.device ?? "own",
      ...(pick ? { modelPick: pick } : {}),
    };
  }

  /**
   * The model gate (Nima, 14 Dec 2026): Fable, Astra or effort above high. bridge_remote.py refused the call and created
   * nothing; show Nima a card in the caller's chat. His yes runs the same call with his approval and wakes the caller
   * with the result (event "approval"); his no wakes it with that.
   */
  #gate(
    me: Me,
    action: "start" | "set_model" | "handoff",
    reason: string,
    where: Record<string, string | undefined>,
    args: ManaStudioArgs,
    rerun: (approval: Approval) => Promise<ManaStudioResult>,
  ): ManaStudioResult {
    const key = createHash("sha1")
      .update(`${me.id}|${action}|${JSON.stringify(args)}|${this.#now()}`)
      .digest("hex")
      .slice(0, 16);
    const spec = normalizeUiBlockSpec({
      type: "confirm",
      title: `Allow ${me.name} a stronger model?`.slice(0, 200),
      danger: true,
      fields: [
        { label: "Agent", value: me.name },
        { label: "Action", value: action },
        ...Object.entries(where)
          .filter((entry): entry is [string, string] => Boolean(entry[1]))
          .map(([label, value]) => ({ label, value: value.slice(0, 200) })),
        { label: "Model", value: args.model ?? "(unchanged or default)" },
        { label: "Effort", value: args.effort ?? "(unchanged or default)" },
      ].slice(0, 8),
      preview: `${reason.replace(/^needs Nima's yes: /u, "Asks for ")}. Fable, Astra and effort above high need your yes; nothing runs before it.`,
      actions: [
        { id: "approve", label: "Allow", style: "primary" },
        { id: "reject", label: "No" },
      ],
    });
    const posted =
      spec !== null && this.#bridge.requestApproval(me.id, key, spec, action, () => rerun({ by: "nima", ref: key }));
    if (!posted) return fail(`${reason}. The approval card could not be shown; nothing ran. Use a free model.`);
    return fail(
      `${reason} (Fable, Astra and effort above high need his approval). A card is in your chat; nothing ran. If he says yes, the tool runs this ${action} itself and tells you the result; if no, it tells you that.`,
      { approval: "pending" },
    );
  }

  async #setModel(me: Me, sid: string, args: ManaStudioArgs, approval?: Approval): Promise<ManaStudioResult> {
    const account = this.#bridge.accountOf(sid);
    const result = startSchema.parse(
      await this.#bridge.remote(account, "set-model", {
        session: sid,
        ...(args.model ? { model: args.model } : {}),
        ...(args.effort ? { effort: args.effort } : {}),
        ...(approval ? { approval } : {}),
      }),
    );
    if (result.approval === "needed" && !approval)
      return this.#gate(me, "set_model", result.error ?? "needs Nima's yes", { Session: sid }, args, (yes) =>
        this.#setModel(me, sid, args, yes),
      );
    if (result.ok) this.#remember(sid, args.model, args.effort);
    return { ...result, account };
  }

  async #handoff(me: Me, sid: string, args: ManaStudioArgs, approval?: Approval): Promise<ManaStudioResult> {
    const account = this.#bridge.accountOf(sid);
    const old = this.#bridge.owners()[sid];
    let group: string | null = null;
    try {
      const groups = groupsSchema.parse(JSON.parse(readFileSync(join(this.#studioDir(), "groups.json"), "utf8")));
      const slug = old?.project ?? "";
      group = groups[slug] ?? groups[slug.replace(/-cloud$/u, "")] ?? null;
    } catch {}
    const text = args.text ?? "";
    const pick = args.model || args.effort ? null : await this.#pick(text, args.title ?? old?.title);
    const model = args.model ?? pick?.model;
    const effort = args.effort ?? pick?.effort;
    const result = startSchema.parse(
      await this.#bridge.remote(account, "handoff", {
        agent: me.name,
        session: sid,
        brief: text.includes("approval-policy.md") ? text : `${text}\n\n${STANDING_APPROVALS}`,
        ...(args.title ? { title: args.title } : {}),
        ...(model ? { model } : {}),
        ...(effort ? { effort } : {}),
        ...(approval ? { approval } : {}),
        group,
      }),
    );
    if (result.approval === "needed" && !approval)
      return this.#gate(me, "handoff", result.error ?? "needs Nima's yes", { "Old session": sid }, args, (yes) =>
        this.#handoff(me, sid, args, yes),
      );
    if (result.ok && result.session) {
      const session = result.session;
      this.#bridge.updateOwners((owners) => {
        owners[session] = {
          agentId: me.id,
          agent: me.name,
          account,
          title: args.title ?? old?.title ?? session,
          ...(old?.project ? { project: old.project } : {}),
          createdAt: this.#now(),
          ...(model ? { model } : {}),
          ...(effort ? { effort } : {}),
        };
      });
    }
    return { ...result, account, ...(pick ? { modelPick: pick } : {}) };
  }

  /** Jev's tier for this work; Sonnet medium when Jev cannot answer or is not sure. Never throws. */
  async #pick(text: string, title?: string): Promise<ModelPick> {
    let probabilities: Record<string, number> | null = null;
    try {
      probabilities = await this.#askTier(text, title);
    } catch {}
    const ranked = Object.entries(probabilities ?? {})
      .filter((entry): entry is [Tier, number] => entry[0] in TIERS)
      .sort((a, b) => b[1] - a[1]);
    const best = ranked[0];
    if (!best || best[1] < PICK_MIN_P) return { tier: "medium", p: best?.[1] ?? null, by: "fallback", ...TIERS.medium };
    return { tier: best[0], p: Math.round(best[1] * 1000) / 1000, by: "jev", ...TIERS[best[0]] };
  }

  #remember(sid: string, model: string | undefined, effort: string | undefined): void {
    this.#bridge.updateOwners((owners) => {
      const owner = owners[sid];
      if (!owner) return;
      if (model) owner.model = model;
      if (effort) owner.effort = effort;
    });
  }

  /**
   * send: a model or effort the captain names switches the session first (through the gate). Otherwise Jev reads the
   * message and the session switches only when its tier changes, Jev is sure and the message says enough about the work.
   */
  async #send(me: Me, sid: string, args: ManaStudioArgs): Promise<ManaStudioResult> {
    const account = this.#bridge.accountOf(sid);
    const text = args.text ?? "";
    let switched: ManaStudioResult | null = null;
    let pick: ModelPick | null = null;
    if (args.model || args.effort) {
      switched = await this.#setModel(me, sid, args);
      if (!switched.ok) return switched;
    } else if (text.length >= SEND_PICK_MIN_CHARS) {
      const owner = this.#bridge.owners()[sid];
      pick = await this.#pick(text, owner?.title);
      const current = owner?.model ?? CAPTAIN_MODEL;
      const currentEffort = owner?.effort ?? "high";
      if (pick.by === "jev" && (pick.model !== current || pick.effort !== currentEffort)) {
        const result = startSchema.parse(
          await this.#bridge.remote(account, "set-model", { session: sid, model: pick.model, effort: pick.effort }),
        );
        if (result.ok) {
          this.#remember(sid, pick.model, pick.effort);
          switched = { ...result, account };
        }
      }
    }
    const sent = await this.#remote(account, "send", { session: sid, agent: me.name, text });
    return {
      ...sent,
      ...(pick ? { modelPick: { ...pick, switched: switched !== null } } : {}),
      ...(switched && !pick ? { modelSet: { model: args.model, effort: args.effort } } : {}),
    };
  }

  #list(me: { id: string; name: string }): ManaStudioResult {
    const owners = this.#bridge.owners();
    const mine = new Set(
      Object.entries(owners)
        .filter(([, owner]) => owner.agentId === me.id)
        .map(([sid]) => sid),
    );
    for (const [sid, state] of this.#bridge.seenSessions())
      if (!owners[sid] && state.starter === me.name) mine.add(sid);
    return {
      ok: true,
      sessions: [...mine].map((sid) => {
        const seen = this.#bridge.seen(sid);
        return {
          session: sid,
          title: seen?.title ?? owners[sid]?.title ?? null,
          account: this.#bridge.accountOf(sid),
          status: seen?.status ?? null,
          summary: (seen?.summary ?? "").slice(0, 200),
        };
      }),
    };
  }

  #link(me: { id: string; name: string }, sid: string): ManaStudioResult {
    this.#bridge.updateOwners((owners) => {
      const own = owners[sid];
      if (own) {
        if (own.agentId !== me.id && !(own.linked ?? []).includes(me.name))
          own.linked = [...(own.linked ?? []), me.name];
        return;
      }
      const seen = this.#bridge.seen(sid);
      owners[sid] = {
        agentId: "",
        agent: seen?.starter ?? "",
        account: this.#bridge.accountOf(sid),
        linked: [me.name],
      };
    });
    return { ok: true, linked: sid, note: "Its questions and permission cards now show in your chat for Nima." };
  }

  #studioDir(): string {
    return join(this.#home, "home/OpenBot/Shared/studio");
  }

  /** Nima's cap: Studio queries per agent in a rolling 24 h, across its own sessions in every account. */
  async #overBudget(me: { id: string; name: string }): Promise<ManaStudioResult | null> {
    let cap = 300;
    try {
      const budgets = budgetsSchema.parse(JSON.parse(readFileSync(join(this.#studioDir(), "budgets.json"), "utf8")));
      const value = budgets[me.name] ?? budgets.default;
      if (typeof value === "number") cap = value;
    } catch {}
    const byAccount = new Map<ManaAccount, string[]>();
    const owners = this.#bridge.owners();
    for (const [sid, owner] of Object.entries(owners))
      if (owner.agentId === me.id) byAccount.set(owner.account, [...(byAccount.get(owner.account) ?? []), sid]);
    for (const [sid, state] of this.#bridge.seenSessions())
      if (!owners[sid] && state.starter === me.name)
        byAccount.set(state.account, [...(byAccount.get(state.account) ?? []), sid]);
    let used = 0;
    for (const [account, sessions] of byAccount) {
      try {
        used += usageSchema.parse(await this.#bridge.remote(account, "usage", { sessions }, 90)).used;
      } catch {}
    }
    if (used >= cap)
      return fail(
        `Budget reached for ${me.name}: ${used}/${cap} Studio queries in the last 24 h. Ask Nima to raise it in Shared/studio/budgets.json.`,
      );
    return null;
  }

  async #probe(account: ManaAccount, sid: string): Promise<Probe> {
    return probeSchema.parse(await this.#bridge.remote(account, "probe", { session: sid }, 120));
  }

  async #move(sid: string, choice: string | undefined, dryRun: boolean): Promise<ManaStudioResult> {
    const from = this.#bridge.accountOf(sid);
    const to = choice && isAccount(choice) ? choice : await this.richest();
    if (to === from) return { ok: true, session: sid, account: from, note: "already runs there; nothing to do" };
    const source = await this.#probe(from, sid);
    if (!source.exists) return fail(`Session ${sid} is not in ${from}, its current account.`);
    const work = source.work ?? {};
    const busy =
      source.generating === true
        ? "a turn is still generating"
        : (work.approvals ?? 0) > 0
          ? "a permission card is waiting"
          : (work.active ?? 0) > 0 || work.state === "running"
            ? "work is running"
            : (work.jobs ?? 0) > 0 || (work.agents ?? 0) > 0
              ? "jobs or agents are still running"
              : null;
    if (busy) return fail(`Not moved: ${busy} in ${from}. Move it between turns, when it is quiet.`);
    const deadline = this.#now() + MOVE_WAIT_MS;
    let target = await this.#probe(to, sid);
    for (;;) {
      const missing = (source.messages ?? []).filter((id) => !(target.messages ?? []).includes(id)).length;
      if (target.exists && !target.archived && missing === 0) break;
      if (this.#now() > deadline)
        return fail(
          `The copy in ${to} is not complete yet (${target.exists ? (target.archived ? "archived there" : `${missing} messages missing`) : "missing"}); the Studio sync may be behind. Try again in a few minutes.`,
        );
      await new Promise((resolve) => setTimeout(resolve, 15_000));
      target = await this.#probe(to, sid);
    }
    const machines = Object.keys(target.policies ?? {});
    if (target.policies && target.machine && !machines.includes(target.machine) && target.machine !== target.device)
      return fail(`Machine ${target.machine} is not paired in ${to} (paired: ${machines.join(", ")}).`);
    const before = source.machine ? source.policies?.[source.machine] : undefined;
    const after = target.machine ? target.policies?.[target.machine] : undefined;
    const plan: ManaStudioResult = {
      ok: true,
      session: sid,
      title: source.title ?? null,
      from,
      to,
      machine: target.machine ?? null,
      folder: target.folder ?? null,
      messages: (source.messages ?? []).length,
      ...(before && after && before !== after
        ? {
            notePermissions: `machine policy ${before} in ${from}, ${after} in ${to}${after === "auto" ? ": expect more permission cards" : ""}`,
          }
        : {}),
    };
    if (dryRun) return { ...plan, dryRun: true };
    this.#bridge.updateOwners((owners) => {
      const own = owners[sid];
      if (own) own.account = to;
      else owners[sid] = { agentId: "", agent: this.#bridge.seen(sid)?.starter ?? "", account: to };
    });
    return { ...plan, account: to, note: `moved: send, status, stop and new turns now run in ${to}` };
  }
}
