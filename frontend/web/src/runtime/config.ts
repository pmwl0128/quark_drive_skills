/** Single load of runtime-config.json for the whole app: memoized so the SPA fetches it ONCE
 * (main + the RuntimeProvider used to fetch it independently, with divergent failure
 * handling), and the one place asset/projection bases are configured. */
import { configureAssets } from "../assets/images.ts";
import { fetchJson, type RuntimeConfig } from "./adapter.ts";
import { configureProjection } from "./projection.ts";

let cache: Promise<RuntimeConfig> | null = null;

export function parseRuntimeConfig(raw: Partial<RuntimeConfig> & Record<string, unknown>): RuntimeConfig {
  const battleMediaBase = typeof raw.battleMediaBase === "string" && raw.battleMediaBase.trim()
    ? raw.battleMediaBase.trim()
    : undefined;
  return {
    runtime: raw.runtime === "online" ? "online" : "local",
    apiBase: typeof raw.apiBase === "string" && raw.apiBase.trim() ? raw.apiBase : "/api",
    projectionBase: typeof raw.projectionBase === "string" && raw.projectionBase.trim() ? raw.projectionBase : "/projection",
    ...(battleMediaBase ? { battleMediaBase } : {}),
    ...(typeof raw.battleMedia3d === "boolean" ? { battleMedia3d: raw.battleMedia3d } : {}),
    ...(raw.shell === "desktop" ? { shell: "desktop" as const } : {}),
  };
}

export function loadRuntimeConfig(): Promise<RuntimeConfig> {
  cache ??= fetchJson<Partial<RuntimeConfig> & Record<string, unknown>>("/runtime-config.json").then((raw) => {
    const cfg = parseRuntimeConfig(raw);
    configureAssets(cfg.projectionBase);
    configureProjection(cfg.projectionBase);
    return cfg;
  });
  return cache;
}
