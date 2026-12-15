import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { z } from "zod";
import type { ManaStudioArgs } from "../../backend/agent/mana-studio-tool";
import { StudioBridge } from "./studio-bridge";
import { StudioTool } from "./studio-tool";

const PROJECTS = {
  nima: {
    device: "nima",
    projects: [
      { slug: "trace", name: "trace", dir: "/data/projects/trace", machine: null },
      { slug: "aaif-sajad", name: "aaif", dir: "/home/sajad/aaif", machine: "sajad-laptop" },
    ],
  },
  sajad: {
    device: "sajad-HP",
    projects: [
      { slug: "trace", name: "trace", dir: "/home/sajad/trace", machine: null },
      { slug: "trace-nima", name: "trace", dir: "/data/projects/trace", machine: "nima-laptop" },
    ],
  },
};

const argsSchema = z.looseObject({ session: z.string().optional() });
type Args = z.infer<typeof argsSchema>;
type Calls = { account: string; command: string; args: Args }[];
type Answers = { [command: string]: ((account: string, args: Args) => unknown) | undefined };

function setup(answers: Answers = {}) {
  const home = mkdtempSync(join(tmpdir(), "mana-tool-"));
  mkdirSync(join(home, "gateway-state"), { recursive: true });
  mkdirSync(join(home, "home/OpenBot/Shared/studio"), { recursive: true });
  writeFileSync(join(home, "gateway-state/credits.json"), JSON.stringify({ order: ["sajad", "nima", "nima2"] }));
  writeFileSync(join(home, "home/OpenBot/Shared/studio/groups.json"), JSON.stringify({ trace: "Trace" }));
  const calls: Calls = [];
  const hub = {
    shell: async (account: string, cmd: string) => {
      if (cmd.startsWith("cat ") || cmd.startsWith("mkdir")) return { code: 0, stdout: "ok\n", stderr: "" };
      const [, command = "", arg = ""] = cmd.match(/bridge_remote\.py (\S+) (\S+)/u) ?? [];
      const args = argsSchema.parse(JSON.parse(Buffer.from(arg, "base64").toString()));
      calls.push({ account, command, args });
      const answer =
        answers[command]?.(account, args) ??
        (command === "projects"
          ? account === "sajad"
            ? PROJECTS.sajad
            : PROJECTS.nima
          : command === "start"
            ? { ok: true, session: "sabcdefgh1234" }
            : command === "usage"
              ? { ok: true, used: 0 }
              : { ok: true });
      return { code: 0, stdout: `${JSON.stringify(answer)}\n`, stderr: "" };
    },
  };
  const bridge = new StudioBridge({
    hub,
    host: { agents: () => [], postCard: () => true, closeCard: () => {}, wake: async () => {} },
    home,
    log: () => {},
  });
  const tool = new StudioTool(bridge, { home });
  const call = (agent: string, args: ManaStudioArgs) => tool.call({ agentId: `id-${agent}`, agentName: agent, args });
  return { home, calls, bridge, tool, call };
}

describe("mana_studio tool", () => {
  it("starts in the richest account with the project of the same machine, under the agent's own name", async () => {
    const t = setup();
    const res = await t.call("Trace Engineer", {
      action: "start",
      project: "trace",
      title: "Fix login",
      text: "Brief.",
    });
    expect(res).toMatchObject({ ok: true, session: "sabcdefgh1234", account: "sajad" });
    const start = t.calls.find((c) => c.command === "start");
    expect(start).toMatchObject({
      account: "sajad",
      args: {
        agent: "Trace Engineer",
        project: "trace-nima",
        group: "Trace",
        model: "anthropic/claude-sonnet-5-5",
        effort: "medium",
      },
    });
    expect(t.bridge.owners().sabcdefgh1234).toMatchObject({ agentId: "id-Trace Engineer", account: "sajad" });
    const legacy = JSON.parse(readFileSync(join(t.home, "home/OpenBot/Shared/studio/session-accounts.json"), "utf8"));
    expect(legacy.sabcdefgh1234).toBe("sajad");
  });

  it("starts the cloud twin by default, the laptop project only on request, with the standing approvals", async () => {
    const t = setup({
      projects: (account) => ({
        device: account === "nima" ? "nima" : "sajad-HP",
        projects: [
          {
            slug: "trace",
            name: "trace",
            dir: "/data/projects/trace",
            machine: account === "nima" ? "nima" : "nima-laptop",
          },
          { slug: "trace-cloud", name: "trace", dir: "/cloud/trace", machine: "cloud" },
          { slug: "tosanbroker", name: "tosanBroker", dir: "/data/projects/tosanBroker", machine: "nima" },
          { slug: "tosanbroker-cloud", name: "tosanBroker", dir: "/cloud/tosanBroker", machine: "cloud" },
          { slug: "dayiomid", name: "DayiOmid", dir: "/data/projects/DayiOmid", machine: "nima" },
          { slug: "azin-cloud", name: "Azin", dir: "/cloud/azin-crm", machine: "cloud" },
        ],
      }),
    });
    writeFileSync(
      join(t.home, "home/OpenBot/Shared/studio/projects.json"),
      JSON.stringify({ DayiOmid: { what: "Azin CRM", cloud: "azin-cloud" } }),
    );
    const start = async (project: string, extra: Partial<ManaStudioArgs> = {}) => {
      t.calls.length = 0;
      const res = await t.call("A", {
        action: "start",
        project,
        title: "T",
        text: "Brief.",
        account: "nima",
        ...extra,
      });
      return { res, args: t.calls.find((c) => c.command === "start")?.args };
    };
    const trace = await start("trace");
    expect(trace.res).toMatchObject({ ok: true, project: "trace-cloud", machine: "cloud" });
    expect(String(trace.args?.brief)).toMatch(/^Brief\.\n\nStanding approvals are in Shared\/approval-policy\.md/u);
    expect((await start("tosanBroker")).args?.project).toBe("tosanbroker-cloud");
    expect((await start("DayiOmid")).args?.project).toBe("azin-cloud");
    expect((await start("trace", { machine: "laptop" })).args?.project).toBe("trace");
    expect((await start("tosanBroker", { machine: "laptop" })).res.error).toMatch(/ambiguous/u);
    expect((await start("trace", { account: "sajad" })).args?.project).toBe("trace-cloud");
    const own = await start("trace", { text: "Brief. Rules: Shared/approval-policy.md." });
    expect(own.args?.brief).toBe("Brief. Rules: Shared/approval-policy.md.");
  });

  it("only the starter may send or stop; a linked agent may read status", async () => {
    const t = setup();
    await t.call("Trace Engineer", { action: "start", project: "trace", title: "T", text: "B", account: "nima" });
    expect(t.calls.find((c) => c.command === "start")?.args.project).toBe("trace");
    const other = await t.call("TosanAgent", { action: "send", session: "sabcdefgh1234", text: "hi" });
    expect(other.ok).toBe(false);
    expect((await t.call("TosanAgent", { action: "status", session: "sabcdefgh1234" })).ok).toBe(false);
    await t.call("TosanAgent", { action: "link", session: "sabcdefgh1234" });
    expect((await t.call("TosanAgent", { action: "status", session: "sabcdefgh1234" })).ok).toBe(true);
    expect((await t.call("TosanAgent", { action: "stop", session: "sabcdefgh1234" })).ok).toBe(false);
    const sent = await t.call("Trace Engineer", { action: "send", session: "sabcdefgh1234", text: "go on" });
    expect(sent).toMatchObject({ ok: true, account: "nima" });
    expect(t.calls.find((c) => c.command === "send")?.args).toMatchObject({ agent: "Trace Engineer", text: "go on" });
  });

  it("refuses at the 24 h budget", async () => {
    const t = setup({ usage: () => ({ ok: true, used: 300 }) });
    await t.call("A", { action: "start", project: "trace", title: "T", text: "B", account: "nima" });
    const second = await t.call("A", { action: "start", project: "trace", title: "T", text: "B", account: "nima" });
    expect(second.ok).toBe(false);
    expect(second.error).toContain("Budget reached");
  });

  it("refuses an unknown or ambiguous project", async () => {
    const t = setup();
    const res = await t.call("A", { action: "start", project: "nope", title: "T", text: "B" });
    expect(res).toMatchObject({ ok: false });
    expect(res.error).toContain("Unknown project");
  });

  it("moves a quiet session whose copy is complete, and refuses a busy one", async () => {
    let busy = true;
    const t = setup({
      probe: (account) => ({
        ok: true,
        exists: true,
        machine: account === "nima" ? "nima" : "nima-laptop",
        device: account === "nima" ? "nima" : "sajad-HP",
        generating: account === "nima" && busy,
        messages: ["m1", "m2"],
        policies: account === "nima" ? { nima: "all" } : { "nima-laptop": "auto" },
        work: { state: "complete", active: 0 },
      }),
    });
    await t.call("A", { action: "start", project: "trace", title: "T", text: "B", account: "nima" });
    const refused = await t.call("A", { action: "move", session: "sabcdefgh1234", account: "sajad" });
    expect(refused.ok).toBe(false);
    busy = false;
    const dry = await t.call("A", { action: "move", session: "sabcdefgh1234", account: "sajad", dryRun: true });
    expect(dry).toMatchObject({ ok: true, dryRun: true, from: "nima", to: "sajad" });
    expect(dry.notePermissions).toContain("more permission cards");
    expect(t.bridge.accountOf("sabcdefgh1234")).toBe("nima");
    await t.call("A", { action: "move", session: "sabcdefgh1234", account: "sajad" });
    expect(t.bridge.accountOf("sabcdefgh1234")).toBe("sajad");
    expect((await t.call("B", { action: "move", session: "sabcdefgh1234", account: "nima" })).ok).toBe(false);
  });
  it("a linked account agent may move a session from or to its account; other linked agents only dry-run (15 Dec)", async () => {
    const t = setup({
      probe: () => ({
        ok: true,
        exists: true,
        machine: "nima",
        device: "nima",
        generating: false,
        messages: ["m1"],
        policies: { nima: "all" },
        work: { state: "complete", active: 0 },
      }),
    });
    await t.call("A", { action: "start", project: "trace", title: "T", text: "B", account: "nima" });
    await t.call("Mana: Nima 2", { action: "link", session: "sabcdefgh1234" });
    await t.call("TosanAgent", { action: "link", session: "sabcdefgh1234" });
    const dry = await t.call("TosanAgent", {
      action: "move",
      session: "sabcdefgh1234",
      account: "nima2",
      dryRun: true,
    });
    expect(dry).toMatchObject({ ok: true, dryRun: true });
    expect((await t.call("TosanAgent", { action: "move", session: "sabcdefgh1234", account: "nima2" })).ok).toBe(false);
    expect(
      (await t.call("Stranger", { action: "move", session: "sabcdefgh1234", account: "nima2", dryRun: true })).ok,
    ).toBe(false);
    expect((await t.call("Mana: Nima 2", { action: "move", session: "sabcdefgh1234", account: "nima2" })).ok).toBe(
      true,
    );
    expect(t.bridge.accountOf("sabcdefgh1234")).toBe("nima2");
  });
});
