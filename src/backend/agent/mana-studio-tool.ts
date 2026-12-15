import { Effect } from "effect";
import { z } from "zod";
import { openBotToolFailure, openBotToolResult } from "./routine-tools";

/**
 * ManaBot: the built-in mana_studio tool. Agents start and steer Mana Studio sessions with it, under their own name;
 * OpenBot knows the calling agent, so only the agent that started a session can send to it or stop it. The work is
 * done in src/main/mana/studio-tool.ts, which registers itself with setManaStudioHandler on a ManaBot server.
 */
export const MANA_STUDIO_TOOL = "mana_studio";

export const MANA_STUDIO_ACTIONS = [
  "projects",
  "start",
  "send",
  "status",
  "stop",
  "list",
  "link",
  "move",
  "set_model",
  "handoff",
] as const;
export const MANA_STUDIO_EFFORTS = ["low", "medium", "high", "xhigh", "max"] as const;
export const MANA_ACCOUNT_CHOICES = ["nima", "nima2", "sajad", "sajad2", "richest"] as const;

export const manaStudioToolSchema = z.object({
  action: z.enum(MANA_STUDIO_ACTIONS),
  session: z
    .string()
    .regex(/^s[a-z0-9]{8,20}$/u)
    .optional()
    .describe("Session id, for send, status, stop, link, move, set_model, handoff (the old session)."),
  project: z.string().min(1).max(120).optional().describe("start: project slug or name, from action projects."),
  title: z.string().min(1).max(120).optional().describe("start: 3-7 words. handoff: optional new title."),
  text: z
    .string()
    .min(1)
    .max(30_000)
    .optional()
    .describe("start: the full brief. send: the message. handoff: the new job (the old session's state is added)."),
  model: z
    .string()
    .max(80)
    .optional()
    .describe(
      "start, send, set_model, handoff. Leave it out (and effort) and Jev picks the cheapest fitting one: Haiku low, Sonnet medium or Opus high; on send it switches only when the work changes. Free: anthropic/claude-haiku-5-5, anthropic/claude-sonnet-5-5, anthropic/claude-opus-5-5. Fable or Astra need Nima's yes (a card).",
    ),
  effort: z
    .enum(MANA_STUDIO_EFFORTS)
    .optional()
    .describe("start, send, set_model, handoff. xhigh and max need Nima's yes (a card). Haiku: up to high."),
  account: z
    .enum(MANA_ACCOUNT_CHOICES)
    .optional()
    .describe("start, move: Mana account. Default: the one with the most credits."),
  machine: z
    .enum(["cloud", "laptop"])
    .optional()
    .describe(
      "start: default cloud (a laptop project with a cloud twin runs as the twin). laptop only for Bluetooth or Nima's own local files.",
    ),
  last: z.number().int().min(1).max(10).optional().describe("status: how many recent messages, default 3."),
  dryRun: z.boolean().optional().describe("move: only check, do not move."),
});
export type ManaStudioArgs = z.infer<typeof manaStudioToolSchema>;

export const MANA_STUDIO_TOOL_DEFINITIONS = [
  {
    name: MANA_STUDIO_TOOL,
    description: [
      "Start and steer Mana Studio sessions (coding sessions on Nima's machines) under your own name.",
      "projects lists the projects; start creates a session (project, title, text = full brief) in the Mana account with",
      "the most credits; send, status, stop act on a session you started; list shows yours; link watches a session you",
      "did not start (its questions reach Nima as cards in your chat); move continues one of yours in another account",
      "(dryRun first, only between turns). set_model changes a session's model or effort from its next turn. handoff",
      "starts a fresh session for a new job on the same project (with the old session's state) and archives the old one:",
      "one job per session. Fable, Astra or effort above high: the tool shows Nima a card and runs the call itself if he",
      "says yes; nothing runs before that. Sessions run on the cloud box by default; machine laptop only when the work",
      "needs Nima's laptop (Bluetooth, his local files). Briefs get the standing approvals (Shared/approval-policy.md).",
      "After start or send, end your turn: OpenBot wakes you through your routine",
      "'Mana Studio events' when the session finishes or needs Nima; the event carries status, summary, receipt and",
      "open todos, so do not call status or ask the session for them. Never poll or sleep. Questions and permission cards",
      "of your sessions show as cards in your chat for Nima: never answer them yourself.",
    ].join(" "),
    shape: manaStudioToolSchema.shape,
  },
] as const;

export interface ManaStudioCall {
  agentId: string;
  agentName: string;
  args: ManaStudioArgs;
}

const resultSchema = z.looseObject({ ok: z.boolean().optional(), error: z.string().optional() });
export type ManaStudioResult = z.infer<typeof resultSchema>;
export type ManaStudioHandler = (call: ManaStudioCall) => Promise<ManaStudioResult>;

let handler: ManaStudioHandler | null = null;

export function setManaStudioHandler(next: ManaStudioHandler | null): void {
  handler = next;
}

export const handleManaStudioTool = Effect.fn("ManaStudioTool.handle")(function* (
  tool: string,
  args: unknown,
  agent: { id: string; name: string } | undefined,
) {
  if (tool !== MANA_STUDIO_TOOL) return null;
  const run = handler;
  if (!run) return openBotToolFailure("mana_studio works only on a ManaBot server with Mana Studio.");
  if (!agent) return openBotToolFailure("The calling OpenBot agent is unknown.");
  const parsed = manaStudioToolSchema.safeParse(args);
  if (!parsed.success) return openBotToolFailure(`${z.prettifyError(parsed.error)}\nCorrect the arguments and retry.`);
  const result = yield* Effect.tryPromise({
    try: () => run({ agentId: agent.id, agentName: agent.name, args: parsed.data }),
    catch: (cause) => cause,
  }).pipe(
    Effect.map((value) => resultSchema.parse(value)),
    Effect.catch((cause) =>
      Effect.succeed<ManaStudioResult>({ ok: false, error: cause instanceof Error ? cause.message : String(cause) }),
    ),
  );
  return result.ok === false ? openBotToolFailure(result.error ?? "mana_studio failed.") : openBotToolResult(result);
});
