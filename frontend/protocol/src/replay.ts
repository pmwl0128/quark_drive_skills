/**
 * Replay Inference API DTOs — turn-by-turn official-game main-perspective battle deduction.
 *
 * First-class input contract models what an official Pokemon Champions battle recording exposes:
 *   - Our side (`mine`): full known team at start + exact integer HP readings.
 *   - Opponent side (`foe`): team preview (6 species) + floored integer HP percentage and bar
 *     color (green > 50%, yellow 20%..50%, red <= 20%), plus ordered observable battle events
 *     (moves, Mega evolution animations, entry abilities, weather/terrain, residuals, item/ability
 *     banners, blocked effects).
 *
 * Showdown protocol lines (`protocolLines`) remain an optional compatibility adapter on top of
 * the canonical event schema rather than dictating the core data model.
 */
import { z } from "zod";
import { FormatIdSchema, SpSpreadSchema, type StatKey } from "./common.ts";
import { TeamMemberDocSchema } from "./team.ts";

export const REPLAY_SCHEMA_VERSION = 1 as const;

export const ReplaySideSchema = z.enum(["mine", "foe"]);
export type ReplaySide = z.infer<typeof ReplaySideSchema>;

export const ReplaySlotSchema = z.enum(["mine_a", "mine_b", "foe_a", "foe_b"]);
export type ReplaySlot = z.infer<typeof ReplaySlotSchema>;

export const ReplayHpColorSchema = z.enum(["green", "yellow", "red"]);
export type ReplayHpColor = z.infer<typeof ReplayHpColorSchema>;

export const ReplayExactHpSchema = z.object({
  kind: z.literal("exact"),
  current: z.number().int().nonnegative(),
  max: z.number().int().positive(),
}).strict();
export type ReplayExactHp = z.infer<typeof ReplayExactHpSchema>;

export const ReplayPercentHpSchema = z.object({
  kind: z.literal("percent"),
  /** Official floored integer percentage (0 = fainted, alive >= 1). Null when only bar color was read. */
  percent: z.number().int().min(0).max(100).nullable().optional(),
  /** Official bar color threshold: green (>50%), yellow (20%..50%], red (<=20%]. */
  color: ReplayHpColorSchema.optional(),
  /** Optional +/- percentage tolerance for CV bar-width extractors (0 = exact displayed integer). */
  tolerance: z.number().int().min(0).max(10).default(0),
}).strict();
export type ReplayPercentHp = z.infer<typeof ReplayPercentHpSchema>;

export const ReplayHpReadingSchema = z.discriminatedUnion("kind", [
  ReplayExactHpSchema,
  ReplayPercentHpSchema,
]);
export type ReplayHpReading = z.infer<typeof ReplayHpReadingSchema>;
export type ReplayHpReadingInput = z.input<typeof ReplayHpReadingSchema>;

export const ReplayDetailLevelSchema = z.enum(["full", "standard", "compact"]);
export type ReplayDetailLevel = z.infer<typeof ReplayDetailLevelSchema>;

export const ReplayMatchupScopeSchema = z.enum(["active", "brought", "full_team", "none"]);
export type ReplayMatchupScope = z.infer<typeof ReplayMatchupScopeSchema>;

/** Whether a matchup row's multi-turn KO verdict exists: computed, a hit that deals no damage, or
 * one the row's engine could not produce. A row never borrows a verdict from another engine. */
export const ReplayKoChanceStatusSchema = z.enum(["ok", "zero_damage", "unavailable"]);
export type ReplayKoChanceStatus = z.infer<typeof ReplayKoChanceStatusSchema>;
/** What a matchup row was priced on: the stateless single-frame calculator, the live battle state
 * (factors the single frame cannot express), or an explicitly chosen oracle backend. */
export const ReplayLiveCombatScopeSchema = z.enum(["ncp_single_frame", "showdown_live_state", "smogon_oracle"]);
export type ReplayLiveCombatScope = z.infer<typeof ReplayLiveCombatScopeSchema>;
/** Per-row calculation source inside `matchups.pairs[].variants[].offense|incoming[]`. Sessions
 * recorded before it existed carry no `caliber`; readers treat that as an unstated source. */
export const ReplayMatchupRowCaliberSchema = z.object({
  damageEngine: z.string(),
  currentHpKoEngine: z.string(),
  koChanceEngine: z.string().nullable(),
  koChanceStatus: ReplayKoChanceStatusSchema,
  caliberConsistent: z.boolean(),
  liveCombatScope: ReplayLiveCombatScopeSchema,
  liveCombatReasons: z.array(z.string()).optional(),
  koUnavailableReason: z.string().optional(),
}).passthrough();
export type ReplayMatchupRowCaliber = z.infer<typeof ReplayMatchupRowCaliberSchema>;
/** A move its engine could not price, listed under `variants[].uncomputed.offense|incoming`
 * instead of being dropped, so it reads differently from a 0% hit. */
export const ReplayUncomputedMoveSchema = z.object({
  move: z.string(),
  engine: z.string(),
  revealed: z.boolean().optional(),
}).passthrough();
export type ReplayUncomputedMove = z.infer<typeof ReplayUncomputedMoveSchema>;

export const ReplayLocaleSchema = z.enum(["zh", "ja", "en"]);
export type ReplayLocale = z.infer<typeof ReplayLocaleSchema>;

export const ReplayMineKnowledgeLevelSchema = z.enum(["exact", "progressive", "species_only"]);
export type ReplayMineKnowledgeLevel = z.infer<typeof ReplayMineKnowledgeLevelSchema>;

export const ReplayMineUpdateSchema = z.object({
  mineIndex: z.number().int().min(0).max(5).optional(),
  species: z.string().min(1).max(100).optional(),
  item: z.string().min(1).max(100).nullable().optional(),
  ability: z.string().min(1).max(100).nullable().optional(),
  nature: z.string().min(1).max(40).nullable().optional(),
  moves: z.array(z.string().min(1).max(100)).max(4).optional(),
  spread: SpSpreadSchema.partial().nullable().optional(),
  maxHp: z.number().int().positive().max(999).optional(),
}).strict();
export type ReplayMineUpdate = z.infer<typeof ReplayMineUpdateSchema>;

export const ReplayStatusSchema = z.enum([
  "Healthy", "Burned", "Paralyzed", "Poisoned", "Badly Poisoned", "Asleep", "Frozen",
]);
export type ReplayStatus = z.infer<typeof ReplayStatusSchema>;

export const ReplayWeatherSchema = z.enum(["", "Sun", "Rain", "Sand", "Snow"]);
export const ReplayTerrainSchema = z.enum(["", "Electric", "Grassy", "Psychic", "Misty"]);

export const ReplayBoostStatSchema = z.enum(["atk", "def", "spa", "spd", "spe", "accuracy", "evasion"]);

export const ReplayPhaseSchema = z.enum(["entry", "action", "end_of_turn", "reactive"]);
export type ReplayPhase = z.infer<typeof ReplayPhaseSchema>;

export const ReplayResidualGroupSchema = z.enum([
  "weather_damage", "grassy_terrain", "leftovers", "status_damage",
  "leech_seed", "speed_boost", "perish_song", "moody", "other",
]);
export type ReplayResidualGroup = z.infer<typeof ReplayResidualGroupSchema>;

export const ReplaySideConditionSchema = z.enum([
  "tailwind", "reflect", "light_screen", "aurora_veil",
  "stealth_rock", "spikes", "toxic_spikes", "sticky_web",
  "safeguard", "mist", "wide_guard", "quick_guard", "helping_hand",
]);

export const ReplayFieldConditionSchema = z.enum([
  "trick_room", "gravity", "magic_room", "wonder_room",
]);

export const ReplayOptionsSchema = z.object({
  detailLevel: ReplayDetailLevelSchema.default("standard"),
  matchupScope: ReplayMatchupScopeSchema.default("active"),
  topKSets: z.number().int().min(1).max(5).default(2),
  includeMatchedTeams: z.boolean().default(false),
  matchedTeamsLimit: z.number().int().min(1).max(10).default(5),
  localize: ReplayLocaleSchema.optional(),
}).strict();
export type ReplayOptions = z.infer<typeof ReplayOptionsSchema>;

export const ReplayFoeKnownSetSchema = z.object({
  species: z.string().min(1).max(100),
  item: z.string().min(1).max(100).nullable().optional(),
  ability: z.string().min(1).max(100).nullable().optional(),
  nature: z.string().min(1).max(40).nullable().optional(),
  moves: z.array(z.string().min(1).max(100)).max(4).optional(),
  spread: SpSpreadSchema.nullable().optional(),
}).strict();
export type ReplayFoeKnownSet = z.infer<typeof ReplayFoeKnownSetSchema>;

/** Ordered official-game observable turn events. */
export const ReplayEventSchema = z.discriminatedUnion("type", [
  z.object({
    type: z.literal("switch"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
    species: z.string().min(1).max(100),
    reason: z.enum(["lead", "voluntary", "faint_replacement", "pivot", "forced"]).default("voluntary"),
    hp: ReplayHpReadingSchema.optional(),
  }).strict(),
  z.object({
    type: z.literal("mega"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
    species: z.string().min(1).max(100).optional(),
    megaForm: z.string().min(1).max(100),
    stone: z.string().min(1).max(100).optional(),
  }).strict(),
  z.object({
    type: z.literal("forme_change"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
    toForm: z.string().min(1).max(100),
    reason: z.string().max(100).optional(),
  }).strict(),
  z.object({
    type: z.literal("ability_trigger"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
    ability: z.string().min(1).max(100),
    action: z.enum(["reveal", "swap", "copy", "replace", "suppress"]).default("reveal"),
    phase: ReplayPhaseSchema.default("reactive"),
    targetSlot: ReplaySlotSchema.optional(),
    otherSlot: ReplaySlotSchema.optional(),
    otherAbility: z.string().min(1).max(100).nullable().optional(),
    note: z.string().max(200).optional(),
  }).strict(),
  z.object({
    type: z.literal("item_trigger"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
    item: z.string().min(1).max(100),
    action: z.enum(["reveal", "consume", "knock_off", "swap", "steal", "fling", "recycle"]).default("reveal"),
    phase: ReplayPhaseSchema.default("reactive"),
    otherSlot: ReplaySlotSchema.optional(),
    otherItem: z.string().min(1).max(100).nullable().optional(),
  }).strict(),
  z.object({
    type: z.literal("move"),
    actorSlot: ReplaySlotSchema,
    move: z.string().min(1).max(100),
    targetSlots: z.array(ReplaySlotSchema).max(4).default([]),
    isSpread: z.boolean().optional(),
    crit: z.boolean().default(false),
    missed: z.boolean().default(false),
    protected: z.boolean().default(false),
    immune: z.boolean().default(false),
    failed: z.boolean().default(false),
    hitCount: z.number().int().min(1).max(10).optional(),
    priorityOverride: z.number().int().min(-7).max(6).optional(),
    firstItemTriggered: z.boolean().default(false),
    note: z.string().max(200).optional(),
  }).strict(),
  z.object({
    type: z.literal("damage"),
    targetSlot: ReplaySlotSchema,
    hpBefore: ReplayHpReadingSchema.optional(),
    hpAfter: ReplayHpReadingSchema,
    sourceKind: z.enum([
      "move", "item", "ability", "status", "weather", "terrain",
      "recoil", "hazard", "substitute", "other", "unknown",
    ]).default("unknown"),
    sourceName: z.string().min(1).max(100).optional(),
    sourceSlot: ReplaySlotSchema.optional(),
    move: z.string().min(1).max(100).optional(),
    crit: z.boolean().default(false),
    singleTarget: z.boolean().optional(),
    hitCount: z.number().int().min(1).max(10).optional(),
    phase: ReplayPhaseSchema.default("action"),
    residualGroup: ReplayResidualGroupSchema.optional(),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("heal"),
    targetSlot: ReplaySlotSchema,
    hpBefore: ReplayHpReadingSchema.optional(),
    hpAfter: ReplayHpReadingSchema,
    sourceKind: z.enum([
      "move", "item", "ability", "terrain", "drain", "other", "unknown",
    ]).default("unknown"),
    sourceName: z.string().min(1).max(100).optional(),
    sourceSlot: ReplaySlotSchema.optional(),
    phase: ReplayPhaseSchema.default("action"),
    residualGroup: ReplayResidualGroupSchema.optional(),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("status"),
    targetSlot: ReplaySlotSchema,
    status: ReplayStatusSchema,
    action: z.enum(["inflict", "cure"]).default("inflict"),
    sourceKind: z.string().max(40).optional(),
    sourceName: z.string().max(100).optional(),
  }).strict(),
  z.object({
    type: z.literal("boost"),
    targetSlot: ReplaySlotSchema,
    stat: ReplayBoostStatSchema.optional(),
    delta: z.number().int().min(-6).max(6).optional(),
    stages: z.record(z.string(), z.number().int().min(-6).max(6)).optional(),
    action: z.enum(["change", "set", "clear", "invert"]).default("change"),
    sourceKind: z.string().max(40).optional(),
    sourceName: z.string().max(100).optional(),
  }).strict(),
  z.object({
    type: z.literal("weather"),
    weather: ReplayWeatherSchema,
    action: z.enum(["set", "end"]).default("set"),
    sourceSlot: ReplaySlotSchema.optional(),
    sourceName: z.string().max(100).optional(),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("terrain"),
    terrain: ReplayTerrainSchema,
    action: z.enum(["set", "end"]).default("set"),
    sourceSlot: ReplaySlotSchema.optional(),
    sourceName: z.string().max(100).optional(),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("side_condition"),
    side: ReplaySideSchema,
    condition: ReplaySideConditionSchema,
    action: z.enum(["start", "end"]).default("start"),
    layers: z.number().int().min(1).max(3).optional(),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("field_condition"),
    condition: ReplayFieldConditionSchema,
    action: z.enum(["start", "end"]).default("start"),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("faint"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
  }).strict(),
  z.object({
    type: z.literal("residual_trigger"),
    side: ReplaySideSchema,
    slot: ReplaySlotSchema,
    group: ReplayResidualGroupSchema,
    effectName: z.string().max(100).optional(),
  }).strict(),
  z.object({
    type: z.literal("blocked_effect"),
    targetSlot: ReplaySlotSchema,
    effect: z.enum([
      "intimidate_blocked", "stat_drop_blocked", "powder_blocked",
      "priority_blocked", "move_immune", "status_blocked",
    ]),
    byItem: z.string().min(1).max(100).optional(),
    byAbility: z.string().min(1).max(100).optional(),
    move: z.string().min(1).max(100).optional(),
    sourceSlot: ReplaySlotSchema.optional(),
  }).strict(),
  z.object({
    type: z.literal("volatile"),
    targetSlot: ReplaySlotSchema,
    volatile: z.string().min(1).max(100),
    action: z.enum(["start", "end"]).default("start"),
    value: z.union([z.boolean(), z.string(), z.number()]).optional(),
    inferred: z.boolean().optional(),
  }).strict(),
  z.object({
    type: z.literal("slot_swap"),
    side: ReplaySideSchema,
    slotA: ReplaySlotSchema,
    slotB: ReplaySlotSchema,
    move: z.string().min(1).max(100).optional(),
  }).strict(),
  z.object({
    type: z.literal("reconciled_gap"),
    slot: ReplaySlotSchema,
    hpBefore: ReplayHpReadingSchema.optional(),
    hpAfter: ReplayHpReadingSchema.optional(),
    speciesAfter: z.string().min(1).max(100).optional(),
    statusAfter: ReplayStatusSchema.optional(),
    boostsAfter: z.record(z.string(), z.number().int().min(-6).max(6)).optional(),
    abilityAfter: z.string().min(1).max(100).optional(),
    clearSticky: z.boolean().optional(),
    reason: z.string().min(1).max(200),
  }).strict(),
]);
export type ReplayEvent = z.infer<typeof ReplayEventSchema>;
export type ReplayEventInput = z.input<typeof ReplayEventSchema>;

export const ReplayAuditFindingSchema = z.object({
  code: z.string().min(1).max(80),
  slots: z.array(ReplaySlotSchema).max(4).default([]),
  eventIndex: z.number().int().nonnegative().nullable().optional(),
  sticky: z.boolean().default(false),
  note: z.string().max(300).optional(),
}).strict();
export type ReplayAuditFinding = z.infer<typeof ReplayAuditFindingSchema>;

export const ReplayTurnIntegrityStatusSchema = z.enum(["clean", "healed", "tainted"]);
export type ReplayTurnIntegrityStatus = z.infer<typeof ReplayTurnIntegrityStatusSchema>;

export const ReplayTurnIntegritySchema = z.object({
  status: ReplayTurnIntegrityStatusSchema,
  findings: z.array(ReplayAuditFindingSchema).default([]),
}).strict();
export type ReplayTurnIntegrity = z.infer<typeof ReplayTurnIntegritySchema>;

export const ReplayIntegrityTurnEntrySchema = z.object({
  turn: z.number().int().nonnegative(),
  status: ReplayTurnIntegrityStatusSchema,
  warningsCount: z.number().int().nonnegative(),
  findingsCount: z.number().int().nonnegative(),
  findings: z.array(ReplayAuditFindingSchema).default([]),
}).strict();
export type ReplayIntegrityTurnEntry = z.infer<typeof ReplayIntegrityTurnEntrySchema>;

export const ReplayIntegritySummarySchema = z.object({
  status: ReplayTurnIntegrityStatusSchema,
  totalTurns: z.number().int().nonnegative(),
  cleanTurns: z.number().int().nonnegative(),
  healedTurns: z.number().int().nonnegative(),
  taintedTurns: z.number().int().nonnegative(),
  warningsCount: z.number().int().nonnegative(),
  findingsCount: z.number().int().nonnegative(),
  perTurn: z.array(ReplayIntegrityTurnEntrySchema).default([]),
}).strict();
export type ReplayIntegritySummary = z.infer<typeof ReplayIntegritySummarySchema>;

export const ReplayEndOfTurnSlotHudSchema = z.object({
  slot: ReplaySlotSchema,
  species: z.string().min(1).max(100).optional(),
  hp: ReplayHpReadingSchema.optional(),
  status: ReplayStatusSchema.optional(),
  fainted: z.boolean().optional(),
}).strict();

export const ReplayEndOfTurnConditionSchema = z.object({
  kind: z.enum(["weather", "terrain", "side_condition", "field_condition"]),
  value: z.string().min(1).max(60),
  side: ReplaySideSchema.optional(),
  remaining: z.number().int().min(0).max(8).nullable().optional(),
  total: z.number().int().min(1).max(8).nullable().optional(),
}).strict();
export type ReplayEndOfTurnCondition = z.infer<typeof ReplayEndOfTurnConditionSchema>;

export const ReplayEndOfTurnHudSchema = z.object({
  slots: z.array(ReplayEndOfTurnSlotHudSchema).max(4).default([]),
  weather: ReplayWeatherSchema.optional(),
  terrain: ReplayTerrainSchema.optional(),
  trickRoom: z.boolean().optional(),
  conditions: z.array(ReplayEndOfTurnConditionSchema).max(16).optional(),
}).strict();

/** POST /api/replay/v1/sessions */
export const ReplayStartRequestDtoSchema = z.object({
  format: FormatIdSchema,
  /** Main-perspective knowledge level: exact (default), progressive (live stream), or species_only. */
  mineKnowledgeLevel: ReplayMineKnowledgeLevelSchema.optional(),
  /** Main-perspective team: 1..6 complete members in exact mode; 0..6 partial/species members in progressive/species_only. */
  mineTeam: z.array(TeamMemberDocSchema).min(0).max(6),
  foePreview: z.array(z.string().min(1).max(100)).min(1).max(6),
  foeKnownSets: z.array(ReplayFoeKnownSetSchema).max(6).optional(),
  initialLeads: z.object({
    mine: z.array(z.string().min(1).max(100)).max(2).optional(),
    foe: z.array(z.string().min(1).max(100)).max(2).optional(),
  }).strict().optional(),
  options: ReplayOptionsSchema.partial().optional(),
}).strict();
export type ReplayStartRequestDto = z.infer<typeof ReplayStartRequestDtoSchema>;

/** POST /api/replay/v1/sessions/{sessionId}/turn */
export const ReplayTurnRequestDtoSchema = z.object({
  expectedRevision: z.number().int().nonnegative(),
  turn: z.number().int().nonnegative(),
  /** Canonical official-game observable events (preferred). */
  events: z.array(ReplayEventSchema).max(200).optional(),
  /** Optional Showdown protocol-line compatibility input (subordinate adapter). */
  protocolLines: z.array(z.string().max(400)).max(300).optional(),
  endOfTurnHud: ReplayEndOfTurnHudSchema.optional(),
  integrity: ReplayTurnIntegritySchema.optional(),
  mineUpdates: z.array(ReplayMineUpdateSchema).max(6).optional(),
  detailLevel: ReplayDetailLevelSchema.optional(),
  matchupScope: ReplayMatchupScopeSchema.optional(),
  topKSets: z.number().int().min(1).max(5).optional(),
  includeMatchedTeams: z.boolean().optional(),
  matchedTeamsLimit: z.number().int().min(1).max(10).optional(),
  localize: ReplayLocaleSchema.optional(),
}).strict();
export type ReplayTurnRequestDto = z.infer<typeof ReplayTurnRequestDtoSchema>;

export const ReplayPatchTurnEntrySchema = z.object({
  turn: z.number().int().nonnegative(),
  events: z.array(ReplayEventSchema).max(200).optional(),
  protocolLines: z.array(z.string().max(400)).max(300).optional(),
  endOfTurnHud: ReplayEndOfTurnHudSchema.optional(),
  integrity: ReplayTurnIntegritySchema.optional(),
  mineUpdates: z.array(ReplayMineUpdateSchema).max(6).optional(),
}).strict();
export type ReplayPatchTurnEntry = z.infer<typeof ReplayPatchTurnEntrySchema>;

/** POST /api/replay/v1/sessions/{sessionId}/patch */
export const ReplayPatchRequestDtoSchema = z.object({
  expectedRevision: z.number().int().nonnegative(),
  fromTurn: z.number().int().nonnegative(),
  turns: z.array(ReplayPatchTurnEntrySchema).max(150),
  includeTimeline: z.boolean().optional(),
  mineTeam: z.array(TeamMemberDocSchema).min(0).max(6).optional(),
  mineKnowledgeLevel: ReplayMineKnowledgeLevelSchema.optional(),
  foePreview: z.array(z.string().min(1).max(100)).min(1).max(6).optional(),
  foeKnownSets: z.array(ReplayFoeKnownSetSchema).max(6).optional(),
  initialLeads: z.object({
    mine: z.array(z.string().min(1).max(100)).max(2).optional(),
    foe: z.array(z.string().min(1).max(100)).max(2).optional(),
  }).strict().optional(),
  detailLevel: ReplayDetailLevelSchema.optional(),
  matchupScope: ReplayMatchupScopeSchema.optional(),
  topKSets: z.number().int().min(1).max(5).optional(),
  includeMatchedTeams: z.boolean().optional(),
  matchedTeamsLimit: z.number().int().min(1).max(10).optional(),
  localize: ReplayLocaleSchema.optional(),
}).strict();
export type ReplayPatchRequestDto = z.infer<typeof ReplayPatchRequestDtoSchema>;

/** POST /api/replay/v1/sessions/{sessionId}/end */
export const ReplayEndRequestDtoSchema = z.object({
  expectedRevision: z.number().int().nonnegative().optional(),
  winner: z.enum(["mine", "foe", "tie", "unknown"]).default("unknown"),
  reason: z.string().max(120).optional(),
  includeLlmReview: z.boolean().default(false),
  localize: ReplayLocaleSchema.optional(),
  detailLevel: ReplayDetailLevelSchema.optional(),
}).strict();
export type ReplayEndRequestDto = z.infer<typeof ReplayEndRequestDtoSchema>;

/** Portable snapshot exported by GET /export and accepted by POST /import */
export const ReplayPortableSnapshotDtoSchema = z.object({
  schema: z.literal("quark_drive_replay_snapshot.v1"),
  revision: z.number().int().nonnegative().optional(),
  start: ReplayStartRequestDtoSchema,
  turns: z.array(z.object({
    turn: z.number().int().nonnegative(),
    events: z.array(ReplayEventSchema).optional(),
    protocolLines: z.array(z.string().max(400)).optional(),
    endOfTurnHud: ReplayEndOfTurnHudSchema.optional(),
    integrity: ReplayTurnIntegritySchema.optional(),
    mineUpdates: z.array(ReplayMineUpdateSchema).max(6).optional(),
  }).strict()).max(150),
  environment: z.object({
    season: z.string(),
    rule: z.string(),
    format: FormatIdSchema,
    sourceFingerprints: z.record(z.string(), z.unknown()).optional(),
    calcEngineDigest: z.string().optional(),
  }).passthrough().optional(),
}).strict();
export type ReplayPortableSnapshotDto = z.infer<typeof ReplayPortableSnapshotDtoSchema>;

export const ReplayImportRequestDtoSchema = z.object({
  snapshot: ReplayPortableSnapshotDtoSchema,
  mode: z.enum(["restore_session", "batch_timeline"]).default("restore_session"),
  includeTimeline: z.boolean().optional(),
  detailLevel: ReplayDetailLevelSchema.optional(),
  matchupScope: ReplayMatchupScopeSchema.optional(),
  includeMatchedTeams: z.boolean().optional(),
  matchedTeamsLimit: z.number().int().min(1).max(10).optional(),
  localize: ReplayLocaleSchema.optional(),
}).strict();
export type ReplayImportRequestDto = z.infer<typeof ReplayImportRequestDtoSchema>;

/** Shared response structures (detailed payloads vary cleanly by `detailLevel`). */
export const ReplayEnvironmentDtoSchema = z.object({
  season: z.string(),
  rule: z.string(),
  format: FormatIdSchema,
  asOf: z.string().nullable().optional(),
  sourceFingerprints: z.record(z.string(), z.unknown()),
  calcEngineDigest: z.string(),
  engine: z.string().optional(),
}).strict();

export const ReplayDeductionNoteDtoSchema = z.object({
  turn: z.number().int().nonnegative(),
  eventIndex: z.number().int().nonnegative().nullable().optional(),
  ruleId: z.string(),
  target: z.string().nullable().optional(),
  summary: z.string(),
  details: z.record(z.string(), z.unknown()).optional(),
}).strict();

export const ReplaySessionMetaDtoSchema = z.object({
  sessionId: z.string(),
  revision: z.number().int().nonnegative(),
  turn: z.number().int().nonnegative(),
  ended: z.boolean(),
  detailLevel: ReplayDetailLevelSchema,
  expiresAt: z.string().nullable().optional(),
  mineKnowledgeLevel: ReplayMineKnowledgeLevelSchema.optional(),
  patchedFromTurn: z.number().int().nonnegative().optional(),
}).strict();

export const ReplayBattleMemberDtoSchema = z.object({
  index: z.number().int().nonnegative(),
  species: z.string(),
  baseSpecies: z.string().optional(),
  battleForm: z.string().optional(),
  activeSlot: ReplaySlotSchema.nullable().optional(),
  brought: z.boolean().optional(),
  fainted: z.boolean().optional(),
  megaEvolved: z.boolean().optional(),
  hp: ReplayHpReadingSchema.optional(),
  status: z.union([ReplayStatusSchema, z.literal("")]).optional(),
  boosts: z.record(z.string(), z.number()).optional(),
  confirmedItem: z.string().nullable().optional(),
  confirmedAbility: z.string().nullable().optional(),
  revealedMoves: z.array(z.string()).optional(),
  excludedItems: z.array(z.string()).optional(),
  excludedAbilities: z.array(z.string()).optional(),
}).passthrough();
export type ReplayBattleMemberDto = z.infer<typeof ReplayBattleMemberDtoSchema>;

export const ReplayBattleSideDtoSchema = z.object({
  active: z.record(z.string(), z.number().int().nonnegative().nullable()).optional(),
  conditions: z.record(z.string(), z.unknown()).optional(),
  megaUsed: z.boolean().optional(),
  team: z.array(ReplayBattleMemberDtoSchema),
}).passthrough();

export const ReplayBattleStateDtoSchema = z.object({
  format: FormatIdSchema,
  turn: z.number().int().nonnegative(),
  ended: z.boolean().optional(),
  field: z.object({
    weather: z.string(),
    terrain: z.string(),
    trickRoom: z.boolean().optional(),
    gravity: z.boolean().optional(),
    magicRoom: z.boolean().optional(),
    wonderRoom: z.boolean().optional(),
  }).passthrough().optional(),
  sides: z.object({
    mine: ReplayBattleSideDtoSchema,
    foe: ReplayBattleSideDtoSchema,
  }).passthrough(),
}).passthrough();
export type ReplayBattleStateDto = z.infer<typeof ReplayBattleStateDtoSchema>;

export const ReplayFoeAnalysisDtoSchema = z.object({
  foeIndex: z.number().int().nonnegative(),
  species: z.string(),
  battleForm: z.string().optional(),
  activeSlot: ReplaySlotSchema.nullable().optional(),
  brought: z.boolean().optional(),
  fainted: z.boolean().optional(),
  hp: ReplayHpReadingSchema.optional(),
}).passthrough();
export type ReplayFoeAnalysisDto = z.infer<typeof ReplayFoeAnalysisDtoSchema>;

const ReplayTurnDtoSchema = z.object({
  schema: z.literal("quark_drive_replay_turn.v1"),
  session: ReplaySessionMetaDtoSchema,
  environment: ReplayEnvironmentDtoSchema,
  battleState: ReplayBattleStateDtoSchema,
  turnDelta: z.record(z.string(), z.unknown()).optional(),
  foeAnalysis: z.array(ReplayFoeAnalysisDtoSchema),
  teamPriors: z.record(z.string(), z.unknown()),
  matchups: z.record(z.string(), z.unknown()).nullable().optional(),
  deductions: z.array(ReplayDeductionNoteDtoSchema),
  integrity: ReplayTurnIntegritySchema.optional(),
  warnings: z.array(z.string()),
  localizedNames: z.record(z.string(), z.string()).optional(),
}).strict();
// Optional on patch only. The latest turn is already the enclosing response.
export const ReplayResponseDtoSchema = ReplayTurnDtoSchema.extend({
  patchedTimeline: z.array(ReplayTurnDtoSchema).optional(),
});
export type ReplayResponseDto = z.infer<typeof ReplayResponseDtoSchema>;

export const ReplayEndResponseDtoSchema = z.object({
  schema: z.literal("quark_drive_replay_summary.v1"),
  sessionId: z.string(),
  revision: z.number().int().nonnegative(),
  winner: z.enum(["mine", "foe", "tie", "unknown"]),
  reason: z.string().nullable().optional(),
  environment: ReplayEnvironmentDtoSchema,
  timeline: z.array(z.record(z.string(), z.unknown())),
  foeFinalAnalysis: z.array(z.record(z.string(), z.unknown())),
  teamPriors: z.record(z.string(), z.unknown()),
  keyTurningPoints: z.array(z.record(z.string(), z.unknown())),
  llmReview: z.object({
    status: z.enum(["ok", "omitted", "degraded"]),
    content: z.string().nullable().optional(),
    errorCode: z.string().nullable().optional(),
    model: z.string().nullable().optional(),
  }).strict(),
  integritySummary: ReplayIntegritySummarySchema.optional(),
  warnings: z.array(z.string()),
  localizedNames: z.record(z.string(), z.string()).optional(),
}).strict();
export type ReplayEndResponseDto = z.infer<typeof ReplayEndResponseDtoSchema>;

export const ReplayImportResponseDtoSchema = z.object({
  schema: z.literal("quark_drive_replay_import.v1"),
  mode: z.enum(["restore_session", "batch_timeline"]),
  session: ReplaySessionMetaDtoSchema.nullable().optional(),
  environment: ReplayEnvironmentDtoSchema,
  latest: ReplayResponseDtoSchema,
  timeline: z.array(ReplayResponseDtoSchema).optional(),
  detectedWinner: z.enum(["mine", "foe", "tie", "unknown"]).optional(),
  integritySummary: ReplayIntegritySummarySchema.optional(),
  warnings: z.array(z.string()),
}).strict();
export type ReplayImportResponseDto = z.infer<typeof ReplayImportResponseDtoSchema>;

/** POST /api/replay/v1/sessions/from-showdown-log */
export const ReplayFromShowdownLogRequestDtoSchema = z.object({
  /** Raw Showdown replay log text, array of lines, or replay.pokemonshowdown.com JSON object. */
  log: z.union([z.string().min(1), z.array(z.string().max(400)).min(1), z.record(z.string(), z.unknown())]),
  /** Main-perspective team MUST be fully specified at match start. */
  mineTeam: z.array(TeamMemberDocSchema).min(1).max(6),
  perspective: z.enum(["p1", "p2"]).default("p1"),
  mode: z.enum(["restore_session", "batch_timeline"]).default("restore_session"),
  includeTimeline: z.boolean().optional(),
  options: ReplayOptionsSchema.partial().optional(),
  detailLevel: ReplayDetailLevelSchema.optional(),
  matchupScope: ReplayMatchupScopeSchema.optional(),
  includeMatchedTeams: z.boolean().optional(),
  matchedTeamsLimit: z.number().int().min(1).max(10).optional(),
  localize: ReplayLocaleSchema.optional(),
}).strict();
export type ReplayFromShowdownLogRequestDto = z.infer<typeof ReplayFromShowdownLogRequestDtoSchema>;

/** POST /api/replay/v1/sessions/{sessionId}/simulate — What-If Showdown Champions multi-turn branching. */
export const ReplaySimulateActionSchema = z.object({
  kind: z.enum(["move", "switch", "pass"]).default("move"),
  move: z.string().min(1).max(100).optional(),
  /** Showdown doubles relative target: +1/+2 = opponent left/right, -1/-2 = ally left/right. */
  target: z.number().int().min(-2).max(2).optional(),
  mega: z.boolean().optional(),
  switchTo: z.string().min(1).max(100).optional(),
}).strict();
export type ReplaySimulateAction = z.infer<typeof ReplaySimulateActionSchema>;

export const ReplaySimulateStepSchema = z.object({
  mineActions: z.array(ReplaySimulateActionSchema).max(2).default([]),
  foeActions: z.array(ReplaySimulateActionSchema).max(2).default([]),
  mineReplacements: z.array(z.string().min(1).max(100)).max(2).optional(),
  foeReplacements: z.array(z.string().min(1).max(100)).max(2).optional(),
}).strict();
export type ReplaySimulateStep = z.infer<typeof ReplaySimulateStepSchema>;

export const ReplaySimulateFoeOverrideSchema = z.object({
  foeIndex: z.number().int().min(0).max(5).optional(),
  species: z.string().min(1).max(100).optional(),
  battleForm: z.string().min(1).max(100).optional(),
  item: z.string().max(100).nullable().optional(),
  ability: z.string().max(100).nullable().optional(),
  nature: z.string().max(40).nullable().optional(),
  moves: z.array(z.string().min(1).max(100)).max(4).optional(),
  spread: SpSpreadSchema.nullable().optional(),
}).strict();

export const ReplaySimulateRngOverrideSchema = z.object({
  drawId: z.string().min(1).max(40).optional(),
  step: z.number().int().min(1).max(4).optional(),
  index: z.number().int().min(0).max(256).optional(),
  occurrence: z.number().int().min(0).max(64).optional(),
  kind: z.enum([
    "damage_roll", "accuracy", "crit", "secondary", "flinch",
    "paralysis", "confusion", "thaw", "sleep", "multihit", "quick_claw", "other",
  ]).optional(),
  actorSlot: ReplaySlotSchema.optional(),
  targetSlot: ReplaySlotSchema.optional(),
  move: z.string().min(1).max(100).optional(),
  rollIndex: z.number().int().min(0).max(15).optional(),
  outcome: z.boolean().optional(),
  value: z.union([z.boolean(), z.number().int().min(0).max(15)]).optional(),
}).strict();
export type ReplaySimulateRngOverride = z.infer<typeof ReplaySimulateRngOverrideSchema>;

export const ReplaySimulateRequestDtoSchema = z.object({
  /** Optional historical turn index `0..turn` to branch from without mutating live state. */
  atTurn: z.number().int().nonnegative().optional(),
  /** 1..4 chained Showdown Champions turns (alternative: single-turn mineActions/foeActions). */
  steps: z.array(ReplaySimulateStepSchema).min(1).max(4).optional(),
  mineActions: z.array(ReplaySimulateActionSchema).max(2).optional(),
  foeActions: z.array(ReplaySimulateActionSchema).max(2).optional(),
  mineReplacements: z.array(z.string().min(1).max(100)).max(2).optional(),
  foeReplacements: z.array(z.string().min(1).max(100)).max(2).optional(),
  foeVariantRank: z.number().int().min(1).max(5).default(1),
  foeSetOverrides: z.union([
    z.array(ReplaySimulateFoeOverrideSchema).max(6),
    z.record(z.string(), ReplaySimulateFoeOverrideSchema),
  ]).optional(),
  rollMode: z.enum(["min_mid_max", "min", "mid", "max", "fixed", "all16"]).default("min_mid_max"),
  rollIndex: z.number().int().min(0).max(15).default(8),
  forceHit: z.boolean().default(true),
  forceCrit: z.boolean().nullable().optional(),
  /** Optional per-site RNG overrides (Phase 2b §7.1 P2) superseding global rollMode/forceHit/forceCrit at matched sites. */
  rngOverrides: z.array(ReplaySimulateRngOverrideSchema).max(64).optional(),
  parseEvents: z.boolean().default(true),
}).strict();
export type ReplaySimulateRequestDto = z.infer<typeof ReplaySimulateRequestDtoSchema>;

export const ReplaySimulateResponseDtoSchema = z.object({
  schema: z.literal("quark_drive_replay_simulate.v1"),
  sessionId: z.string(),
  baseRevision: z.number().int().nonnegative(),
  baseTurn: z.number().int().nonnegative(),
  environment: ReplayEnvironmentDtoSchema,
  engine: z.string(),
  rollMode: z.string(),
  foeSetsUsed: z.array(z.record(z.string(), z.unknown())),
  branches: z.array(z.record(z.string(), z.unknown())),
  envelope: z.object({
    mine: z.array(z.record(z.string(), z.unknown())),
    foe: z.array(z.record(z.string(), z.unknown())),
  }).strict(),
  warnings: z.array(z.string()),
}).strict();
export type ReplaySimulateResponseDto = z.infer<typeof ReplaySimulateResponseDtoSchema>;

/** GET /api/replay/v1/meta — Auth check, rule watermark, service limits, and API key quota summary. */
export const ReplayMetaResponseDtoSchema = z.object({
  schema: z.literal("quark_drive_replay_meta.v1"),
  apiVersion: z.literal("v1"),
  schemaVersion: z.number().int().positive(),
  environment: z.object({
    season: z.string(),
    rule: z.string(),
    asOf: z.string().nullable().optional(),
    supportedFormats: z.array(FormatIdSchema),
    calcEngineDigest: z.string(),
    engine: z.string(),
  }).strict(),
  limits: z.object({
    maxBodyBytes: z.number().int().positive(),
    ndjsonHeartbeatSec: z.number().int().positive(),
    maxTurnsPerSnapshot: z.number().int().positive(),
    maxSimulateSteps: z.number().int().positive(),
    sessionIdleTtlSec: z.number().int().positive(),
  }).strict(),
  key: z.object({
    keyId: z.string(),
    label: z.string(),
    accessKind: z.enum(["api_key", "local", "dev", "smoke"]),
    activeSessions: z.number().int().nonnegative(),
    maxConcurrentSessions: z.number().int().nonnegative(),
    ratePerMinute: z.number().int().nonnegative(),
    dailyTurnBudget: z.number().int().nonnegative().nullable(),
    turnsUsedToday: z.number().int().nonnegative(),
    turnsRemainingToday: z.number().int().nonnegative().nullable(),
    allowMatchedTeams: z.boolean(),
    allowLlmReview: z.boolean(),
    dailyLlmTokenBudget: z.number().int().nonnegative().nullable(),
    totalLlmTokenBudget: z.number().int().nonnegative().nullable(),
  }).strict(),
}).strict();
export type ReplayMetaResponseDto = z.infer<typeof ReplayMetaResponseDtoSchema>;

/** Compile-time check helper keeping StatKey referenced for protocol consumers. */
export type ReplaySpKey = StatKey;
