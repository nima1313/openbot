import assert from "node:assert/strict";
import type { AgentEvent, ConversationSnapshot } from "@openbot/contracts/ipc";
import { uiBlockAnswersFromResponse } from "@openbot/contracts/ui-blocks";
import { Effect } from "effect";
import { AttentionRegistry, type PromptResponder } from "../src/backend/agent/attention-registry";
import { permissionCardSpec, questionCardSpec, readCardAnswer } from "../src/main/mana/studio-cards";

const AGENT = "agent-1";
const THREAD = "thread-1";
const OWNER: PromptResponder = { sender: { id: "owner", name: "Nima" }, privileged: true };
const MEMBER: PromptResponder = { sender: { id: "member", name: "Mia" }, privileged: false };

function registry() {
  const snapshot = {
    agentId: AGENT,
    threadId: THREAD,
    activeTurnId: null,
    revision: 0,
    messages: [],
  } as unknown as ConversationSnapshot;
  const events: AgentEvent[] = [];
  const attention = new AttentionRegistry({
    conversation: {
      agentForThread: (threadId) => (threadId === THREAD ? AGENT : undefined),
      publicThreadId: (_agentId, threadId) => threadId,
      ensureSnapshot: () => snapshot,
      emitConversation: () => {
        snapshot.revision += 1;
      },
    },
    browser: {
      listTabs: () => [],
      beginTakeover: () => Effect.succeed(false),
      endTakeover: () => {},
      toolCanUseTab: () => false,
    },
    hostedSites: { prepareApproval: () => Effect.succeed(null), resolveApproval: () => Effect.void },
    routines: { markNeedsAttention: () => {}, markRunningForTurn: () => {}, runsTurn: () => false },
    emit: (event) => events.push(event),
    emitError: () => {},
    emitRuntimeSnapshot: () => {},
  });
  return { attention, snapshot, events };
}

const tests: [string, () => Promise<void>][] = [
  [
    "shows a permission card outside any turn; only the owner can approve, and the action runs once",
    async () => {
      const { attention, snapshot, events } = registry();
      const spec = permissionCardSpec(
        { card: "c1", cmd: "rm -rf build", machine: "nima-laptop", session: "s1" },
        "nima",
      );
      assert.ok(spec);
      let runs = 0;
      const answers: unknown[] = [];
      const requestId = attention.surfaceServerUiBlock({
        agentId: AGENT,
        publicThreadId: THREAD,
        key: "card:nima:c1:1",
        block: {
          blockId: "mana-card-c1",
          spec: spec!,
          confirmed: {
            actionId: "approve",
            run: () =>
              Effect.sync(() => {
                runs += 1;
                return { result: "answered" };
              }),
          },
        },
        respond: (result) => answers.push(result),
      });
      assert.equal(requestId, "server-block:card:nima:c1:1");
      assert.ok(events.some((event) => event.type === "prompt"));
      const message = snapshot.messages.find((m) => m.itemType === "question_prompt");
      assert.equal(message?.uiBlock?.state.status, "pending");
      assert.equal(attention.pendingPrompts().length, 1);
      // the same key is not posted twice
      assert.equal(
        attention.surfaceServerUiBlock({
          agentId: AGENT,
          publicThreadId: THREAD,
          key: "card:nima:c1:1",
          block: { blockId: "x", spec: spec! },
          respond: () => {},
        }),
        requestId,
      );
      assert.equal(snapshot.messages.filter((m) => m.itemType === "question_prompt").length, 1);

      const press = (responder: PromptResponder) =>
        Effect.runPromise(
          attention.respondToPrompt(
            { requestId: requestId!, answers: uiBlockAnswersFromResponse(spec!, { actionId: "approve" }) },
            responder,
          ),
        );
      await assert.rejects(press(MEMBER));
      assert.equal(runs, 0);
      await press(OWNER);
      assert.equal(runs, 1);
      assert.equal(attention.pendingPrompts().length, 0);
      assert.notEqual(message?.uiBlock?.state.status, "pending");
      assert.equal(readCardAnswer(answers[0]), null);
    },
  ],

  [
    "passes a typed answer to the bridge and closes a card that no longer waits",
    async () => {
      const { attention, snapshot } = registry();
      const spec = questionCardSpec({ ask: "q1", session: "s1", kind: "question", question: "Which port?" }, "nima")!;
      const answers: unknown[] = [];
      const requestId = attention.surfaceServerUiBlock({
        agentId: AGENT,
        publicThreadId: THREAD,
        key: "ask:q1:1",
        block: { blockId: "mana-ask-q1", spec },
        respond: (result) => answers.push(result),
      })!;
      await Effect.runPromise(
        attention.respondToPrompt(
          { requestId, answers: uiBlockAnswersFromResponse(spec, { actionId: "_text", text: "8080" }) },
          OWNER,
        ),
      );
      assert.deepEqual(
        { ...readCardAnswer(answers[0]), values: undefined },
        { actionId: "_text", text: "8080", values: undefined },
      );

      attention.surfaceServerUiBlock({
        agentId: AGENT,
        publicThreadId: THREAD,
        key: "ask:q2:1",
        block: { blockId: "mana-ask-q2", spec },
        respond: () => {},
      });
      assert.equal(attention.closeServerUiBlock("ask:q2:1", "Answered in Studio."), true);
      assert.equal(attention.closeServerUiBlock("ask:q2:1", "again"), false);
      const closed = snapshot.messages.find((m) => String(m.id).includes("ask:q2:1"));
      assert.equal(closed?.uiBlock?.state.status, "closed");
      assert.equal(attention.pendingPrompts().length, 0);
    },
  ],
];

for (const [name, run] of tests) {
  await run();
  console.log(`ok - ${name}`);
}
console.log("mana server cards e2e: all passed");
