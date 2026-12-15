import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { z } from "zod";
import { type ServerCard, type Snapshot, StudioBridge, type StudioBridgeHost } from "./studio-bridge";

const payloadSchema = z.looseObject({ event: z.string().optional(), session: z.string().optional() });
const relayedSchema = z.looseObject({ ask: z.string(), action: z.string(), text: z.string() });

const AGENTS = [
  { id: "a-trace", name: "Trace Engineer" },
  { id: "a-nima", name: "Mana: Nima" },
  { id: "a-sajad", name: "Mana: Sajad" },
];

function setup(
  mode: "live" | "shadow" | null,
  routing: Record<string, string> = {},
  state?: unknown,
  nothingChance: (s: Record<string, string>) => Promise<number | null> = async () => null,
) {
  const home = mkdtempSync(join(tmpdir(), "mana-bridge-"));
  mkdirSync(join(home, "mana-bridge"), { recursive: true });
  mkdirSync(join(home, "home/OpenBot/Shared/studio"), { recursive: true });
  if (mode) writeFileSync(join(home, "mana-bridge/mode"), mode);
  if (state) writeFileSync(join(home, "mana-bridge/state.json"), JSON.stringify(state));
  writeFileSync(join(home, "home/OpenBot/Shared/studio/session-accounts.json"), JSON.stringify(routing));
  const posted: { agentId: string; key: string; card: ServerCard; respond: (r: unknown) => void }[] = [];
  const closed: { key: string; outcome: string }[] = [];
  const woken: { agentId: string; payload: z.infer<typeof payloadSchema> }[] = [];
  const shells: { account: string; cmd: string }[] = [];
  const host: StudioBridgeHost = {
    agents: () => AGENTS,
    postCard: (agentId, key, card, respond) => {
      posted.push({ agentId, key, card, respond });
      return true;
    },
    closeCard: (key, outcome) => closed.push({ key, outcome }),
    wake: async (agentId, _name, _instruction, payload) => {
      woken.push({ agentId, payload: payloadSchema.parse(JSON.parse(payload)) });
    },
  };
  let clock = 1_800_000_000_000;
  const hub = {
    shell: async (account: string, cmd: string) => {
      shells.push({ account, cmd });
      if (cmd.startsWith("cat ")) return { code: 0, stdout: "", stderr: "" };
      if (cmd.startsWith("mkdir")) return { code: 0, stdout: "ok\n", stderr: "" };
      if (cmd.includes("bridge_remote.py status "))
        return {
          code: 0,
          stdout: `${JSON.stringify({ ok: true, receipt: { kind: "pr", pr: 7 }, receiptMissing: false, waitingForApproval: false, work: { state: "complete" }, recent: [{ text: "Merged #7, CI green." }] })}\n`,
          stderr: "",
        };
      return { code: 0, stdout: '{"result": "answered"}\n', stderr: "" };
    },
  };
  const lines: string[] = [];
  const bridge = new StudioBridge({
    hub,
    host,
    home,
    log: (line) => lines.push(line),
    now: () => clock,
    nothingChance,
  });
  /** Handle a snapshot as the live loop would over time: now and again after the settle time and wake gap passed. */
  const settle = async (account: Parameters<StudioBridge["handle"]>[0], s: Snapshot) => {
    await bridge.handle(account, s);
    clock += 11 * 60_000;
    await bridge.handle(account, s);
  };
  return {
    bridge,
    posted,
    closed,
    woken,
    shells,
    home,
    settle,
    lines,
    tick: (ms: number) => (clock += ms),
    now: () => clock,
  };
}

const snap = (part: Partial<Snapshot>): Snapshot => ({
  sig: "s",
  cards: [],
  asks: [],
  sessions: {},
  owners: {},
  ...part,
});

describe("Mana Studio bridge", () => {
  it("shows a session's permission card to its agent and relays the approval", async () => {
    const t = setup("live");
    await t.bridge.handle(
      "nima",
      snap({ cards: [{ card: "c1", session: "s1", owners: ["Trace Engineer"], cmd: "ls", machine: "nima" }] }),
    );
    expect(t.posted).toHaveLength(1);
    expect(t.posted[0]?.agentId).toBe("a-trace");
    expect(t.posted[0]?.card.spec.type).toBe("confirm");
    const out = await t.posted[0]?.card.confirmed?.run();
    expect(out).toEqual({ result: "answered" });
    expect(t.shells.some((s) => s.cmd.includes("answer-card"))).toBe(true);
    // the same card is not shown twice; once gone it is not closed again (answered here)
    await t.bridge.handle("nima", snap({ cards: [{ card: "c1", session: "s1", owners: ["Trace Engineer"] }] }));
    expect(t.posted).toHaveLength(1);
    await t.bridge.handle("nima", snap({}));
    expect(t.closed).toHaveLength(0);
  });

  it("leaves Nima's own Studio sessions alone and sends agent commands to the account's agent", async () => {
    const t = setup("live");
    await t.bridge.handle(
      "sajad",
      snap({
        cards: [
          { card: "c2", session: "s9", owners: [] },
          { card: "c3", session: null, cmd: "whoami" },
        ],
      }),
    );
    expect(t.posted.map((p) => p.agentId)).toEqual(["a-sajad"]);
  });

  it("closes a card that was answered in Studio", async () => {
    const t = setup("live");
    await t.bridge.handle("nima", snap({ cards: [{ card: "c4", session: "s1", owners: ["Trace Engineer"] }] }));
    await t.bridge.handle("nima", snap({}));
    expect(t.closed).toHaveLength(1);
    expect(t.closed[0]?.key).toBe(t.posted[0]?.key);
  });

  it("only logs in shadow mode, then shows for real once live", async () => {
    const t = setup(null);
    const s = snap({
      asks: [{ ask: "q1", session: "s1", kind: "question", owners: ["Trace Engineer"], question: "Go?" }],
    });
    await t.bridge.handle("nima", s);
    expect(t.posted).toHaveLength(0);
    writeFileSync(join(t.home, "mana-bridge/mode"), "live");
    await t.bridge.handle("nima", s);
    expect(t.posted).toHaveLength(1);
    expect(t.posted[0]?.card.confirmed?.actionId).toBe("approve");
  });

  it("relays a typed answer to a question", async () => {
    const t = setup("live");
    await t.bridge.handle(
      "nima",
      snap({ asks: [{ ask: "q2", session: "s1", kind: "question", owners: ["Trace Engineer"], question: "Which?" }] }),
    );
    t.posted[0]?.respond({
      contentItems: [{ text: JSON.stringify({ status: "answered", actionId: "_text", text: "the second one" }) }],
    });
    await vi.waitFor(() => expect(t.shells.some((s) => s.cmd.includes("answer-ask"))).toBe(true));
    const relayed = t.shells.find((s) => s.cmd.includes("answer-ask"));
    const arg = relayedSchema.parse(JSON.parse(Buffer.from(relayed?.cmd.split(" ").pop() ?? "", "base64").toString()));
    expect(arg).toMatchObject({ ask: "q2", action: "_text", text: "the second one" });
  });

  it("wakes the owner once when its session finishes, only from the account it runs in", async () => {
    const t = setup("live", { s2: "sajad" });
    const state = (status: string, updatedAt: number) => ({
      // times in ms; a session counts as finished only 5 s after it was created
      status,
      updatedAt,
      createdAt: 1,
      summary: "done: tests pass",
      work: { state: "complete", active: 0 },
    });
    const owners = { s1: ["Trace Engineer"], s2: ["Trace Engineer"] };
    await t.settle("nima", snap({ owners, sessions: { s1: state("working", 10_000), s2: state("working", 10_000) } }));
    expect(t.woken).toHaveLength(0);
    await t.settle("nima", snap({ owners, sessions: { s1: state("idle", 20_000), s2: state("idle", 20_000) } }));
    expect(t.woken.map((w) => w.payload.session)).toEqual(["s1"]);
    await t.settle("nima", snap({ owners, sessions: { s1: state("idle", 20_000) } }));
    expect(t.woken).toHaveLength(1);
  });

  it("wakes the owner when a turn ends without a summary (15 Dec: 12 of 22 sessions never woke)", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"], s2: ["Trace Engineer"] };
    const created = 1_800_000_000_000 - 300_000;
    const s = (status: string, updatedAt: number) => ({
      status,
      updatedAt,
      createdAt: created,
      work: { state: "complete" },
    });
    // s2 has just been created and is idle before its turn starts: no wake.
    const fresh = { status: "idle", updatedAt: created + 2_000, createdAt: created, work: { state: "complete" } };
    await t.settle("nima", snap({ owners, sessions: { s1: s("working", created + 60_000) } }));
    await t.settle("nima", snap({ owners, sessions: { s1: s("idle", created + 241_000), s2: fresh } }));
    await t.settle("nima", snap({ owners, sessions: { s1: s("idle", created + 241_000), s2: fresh } }));
    expect(t.woken.map((w) => [w.payload.session, w.payload.event])).toEqual([["s1", "finished"]]);
    expect(t.lines.some((l) => l.includes("no-summary s1"))).toBe(true);
  });

  it("wakes the owner when its session waits on Nima without a question card", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (status: string) => ({ status, updatedAt: 5, createdAt: 1, summary: "x", work: { state: "complete" } });
    await t.settle("nima", snap({ owners, sessions: { s1: s("working") } }));
    await t.settle("nima", snap({ owners, sessions: { s1: s("blocked") } }));
    await t.settle("nima", snap({ owners, sessions: { s1: s("blocked") } }));
    expect(t.woken).toHaveLength(1);
    expect(t.woken[0]?.payload).toMatchObject({ event: "needs-attention", why: ["status blocked"] });
  });

  it("wakes once when a turn ends in review with a receipt, even while its CI job still runs (12 Dec smxke2m2jam7k)", async () => {
    const t = setup("live", { s1: "sajad" });
    const owners = { s1: ["Trace Engineer"] };
    const base = t.now();
    type Work = { state: string; active: number; agents: number; jobs: number };
    const s = (
      status: string,
      updatedAt: number,
      work: Work,
      summary = "PRs #80/#81 open, CI running",
      receipt = "pr",
    ) => ({
      status,
      updatedAt: base + updatedAt,
      createdAt: base,
      summary,
      receipt,
      work,
    });
    const turn = { state: "running", active: 1, agents: 1, jobs: 0 };
    const ciOnly = { state: "running", active: 1, agents: 0, jobs: 1 };
    const quiet = { state: "complete", active: 0, agents: 0, jobs: 0 };
    await t.settle("sajad", snap({ owners, sessions: { s1: s("working", 10_000, turn, "", "") } }));
    // receipt and "review" written mid-turn: not finished yet
    await t.settle("sajad", snap({ owners, sessions: { s1: s("review", 20_000, turn) } }));
    expect(t.woken).toHaveLength(0);
    // the turn ends; only the CI watcher job runs: finished, once
    await t.settle("sajad", snap({ owners, sessions: { s1: s("review", 30_000, ciOnly) } }));
    expect(t.woken.map((w) => w.payload.event)).toEqual(["finished"]);
    // later writes with nothing new (job updates, review -> idle, job done): no more wakes
    await t.settle("sajad", snap({ owners, sessions: { s1: s("review", 31_000, ciOnly) } }));
    await t.settle("sajad", snap({ owners, sessions: { s1: s("idle", 32_000, ciOnly) } }));
    await t.settle("sajad", snap({ owners, sessions: { s1: s("idle", 40_000, quiet) } }));
    expect(t.woken).toHaveLength(1);
    // a new turn with a new result: one more wake
    await t.bridge.handle("sajad", snap({ owners, sessions: { s1: s("working", 50_000, turn) } }));
    await t.settle("sajad", snap({ owners, sessions: { s1: s("idle", 60_000, quiet, "#80 merged, CI green") } }));
    await t.settle("sajad", snap({ owners, sessions: { s1: s("idle", 61_000, quiet, "#80 merged, CI green") } }));
    expect(t.woken.map((w) => w.payload.summary)).toEqual(["PRs #80/#81 open, CI running", "#80 merged, CI green"]);
  });

  it("wakes needs-attention once per reason and summary, not on every write (12 Dec smxk6kgdxtwde)", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (updatedAt: number, summary: string) => ({
      status: "needs-you",
      updatedAt,
      createdAt: 1,
      summary,
      work: { state: "complete", active: 0, agents: 0, jobs: 0 },
    });
    await t.settle("nima", snap({ owners, sessions: { s1: { ...s(5_000, "x"), status: "working" } } }));
    for (const at of [10_000, 11_000, 12_000, 13_000, 14_000])
      await t.settle("nima", snap({ owners, sessions: { s1: s(at, "needs the DigiPay takes") } }));
    expect(t.woken).toHaveLength(1);
    await t.settle("nima", snap({ owners, sessions: { s1: s(20_000, "needs a deploy yes") } }));
    expect(t.woken.map((w) => w.payload.event)).toEqual(["needs-attention", "needs-attention"]);
  });

  it("reads a state file from before fingerprints without waking for old results", async () => {
    const t = setup("live", {}, { boot: 1, finished: { s1: 30_000, s2: 30_000 }, attention: {}, shown: {} });
    const owners = { s1: ["Trace Engineer"], s2: ["Trace Engineer"] };
    const done = (updatedAt: number) => ({
      status: "idle",
      updatedAt,
      createdAt: 1,
      summary: "ok",
      work: { state: "complete", agents: 0 },
    });
    await t.settle("nima", snap({ owners, sessions: { s1: done(30_000), s2: done(45_000) } }));
    expect(t.woken.map((w) => w.payload.session)).toEqual(["s2"]);
    await t.settle("nima", snap({ owners, sessions: { s1: done(31_000), s2: done(46_000) } }));
    expect(t.woken).toHaveLength(1);
  });
  it("does not wake for blocked when its question card follows within the settle time (14 Dec cost)", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (status: string) => ({ status, updatedAt: 5, createdAt: 1, summary: "x", work: { state: "complete" } });
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("working") } }));
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("blocked") } }));
    t.tick(20_000);
    const asks = [
      { ask: "q1", session: "s1", kind: "question" as const, owners: ["Trace Engineer"], question: "Go ahead?" },
    ];
    await t.bridge.handle("nima", snap({ owners, asks, sessions: { s1: s("blocked") } }));
    t.tick(5 * 60_000);
    await t.bridge.handle("nima", snap({ owners, asks, sessions: { s1: s("blocked") } }));
    expect(t.woken).toHaveLength(0);
  });

  it("wakes once with the latest result when short turns keep finishing (14 Dec smxm9p2x23i4q: 25 wakes)", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (status: string, summary: string, agents: number) => ({
      status,
      updatedAt: t.now(),
      createdAt: 1,
      summary,
      receipt: "pr",
      work: { state: agents ? "running" : "complete", active: agents, agents, jobs: 0 },
    });
    for (let i = 1; i <= 6; i += 1) {
      await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("working", `CI run ${i}`, 1) } }));
      t.tick(30_000);
      await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("review", `CI run ${i} green`, 0) } }));
      t.tick(60_000);
    }
    expect(t.woken).toHaveLength(0);
    t.tick(3 * 60_000);
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("review", "CI run 6 green", 0) } }));
    expect(t.woken.map((w) => w.payload.summary)).toEqual(["CI run 6 green"]);
    // a new result right after a wake waits for the gap
    t.tick(60_000);
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("review", "merged", 0) } }));
    t.tick(3 * 60_000);
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("review", "merged", 0) } }));
    expect(t.woken).toHaveLength(1);
    t.tick(7 * 60_000);
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("review", "merged", 0) } }));
    expect(t.woken.map((w) => w.payload.summary)).toEqual(["CI run 6 green", "merged"]);
  });

  it("never holds a result back longer than 30 minutes", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (summary: string, agents: number) => ({
      status: agents ? "working" : "review",
      updatedAt: t.now(),
      createdAt: 1,
      summary,
      work: { state: agents ? "running" : "complete", active: agents, agents, jobs: 0 },
    });
    for (let i = 0; i < 40; i += 1) {
      await t.bridge.handle("nima", snap({ owners, sessions: { s1: s(`step ${i}`, i % 2) } }));
      t.tick(60_000);
    }
    expect(t.woken).toHaveLength(1);
  });
  it("asks Jev before a wake and drops it only when Jev is sure and nobody waits on Nima (14 Dec cost)", async () => {
    const asked: Record<string, string>[] = [];
    const t = setup("live", {}, undefined, async (s) => {
      asked.push(s);
      const summary = s.summary ?? "";
      return summary.startsWith("unsure") ? 0.6 : summary.startsWith("down") ? null : 0.97;
    });
    const owners = { s1: ["Trace Engineer"], s2: ["Trace Engineer"], s3: ["Trace Engineer"], s4: ["Trace Engineer"] };
    const s = (status: string, summary: string) => ({
      status,
      updatedAt: 50_000,
      createdAt: 1,
      summary,
      work: { state: "complete", active: 0, agents: 0, jobs: 0 },
    });
    const sessions = {
      s1: s("idle", "CI still running on #120, nothing new"),
      s2: s("blocked", "CI still running on #120"),
      s3: s("idle", "PR #31 green, ready for Nima's merge OK"),
      s4: s("idle", "unsure: report written"),
    };
    await t.bridge.handle(
      "nima",
      snap({ owners, sessions: Object.fromEntries(Object.keys(sessions).map((k) => [k, s("working", "x")])) }),
    );
    await t.settle("nima", snap({ owners, sessions }));
    // s1 dropped (Jev 0.97); s2 waits on a person and s3 mentions Nima: never asked; s4: Jev unsure -> wake
    expect(t.woken.map((w) => w.payload.session).sort()).toEqual(["s2", "s3", "s4"]);
    expect(asked.map((a) => a.summary).sort()).toEqual([
      "CI still running on #120, nothing new",
      "unsure: report written",
    ]);
    expect(t.lines.some((line) => line.includes("jev-skip finished s1"))).toBe(true);
    // Jev down: wake as before
    await t.settle("nima", snap({ owners, sessions: { s1: s("idle", "down: merged #120") } }));
    expect(t.woken.map((w) => w.payload.session)).toContain("s1");
  });
  it("puts the session's result in a finished wake so the captain needs no status call (14 Dec cost)", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (status: string) => ({
      status,
      updatedAt: 50_000,
      createdAt: 1,
      summary: "Merged #7",
      work: { state: "complete", active: 0, agents: 0, jobs: 0 },
    });
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("working") } }));
    await t.settle("nima", snap({ owners, sessions: { s1: s("idle") } }));
    expect(t.woken).toHaveLength(1);
    expect(t.woken[0]?.payload.result).toEqual({
      receipt: { kind: "pr", pr: 7 },
      receiptMissing: false,
      waitingForApproval: false,
      work: { state: "complete" },
      lastMessage: "Merged #7, CI green.",
    });
  });
});
