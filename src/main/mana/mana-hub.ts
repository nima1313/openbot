import { readFileSync } from "node:fs";
import { request } from "node:http";
import { z } from "zod";

/**
 * ManaBot: client for the Mana hub on this server (127.0.0.1:8790). The hub runs shell orders inside a Mana account's
 * sandbox (nima, nima2, sajad) as that account's owner. Local address, so no proxy.
 */
export interface HubShellResult {
  code: number;
  stdout: string;
  stderr: string;
}

export interface ManaHub {
  shell(account: string, cmd: string, timeoutSeconds: number): Promise<HubShellResult>;
}

export interface ManaHubOptions {
  url?: string;
  keyFile?: string;
  actor?: string;
}

const DEFAULT_URL = "http://127.0.0.1:8790";
const DEFAULT_KEY_FILE = "/workspace/manabot/gateway-state/hub-admin-key";
const ORDER_LIMIT_BYTES = 140_000;

const orderSchema = z.looseObject({
  id: z.union([z.string(), z.number()]).optional(),
  status: z.string().optional(),
  error: z.unknown().optional(),
  result: z
    .looseObject({ code: z.number().optional(), stdout: z.string().optional(), stderr: z.string().optional() })
    .nullish(),
});

type HubOrder = z.infer<typeof orderSchema>;

function call(
  url: URL,
  method: "GET" | "POST",
  key: string,
  actor: string,
  body: unknown,
  timeoutMs: number,
): Promise<HubOrder> {
  return new Promise((resolve, reject) => {
    const data = body === undefined ? undefined : Buffer.from(JSON.stringify(body));
    const req = request(
      url,
      {
        method,
        headers: {
          Authorization: `Bearer ${key}`,
          "X-Actor": actor,
          "User-Agent": "manabot-bridge/1.0",
          ...(data ? { "Content-Type": "application/json", "Content-Length": String(data.length) } : {}),
        },
        timeout: timeoutMs,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on("data", (chunk: Buffer) => chunks.push(chunk));
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf8");
          if ((res.statusCode ?? 500) >= 400) {
            reject(new Error(`hub said ${res.statusCode}: ${text.slice(0, 300)}`));
            return;
          }
          try {
            resolve(orderSchema.parse(JSON.parse(text)));
          } catch {
            reject(new Error(`hub answer is not an order: ${text.slice(0, 200)}`));
          }
        });
      },
    );
    req.on("timeout", () => req.destroy(new Error("hub did not answer in time")));
    req.on("error", reject);
    if (data) req.write(data);
    req.end();
  });
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export function createManaHub(options: ManaHubOptions = {}): ManaHub {
  const base = options.url ?? DEFAULT_URL;
  const keyFile = options.keyFile ?? DEFAULT_KEY_FILE;
  const actor = options.actor ?? "ManaBot bridge";
  return {
    async shell(account, cmd, timeoutSeconds) {
      if (Buffer.byteLength(cmd) > ORDER_LIMIT_BYTES) throw new Error("hub order too large");
      const key = readFileSync(keyFile, "utf8").trim();
      const deadline = Date.now() + (timeoutSeconds + 30) * 1000;
      let order = await call(
        new URL("/api/admin/orders", base),
        "POST",
        key,
        actor,
        { account, kind: "shell", args: { cmd, timeout: timeoutSeconds }, wait: Math.min(timeoutSeconds, 50) },
        70_000,
      );
      while (["queued", "taken", "running"].includes(String(order.status)) && Date.now() < deadline) {
        await sleep(1000);
        order = await call(
          new URL(`/api/admin/orders/${String(order.id)}`, base),
          "GET",
          key,
          actor,
          undefined,
          30_000,
        );
      }
      if (order.status !== "done")
        throw new Error(`Mana order ended as ${String(order.status)}: ${String(order.error ?? "")}`);
      const result = order.result ?? {};
      return { code: result.code ?? 1, stdout: result.stdout ?? "", stderr: result.stderr ?? "" };
    },
  };
}
