import { getAgentDir } from "@earendil-works/pi-coding-agent";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

export default async function (pi: ExtensionAPI) {
  try {
    const file = join(getAgentDir(), "models.json");
    const config = JSON.parse(await readFile(file, "utf8")) as {
      providers?: Record<string, {
        baseUrl?: string; api?: string; compat?: Record<string, unknown>;
        models?: Array<{ id: string; name?: string; compat?: Record<string, unknown>; cost?: unknown; [k: string]: unknown }>;
      }>;
    };
    const provider = config.providers?.["local-qwen4"];
    if (!provider?.baseUrl || !provider.models?.length) return;

    const health = await fetch(new URL("/health", provider.baseUrl), { signal: AbortSignal.timeout(2000) });
    if (!health.ok) return;
    const body = (await health.json()) as { max_context?: unknown; slots?: unknown };
    const maxContext = body.max_context;
    if (typeof maxContext !== "number" || !Number.isInteger(maxContext) || maxContext <= 0) return;

    // Extension-registered models replace models.json ones: no compat or cost inherited, so set both per model (apiKey still comes from models.json).
    const slots = typeof body.slots === "number" && body.slots > 0 ? body.slots : 1;
    pi.registerProvider("local-qwen4", {
      baseUrl: provider.baseUrl,
      api: provider.api ?? "openai-completions",
      models: provider.models.map((model) => ({
        ...model,
        name: `${(model.name ?? model.id).replace(/ \([^)]*\)$/, "")} (${slots}x ${Math.round(maxContext / 1000)}K)`,
        contextWindow: maxContext,
        cost: model.cost ?? { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
        compat: { ...provider.compat, ...model.compat },
      })),
    });
  } catch {
    // any failure: keep the static models.json entry active
  }
}