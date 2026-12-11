import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { type ServerCard, type Snapshot, StudioBridge, type StudioBridgeHost } from "./studio-bridge";

const AGENTS = [
  { id: "a-trace", name: "Trace Engineer" },
  { id: "a-nima", name: "Mana: Nima" },
  { id: "a-sajad", name: "Mana: Sajad" },
];

function setup(mode: "live" | "shadow" | null, routing: Record<string, string> = {}) {
  const home = mkdtempSync(join(tmpdir(), "mana-bridge-"));
  mkdirSync(join(home, "mana-bridge"), { recursive: true });
  mkdirSync(join(home, "home/OpenBot/Shared/studio"), { recursive: true });
  if (mode) writeFileSync(join(home, "mana-bridge/mode"), mode);
  writeFileSync(join(home, "home/OpenBot/Shared/studio/session-accounts.json"), JSON.stringify(routing));
  const posted: { agentId: string; key: string; card: ServerCard; respond: (r: unknown) => void }[] = [];
  const closed: { key: string; outcome: string }[] = [];
  const woken: { agentId: string; payload: Record<string, unknown> }[] = [];
  const shells: { account: string; cmd: string }[] = [];
  const host: StudioBridgeHost = {
    agents: () => AGENTS,
    postCard: (agentId, key, card, respond) => {
      posted.push({ agentId, key, card, respond });
      return true;
    },
    closeCard: (key, outcome) => closed.push({ key, outcome }),
    wake: async (agentId, _name, _instruction, payload) => {
      woken.push({ agentId, payload: JSON.parse(payload) as Record<string, unknown> });
    },
  };
  let clock = 1_800_000_000_000;
  const hub = {
    shell: async (account: string, cmd: string) => {
      shells.push({ account, cmd });
      if (cmd.startsWith("cat ")) return { code: 0, stdout: "", stderr: "" };
      if (cmd.startsWith("mkdir")) return { code: 0, stdout: "ok\n", stderr: "" };
      return { code: 0, stdout: '{"result": "answered"}\n', stderr: "" };
    },
  };
  const bridge = new StudioBridge({ hub, host, home, log: () => {}, now: () => clock });
  return { bridge, posted, closed, woken, shells, home, tick: (ms: number) => (clock += ms), now: () => clock };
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
    await new Promise((resolve) => setTimeout(resolve, 10));
    const relayed = t.shells.find((s) => s.cmd.includes("answer-ask"));
    const arg = JSON.parse(Buffer.from(relayed?.cmd.split(" ").pop() ?? "", "base64").toString()) as Record<
      string,
      unknown
    >;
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
    await t.bridge.handle(
      "nima",
      snap({ owners, sessions: { s1: state("working", 10_000), s2: state("working", 10_000) } }),
    );
    expect(t.woken).toHaveLength(0);
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: state("idle", 20_000), s2: state("idle", 20_000) } }));
    expect(t.woken.map((w) => w.payload.session)).toEqual(["s1"]);
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: state("idle", 20_000) } }));
    expect(t.woken).toHaveLength(1);
  });

  it("wakes the owner when its session waits on Nima without a question card", async () => {
    const t = setup("live");
    const owners = { s1: ["Trace Engineer"] };
    const s = (status: string) => ({ status, updatedAt: 5, createdAt: 1, summary: "x", work: { state: "complete" } });
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("working") } }));
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("blocked") } }));
    await t.bridge.handle("nima", snap({ owners, sessions: { s1: s("blocked") } }));
    expect(t.woken).toHaveLength(1);
    expect(t.woken[0]?.payload).toMatchObject({ event: "needs-attention", why: ["status blocked"] });
  });
});
