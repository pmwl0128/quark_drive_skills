/** RuntimeAdapter — the ONLY seam between the UI and a deployment (design §2). Components
 * never fetch or branch on runtime; they consume DTOs through domain hooks that call this
 * interface. Both implementations validate at the boundary with the protocol package. */
import type {
  ActualMatchupRequestDto, ActualMatchupResponseDto, ArtifactAppendEventDto, BuilderJobDto,
  BuilderRequestDto, BuilderStartDto, Capabilities, ConsoleStatusDto,
  DamageBatchResultDto, DamageRequestDto, DamageResultDto, DiagnoseFactsDto, DiagnoseReportDto,
  DiagnoseRequestDto, FieldBucketsResponseDto, FormatId, LearnersDto, MetaDetailDto, MetaFacetsDto, MetaKoDto,
  OppCheckGridDto, OppDetailsDto, OppKoGridDto, OppSetCatalogDto,
  PokemonCardDto,
  OnlineQuotaDto, QaAnswerDto, QaProgressDto, QaRequestDto, RankingDto, ResolveEntryDto, SessionDto, SessionWithLedgerDto, SessionOverviewDto,
  MetaKoTrendDto, SpeedBatchResultDto, SpeedInputDto, TopMetaDetailDto, TopMetaRankingDto,
  TopMetaScopeId, TrendDto, TuneFrontierRequestDto, TuneFrontierResultDto, TuneResultDto, UsageTrendDto,
  WorkspaceInfoDto, WorkspaceLibraryDto,
} from "@pokemon-champions/protocol";
import { OnlineErrorDetailSchema } from "@pokemon-champions/protocol";
import type { TeamCodeResultDto, TeamOcrResultDto } from "@pokemon-champions/protocol";
import type {
  BattleIntelDto, BattleIntelQuery, BattleLogEditDto, BattleLogEntryDto, BattleLogExportDto,
  BattleLogFieldPoolDto, BattleLogListDto, BattleLogSettingsDto, BattleStatsDto, BattleTeamNoteDto,
} from "@pokemon-champions/protocol";
import type { CalibrationResponseDto, FrameDiagnosisResponseDto } from "@pokemon-champions/protocol";
import type {
  ClientDeviceActionRequestDto,
  ClientDeviceActionResponseDto,
  ClientPolicyUpdateRequestDto,
  ClientPolicyUpdateResponseDto,
  ClientUserActionRequestDto,
  ClientUserActionResponseDto,
  ClientUserDetailDto,
  ClientUsersOverviewDto,
} from "@pokemon-champions/protocol";
import type {
  ReplayEndResponseDto,
  ReplayEventInput,
  ReplayImportResponseDto,
  ReplayPortableSnapshotDto,
  ReplayResponseDto,
  ReplaySimulateResponseDto,
} from "@pokemon-champions/protocol";

/** Lightweight dex-browse entry (projection-only shape: full cards stay lazy). */
export interface DexIndexEntry {
  key: string;
  slug: string;
  name: string;
  nameZh?: string;
  nameJa?: string;
  nationalDex: number;
  types: string[];
  stats: { hp: number; atk: number; def: number; spa: number; spd: number; spe: number };
  abilities: Array<{ name: string; nameZh?: string; nameJa?: string }>;
  isMega: boolean;
  baseSpecies?: string;   // the species this entry is a form of (Mega, regional, appearance, ...)
  megaForms?: PokemonCardDto["megaForms"];
}

/** Local-only UEP session surface (design §4.2/§6). Artifacts are OPAQUE text here: the
 * store round-trips the exact bytes the agent submitted, so the panel renders best-effort
 * and never re-serializes. Only the LocalAdapter provides this — the interface member stays
 * optional so the OnlineAdapter never carries reject-stubs for a surface it cannot have. */
export interface SessionApi {
  overview(teamId?: string): Promise<SessionOverviewDto>;
  list(options?: { limit?: number; prioritizeDecisions?: boolean;
    archived?: "exclude" | "include" | "only" }): Promise<SessionDto[]>;
  create(meta?: Record<string, unknown>): Promise<SessionDto>;
  /** The reader's bookkeeping, outside the ledger: a display title (null clears it), archiving,
   * and deleting a session with its ledger. */
  rename(id: string, title: string | null): Promise<SessionDto>;
  /** The session's latest `diagnose` artifact as the online diagnose page's report. */
  diagnosis(id: string): Promise<DiagnoseFactsDto>;
  archive(id: string, archived: boolean): Promise<SessionDto>;
  remove(id: string): Promise<void>;
  get(id: string): Promise<SessionWithLedgerDto>;
  /** Raw artifact payload, verbatim (kind comes from the X-Artifact-Kind header). */
  artifact(hash: string): Promise<{ kind: string; text: string }>;
  /** CAS append under the revision the caller saw; a 409 HttpError means re-read and retry. */
  putArtifact(sessionId: string, kind: string, payload: string,
              revision: number): Promise<ArtifactAppendEventDto>;
  /** One shared SSE feed per tab: committed appends (all sessions), new sessions, and `resync`
   * after a reconnect, when events may have been missed and readers should look again. Returns
   * the unsubscribe function. */
  subscribe(onChange: (change: SessionChange) => void): () => void;
  /** The feed's health, as a useSyncExternalStore pair: the live badge and the signed-out notice. */
  liveStatus(): LiveStatus;
  onLiveStatus(listener: () => void): () => void;
  /** Assistant link and projection status for the Console's setup card. */
  consoleStatus(): Promise<ConsoleStatusDto>;
}

export type SessionChange =
  | { type: "artifact"; event: ArtifactAppendEventDto }
  | { type: "session"; sessionId: string; change?: "created" | "updated" | "deleted" }
  /** An operator run or an assistant's wait began or ended (live state, not the ledger). */
  | { type: "activity"; sessionId: string }
  | { type: "resync" };

/** `signedOut`: the bridge answers but no longer knows this tab (it restarted, so its cookie is
 * gone); `offline`: the bridge does not answer at all. Both keep retrying. */
export type LiveStatus = "connecting" | "live" | "offline" | "signedOut";

/** Local-only live capture & SSE surface (`/api/local/replay-stream/v1/*`).
 * Present ONLY on `LocalAdapter.replay.localStream` — `OnlineAdapter` never implements or
 * references any `/api/local/*` endpoint (`frontend/design.md` §7.6). */
export type ReplayStreamEvent =
  | { type: "stream_status"; data: Record<string, unknown> }
  | { type: "provisional_hint"; data: Record<string, unknown> }
  | { type: "battle_start"; data: ReplayResponseDto & { streamRunId?: string; battleIndex?: number; turnEvents?: ReplayEventInput[]; inferenceMs?: number; foeTrainer?: string } }
  | { type: "turn_update"; data: ReplayResponseDto & { ptsSec?: number; streamRunId?: string; battleIndex?: number; turnEvents?: ReplayEventInput[]; inferenceMs?: number; cmdToPushMs?: number } }
  | { type: "turn_draft"; data: ReplayResponseDto & { streamRunId?: string; battleIndex?: number; turnEvents?: ReplayEventInput[]; inferenceMs?: number; isDraft?: boolean; triggerReason?: string; ptsSec?: number; eventTimes?: number[]; draftSeq?: number } }
  | { type: "turn_patch"; data: ReplayResponseDto & { streamRunId?: string; battleIndex?: number; turnEvents?: ReplayEventInput[]; patchedFromTurn?: number; patchReason?: string; inferenceMs?: number } }
  | { type: "battle_end"; data: ReplayEndResponseDto & { ptsSec?: number; streamRunId?: string; battleIndex?: number } }
  | { type: "battle_pruned"; data: { streamRunId?: string; battleIndex?: number; sessionId?: string; reason?: string } }
  | { type: "session_reset"; data: { streamRunId?: string; reason?: string } }
  | { type: "broadcast_state"; data: Record<string, unknown> }
  | { type: "sse_state"; state: "connecting" | "open" | "error" };

export interface ReplayLocalStreamApi {
  sources(): Promise<Record<string, unknown>>;
  /** Open a native OS file picker (local-only) to select a local video recording. */
  pickFile?(body?: { kind?: "video"; lang?: "zh" | "en" | "ja"; initial?: string }): Promise<{
    ok: boolean;
    cancelled: boolean;
    path: string | null;
  }>;
  status(): Promise<Record<string, unknown>>;
  latest(): Promise<{
    streamRunId?: string | null;
    status: Record<string, unknown>;
    activeSessionId: string | null;
    activeBattleIndex?: number | null;
    latestTurn: ReplayResponseDto | null;
    latestSummary: ReplayEndResponseDto | null;
    activeDraft?: (ReplayResponseDto & { streamRunId?: string; battleIndex?: number; turnEvents?: ReplayEventInput[]; inferenceMs?: number; isDraft?: boolean; triggerReason?: string; ptsSec?: number; eventTimes?: number[]; draftSeq?: number }) | null;
    battles?: Array<Record<string, unknown>>;
  }>;
  calibrate(body: Record<string, unknown>): Promise<CalibrationResponseDto>;
  /** Single-frame capture diagnosis of a pasted screenshot (`imageBase64`, plus crop / colour settings). */
  diagnoseFrame(body: Record<string, unknown>): Promise<FrameDiagnosisResponseDto>;
  startStream(body: Record<string, unknown>): Promise<Record<string, unknown>>;
  pauseStream(): Promise<Record<string, unknown>>;
  resumeStream(): Promise<Record<string, unknown>>;
  stopStream(): Promise<Record<string, unknown>>;
  subscribeStream(onEvent: (event: ReplayStreamEvent) => void, options?: { role?: "workbench" | "obs" }): () => void;
  /** Local broadcast director & presented state shared with OBS Browser Source / secondary window. */
  getBroadcast?(): Promise<Record<string, unknown>>;
  updateBroadcast?(body: Record<string, unknown>): Promise<Record<string, unknown>>;
  /** Stage real picture: scope each same-origin media URL to its capture run. */
  readonly frameUrls: {
    live(runId?: string | null): string;
    turn(battleIndex: number, turn: number, runId?: string | null, at?: number): string;
    media(runId?: string | null): string;
    /** Playable picture of an online video / live stream (video track re-wrapped as fMP4); a VOD
     * starts at `sec`. */
    preview(sec: number | null, runId?: string | null): string;
  };
  /** Media time (seconds) at which each turn (and each turn event / battle span) was read. */
  turnTimes(battleIndex: number, runId?: string | null): Promise<{
    turns: Record<string, number>;
    eventTimes?: Record<string, number[]>;
    battles?: Array<{ battleIndex: number; startSec: number; endSec: number }>;
  }>;
  /** Non-mutating causal inference + matchup preview up through `throughEvent` of `turn`. */
  previewAction?(
    sessionId: string,
    body: {
      turn: number;
      throughEvent: number;
      events?: ReplayEventInput[];
      matchupScope?: string;
      topKSets?: number;
      localize?: string;
    },
  ): Promise<ReplayResponseDto>;
}

/** Pure Replay inference API (`/api/replay/v1/*`). Available on both `LocalAdapter` (with
 * `localStream`) and `OnlineAdapter` (inference-only, NDJSON streaming for CDN 10s TTFB,
 * main-site same-origin cookie + IP anti-abuse protection, zero `/api/local/*` calls). */
export interface ReplayInferenceApi {
  importSnapshot(body: Record<string, unknown>): Promise<ReplayImportResponseDto>;
  fromShowdownLog(body: Record<string, unknown>): Promise<ReplayImportResponseDto>;
  exportSnapshot(sessionId: string): Promise<ReplayPortableSnapshotDto>;
  patchTurns(sessionId: string, body: Record<string, unknown>): Promise<ReplayResponseDto>;
  simulate(sessionId: string, body: Record<string, unknown>): Promise<ReplaySimulateResponseDto>;
  queryState(sessionId: string, params?: Record<string, string | number | boolean>): Promise<ReplayResponseDto>;
  endSession(sessionId: string, body?: Record<string, unknown>): Promise<ReplayEndResponseDto>;
  /** Local-only capture & SSE controls; undefined on online/import-only runtimes. */
  readonly localStream?: ReplayLocalStreamApi;
}

/** Local battle log (`/api/local/battles/v1/*`): every finished battle of the workbench, kept in the
 * workspace. Present ONLY on `LocalAdapter` with the replay workbench enabled. */
export interface BattleLogListQuery {
  perspective?: "self" | "spectate";
  rule?: string;
  winner?: "mine" | "foe" | "tie" | "unknown";
  species?: string;
  limit?: number;
  offset?: number;
}

export type BattleLogSourceKind = "showdown" | "import" | "file" | "live_stream" | "capture_card" | "desktop";

export interface BattleLogApi {
  list(query?: BattleLogListQuery): Promise<BattleLogListDto>;
  get(id: string): Promise<BattleLogEntryDto>;
  /** Save an open replay session into the log (a Showdown import, or a stream battle while auto-save is off). */
  save(body: { sessionId: string; sourceKind?: BattleLogSourceKind; sourceLabel?: string }): Promise<BattleLogEntryDto>;
  edit(id: string, body: BattleLogEditDto): Promise<BattleLogEntryDto>;
  remove(id: string): Promise<void>;
  /** The stored portable snapshot (`quark_drive_replay_snapshot.v1`) for reopening the battle. */
  snapshot(id: string): Promise<Record<string, unknown>>;
  /** Tie a session reopened from this battle's snapshot to it, so workbench patches update the row. */
  link(id: string, sessionId: string): Promise<BattleLogEntryDto>;
  exportAll(): Promise<BattleLogExportDto>;
  settings(): Promise<BattleLogSettingsDto>;
  putSettings(body: Partial<BattleLogSettingsDto>): Promise<BattleLogSettingsDto>;
  /** History against a foe team / trainer (the workbench's preview card). */
  intel(query: BattleIntelQuery): Promise<BattleIntelDto>;
  /** One free note per foe team; an empty note removes it. */
  putTeamNote(foe: string[], note: string): Promise<BattleTeamNoteDto>;
  /** Every stored foe-team note, newest first. */
  teamNotes(): Promise<BattleTeamNoteDto[]>;
  /** Forget every stored opponent name. */
  purgeFoeNames(): Promise<number>;
  /** Personal stats (`rule` omitted = every rule; `team` = an own-team key from `teams`). */
  stats(query?: { rule?: string; team?: string; perspective?: "self" | "spectate"; minGames?: number; since?: number; format?: "single" | "double" }): Promise<BattleStatsDto>;
  /** Weighted Field Bucket aggregated strictly from observed battle-log opponent facts (#1). */
  fieldPool?(query?: { format?: FormatId; perspective?: "self" | "spectate" | "all"; rule?: string; maxTeams?: number }): Promise<BattleLogFieldPoolDto>;
}

/** Backward-compatible alias for pure replay inference surface + optional `localStream`. */
export type ReplayWorkbenchApi = ReplayInferenceApi;

/** Local-only unified battle transport proxy (`/api/local/battle/v1/*`).
 * Present ONLY on `LocalAdapter.battle` — `OnlineAdapter` never implements or references any
 * `/api/local/*` endpoint (`frontend/design.md` §7.6). */
export interface BattleServerProfile {
  id: string;
  kind: "battle_lab" | "showdown";
  name: string;
  httpBase: string;
  wsUrl: string;
  loginServer?: string;
  builtin?: boolean;
  description?: string;
}

export type BattleWsEvent =
  | { type: "connecting" }
  | { type: "connected"; serverId: string; upstreamUrl: string }
  | { type: "frame"; data: string }
  | { type: "error"; code: string; message: string }
  | { type: "closed"; reason?: string };

export interface BattleWsHandle {
  /** Returns `true` if the frame was written to an OPEN socket (or queued as a lobby frame during CONNECTING). */
  send(rawProtocolFrame: string): boolean;
  close(): void;
}

/** Gen 1-Gen 9 `@smogon/calc` batch input/output served by the desktop sidecar (`/api/local/battle/v1/*`). */
export interface MultigenMonInput {
  name: string;
  level?: number;
  nature?: string;
  evs?: Partial<Record<"hp" | "atk" | "def" | "spa" | "spd" | "spe", number>>;
  ivs?: Partial<Record<"hp" | "atk" | "def" | "spa" | "spd" | "spe", number>>;
  boosts?: Partial<Record<"atk" | "def" | "spa" | "spd" | "spe", number>>;
  status?: string;
  ability?: string;
  item?: string;
  teraType?: string;
  isDynamaxed?: boolean;
  dynamaxLevel?: number;
  curHP?: number;
  alliesFainted?: number;
  gender?: string;
}

export interface MultigenSideInput {
  helpingHand?: boolean;
  reflect?: boolean;
  lightScreen?: boolean;
  auroraVeil?: boolean;
  tailwind?: boolean;
  friendGuard?: boolean;
  stealthRock?: boolean;
  spikes?: number;
}

export interface MultigenFieldInput {
  format?: "single" | "double";
  weather?: string;
  terrain?: string;
  gravity?: boolean;
  magicRoom?: boolean;
  wonderRoom?: boolean;
  attackerSide?: MultigenSideInput;
  defenderSide?: MultigenSideInput;
}

export interface MultigenDamageRequest {
  gen: number;
  attacker: MultigenMonInput;
  defender: MultigenMonInput;
  move: string;
  field?: MultigenFieldInput;
  isCrit?: boolean;
  useZ?: boolean;
  useMax?: boolean;
  basePower?: number;
  hits?: number;
  singleTarget?: boolean;
}

export interface MultigenDamageResult {
  ok: boolean;
  gen?: number;
  attacker?: string;
  defender?: string;
  move?: string;
  category?: string;
  moveType?: string;
  rolls?: number[];
  min?: number;
  max?: number;
  minPercent?: number;
  maxPercent?: number;
  defenderMaxHp?: number;
  attackerSpeed?: number;
  defenderSpeed?: number;
  isSpread?: boolean;
  koChance?: { n?: number; chance?: number | null; guaranteed?: boolean; text?: string } | null;
  description?: string;
  error?: { code: string; message: string };
}

export interface MultigenSpeedRequest {
  gen: number;
  pokemon: MultigenMonInput;
  field?: MultigenFieldInput;
}

export interface MultigenSpeedResult {
  ok: boolean;
  gen?: number;
  name?: string;
  rawSpeed?: number;
  finalSpeed?: number;
  error?: { code: string; message: string };
}

export interface BattleClientApi {
  listServers(): Promise<{ servers: BattleServerProfile[] }>;
  saveServer(body: Partial<BattleServerProfile> & { name: string; kind: "battle_lab" | "showdown" }): Promise<{ ok: boolean; server: BattleServerProfile; servers: BattleServerProfile[] }>;
  deleteServer(serverId: string): Promise<{ ok: boolean; servers: BattleServerProfile[] }>;
  labMe(serverId: string): Promise<{ authenticated: boolean; me: Record<string, unknown> | null; status?: number }>;
  labLogin(body: { serverId: string; username: string; password: string; remember?: boolean }): Promise<{ ok: boolean; authenticated: boolean; me: Record<string, unknown> | null }>;
  labRegister(body: { serverId: string; username: string; password: string; invite_code: string; remember?: boolean }): Promise<{ ok: boolean; authenticated: boolean; me: Record<string, unknown> | null }>;
  labLogout(serverId: string): Promise<{ ok: boolean; authenticated: boolean }>;
  labSwitchUser(serverId: string, username: string | null): Promise<{ ok: boolean; me: Record<string, unknown> }>;
  labTrial(serverId: string, includePresets?: boolean): Promise<Record<string, unknown>>;
  labPool(serverId: string, path: string): Promise<Record<string, unknown>>;
  labOpponentTeam(serverId: string, body: Record<string, unknown>): Promise<Record<string, unknown>>;
  labLiveDecisions(serverId: string, room: string): Promise<Record<string, unknown>>;
  labGameClock(serverId: string, room: string): Promise<Record<string, unknown>>;
  labExtendClock(serverId: string, room: string): Promise<Record<string, unknown>>;
  showdownAssertion(body: { serverId: string; challstr: string; name: string; password?: string }): Promise<{ ok: boolean; assertion: string; actionsuccess?: boolean; curuser?: unknown }>;
  calcBatch?(requests: MultigenDamageRequest[]): Promise<{ results: MultigenDamageResult[] }>;
  speedBatch?(requests: MultigenSpeedRequest[]): Promise<{ results: MultigenSpeedResult[] }>;
  connectWs(serverId: string, onEvent: (ev: BattleWsEvent) => void): BattleWsHandle;
}

/** Online-only builder wizard (llm.builder, design §7.3): one form -> a queued server-side
 * job -> one confirmed team. The client holds only the job id and read-only progress. */
export interface BuilderApi {
  start(req: BuilderRequestDto): Promise<BuilderStartDto>;
  job(id: string): Promise<BuilderJobDto>;
  /** SSE feed of job snapshots; returns the unsubscribe function. On transport failure the
   * caller falls back to polling `job()` — the stream is progress sugar, not the contract. */
  subscribe(id: string, onSnapshot: (j: BuilderJobDto) => void,
            onError: () => void): () => void;
}

/** Owner-only public-beta PC client account & telemetry administration (`/api/client-admin/v1/*`).
 * Authenticated via browser-extension-injected `X-PCUI-Dev-Key` on same-origin `/api/` requests. */
export interface ClientUsersAdminApi {
  overview(eventsLimit?: number): Promise<ClientUsersOverviewDto>;
  userDetail(userId: string, days?: number): Promise<ClientUserDetailDto>;
  userAction(userId: string, body: ClientUserActionRequestDto): Promise<ClientUserActionResponseDto>;
  deviceAction(deviceTag: string, body: ClientDeviceActionRequestDto): Promise<ClientDeviceActionResponseDto>;
  updatePolicy(body: ClientPolicyUpdateRequestDto): Promise<ClientPolicyUpdateResponseDto>;
}

export interface RuntimeAdapter {
  teamCode(code: string, format: FormatId): Promise<TeamCodeResultDto>;
  teamOcr(images: [string, string], format: FormatId, onStage?: (stage: string) => void): Promise<TeamOcrResultDto>;
  readonly runtime: "local" | "online";
  readonly storage?: WorkspaceApi;
  capabilities(): Promise<Capabilities>;
  ranking(format: FormatId, limit?: number): Promise<RankingDto>;
  detail(format: FormatId, slug: string): Promise<MetaDetailDto>;
  trend(format: FormatId): Promise<TrendDto>;
  usageTrend(format: FormatId, slug: string): Promise<UsageTrendDto>;
  /** The KO axis for one Pokemon — a separate file family with its own snapshot clock, so it is
   * its own call rather than another panel on `detail()`. 404 = this snapshot was not collected. */
  ko(format: FormatId, slug: string): Promise<MetaKoDto>;
  /** History for the KO panels. Its own call for the same reason `ko()` is: a different capture
   * clock, so its periods are not the usage trend's periods. */
  koTrend(format: FormatId, slug: string): Promise<MetaKoTrendDto>;
  /** Inverted facet index for the filter rail; one lazy document per format. */
  metaFacets(format: FormatId): Promise<MetaFacetsDto>;
  /** Top Meta (竞技环境): the real-team library on the metagame's own fields, one ranking per scope.
   * 404 = no table ships for the current rule. */
  topRanking(format: FormatId, scope: TopMetaScopeId): Promise<TopMetaRankingDto>;
  /** One Pokemon's Top Meta panels, both scopes in one document; also the in-game page's comparison
   * source. 404 = the Pokemon has no Top Meta sample. */
  topDetail(format: FormatId, slug: string): Promise<TopMetaDetailDto>;
  dexIndex(): Promise<DexIndexEntry[]>;
  /** Move -> learners index for the dex browse filter; one lazy document for the whole roster. */
  learners(): Promise<LearnersDto>;
  pokemonCard(nameOrSlug: string): Promise<PokemonCardDto>;
  resolve(names: string[], kind?: string): Promise<ResolveEntryDto[]>;
  damage(req: DamageRequestDto): Promise<DamageResultDto>;
  /** One attacker's moves × several defenders in a single fault-isolated batch (calc runtime only). */
  damageBatch(items: DamageRequestDto[], options?: { lane?: "interactive" | "inference" }): Promise<DamageBatchResultDto>;
  /** A speed ladder (my mon + opponents) in one fault-isolated batch (calc runtime only). */
  speedBatch(items: SpeedInputDto[], options?: { lane?: "interactive" | "inference" }): Promise<SpeedBatchResultDto>;
  /** One species' build rows plus their reverse cells, without downloading the full matrix. */
  oppDetails(format: FormatId, slug: string): Promise<OppDetailsDto>;
  /** Processed real-build catalog without the damage matrix. */
  oppSets(format: FormatId): Promise<OppSetCatalogDto>;
  /** Lean default-page KO verdicts; full cell facts stay lazy in `oppDetails`. */
  oppKo(format: FormatId): Promise<OppKoGridDto>;
  /** Derived C2/C1/C0 check grid over the same matrix (both runtimes, same static cache). */
  oppChecks(format: FormatId): Promise<OppCheckGridDto>;
  /** User-registered sets vs a freely selected 1..60 usage target field. The request accepts
   * structured team-json or free-form text and returns the server-normalized source team. */
  actualMatchup(req: ActualMatchupRequestDto): Promise<ActualMatchupResponseDto>;
  /** Authoritative SP cliff cards from the team skill's `tune` operator. Online availability is
   * capability-gated and workload-limited; `team` is team-json and `benchmarks` are cliff targets. */
  tune(team: unknown, benchmarks: unknown[]): Promise<TuneResultDto>;
  /** Sanitized frequency-weighted built-in field buckets for the current regulation. */
  fieldBuckets?(format: FormatId): Promise<FieldBucketsResponseDto>;
  /** 66-SP speed-conditioned decomposable Pareto frontier scan and structured Flip Ledger. */
  tuneFrontier(req: TuneFrontierRequestDto): Promise<TuneFrontierResultDto>;
  /** UEP session store — LocalAdapter only (team.uep); absent on the online runtime. */
  readonly sessions?: SessionApi;
  /** Replay inference surface (`/api/replay/v1/*`); `localStream` is populated only on `LocalAdapter`. */
  readonly replay?: ReplayInferenceApi;
  /** Local-only Showdown / Battle Lab desktop client transport (`/api/local/battle/v1/*`). */
  readonly battle?: BattleClientApi;
  /** Local battle log (`/api/local/battles/v1/*`) — LocalAdapter only, with the replay workbench on. */
  readonly battleLog?: BattleLogApi;
  /** The Windows desktop client's own surface (`/api/local/desktop/v1/*`): present only when the
   * desktop daemon serves this SPA (`runtime-config.json` `shell: "desktop"`). */
  readonly desktop?: DesktopApi;
  /** Online-only fact QA (llm.qa, design §7.2): one question, one tool-grounded answer, no
   * history. Absent on the local runtime — a local user has a real agent instead. */
  qa?(req: QaRequestDto, onProgress?: (progress: QaProgressDto) => void): Promise<QaAnswerDto>;
  /** Read-only daily usage for all public model surfaces. */
  quota?(): Promise<OnlineQuotaDto>;
  /** Online-only builder wizard (llm.builder, design §7.3). Absent on the local runtime —
   * a local user has the full UEP session panel and a real agent instead. */
  readonly builder?: BuilderApi;
  /** Deterministic team diagnose (team.validate, §7.5): free-form
   * team text -> parse -> validate + diagnose report. Zero LLM, rate-limited. */
  diagnose?(req: DiagnoseRequestDto,
            onReport?: (report: DiagnoseReportDto) => void): Promise<DiagnoseReportDto>;
  /** Owner-only public-beta PC client user & telemetry administration (online runtime only). */
  readonly clientUsersAdmin?: ClientUsersAdminApi;
}

/** Local user files. The workspace identity also guards writes from older open windows. */
export interface WorkspaceApi {
  info(): Promise<WorkspaceInfoDto>;
  pickFolder(lang: "zh" | "en" | "ja"): Promise<string | null>;
  library(): Promise<WorkspaceLibraryDto>;
  saveLibrary(document: WorkspaceLibraryDto): Promise<WorkspaceLibraryDto>;
  importBrowser(document: WorkspaceLibraryDto & { records: unknown[] }): Promise<void>;
  records(): Promise<unknown[]>;
  putRecord(record: Record<string, unknown>): Promise<void>;
  deleteRecords(ids: string[]): Promise<void>;
  switch(path: string, migrate: boolean): Promise<WorkspaceInfoDto>;
}

export interface RuntimeConfig {
  runtime: "local" | "online";
  apiBase: string;
  projectionBase: string;
  /** Optional base URL/path for `battle-media-pack` 3D animated sprites (omitted = safe classic fallback). */
  battleMediaBase?: string;
  /** Whether the mounted `battle-media-pack` actually ships Champions 3D sprites (undefined = check manifest). */
  battleMedia3d?: boolean;
  /** Set by the desktop client's daemon; absent for `pcui serve` and the online site. */
  shell?: "desktop";
}

export interface DesktopInfo {
  daemonVersion: string;
  buildSeq?: number;
  dataPack: { source: string; season?: string | null; rule?: string | null; asOf?: string | null };
}

export interface DesktopAccount {
  enforced: boolean;
  authenticated: boolean;
  state: string;
  username?: string | null;
  banReason?: string | null;
  features: { basic: boolean; replay: boolean; showdown: boolean };
  expiresAt?: number | null;
  offlineDaysLeft?: number | null;
}

export interface DesktopUpdateStatus {
  state: string;
  mode: string;
  available: boolean;
  mandatory: boolean;
  currentBuildSeq: number;
  latestBuildSeq: number;
  appVersion: string;
  notes: string[];
  changedLayers: string[];
  fullDownloadUrl: string;
  downloadedBytes: number;
  totalBytes: number;
  reusedFiles: number;
  downloadedFiles: number;
  totalFiles: number;
  progressPct: number;
  restartRequired: boolean;
  updaterPlanPath: string;
  error: string;
}

/** Folders the client may open in the file manager; a closed set, never a caller path. */
export type DesktopFolder = "data" | "logs" | "diagnostics";

export interface DesktopApi {
  info(): Promise<DesktopInfo>;
  account(): Promise<DesktopAccount>;
  updatesStatus(): Promise<DesktopUpdateStatus>;
  checkUpdates(): Promise<DesktopUpdateStatus>;
  downloadUpdates(): Promise<DesktopUpdateStatus>;
  confirmUpdates(): Promise<void>;
  /** Writes a redacted diagnostics zip under the data folder; resolves to its file name. */
  exportDiagnostics(): Promise<string>;
  reveal(folder: DesktopFolder): Promise<void>;
  /** Native window actions, present only inside the desktop shell's own window (not a browser tab). */
  readonly window?: {
    toggleMiniHud(): void;
    restart(): void;
    applyUpdater(): void;
    print?(): void;
    openInBrowser?(path: string): void;
  };
}

/** HTTP failure carrying the status code, so callers can tell a 404 (e.g. "not ranked this
 * period" — a fact) from a 401 (auth) or a 5xx (real failure) instead of parsing a string. */
export class HttpError extends Error {
  /** The online API's `detail.error.code` / `.message` when the body carried them. Pages branch on
   * `code`, never on message text (design §2.1). */
  readonly code?: string;
  readonly reason?: string;
  /** The entries a refusal concerns (`detail.error.names`), as typed or as dex canonical names. */
  readonly names?: readonly string[];
  constructor(readonly status: number, message: string, readonly detail?: unknown) {
    super(message);
    this.name = "HttpError";
    const parsed = OnlineErrorDetailSchema.safeParse(detail);
    if (parsed.success) {
      this.code = parsed.data.error.code;
      this.reason = parsed.data.error.message;
      this.names = parsed.data.error.names;
    }
  }
}

/** An HttpError for a non-OK response, keeping the body's `detail` both readable and typed. */
async function responseError(resp: Response, url: string): Promise<HttpError> {
  let detail: unknown;
  try {
    detail = ((await resp.json()) as { detail?: unknown }).detail;
  } catch { /* non-JSON error body */ }
  const text = detail === undefined ? "" : JSON.stringify(detail);
  return new HttpError(resp.status, `${resp.status} ${url}${text ? ` — ${text}` : ""}`, detail);
}

let projectionVersion = "";
/** Set once, post-handshake, to the resolved deploymentId (both runtimes). */
export function setProjectionVersion(v: string): void { projectionVersion = v; }
/** Cache-bust suffix for stable-URL projection CONTENT
 * (ranking/detail/trend/usage-trend/cards/learnset/matchup),
 * which design §7.1 serves under a long cache. Without it a browser can pair a fresh capabilities +
 * manifest (both no-store) with a STALE long-cached content file and still pass the identity check
 * (external audit 2026-07-14). Empty until the handshake sets it — and the identity files are no-store
 * and fetched BEFORE it, so they never carry the param. */
export function versionParam(): string {
  return projectionVersion ? `?v=${encodeURIComponent(projectionVersion)}` : "";
}

export async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  if (!resp.ok) throw await responseError(resp, url);
  return (await resp.json()) as T;
}

/** POST one slow online request and read its NDJSON event stream.
 *
 * The public origin sits behind a CDN that closes an origin-pull connection which has produced no
 * bytes for about ten seconds, so a plain JSON POST of a 15-60 s deterministic job never reaches
 * the browser at all — it fails as a bare network error while the server happily finishes the
 * work. Asking for `application/x-ndjson` puts the same endpoint on a stream that opens before the
 * work starts and heartbeats while it runs. Events: `progress` (ignored), `report` (an
 * intermediate snapshot handed to `onReport`), `done` (the final payload) and `error` (rethrown
 * with the status the plain JSON response would have carried).
 */
async function readNdjsonResponse(
  response: Response,
  url: string,
  onReport?: (report: unknown) => void,
): Promise<unknown> {
  if (!response.ok) throw await responseError(response, url);
  // A deployment that answered plain JSON (an older origin, or a proxy that stripped the
  // stream) still carries the whole payload in the body.
  const mediaType = response.headers.get("Content-Type")?.split(";", 1)[0]?.trim().toLowerCase();
  if (!response.body || mediaType === "application/json" || mediaType?.endsWith("+json")) {
    return await response.json();
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const lines = buffer.split("\n");
      buffer = done ? "" : (lines.pop() ?? "");
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line) as {
          type?: string; result?: unknown; report?: unknown; status?: number; detail?: unknown;
        };
        if (event.type === "error") {
          throw new HttpError(event.status ?? 500,
            `${event.status ?? 500} ${url} — ${JSON.stringify(event.detail ?? "")}`, event.detail);
        }
        if (event.type === "report") onReport?.(event.report);
        if (event.type === "done") {
          // Completion is an application event: a proxy may keep the connection open after it.
          try { await reader.cancel(); } catch { /* the result is already complete */ }
          return event.result;
        }
      }
      if (done) break;
    }
    throw new HttpError(502, `502 ${url} — incomplete event stream`);
  } catch (error) {
    try { await reader.cancel(); } catch { /* transport may already be closed */ }
    if (error instanceof HttpError) throw error;
    throw new HttpError(502, `502 ${url} — malformed event stream`);
  } finally {
    reader.releaseLock();
  }
}

export async function postNdjson(url: string, body: unknown,
                                 onReport?: (report: unknown) => void,
                                 extraHeaders?: Record<string, string>): Promise<unknown> {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "Accept": "application/x-ndjson", ...extraHeaders },
    body: JSON.stringify(body),
  });
  return readNdjsonResponse(response, url, onReport);
}

/** GET one potentially slow online request (e.g. `/replay/v1/sessions/{id}/state`) over NDJSON for CDN TTFB safety. */
export async function getNdjson(url: string,
                                extraHeaders?: Record<string, string>,
                                onReport?: (report: unknown) => void): Promise<unknown> {
  const response = await fetch(url, {
    method: "GET",
    headers: { "Accept": "application/x-ndjson", ...extraHeaders },
    cache: "no-store",
  });
  return readNdjsonResponse(response, url, onReport);
}

/** Single-flight promise cache that DROPS a rejected result so a transient failure can be
 * retried instead of poisoning the cache for the whole session (a page reload was otherwise
 * the only recovery). Success is cached for the session as before. */
export class AsyncOnce<T> {
  private pending: Promise<T> | null = null;
  get(make: () => Promise<T>): Promise<T> {
    if (!this.pending) {
      const p = make();
      this.pending = p;
      p.catch(() => { if (this.pending === p) this.pending = null; });
    }
    return this.pending;
  }
}

/** Immutable facts read outside hooks (auto-fill and editors) also share pending requests. Ready
 * entries are bounded; failures retry and pending entries stay shared until their requests settle. */
export class AsyncFacts<T> {
  private entries = new Map<string, { promise: Promise<T>; ready: boolean }>();
  constructor(private readonly capacity = 128) {}
  get(key: string, make: () => Promise<T>): Promise<T> {
    const hit = this.entries.get(key);
    if (hit) { this.entries.delete(key); this.entries.set(key, hit); return hit.promise; }
    const entry: { promise: Promise<T>; ready: boolean } = { promise: Promise.resolve(null as T), ready: false };
    entry.promise = make().then(value => {
      entry.ready = true;
      let ready = [...this.entries.values()].filter(row => row.ready).length;
      for (const [id, row] of this.entries) {
        if (ready <= this.capacity) break;
        if (row.ready) { this.entries.delete(id); ready--; }
      }
      return value;
    }, error => {
      if (this.entries.get(key) === entry) this.entries.delete(key);
      throw error;
    });
    this.entries.set(key, entry);
    return entry.promise;
  }
}
