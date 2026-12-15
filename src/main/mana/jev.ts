import { readFileSync } from "node:fs";
import { request } from "node:http";
import { join } from "node:path";
import { z } from "zod";

/**
 * ManaBot: TypeSafe's Jev ("System One": answers choice questions about a state with probabilities; $0.042 per 1M
 * input tokens, output free) through the ManaBot connect gateway on 127.0.0.1, which adds the saved TypeSafe key.
 * Used where a cheap yes/no saves an expensive model turn (14 Dec 2026, Nima: "use Jev to cut Mana cost").
 * Never throws: null when Jev can't answer in time, so callers fall back to the safe choice.
 */

const answerSchema = z.object({
  answers: z.record(
    z.string(),
    z.object({ choice: z.string().optional(), probabilities: z.record(z.string(), z.number()) }),
  ),
});

export type JevQuestion = { instructions: string; criteria: Record<string, string> };

export async function jevAsk(
  home: string,
  state: Record<string, string>,
  question: JevQuestion,
  timeoutMs = 8000,
): Promise<Record<string, number> | null> {
  let key: string;
  try {
    key = readFileSync(join(home, "gateway-state/key"), "utf8").trim();
  } catch {
    return null;
  }
  const port = Number(process.env.MANABOT_CONNECT_PORT ?? 50455);
  const body = JSON.stringify({ model: "jev-latest", state, questions: { q: { type: "choice", ...question } } });
  const raw = await new Promise<string | null>((resolve) => {
    const req = request(
      {
        host: "127.0.0.1",
        port,
        path: "/connect/typesafe/v1/systemone",
        method: "POST",
        timeout: timeoutMs,
        headers: {
          authorization: `Bearer ${key}`,
          "content-type": "application/json",
          "content-length": Buffer.byteLength(body),
        },
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (chunk: Buffer) => chunks.push(chunk));
        res.on("end", () => resolve(res.statusCode === 200 ? Buffer.concat(chunks).toString("utf8") : null));
        res.on("error", () => resolve(null));
      },
    );
    req.on("timeout", () => req.destroy());
    req.on("error", () => resolve(null));
    req.end(body);
  });
  if (!raw) return null;
  try {
    return answerSchema.parse(JSON.parse(raw)).answers.q?.probabilities ?? null;
  } catch {
    return null;
  }
}

/** Studio event -> will the captain do anything with it? Wording tested on the 325 real wakes of 13-14 Dec. */
export const CAPTAIN_ACTS: JevQuestion = {
  instructions:
    "A coding session (run by a cheaper worker model) reports an event to its captain agent. Waking the captain costs an " +
    "expensive model turn. The captain's rules: on 'finished' it reads the result and reports it to its human or starts " +
    "the next step; on 'needs-attention' it tells its human what the session needs, but says nothing when the session is " +
    "simply still working, when the event repeats one it already saw, or when only an approval card is open (the human " +
    "already sees that card). Pick what the captain will do with this event.",
  criteria: {
    act:
      "The captain will report something new to its human or take a step: a final result, a merged or deployed change, " +
      "a failure or error, a decision or question that needs the human, or the next task to start.",
    nothing:
      "The captain will say nothing and do nothing: the session is still running or working again, CI or a job is still " +
      "in progress, it repeats what the captain already saw, or the only open item is an approval card the human already sees.",
  },
};

/**
 * Brief or message -> the cheapest model tier that will do it well (Nima, 14 Dec 2026: "add Jev to make it even more
 * cost efficient"). Wording tested by ManaBotProjectManager on 37 real session titles: 33 medium, 4 small, 0 top.
 */
export const MODEL_TIER: JevQuestion = {
  instructions:
    "Pick the cheapest AI coding model tier that will do this task well. Most tasks do not need the top tier; pick top " +
    "only when a weaker model would likely get it wrong.",
  criteria: {
    small:
      "Mechanical or watch-only work: wait for CI and merge on green, rerun or re-trigger a job, read a status, small " +
      "config or text change, rename, simple lookup.",
    medium:
      "Normal engineering: implement or fix a feature, write tests, a focused investigation, a report from given data, " +
      "a clear refactor.",
    top:
      "Hard work: architecture or design across many parts, subtle concurrency, production incident root cause, " +
      "research that needs deep reasoning, security-sensitive change.",
  },
};

/**
 * Studio background result -> does the session's model need a turn for it? (Nima, 14 Dec 2026: Jev as the middleman
 * for Studio's CI and job wake-ups.) Studio asks only for all-green job batches; failures always wake.
 */
export const STUDIO_TURN: JevQuestion = {
  instructions:
    "A background job of an AI coding session (a CI run, a build, a test or a watcher) ended green. Waking the session's " +
    "model to read the result costs an expensive model turn. Pick what the session would do with this result, given " +
    "the session's status and summary.",
  criteria: {
    act:
      "The session would act or report: a CI run or check it waited for finished and lets it merge, deploy, report or " +
      "take its next step; the result contains an error, a warning, a question, or something new it has not seen yet.",
    nothing:
      "The session would do nothing: the work is still running elsewhere, the result repeats what the session already " +
      "has or already reported, or it is a routine green check the session's summary says is done.",
  },
};
