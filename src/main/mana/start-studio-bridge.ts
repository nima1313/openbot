import { existsSync } from "node:fs";
import { Effect } from "effect";
import { setManaStudioHandler } from "../../backend/agent/mana-studio-tool";
import type { AgentService } from "../../backend/agent-service";
import { createManaHub } from "./mana-hub";
import { StudioBridge, type StudioBridgeHost } from "./studio-bridge";
import { StudioTool } from "./studio-tool";

const HUB_KEY_FILE = "/workspace/manabot/gateway-state/hub-admin-key";

/**
 * ManaBot: start the Mana Studio bridge (studio-bridge.ts) on a ManaBot server. Does nothing in plain OpenBot: it
 * needs the Mana model gateway (OPENBOT_MANA_GATEWAY_URL) and the hub's admin key on this machine.
 * Returns a stop function, or null when the bridge does not run here.
 */
export function startManaStudioBridge(service: AgentService): (() => void) | null {
  if (!process.env.OPENBOT_MANA_GATEWAY_URL || process.env.MANABOT_STUDIO_BRIDGE === "off") return null;
  if (!existsSync(HUB_KEY_FILE)) return null;
  const host: StudioBridgeHost = {
    agents: () => service.listAgents().map((agent) => ({ id: agent.id, name: agent.name })),
    postCard: (agentId, key, card, respond) => {
      const confirmed = card.confirmed;
      return (
        service.postServerCard(
          agentId,
          key,
          {
            blockId: card.blockId,
            spec: card.spec,
            ...(confirmed
              ? {
                  confirmed: {
                    actionId: confirmed.actionId,
                    run: () => Effect.tryPromise({ try: confirmed.run, catch: (cause) => ({ cause }) }),
                  },
                }
              : {}),
          },
          respond,
        ) !== null
      );
    },
    closeCard: (key, outcome) => {
      service.closeServerCard(key, outcome);
    },
    wake: async (agentId, routineName, instruction, payload) => {
      let routine = service.listRoutines(agentId).find((candidate) => candidate.name === routineName);
      routine ??= service.createRoutine({
        agentId,
        name: routineName,
        instruction,
        active: false,
        timezone: "UTC",
        schedule: { kind: "daily", time: "09:00" },
      });
      await Effect.runPromise(service.runRoutineForServer({ agentId, routineId: routine.id, payload }));
    },
  };
  const bridge = new StudioBridge({ hub: createManaHub({ keyFile: HUB_KEY_FILE }), host });
  bridge.start();
  const tool = new StudioTool(bridge);
  setManaStudioHandler((call) => tool.call(call));
  return () => {
    setManaStudioHandler(null);
    bridge.stop();
  };
}
