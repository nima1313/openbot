// ManaBot: Pi sends the Mana endpoint's Claude models to the gateway in Anthropic's own Messages format.
//
// OpenBot registers every custom endpoint with Pi as OpenAI Chat Completions, so Claude requests used to
// be translated twice (Pi -> OpenAI format -> gateway -> Anthropic format), and thinking blocks only
// survived through the gateway's cache. seed-config.py installs this file in ~/.pi/agent/extensions/.
// Pi loads those global extensions after OpenBot's --extension files, so this registration of the "mana"
// provider replaces OpenBot's: Claude models use "anthropic-messages" against the gateway's /v1/messages,
// GPT models stay exactly as OpenBot registered them.
//
// It reads the endpoint list that OpenBot's own custom-endpoints extension keeps. When anything looks
// different from what this file expects, it does nothing and Claude keeps working through the translation.
export default function (pi) {
  const raw = globalThis[Symbol.for("openbot.pi.customEndpoints")] ?? process.env.OPENBOT_PI_CUSTOM_ENDPOINTS;
  if (typeof raw !== "string") return;
  let endpoints;
  try {
    endpoints = JSON.parse(raw);
  } catch {
    return;
  }
  const mana = Array.isArray(endpoints) ? endpoints.find((endpoint) => endpoint?.id === "mana") : undefined;
  if (mana?.api !== "openai-completions" || !Array.isArray(mana.models) || typeof mana.baseUrl !== "string") return;
  let gateway;
  try {
    gateway = new URL(mana.baseUrl);
  } catch {
    return;
  }
  if (gateway.hostname !== "127.0.0.1" || !/^\/v1\/?$/u.test(gateway.pathname)) return;
  const claude = (model) => typeof model?.id === "string" && model.id.startsWith("claude-");
  if (!mana.models.some(claude)) return;

  const literal = (value) => value.replaceAll("$", "$$$$").replace(/^!/, "$$!");
  pi.registerProvider(mana.id, {
    name: mana.name,
    baseUrl: mana.baseUrl,
    api: mana.api,
    apiKey: mana.apiKey ? literal(mana.apiKey) : "openbot",
    ...(mana.authHeader ? { authHeader: true } : {}),
    headers: Object.fromEntries(Object.entries(mana.headers ?? {}).map(([name, value]) => [name, literal(value)])),
    models: mana.models.map((model) => ({
      type: "chat",
      id: model.id,
      name: model.name,
      reasoning: model.thinkingLevelMap !== undefined,
      ...(model.thinkingLevelMap ? { thinkingLevelMap: model.thinkingLevelMap } : {}),
      input: model.input,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
      contextWindow: model.contextWindow,
      maxTokens: model.maxTokens,
      ...(claude(model)
        ? { api: "anthropic-messages", baseUrl: gateway.origin, compat: { forceAdaptiveThinking: true } }
        : mana.compat
          ? { compat: mana.compat }
          : {}),
    })),
  });
}
