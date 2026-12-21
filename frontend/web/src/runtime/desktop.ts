/** The desktop client's own API (`/api/local/desktop/v1/*`, clients/desktop/sidecar/daemon.py).
 * Responses are validated here at the boundary; pages only see the narrowed `DesktopApi` types. */
import { z } from "zod";
import { fetchJson, type DesktopApi, type DesktopFolder } from "./adapter.ts";

const InfoSchema = z.object({
  daemonVersion: z.string(),
  buildSeq: z.number().optional(),
  dataPack: z.object({
    source: z.string(),
    season: z.string().nullish(),
    rule: z.string().nullish(),
    asOf: z.string().nullish(),
  }),
});

const AccountSchema = z.object({
  enforced: z.boolean(),
  authenticated: z.boolean(),
  state: z.string(),
  username: z.string().nullish(),
  banReason: z.string().nullish(),
  features: z.object({
    basic: z.boolean(),
    replay: z.boolean(),
    showdown: z.boolean(),
  }).default({ basic: true, replay: true, showdown: true }),
  expiresAt: z.number().nullish(),
  offlineDaysLeft: z.number().nullish(),
});

const UpdateStatusSchema = z.object({
  state: z.string(),
  mode: z.string().default("up_to_date"),
  available: z.boolean().default(false),
  mandatory: z.boolean().default(false),
  currentBuildSeq: z.number().default(0),
  latestBuildSeq: z.number().default(0),
  appVersion: z.string().default(""),
  notes: z.array(z.string()).default([]),
  changedLayers: z.array(z.string()).default([]),
  fullDownloadUrl: z.string().default(""),
  downloadedBytes: z.number().default(0),
  totalBytes: z.number().default(0),
  reusedFiles: z.number().default(0),
  downloadedFiles: z.number().default(0),
  totalFiles: z.number().default(0),
  progressPct: z.number().default(0),
  restartRequired: z.boolean().default(false),
  updaterPlanPath: z.string().default(""),
  error: z.string().default(""),
});

const DiagnosticsSchema = z.object({ ok: z.literal(true), filename: z.string() });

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
    account: async () => AccountSchema.parse(await fetchJson(`${base}/account`)),
    updatesStatus: async () => UpdateStatusSchema.parse(await fetchJson(`${base}/updates/status`)),
    checkUpdates: async () => UpdateStatusSchema.parse(await post("/updates/check")),
    downloadUpdates: async () => UpdateStatusSchema.parse(await post("/updates/download")),
    confirmUpdates: async () => { await post("/updates/confirm"); },
    exportDiagnostics: async () => DiagnosticsSchema.parse(await post("/diagnostics")).filename,
    reveal: async (folder: DesktopFolder) => { await post("/reveal", { target: folder }); },
    ...(native ? {
      window: {
        toggleMiniHud: () => { location.href = "quarkdrive://mini-hud"; },
        restart: () => { location.href = "quarkdrive://restart"; },
        applyUpdater: () => { location.href = "quarkdrive://apply-updater"; },
        print: () => { location.href = "quarkdrive://print"; },
        openInBrowser: (path: string) => {
          const clean = path.startsWith("/") ? path : `/${path}`;
          location.href = `quarkdrive://open-in-browser?path=${encodeURIComponent(clean)}`;
        },
      },
    } : {}),
  };
}
