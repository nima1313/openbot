import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import type { ManaStudioArgs } from "../../backend/agent/mana-studio-tool";
import { type ServerCard, type Snapshot, StudioBridge, type StudioBridgeHost } from "./studio-bridge";
import { StudioTool } from "./studio-tool";

/** Quiet Studio (14 Dec 2026): pending quiet results, the event capsule, answered asks, the model gate, handoff. */

const argsSchema = z.looseObject({
  session: z.string().optional(),
  model: z.string().optional(),
  effort: z.string().optional(),
  brief: z.string().optional(),
  approval: z.object({ by: z.string(), ref: z.string() }).optional(),
  jev: z.boolean().optional(),
  id: z.string().optional(),
  verdict: z.string().optional(),
  p: z.number().nullable().optional(),
});
type Args = z.infer<typeof argsSchema>;
const payloadSchema = z.looseObject({
  event: z.string(),
  action: z.string().optional(),
  decision: z.string().optional(),
});
type Call = { account: string; command: string; args: Args };
type Answers = { [command: string]: ((args: Args) => object) | undefined };

function setup(
  answers: Answers = {},
  tier: Record<string, number> | null = null,
  turnNothing: () => Promise<number | null> = async () => null,
) {
  const home = mkdtempSync(join(tmpdir(), "mana-quiet-"));
  mkdirSync(join(home, "mana-bridge"), { recursive: true });
  mkdirSync(join(home, "gateway-state"), { recursive: true });
  mkdirSync(join(home, "home/OpenBot/Shared/studio"), { recursive: true });
  writeFileSync(join(home, "mana-bridge/mode"), "live");
  writeFileSync(join(home, "gateway-state/credits.json"), JSON.stringify({ order: ["nima2"] }));
  writeFileSync(join(home, "home/OpenBot/Shared/studio/session-accounts.json"), "{}");
  const posted: { agentId: string; key: string; card: ServerCard; respond: (r: unknown) => void }[] = [];
  const woken: { agentId: string; payload: z.infer<typeof payloadSchema> }[] = [];
  const calls: Call[] = [];
  const host: StudioBridgeHost = {
    agents: () => [{ id: "a-trace", name: "Trace Engineer" }],
    postCard: (agentId, key, card, respond) => {
      posted.push({ agentId, key, card, respond });
      return true;
    },
    closeCard: () => {},
    wake: async (agentId, _n, _i, payload) => {
      woken.push({ agentId, payload: payloadSchema.parse(JSON.parse(payload)) });
    },
  };
  const hub = {
    shell: async (account: string, cmd: string) => {
      if (cmd.startsWith("cat ") || cmd.startsWith("mkdir")) return { code: 0, stdout: "ok\n", stderr: "" };
      const [, command = "", arg = ""] = cmd.match(/bridge_remote\.py (\S+) (\S+)/u) ?? [];
      const args = argsSchema.parse(JSON.parse(Buffer.from(arg, "base64").toString()));
      calls.push({ account, command, args });
      const answer =
        answers[command]?.(args) ??
        (command === "projects"
          ? { device: "cloud", projects: [{ slug: "trace-cloud", name: "trace", machine: "cloud" }] }
          : command === "usage"
            ? { ok: true, used: 0 }
            : command === "status"
              ? { ok: true, receipt: null, work: {}, recent: [] }
              : { ok: true, session: "snewsession01" });
      return { code: 0, stdout: `${JSON.stringify(answer)}\n`, stderr: "" };
    },
  };
  let clock = 1_800_000_000_000;
  const bridge = new StudioBridge({
    hub,
    host,
    home,
    log: () => {},
    now: () => clock,
    nothingChance: async () => null,
    studioTurnNothing: turnNothing,
  });
  const asked: string[] = [];
  const tool = new StudioTool(bridge, {
    home,
    now: () => clock,
    askTier: async (text) => {
      asked.push(text);
      return tier;
    },
  });
  const call = (args: ManaStudioArgs) => tool.call({ agentId: "a-trace", agentName: "Trace Engineer", args });
  const settle = async (s: Snapshot) => {
    await bridge.handle("nima", s);
    clock += 11 * 60_000;
    await bridge.handle("nima", s);
  };
  const snap = (part: Partial<Snapshot>): Snapshot => ({
    sig: "s",
    cards: [],
    asks: [],
    sessions: {},
    owners: {},
    ...part,
  });
  return { asked, home, bridge, tool, call, posted, woken, calls, settle, snap, tick: (ms: number) => (clock += ms) };
}

const answer = (actionId: string) => ({ contentItems: [{ text: JSON.stringify({ status: "answered", actionId }) }] });

describe("quiet Studio: bridge", () => {
  it("holds 'finished' while quiet results are pending, then wakes once with todos, model and effort", async () => {
    const t = setup();
    const owners = { s1: ["Trace Engineer"] };
    const row = (status: string, pendingResults: number) => ({
      status,
      updatedAt: 20_000,
      createdAt: 1,
      summary: "PR #9 open, CI running",
      model: "anthropic/claude-sonnet-5-5",
      effort: "medium",
      todos: [{ content: "merge on green", status: "in_progress" }],
      work: { state: "complete", active: 0, agents: 0, jobs: 1, pendingResults },
    });
    await t.settle(t.snap({ owners, sessions: { s1: row("working", 0) } }));
    await t.settle(t.snap({ owners, sessions: { s1: row("idle", 1) } }));
    expect(t.woken).toHaveLength(0);
    await t.settle(t.snap({ owners, sessions: { s1: row("idle", 0) } }));
    expect(t.woken).toHaveLength(1);
    expect(t.woken[0]?.payload).toMatchObject({
      event: "finished",
      model: "anthropic/claude-sonnet-5-5",
      effort: "medium",
      todos: [{ content: "merge on green", status: "in_progress" }],
    });
  });

  it("never shows an answered question again within 24 h, also after a restart", async () => {
    const t = setup();
    const s = t.snap({
      asks: [{ ask: "k1", session: "s1", kind: "question", owners: ["Trace Engineer"], question: "Go?" }],
    });
    await t.bridge.handle("nima", s);
    expect(t.posted).toHaveLength(1);
    await t.posted[0]?.card.confirmed?.run();
    await t.bridge.handle("nima", t.snap({}));
    await t.bridge.handle("nima", s);
    expect(t.posted).toHaveLength(1);
    const again = new StudioBridge({
      hub: { shell: async () => ({ code: 0, stdout: "{}\n", stderr: "" }) },
      host: {
        agents: () => [{ id: "a-trace", name: "Trace Engineer" }],
        postCard: (agentId, key, card, respond) => {
          t.posted.push({ agentId, key, card, respond });
          return true;
        },
        closeCard: () => {},
        wake: async () => {},
      },
      home: t.home,
      log: () => {},
      now: () => 1_800_000_000_000 + 60_000,
    });
    await again.handle("nima", s);
    expect(t.posted).toHaveLength(1);
  });
});

describe("quiet Studio: mana_studio", () => {
  const gated = { ok: false, approval: "needed", error: "needs Nima's yes: effort max" };

  it("start with a gated effort shows Nima a card, runs nothing, and runs the start on his yes", async () => {
    const t = setup({ start: (args) => (args.approval ? { ok: true, session: "sgated000001" } : gated) });
    const res = await t.call({
      action: "start",
      project: "trace-cloud",
      title: "Hard bug",
      text: "Brief.",
      effort: "max",
    });
    expect(res).toMatchObject({ ok: false, approval: "pending" });
    expect(String(res.error)).toContain("A card is in your chat; nothing ran");
    expect(t.posted).toHaveLength(1);
    expect(t.posted[0]?.card.spec).toMatchObject({ type: "confirm", danger: true });
    expect(t.bridge.owners().sgated000001).toBeUndefined();
    await t.posted[0]?.card.confirmed?.run();
    const starts = t.calls.filter((c) => c.command === "start");
    expect(starts.at(-1)?.args).toMatchObject({ effort: "max", approval: { by: "nima" } });
    expect(t.bridge.owners().sgated000001).toMatchObject({ agentId: "a-trace" });
    expect(t.woken.at(-1)?.payload).toMatchObject({ event: "approval", action: "start", decision: "yes" });
  });

  it("Nima's no wakes the caller and runs nothing", async () => {
    const t = setup({ "set-model": () => gated });
    t.bridge.updateOwners((o) => {
      o.sowned000001 = { agentId: "a-trace", agent: "Trace Engineer", account: "nima2" };
    });
    const res = await t.call({ action: "set_model", session: "sowned000001", effort: "max" });
    expect(res).toMatchObject({ approval: "pending" });
    t.posted[0]?.respond(answer("reject"));
    await vi.waitFor(() => expect(t.woken.at(-1)?.payload).toMatchObject({ event: "approval", decision: "no" }));
    expect(t.calls.filter((c) => c.command === "set-model")).toHaveLength(1);
  });

  it("set_model passes model and effort for the owner only", async () => {
    const t = setup({ "set-model": (a) => ({ ok: true, session: a.session, model: a.model, effort: a.effort }) });
    t.bridge.updateOwners((o) => {
      o.sowned000001 = { agentId: "a-trace", agent: "Trace Engineer", account: "nima2" };
      o.sother000001 = { agentId: "a-other", agent: "Other", account: "nima2" };
    });
    const res = await t.call({
      action: "set_model",
      session: "sowned000001",
      model: "anthropic/claude-haiku-5-5",
      effort: "low",
    });
    expect(res).toMatchObject({ ok: true, account: "nima2", effort: "low" });
    expect(await t.call({ action: "set_model", session: "sother000001", effort: "low" })).toMatchObject({ ok: false });
    expect(await t.call({ action: "set_model", session: "sowned000001" })).toMatchObject({ ok: false });
  });

  it("handoff starts the next job in a fresh session, owned by the caller, with the standing approvals", async () => {
    const t = setup({
      handoff: () => ({ ok: true, session: "snext0000001", handedOffFrom: "sowned000001", oldArchived: true }),
    });
    t.bridge.updateOwners((o) => {
      o.sowned000001 = {
        agentId: "a-trace",
        agent: "Trace Engineer",
        account: "nima2",
        project: "trace-cloud",
        title: "E2E",
      };
    });
    const res = await t.call({ action: "handoff", session: "sowned000001", text: "Add the console page." });
    expect(res).toMatchObject({ ok: true, session: "snext0000001", oldArchived: true, account: "nima2" });
    const sent = t.calls.find((c) => c.command === "handoff");
    expect(sent?.account).toBe("nima2");
    expect(String(sent?.args.brief)).toContain("approval-policy.md");
    expect(t.bridge.owners().snext0000001).toMatchObject({
      agentId: "a-trace",
      account: "nima2",
      project: "trace-cloud",
    });
  });
});

describe("quiet Studio: Jev model picker", () => {
  const owned = (t: ReturnType<typeof setup>, model?: string, effort?: string) =>
    t.bridge.updateOwners((o) => {
      o.sowned000001 = {
        agentId: "a-trace",
        agent: "Trace Engineer",
        account: "nima2",
        title: "E2E",
        ...(model ? { model } : {}),
        ...(effort ? { effort } : {}),
      };
    });
  const long = "Wait for CI on PR #41 and merge it when green; then rerun the nightly job and read its status back.";

  it("start without a model takes Jev's tier and logs the pick", async () => {
    const t = setup({}, { small: 0.82, medium: 0.15, top: 0.03 });
    const res = await t.call({ action: "start", project: "trace-cloud", title: "Merge on green", text: long });
    expect(res).toMatchObject({ ok: true, modelPick: { tier: "small", p: 0.82, by: "jev" } });
    expect(t.calls.find((c) => c.command === "start")?.args).toMatchObject({
      model: "anthropic/claude-haiku-5-5",
      effort: "low",
    });
    expect(t.bridge.owners().snewsession01).toMatchObject({ model: "anthropic/claude-haiku-5-5", effort: "low" });
  });

  it("start falls back to Sonnet medium when Jev cannot answer or is unsure", async () => {
    for (const tier of [null, { small: 0.4, medium: 0.35, top: 0.25 }]) {
      const t = setup({}, tier);
      const res = await t.call({
        action: "start",
        project: "trace-cloud",
        title: "Fix it",
        text: "Fix the login bug.",
      });
      expect(res).toMatchObject({ modelPick: { tier: "medium", by: "fallback" } });
      expect(t.calls.find((c) => c.command === "start")?.args).toMatchObject({
        model: "anthropic/claude-sonnet-5-5",
        effort: "medium",
      });
    }
  });

  it("a model or effort the captain names wins and Jev is not asked", async () => {
    const t = setup({}, { small: 0.99 });
    const res = await t.call({
      action: "start",
      project: "trace-cloud",
      title: "Design",
      text: "Redesign the relay.",
      model: "anthropic/claude-opus-5-5",
    });
    expect(res.modelPick).toBeUndefined();
    expect(t.asked).toHaveLength(0);
    expect(t.calls.find((c) => c.command === "start")?.args).toMatchObject({ model: "anthropic/claude-opus-5-5" });
  });

  it("send switches the model only when Jev's tier changes", async () => {
    const t = setup({ "set-model": (a) => ({ ok: true, session: a.session }) }, { small: 0.9, medium: 0.1 });
    owned(t);
    const res = await t.call({ action: "send", session: "sowned000001", text: long });
    expect(res).toMatchObject({ modelPick: { tier: "small", by: "jev", switched: true } });
    expect(t.calls.filter((c) => c.command !== "usage").map((c) => c.command)).toEqual(["set-model", "send"]);
    expect(t.calls.find((c) => c.command === "set-model")?.args).toMatchObject({
      model: "anthropic/claude-haiku-5-5",
      effort: "low",
    });
    await t.call({ action: "send", session: "sowned000001", text: long });
    expect(t.calls.filter((c) => c.command !== "usage").map((c) => c.command)).toEqual(["set-model", "send", "send"]);
  });

  it("a short send never asks Jev or switches", async () => {
    const t = setup({}, { small: 0.99 });
    owned(t, "anthropic/claude-opus-5-5", "high");
    await t.call({ action: "send", session: "sowned000001", text: "Yes, go ahead." });
    expect(t.asked).toHaveLength(0);
    expect(t.calls.filter((c) => c.command !== "usage").map((c) => c.command)).toEqual(["send"]);
  });

  it("send with a gated effort shows the card and sends nothing", async () => {
    const t = setup({ "set-model": () => ({ ok: false, approval: "needed", error: "needs Nima's yes: effort max" }) });
    owned(t);
    const res = await t.call({ action: "send", session: "sowned000001", text: "Think hard.", effort: "max" });
    expect(res).toMatchObject({ approval: "pending" });
    expect(t.calls.filter((c) => c.command !== "usage").map((c) => c.command)).toEqual(["set-model"]);
    expect(t.posted).toHaveLength(1);
  });
});

describe("quiet Studio: Jev middleman for Studio's own job wake-ups", () => {
  const question = {
    id: "wbq1",
    session: "s1",
    result: "CI green on 1a2b3c",
    sessionTitle: "E2E",
    sessionStatus: "working",
    sessionSummary: "Waiting for CI to merge PR #9",
  };
  const verdicts = (t: ReturnType<typeof setup>) =>
    t.calls.filter((c) => c.command === "jev-verdict").map((c) => c.args);

  it("answers skip when Jev is sure the session would do nothing, once per question", async () => {
    const t = setup({ "jev-verdict": (a) => ({ ok: true, verdict: a.verdict }) }, null, async () => 0.95);
    await t.bridge.handle("nima2", t.snap({ jev: [question] }));
    await vi.waitFor(() => expect(verdicts(t)).toHaveLength(1));
    expect(verdicts(t)[0]).toMatchObject({ id: "wbq1", verdict: "skip", p: 0.95 });
    await t.bridge.handle("nima2", t.snap({ jev: [question] }));
    expect(verdicts(t)).toHaveLength(1);
  });

  it("answers turn when Jev is unsure or cannot answer", async () => {
    for (const p of [0.6, null]) {
      const t = setup({}, null, async () => p);
      await t.bridge.handle("nima2", t.snap({ jev: [question] }));
      await vi.waitFor(() => expect(verdicts(t)).toHaveLength(1));
      expect(verdicts(t)[0]).toMatchObject({ verdict: "turn" });
    }
  });

  it("a shadow bridge neither offers to answer nor answers", async () => {
    const t = setup({}, null, async () => 0.99);
    writeFileSync(join(t.home, "mana-bridge/mode"), "shadow");
    await t.bridge.handle("nima2", t.snap({ jev: [question] }));
    await t.bridge.watch("nima2", "-");
    expect(verdicts(t)).toHaveLength(0);
    expect(t.calls.find((c) => c.command === "watch")?.args.jev).toBeUndefined();
  });

  it("a live bridge tells Studio it answers", async () => {
    const t = setup();
    await t.bridge.watch("nima2", "-");
    expect(t.calls.find((c) => c.command === "watch")?.args.jev).toBe(true);
  });
});
