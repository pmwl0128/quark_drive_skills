/** LocalAdapter: the bridge API (pcui serve). Handles the #bootstrap=<token> fragment once
 * (token -> HttpOnly cookie, then scrubbed from the URL); dev mode injects the CLI secret
 * via the vite proxy instead. Zod-validates every response at the boundary (design §3). */
import {
  ActualMatchupResponseDtoSchema, ArtifactAppendEventDtoSchema, CapabilitiesSchema,
  ConsoleStatusDtoSchema, DamageBatchResultDtoSchema, DiagnoseFactsDtoSchema,
  DamageResultDtoSchema, FieldBucketsResponseDtoSchema, MetaDetailDtoSchema,
  OppCheckGridDtoSchema, OppDetailsDtoSchema, OppKoGridDtoSchema, OppSetCatalogDtoSchema,
  PokemonCardDtoSchema,
  RankingDtoSchema, ResolveEntryDtoSchema, SessionDtoSchema, SessionWithLedgerDtoSchema, SessionOverviewDtoSchema,
  LearnersDtoSchema, MetaFacetsDtoSchema, MetaKoDtoSchema,
  MetaKoTrendDtoSchema, SpeedBatchResultDtoSchema, TrendDtoSchema,
  TuneFrontierResultDtoSchema, TuneResultDtoSchema,
  TopMetaDetailDtoSchema, TopMetaRankingDtoSchema, UsageTrendDtoSchema,
  WorkspaceInfoDtoSchema, WorkspaceLibraryDtoSchema, WorkspaceRecordsDtoSchema, WorkspacePickerResultDtoSchema,
  type ActualMatchupRequestDto, type Capabilities, type DamageRequestDto, type FormatId,
  type SpeedInputDto, type TopMetaScopeId, type TuneFrontierRequestDto,
} from "@pokemon-champions/protocol";
import { z } from "zod";
import {
  BattleIntelDtoSchema, BattleLogEntryDtoSchema, BattleLogExportDtoSchema, BattleLogFieldPoolDtoSchema,
  BattleLogListDtoSchema, BattleLogSettingsDtoSchema, BattleStatsDtoSchema, BattleTeamNoteDtoSchema,
  BattleTeamNotesDtoSchema,
  CalibrationResponseDtoSchema,
  FrameDiagnosisResponseDtoSchema,
  ReplayEndResponseDtoSchema, ReplayImportResponseDtoSchema, ReplayPortableSnapshotDtoSchema,
  ReplayResponseDtoSchema, ReplaySimulateResponseDtoSchema,
  TeamCodeResultDtoSchema, TeamOcrResultDtoSchema,
} from "@pokemon-champions/protocol";
import {
  HttpError, fetchJson, postNdjson,
  type BattleClientApi, type BattleLogApi, type BattleWsEvent, type BattleWsHandle,
  type DexIndexEntry, type ReplayInferenceApi, type ReplayLocalStreamApi, type ReplayStreamEvent,
  type DesktopApi, type RuntimeAdapter, type RuntimeConfig, type SessionApi, type WorkspaceApi,
} from "./adapter.ts";
import { createDesktopApi } from "./desktop.ts";
import { loadProjectionDexIndex } from "./online.ts";
import { SessionFeed } from "./sessionFeed.ts";

export class LocalAdapter implements RuntimeAdapter {
  async teamCode(code: string, format: FormatId) {
    return TeamCodeResultDtoSchema.parse(await this.post("/team/code", { code, format }));
  }
  async teamOcr(images: [string, string], format: FormatId, onStage?: (stage: string) => void) {
    const raw = await postNdjson(
      `${this.cfg.apiBase}/team/ocr`,
      { images, format },
      onStage ? (report) => {
        if (report && typeof report === "object" && "stage" in report && typeof report.stage === "string") {
          onStage(report.stage);
        }
      } : undefined,
      this.workspaceId ? { "X-PCUI-Workspace": this.workspaceId } : undefined,
    );
    return TeamOcrResultDtoSchema.parse(raw);
  }
  readonly runtime = "local" as const;

  readonly desktop?: DesktopApi;
  /** AI sessions need an assistant on the `pcui` CLI, which the desktop client does not ship; without
   * this surface every session hook stays inert (no event feed is opened). */
  readonly sessions?: SessionApi;

  constructor(private cfg: RuntimeConfig) {
    if (cfg.shell === "desktop") this.desktop = createDesktopApi(cfg.apiBase);
    else this.sessions = this.sessionApi;
  }

  private workspaceId = "";
  readonly storage: WorkspaceApi = {
    info: async () => WorkspaceInfoDtoSchema.parse(await this.get("/workspace")),
    pickFolder: async lang => WorkspacePickerResultDtoSchema.parse(await this.post("/workspace/pick-folder", { workspaceId: this.workspaceId, lang })).path,
    library: async () => {
      const doc = WorkspaceLibraryDtoSchema.parse(await this.get("/workspace/library"));
      this.checkWorkspace(doc.workspaceId);
      return doc;
    },
    saveLibrary: async doc => WorkspaceLibraryDtoSchema.parse(await this.post("/workspace/library", doc)),
    importBrowser: async doc => { await this.post("/workspace/import-browser", doc); },
    records: async () => {
      const doc = WorkspaceRecordsDtoSchema.parse(await this.get("/workspace/records"));
      this.checkWorkspace(doc.workspaceId);
      return doc.records;
    },
    putRecord: async record => { await this.post("/workspace/records", { workspaceId: this.workspaceId, record }); },
    deleteRecords: async ids => { await this.post("/workspace/records/delete", { workspaceId: this.workspaceId, ids }); },
    switch: async (path, migrate) => WorkspaceInfoDtoSchema.parse(await this.post("/workspace/switch", {
      path, migrate, workspaceId: this.workspaceId,
    })),
  };

  private checkWorkspace(id: string) {
    if (id !== this.workspaceId) throw new HttpError(409, "Workspace changed; reload", { error: { code: "workspace_changed", message: "Workspace changed" } });
  }

  async init(): Promise<void> {
    if (/[#&]bootstrap=/.test(location.hash)) {
      history.replaceState(null, "", location.pathname + location.search);
    }
    this.workspaceId = (await this.storage.info()).workspaceId;
  }

  private get<T>(path: string): Promise<T> {
    return fetchJson<T>(`${this.cfg.apiBase}${path}`, {
      headers: this.workspaceId && path !== "/workspace" ? { "X-PCUI-Workspace": this.workspaceId } : {},
    });
  }

  private post<T>(path: string, body: unknown): Promise<T> {
    return fetchJson<T>(`${this.cfg.apiBase}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(this.workspaceId ? { "X-PCUI-Workspace": this.workspaceId } : {}) },
      body: JSON.stringify(body),
    });
  }

  async capabilities(): Promise<Capabilities> {
    return CapabilitiesSchema.parse(await this.get("/capabilities"));
  }

  async ranking(format: FormatId, limit = 300) {
    return RankingDtoSchema.parse(
      await this.get(`/meta/ranking?format=${format}&limit=${limit}`));
  }

  async detail(format: FormatId, slug: string) {
    return MetaDetailDtoSchema.parse(
      await this.get(`/meta/detail?format=${format}&pokemon=${encodeURIComponent(slug)}`));
  }

  async trend(format: FormatId) {
    return TrendDtoSchema.parse(await this.get(`/meta/trend?format=${format}`));
  }

  async usageTrend(format: FormatId, slug: string) {
    return UsageTrendDtoSchema.parse(
      await this.get(`/meta/usage-trend?format=${format}&pokemon=${encodeURIComponent(slug)}`));
  }

  async ko(format: FormatId, slug: string) {
    return MetaKoDtoSchema.parse(
      await this.get(`/meta/ko?format=${format}&pokemon=${encodeURIComponent(slug)}`));
  }

  async koTrend(format: FormatId, slug: string) {
    return MetaKoTrendDtoSchema.parse(
      await this.get(`/meta/ko-trend?format=${format}&pokemon=${encodeURIComponent(slug)}`));
  }

  async metaFacets(format: FormatId) {
    return MetaFacetsDtoSchema.parse(await this.get(`/meta/facets?format=${format}`));
  }

  async topRanking(format: FormatId, scope: TopMetaScopeId) {
    return TopMetaRankingDtoSchema.parse(
      await this.get(`/meta/top-ranking?format=${format}&scope=${scope}`));
  }

  async topDetail(format: FormatId, slug: string) {
    return TopMetaDetailDtoSchema.parse(
      await this.get(`/meta/top-detail?format=${format}&pokemon=${encodeURIComponent(slug)}`));
  }

  async fieldBuckets(format: FormatId) {
    try {
      return FieldBucketsResponseDtoSchema.parse(
        await this.get(`/meta/field-buckets?format=${format}`));
    } catch {
      return { schemaVersion: 1, format, rule: null, buckets: [] };
    }
  }

  /** The browse index is projection data on BOTH runtimes (same static layer). */
  dexIndex(): Promise<DexIndexEntry[]> {
    return loadProjectionDexIndex(this.cfg.projectionBase);
  }

  async learners() {
    return LearnersDtoSchema.parse(await this.get("/dex/learners"));
  }

  async pokemonCard(nameOrSlug: string) {
    return PokemonCardDtoSchema.parse(
      await this.post("/dex/pokemon", { name: nameOrSlug }));
  }

  async resolve(names: string[], kind?: string) {
    return z.array(ResolveEntryDtoSchema).parse(
      await this.post("/dex/resolve/batch", { names, kind }));
  }

  async damage(req: DamageRequestDto) {
    return DamageResultDtoSchema.parse(await this.post("/calc/damage", req));
  }

  async damageBatch(items: DamageRequestDto[]) {
    return DamageBatchResultDtoSchema.parse(await this.post("/calc/batch", { items }));
  }

  async speedBatch(items: SpeedInputDto[]) {
    return SpeedBatchResultDtoSchema.parse(await this.post("/calc/speedbatch", { items }));
  }

  async oppDetails(format: FormatId, slug: string) {
    return OppDetailsDtoSchema.parse(await this.get(
      `/team/oppcache?format=${format}&view=details&species=${encodeURIComponent(slug)}`));
  }

  async oppSets(format: FormatId) {
    return OppSetCatalogDtoSchema.parse(await this.get(`/team/oppcache?format=${format}&view=sets`));
  }

  async oppKo(format: FormatId) {
    return OppKoGridDtoSchema.parse(await this.get(`/team/oppcache?format=${format}&view=ko`));
  }

  async oppChecks(format: FormatId) {
    return OppCheckGridDtoSchema.parse(await this.get(`/team/oppcache?format=${format}&view=checks`));
  }

  async actualMatchup(req: ActualMatchupRequestDto) {
    return ActualMatchupResponseDtoSchema.parse(await this.post("/team/matchup", req));
  }

  private feedInstance: SessionFeed | null = null;
  private get feed(): SessionFeed {
    return this.feedInstance ??= new SessionFeed(`${this.cfg.apiBase}/events`, async signal =>
      (await fetch(`${this.cfg.apiBase}/health`, { cache: "no-store", signal })).status);
  }

  /** UEP session surface (team.uep). Artifact payloads travel as verbatim text — the store's
   * round-trip guarantee ends the moment anyone re-serializes, so no JSON.parse here. */
  private readonly sessionApi: SessionApi = {
    overview: async teamId => SessionOverviewDtoSchema.parse(await this.get(
      `/sessions/overview${teamId ? `?team_id=${encodeURIComponent(teamId)}` : ""}`)),
    list: async (options) => {
      const query = new URLSearchParams();
      if (options?.limit) query.set("limit", String(options.limit));
      if (options?.prioritizeDecisions) query.set("prioritize_decisions", "true");
      if (options?.archived) query.set("archived", options.archived);
      return z.array(SessionDtoSchema).parse(await this.get(`/sessions?${query}`));
    },
    create: async (meta) =>
      SessionDtoSchema.parse(await this.post("/sessions", { meta: meta ?? {} })),
    diagnosis: async (id) =>
      DiagnoseFactsDtoSchema.parse(await this.get(`/sessions/${encodeURIComponent(id)}/diagnose`)),
    rename: async (id, title) =>
      SessionDtoSchema.parse(await this.post(`/sessions/${encodeURIComponent(id)}/title`, { title })),
    archive: async (id, archived) =>
      SessionDtoSchema.parse(await this.post(`/sessions/${encodeURIComponent(id)}/archive`, { archived })),
    remove: async (id) => {
      await fetchJson(`${this.cfg.apiBase}/sessions/${encodeURIComponent(id)}`, {
        method: "DELETE", headers: this.workspaceId ? { "X-PCUI-Workspace": this.workspaceId } : {},
      });
    },
    get: async (id) =>
      SessionWithLedgerDtoSchema.parse(await this.get(`/sessions/${encodeURIComponent(id)}`)),
    artifact: async (hash) => {
      const resp = await fetch(`${this.cfg.apiBase}/artifacts/${encodeURIComponent(hash)}`);
      if (!resp.ok) throw new HttpError(resp.status, `${resp.status} artifact ${hash}`);
      return { kind: resp.headers.get("X-Artifact-Kind") ?? "", text: await resp.text() };
    },
    putArtifact: async (sessionId, kind, payload, revision) =>
      ArtifactAppendEventDtoSchema.parse(await this.post(
        `/sessions/${encodeURIComponent(sessionId)}/artifacts`, { kind, payload, revision })),
    subscribe: (onChange) => this.feed.subscribe(onChange),
    liveStatus: () => this.feed.liveStatus(),
    onLiveStatus: (listener) => this.feed.onLiveStatus(listener),
    consoleStatus: async () => ConsoleStatusDtoSchema.parse(await this.get("/console")),
  };

  async tune(team: unknown, benchmarks: unknown[]) {
    return TuneResultDtoSchema.parse(
      await this.post("/team/tune", { team, benchmarks }));
  }

  async tuneFrontier(req: TuneFrontierRequestDto) {
    return TuneFrontierResultDtoSchema.parse(
      await this.post("/team/tune/frontier", req));
  }

  /** Local-only live capture & SSE controls (`/api/local/replay-stream/v1/*`). */
  private readonly replayLocalStream: ReplayLocalStreamApi = {
    sources: () => this.get("/local/replay-stream/v1/sources"),
    pickFile: (body) => this.post("/local/replay-stream/v1/pick-file", body ?? {}),
    status: () => this.get("/local/replay-stream/v1/status"),
    latest: () => this.get("/local/replay-stream/v1/latest"),
    calibrate: async (body) =>
      CalibrationResponseDtoSchema.parse(await this.post("/local/replay-stream/v1/calibrate", body)),
    diagnoseFrame: async (body) =>
      FrameDiagnosisResponseDtoSchema.parse(await this.post("/local/replay-stream/v1/diagnose-frame", body)),
    startStream: (body) => this.post("/local/replay-stream/v1/start", body),
    pauseStream: () => this.post("/local/replay-stream/v1/pause", {}),
    resumeStream: () => this.post("/local/replay-stream/v1/resume", {}),
    stopStream: () => this.post("/local/replay-stream/v1/stop", {}),
    subscribeStream: (onEvent, options) => {
      const qs = options?.role === "obs" ? "?client=obs" : "";
      const es = new EventSource(`${this.cfg.apiBase}/local/replay-stream/v1/events${qs}`);
      onEvent({ type: "sse_state", state: "connecting" });
      const safeParse = (raw: string) => {
        try { return JSON.parse(raw); } catch { return null; }
      };
      es.addEventListener("hello", () => onEvent({ type: "sse_state", state: "open" }));
      for (const name of [
        "stream_status", "provisional_hint", "battle_start",
        "turn_update", "turn_draft", "turn_patch", "battle_end", "battle_pruned", "session_reset",
        "broadcast_state",
      ] as const) {
        es.addEventListener(name, (ev) => {
          const data = safeParse((ev as MessageEvent).data);
          if (data && typeof data === "object") {
            onEvent({ type: name, data } as ReplayStreamEvent);
          }
        });
      }
      es.onerror = () => onEvent({ type: "sse_state", state: "error" });
      return () => { es.close(); };
    },
    getBroadcast: () => this.get("/local/replay-stream/v1/broadcast"),
    updateBroadcast: (body) => this.post("/local/replay-stream/v1/broadcast", body),
    // URLs are built on read: `cfg` is assigned after this field initializer runs.
    frameUrls: (() => {
      const base = () => `${this.cfg.apiBase}/local/replay-stream/v1`;
      const run = (runId?: string | null) => (runId ? `?run=${encodeURIComponent(runId)}` : "");
      return {
        live: (runId?: string | null) => `${base()}/frame/live.mjpeg${run(runId)}`,
        turn: (battleIndex: number, turn: number, runId?: string | null, at?: number) => {
          const time = at == null ? "" : `${runId ? "&" : "?"}at=${at.toFixed(3)}`;
          return `${base()}/frame/turn/${battleIndex}/${turn}${run(runId)}${time}`;
        },
        media: (runId?: string | null) => `${base()}/media${run(runId)}`,
        preview: (sec: number | null, runId?: string | null) => {
          const q = [sec != null ? `t=${sec.toFixed(1)}` : "", runId ? `run=${encodeURIComponent(runId)}` : ""].filter(Boolean).join("&");
          return `${base()}/preview.mp4${q ? `?${q}` : ""}`;
        },
      };
    })(),
    turnTimes: (battleIndex, runId) => this.get(`/local/replay-stream/v1/frame/turn-times/${battleIndex}${runId ? `?run=${encodeURIComponent(runId)}` : ""}`),
    previewAction: async (sessionId, body) =>
      ReplayResponseDtoSchema.parse(
        await this.post(`/local/replay-stream/v1/sessions/${encodeURIComponent(sessionId)}/preview-action`, body),
      ),
  };

  /** Local Replay & Live-Stream Workbench (`/api/replay/v1/*` + local `localStream`). */
  readonly replay: ReplayInferenceApi = {
    localStream: this.replayLocalStream,
    importSnapshot: async (body) =>
      ReplayImportResponseDtoSchema.parse(await this.post("/replay/v1/sessions/import", body)),
    fromShowdownLog: async (body) =>
      ReplayImportResponseDtoSchema.parse(await this.post("/replay/v1/sessions/from-showdown-log", body)),
    exportSnapshot: async (sessionId) =>
      ReplayPortableSnapshotDtoSchema.parse(await this.get(`/replay/v1/sessions/${encodeURIComponent(sessionId)}/export`)),
    patchTurns: async (sessionId, body) =>
      ReplayResponseDtoSchema.parse(await this.post(`/replay/v1/sessions/${encodeURIComponent(sessionId)}/patch`, body)),
    simulate: async (sessionId, body) =>
      ReplaySimulateResponseDtoSchema.parse(await this.post(`/replay/v1/sessions/${encodeURIComponent(sessionId)}/simulate`, body)),
    queryState: async (sessionId, params) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params ?? {})) {
        if (v !== undefined && v !== null) qs.set(k, String(v));
      }
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      return ReplayResponseDtoSchema.parse(
        await this.get(`/replay/v1/sessions/${encodeURIComponent(sessionId)}/state${suffix}`),
      );
    },
    endSession: async (sessionId, body) =>
      ReplayEndResponseDtoSchema.parse(await this.post(`/replay/v1/sessions/${encodeURIComponent(sessionId)}/end`, body ?? {})),
  };

  private send<T>(method: "PATCH" | "PUT" | "DELETE", path: string, body?: unknown): Promise<T> {
    return fetchJson<T>(`${this.cfg.apiBase}${path}`, {
      method,
      headers: {
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...(this.workspaceId ? { "X-PCUI-Workspace": this.workspaceId } : {}),
      },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
  }

  /** Local battle log (`/api/local/battles/v1/*`); the UI shows it only with `replay.workbench`. */
  readonly battleLog: BattleLogApi = {
    list: async (query = {}) => {
      const qs = new URLSearchParams();
      for (const [key, value] of Object.entries(query)) {
        if (value !== undefined && value !== null && value !== "") qs.set(key, String(value));
      }
      const suffix = qs.toString() ? `?${qs}` : "";
      return BattleLogListDtoSchema.parse(await this.get(`/local/battles/v1/battles${suffix}`));
    },
    get: async (id) => BattleLogEntryDtoSchema.parse(await this.get(`/local/battles/v1/battles/${encodeURIComponent(id)}`)),
    save: async (body) => BattleLogEntryDtoSchema.parse(await this.post("/local/battles/v1/battles", body)),
    edit: async (id, body) =>
      BattleLogEntryDtoSchema.parse(await this.send("PATCH", `/local/battles/v1/battles/${encodeURIComponent(id)}`, body)),
    remove: async (id) => { await this.send("DELETE", `/local/battles/v1/battles/${encodeURIComponent(id)}`); },
    snapshot: async (id) =>
      z.record(z.string(), z.unknown()).parse(await this.get(`/local/battles/v1/battles/${encodeURIComponent(id)}/snapshot`)),
    link: async (id, sessionId) =>
      BattleLogEntryDtoSchema.parse(await this.post(`/local/battles/v1/battles/${encodeURIComponent(id)}/link`, { sessionId })),
    exportAll: async () => BattleLogExportDtoSchema.parse(await this.get("/local/battles/v1/export")),
    settings: async () => BattleLogSettingsDtoSchema.parse(await this.get("/local/battles/v1/settings")),
    putSettings: async (body) => BattleLogSettingsDtoSchema.parse(await this.send("PUT", "/local/battles/v1/settings", body)),
    intel: async (query) => BattleIntelDtoSchema.parse(await this.post("/local/battles/v1/intel", query)),
    putTeamNote: async (foe, note) =>
      BattleTeamNoteDtoSchema.parse(await this.send("PUT", "/local/battles/v1/team-notes", { foe, note })),
    teamNotes: async () => BattleTeamNotesDtoSchema.parse(await this.get("/local/battles/v1/team-notes")).notes,
    stats: async (query = {}) => {
      const qs = new URLSearchParams();
      for (const [key, value] of Object.entries(query)) {
        if (value !== undefined && value !== null && value !== "") qs.set(key, String(value));
      }
      const suffix = qs.toString() ? `?${qs}` : "";
      return BattleStatsDtoSchema.parse(await this.get(`/local/battles/v1/stats${suffix}`));
    },
    fieldPool: async (query = {}) => {
      const qs = new URLSearchParams();
      for (const [key, value] of Object.entries(query)) {
        if (value !== undefined && value !== null && value !== "") qs.set(key, String(value));
      }
      const suffix = qs.toString() ? `?${qs}` : "";
      return BattleLogFieldPoolDtoSchema.parse(await this.get(`/local/battles/v1/field-pool${suffix}`));
    },
    purgeFoeNames: async () =>
      z.object({ cleared: z.number().int() }).parse(await this.post("/local/battles/v1/foe-names/purge", {})).cleared,
  };

  /** Local-only unified battle transport proxy (`/api/local/battle/v1/*`). */
  readonly battle: BattleClientApi = {
    listServers: () => this.get("/local/battle/v1/servers"),
    saveServer: (body) => this.post("/local/battle/v1/servers", body),
    deleteServer: async (serverId) => fetchJson(`${this.cfg.apiBase}/local/battle/v1/servers/${encodeURIComponent(serverId)}`, {
      method: "DELETE",
      headers: this.workspaceId ? { "X-PCUI-Workspace": this.workspaceId } : {},
    }),
    labMe: (serverId) => this.get(`/local/battle/v1/lab/me?serverId=${encodeURIComponent(serverId)}`),
    labLogin: (body) => this.post("/local/battle/v1/lab/login", body),
    labRegister: (body) => this.post("/local/battle/v1/lab/register", body),
    labLogout: (serverId) => this.post("/local/battle/v1/lab/logout", { serverId }),
    labSwitchUser: (serverId, username) => this.post("/local/battle/v1/lab/switch-user", { serverId, username }),
    labTrial: (serverId, includePresets = true) =>
      this.get(`/local/battle/v1/lab/trial?serverId=${encodeURIComponent(serverId)}&presets=${includePresets ? "1" : "0"}`),
    labPool: (serverId, path) =>
      this.get(`/local/battle/v1/lab/pool?serverId=${encodeURIComponent(serverId)}&path=${encodeURIComponent(path)}`),
    labOpponentTeam: (serverId, body) => this.post("/local/battle/v1/lab/opponent-team", { serverId, ...body }),
    labLiveDecisions: (serverId, room) =>
      this.get(`/local/battle/v1/lab/live-decisions?serverId=${encodeURIComponent(serverId)}&room=${encodeURIComponent(room)}`),
    labGameClock: (serverId, room) =>
      this.get(`/local/battle/v1/lab/game-clock?serverId=${encodeURIComponent(serverId)}&room=${encodeURIComponent(room)}`),
    labExtendClock: (serverId, room) => this.post("/local/battle/v1/lab/game-clock", { serverId, room }),
    showdownAssertion: (body) => this.post("/local/battle/v1/showdown/assertion", body),
    calcBatch: (requests) => this.post("/local/battle/v1/calc-batch", { requests }),
    speedBatch: (requests) => this.post("/local/battle/v1/speed-batch", { requests }),
    connectWs: (serverId: string, onEvent: (ev: BattleWsEvent) => void): BattleWsHandle => {
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      const base = this.cfg.apiBase.startsWith("http")
        ? this.cfg.apiBase.replace(/^http/, "ws")
        : `${proto}//${location.host}${this.cfg.apiBase}`;
      const wsUrl = `${base}/local/battle/v1/ws?serverId=${encodeURIComponent(serverId)}`;
      const ws = new WebSocket(wsUrl);
      const pending: string[] = [];
      let closedByClient = false;
      onEvent({ type: "connecting" });

      ws.onopen = () => {
        while (pending.length > 0 && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "send", data: pending.shift()! }));
        }
      };
      ws.onmessage = (msg) => {
        try {
          const parsed = JSON.parse(String(msg.data)) as BattleWsEvent;
          if (parsed && typeof parsed.type === "string") onEvent(parsed);
        } catch {
          onEvent({ type: "frame", data: String(msg.data) });
        }
      };
      ws.onerror = () => {
        if (!closedByClient) onEvent({ type: "error", code: "ws_error", message: "本地代理连接异常" });
      };
      ws.onclose = (ev) => {
        if (!closedByClient) onEvent({ type: "closed", reason: ev.reason || `code=${ev.code}` });
      };

      return {
        send(rawProtocolFrame: string): boolean {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: "send", data: rawProtocolFrame }));
            return true;
          }
          // Only global lobby frames (`|...`) may queue during CONNECTING. Room-scoped battle
          // commands (`battle-...|/choose ...`) must never drain on `onopen` before `/trn` and
          // `/join` restore the room, and CLOSED/CLOSING sockets never accept frames.
          if (ws.readyState === WebSocket.CONNECTING && rawProtocolFrame.startsWith("|")) {
            pending.push(rawProtocolFrame);
            return true;
          }
          return false;
        },
        close() {
          closedByClient = true;
          try { ws.close(); } catch { /* noop */ }
        },
      };
    },
  };
}
