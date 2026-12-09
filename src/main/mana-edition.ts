import { DEFAULT_CUSTOM_PROVIDER_HARNESS } from "@openbot/contracts/ipc";
import { Effect } from "effect";
import type { CustomProviderStore } from "./custom-provider-store";
import type { ProviderRuntimeManager } from "./provider-runtime-manager";

export function startSavedEndpointRuntimes(
  customProviders: Pick<CustomProviderStore, "configs">,
  providerRuntimes: Pick<ProviderRuntimeManager, "startCustomProviderHarness">,
): void {
  const harnesses = new Set(
    customProviders
      .configs()
      .filter((endpoint) => endpoint.models.length > 0)
      .map((endpoint) => endpoint.harness ?? DEFAULT_CUSTOM_PROVIDER_HARNESS),
  );
  for (const harness of harnesses) Effect.runFork(providerRuntimes.startCustomProviderHarness(harness));
}
