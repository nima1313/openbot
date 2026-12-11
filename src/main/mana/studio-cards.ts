import { normalizeUiBlockSpec, type UiBlockSpec } from "@openbot/contracts/ui-blocks";
import { z } from "zod";

/** ManaBot: the cards the Mana bridge shows in an agent's chat. Plain text only; limits as in UI_BLOCK_LIMITS. */

const text = z.string().nullish();

export const studioCardSchema = z.object({
  card: z.string(),
  kind: text,
  mode: text,
  machine: text,
  cwd: text,
  cmd: text,
  description: text,
  note: text,
  session: text,
  title: text,
  project: text,
  owners: z.array(z.string()).optional(),
  expiresAt: z.number().nullish(),
});
export type StudioCard = z.infer<typeof studioCardSchema>;

const askQuestionSchema = z.object({
  id: text,
  title: text,
  basis: text,
  options: z.array(z.object({ value: z.unknown(), label: text, recommended: z.boolean().optional() })).optional(),
});

export const studioAskSchema = z.object({
  ask: z.string(),
  session: z.string(),
  kind: z.enum(["question", "decision"]),
  title: text,
  project: text,
  status: text,
  owners: z.array(z.string()).optional(),
  summary: text,
  question: text,
  page: z.string().optional(),
  round: z.string().optional(),
  pageTitle: text,
  questions: z.array(askQuestionSchema).optional(),
});
export type StudioAsk = z.infer<typeof studioAskSchema>;

export const CARD_APPROVE = "approve";
export const CARD_REJECT = "reject";
export const ASK_YES = "approve";
export const ASK_NO = "reject";
export const ASK_SEND = "submit";

const cut = (input: unknown, limit: number) => {
  const value = typeof input === "string" ? input : input == null ? "" : String(input);
  return value.length > limit ? `${value.slice(0, limit - 1)}…` : value;
};

const field = (label: string, value: unknown) => {
  const text = cut(value, 2000).trim();
  return text ? [{ label, value: text }] : [];
};

export function blockIdFor(prefix: string, id: string): string {
  return `${prefix}-${id}`.replace(/[^A-Za-z0-9_.:-]/gu, "_").slice(0, 64);
}

/** A Mana Terminal permission card: a command that waits for Nima's OK on a paired machine. */
export function permissionCardSpec(card: StudioCard, account: string): UiBlockSpec | null {
  const where = card.machine ? ` on ${card.machine}` : "";
  const lines = [card.description, card.note].filter((x): x is string => typeof x === "string" && x.trim() !== "");
  return normalizeUiBlockSpec({
    type: "confirm",
    title: cut(`Run this command${where}?`, 200),
    danger: true,
    fields: [
      ...field("Studio session", card.title ?? (card.session ? card.session : "")),
      ...field("Project", card.project),
      ...field("Mana account", account),
      ...field("Folder", card.cwd),
      ...field("Expires", card.expiresAt ? `${new Date(card.expiresAt).toISOString().slice(11, 16)} UTC` : ""),
    ].slice(0, 8),
    preview: cut([String(card.cmd ?? "") || "(Mana did not say which command)", ...lines].join("\n\n"), 8000),
    actions: [
      { id: CARD_APPROVE, label: "Approve", style: "primary" },
      { id: CARD_REJECT, label: "Reject" },
    ],
  });
}

/** A Studio session's question for Nima: yes, no, or his own words (sent as his own Studio message). */
export function questionCardSpec(ask: StudioAsk, account: string): UiBlockSpec | null {
  return normalizeUiBlockSpec({
    type: "confirm",
    title: cut(`Studio asks you: ${ask.title ?? ask.session}`, 200),
    fields: [...field("Mana account", account), ...field("Project", ask.project), ...field("Status", ask.status)],
    preview: cut(ask.question || ask.summary || "(The session did not include its question; open it in Studio.)", 8000),
    actions: [
      { id: ASK_YES, label: "Yes, go ahead", style: "primary", confirm: true },
      { id: ASK_NO, label: "No" },
    ],
  });
}

const formId = (id: unknown, index: number) => {
  const text = typeof id === "string" ? id.replace(/[^A-Za-z0-9_.:-]/gu, "_").slice(0, 60) : "";
  return text && text !== "submit" && !text.startsWith("_") ? text : `q${index + 1}`;
};

export function optionLabel(option: { label?: string | null; recommended?: boolean }): string {
  return cut(`${option.label ?? ""}${option.recommended ? " (recommended)" : ""}`, 120);
}

/** A Studio decision page: one picker per question, the recommended option chosen. */
export function decisionCardSpec(ask: StudioAsk): { spec: UiBlockSpec | null; ids: Record<string, string> } {
  const ids: Record<string, string> = {};
  const fields = (ask.questions ?? []).slice(0, 20).flatMap((question, index) => {
    const options = (question.options ?? [])
      .slice(0, 50)
      .map(optionLabel)
      .filter((label) => label.trim() !== "");
    if (options.length === 0) return [];
    const id = formId(question.id, index);
    ids[id] = typeof question.id === "string" ? question.id : id;
    const chosen = (question.options ?? []).find((option) => option.recommended);
    return [
      {
        id,
        kind: "select" as const,
        label: cut(question.title ?? `Question ${index + 1}`, 120),
        options: [...new Set(options)],
        value: chosen ? optionLabel(chosen) : options[0],
        required: true,
      },
    ];
  });
  return {
    spec: normalizeUiBlockSpec({
      type: "form",
      title: cut(`Studio decision: ${ask.pageTitle ?? ask.title ?? ask.session}`, 200),
      fields,
      submit: "Send answers",
    }),
    ids,
  };
}

const cardAnswerSchema = z.object({
  status: z.literal("answered"),
  actionId: z.string(),
  values: z.record(z.string(), z.union([z.string(), z.array(z.string())])).optional(),
  text: z.string().optional(),
});
const toolResultSchema = z.object({ contentItems: z.array(z.object({ text: z.string().optional() })).min(1) });

/** Reads the JSON that a card answer carries: {status, actionId, values, text}; null for anything else. */
export function readCardAnswer(
  result: unknown,
): { actionId: string; values: Record<string, string | string[]>; text: string } | null {
  const outer = toolResultSchema.safeParse(result);
  const raw = outer.success ? outer.data.contentItems[0]?.text : undefined;
  if (!raw) return null;
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    return null;
  }
  const answer = cardAnswerSchema.safeParse(value);
  if (!answer.success) return null;
  return { actionId: answer.data.actionId, values: answer.data.values ?? {}, text: answer.data.text ?? "" };
}
