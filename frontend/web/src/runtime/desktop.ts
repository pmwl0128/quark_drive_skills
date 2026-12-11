/** The desktop client's own API (`/api/local/desktop/v1/*`, clients/desktop/sidecar/daemon.py).
 * Responses are validated here at the boundary; pages only see the narrowed `DesktopApi` types. */
import { z } from "zod";
import { fetchJson, type DesktopApi, type DesktopFolder } from "./adapter.ts";

const InfoSchema = z.object({
  daemonVersion: z.string(),
  dataPack: z.object({
    source: z.string(),
    season: z.string().nullish(),
    rule: z.string().nullish(),
    asOf: z.string().nullish(),
  }),
});

const LicenseSchema = z.object({
  enforced: z.boolean(),
  licensed: z.boolean(),
  state: z.string(),
  scope: z.string().nullish(),
  expiresAt: z.number().nullish(),
  offlineDaysLeft: z.number().nullish(),
});

const DiagnosticsSchema = z.object({ ok: z.literal(true), filename: z.string() });

/** The desktop shell's injected marker (src-tauri initialization script). A browser tab opened on the
 * same daemon has none, so window actions are offered only where something can carry them out. */
interface ShellMarker { version?: string }

function shellMarker(): ShellMarker | null {
  const marker = (globalThis as { __QUARK_DRIVE_SHELL__?: unknown }).__QUARK_DRIVE_SHELL__;
  return marker && typeof marker === "object" ? marker as ShellMarker : null;
}

export function createDesktopApi(apiBase: string): DesktopApi {
  const base = `${apiBase}/local/desktop/v1`;
  const post = (path: string, body: unknown = {}) => fetchJson<unknown>(`${base}${path}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const native = shellMarker();
  return {
    info: async () => InfoSchema.parse(await fetchJson(`${base}/info`)),
    license: async () => LicenseSchema.parse(await fetchJson(`${base}/license`)),
    exportDiagnostics: async () => DiagnosticsSchema.parse(await post("/diagnostics")).filename,
    reveal: async (folder: DesktopFolder) => { await post("/reveal", { target: folder }); },
    // The shell cancels navigations to its own scheme and runs the action instead (src-tauri main.rs).
    ...(native ? { window: { toggleMiniHud: () => { location.href = "quarkdrive://mini-hud"; } } } : {}),
  };
}
