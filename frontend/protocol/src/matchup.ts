/**
 * Opponent standard-set matchup cache DTOs (the team skill's M5 reference grid). Two views over
 * ONE dataset: the stored KO matrix (`OppCacheDto` — attacker i's hardest move vs defender j's
 * standard set) and the derived check-grade view (C2/C1/C0 over observed-build pairs). Every cell is `low` confidence
 * (retained observed builds, never a real team) — the UI surfaces that, never a score or ranking.
 *
 * Mapped from `.../opponent_cache/<rule>_<format>.json` by the backend mapper, which resolves each
 * canonical species name to its dex slug + trilingual names (so the grid can show sprites + localized
 * labels; conventions §4 — `name` stays the English join key). The static online projection includes
 * de-attributed processed sets; the bridge also carries their local provenance fields.
 */
import { z } from "zod";
import {
  FormatIdSchema, MoveCategorySchema, SpSpreadSchema, namedFields,
} from "./common.ts";
import { KoCaveatDtoSchema, KoChanceDtoSchema } from "./calc.ts";
import { TeamMemberDocSchema } from "./team.ts";

export const CheckGradeSchema = z.enum(["C2", "C1", "C0"]);
export type CheckGrade = z.infer<typeof CheckGradeSchema>;

/** The attacker's single hardest move (by max roll) vs a defender's standard set. `koExact` is
 * true only for a real OHKO — every 2+HKO is a static N-hit approximation (read `koChance` for the
 * recovery-aware verdict). `disguiseAdjusted` is present only vs a Disguise (Mimikyu) defender. */
export const OppOffenseDtoSchema = z.object({
  move: z.string(),
  minPercent: z.number(),
  maxPercent: z.number(),
  koPossible: z.number().int().nullable(),
  koGuaranteed: z.number().int().nullable(),
  ko: z.string(),
  koExact: z.boolean(),
  category: MoveCategorySchema,
  koChance: KoChanceDtoSchema.nullable(),
  koCaveats: z.array(KoCaveatDtoSchema).nullable().optional(),
  disguiseAdjusted: z.object({
    effectiveKoPossible: z.number().int().nullable(),
    effectiveKoGuaranteed: z.number().int().nullable(),
    note: z.string(),
  }).optional(),
});
export type OppOffenseDto = z.infer<typeof OppOffenseDtoSchema>;

/** Exact speed line for the two named representative builds. */
export const OppSpeedDtoSchema = z.object({
  attacker: z.number().int().nullable(),
  defender: z.number().int().nullable(),
  faster: z.enum(["attacker", "defender", "tie"]).nullable(),
});
export type OppSpeedDto = z.infer<typeof OppSpeedDtoSchema>;

export const OppCellDtoSchema = z.object({
  offense: OppOffenseDtoSchema.nullable(),
  speed: OppSpeedDtoSchema,
});
export type OppCellDto = z.infer<typeof OppCellDtoSchema>;

/** A species' resolved standard set. `moves` is null for a defender-only (meta-only) species (no
 * real joint move set); `sps` is remapped to smogon stat keys for display parity with the rest of
 * the UI. `runForm` differs from `species` only when the run form ≠ the meta key (a singles Mega). */
export const OppSetDtoSchema = z.object({
  species: z.string(),
  runForm: z.string().nullable(),
  ability: z.string().nullable().optional(),
  item: z.string().nullable().optional(),
  nature: z.string().nullable().optional(),
  moves: z.array(z.string()).nullable(),
  sps: SpSpreadSchema.nullable(),
  source: z.string().nullable().optional(),
  confidence: z.string().nullable().optional(),
  /** Optional: the public projection strips ALL provenance (revised §7.1 — processed
   * sets ship without real-team attribution); the local bridge still sends it. */
  realTeamBacked: z.boolean().optional(),
  note: z.string().nullable().optional(),
  /** Variant-expanded grids only: which build this is. `isModal` marks the species' default row and
   * `coverage` is its share of that species' real teams. `baseAbility` is the PRE-Mega ability when
   * it differs from the battle one — it still fires on switch-in, so two builds sharing a stone can
   * be genuinely different opponents. */
  isModal: z.boolean().optional(),
  coverage: z.number().nullable().optional(),
  sampleCount: z.number().int().nullable().optional(),
  representativeCount: z.number().int().nullable().optional(),
  clusterBasis: z.literal("item_ability").nullable().optional(),
  representedCoverage: z.number().nullable().optional(),
  unrepresentedCoverage: z.number().nullable().optional(),
  speedProfile: z.object({
    sample: z.number().int(),
    minSpeSp: z.number().int().nullable(),
    maxSpeSp: z.number().int().nullable(),
    natures: z.array(z.string()),
    heterogeneous: z.boolean(),
  }).nullable().optional(),
  baseAbility: z.string().optional(),
});
export type OppSetDto = z.infer<typeof OppSetDtoSchema>;

/** One build of a species in the variant-expanded grid. `key` indexes `sets` and `matrix`. */
export const OppVariantRefSchema = z.object({
  key: z.string().min(1),
  item: z.string().nullable().optional(),
  ability: z.string().nullable().optional(),
  isModal: z.boolean(),
  coverage: z.number().nullable().optional(),
  runForm: z.string().optional(),
  baseAbility: z.string().optional(),
});
export type OppVariantRef = z.infer<typeof OppVariantRefSchema>;

/** One roster row (fixes display order); `name` is the canonical English matrix key, resolved to a
 * dex `slug` + trilingual names by the mapper. `realTeamBacked` species get an attacker row. */
export const SpeciesRowDtoSchema = z.object({
  rank: z.number().int().nullable(),
  slug: z.string().min(1),
  ...namedFields,
  realTeamBacked: z.boolean(),
  setSource: z.string().nullable().optional(),
  setConfidence: z.string().nullable().optional(),
  runForm: z.string().optional(),
  /** The species' real builds, modal first-class via `isModal`. One entry on a legacy grid. The
   * default view picks each species' modal key; switching a build re-indexes `matrix` client-side. */
  variants: z.array(OppVariantRefSchema).optional(),
});
export type SpeciesRowDto = z.infer<typeof SpeciesRowDtoSchema>;

/** Lightweight real-build catalog shared by the calculator and matchup header pickers. It is the
 * species + processed-set slice of OppCacheDto, without the multi-megabyte damage matrix. */
export const OppSetCatalogDtoSchema = z.object({
  teamEvidenceExpiresAt: z.string().datetime({ offset: true }).optional(),
  format: FormatIdSchema,
  species: z.array(SpeciesRowDtoSchema),
  sets: z.record(z.string(), OppSetDtoSchema),
});
export type OppSetCatalogDto = z.infer<typeof OppSetCatalogDtoSchema>;

export const OppCacheDtoSchema = z.object({
  teamEvidenceExpiresAt: z.string().datetime({ offset: true }).optional(),
  season: z.string().min(1),
  rule: z.string().min(1),
  format: FormatIdSchema,
  builtAt: z.string(),
  topK: z.number().int().positive(),
  variantCount: z.number().int().positive(),
  confidence: z.string(),
  confidenceReason: z.string(),
  species: z.array(SpeciesRowDtoSchema),
  /** Keyed by the variant ref's lossless wire key (species slug on legacy grids). OPTIONAL for
   * backward/lean deployments. The current static projection ships processed sets for detail panels
   * and calculator hand-offs, but strips every provenance field; the local bridge also sends those
   * provenance fields (design §7.1). */
  sets: z.record(z.string(), OppSetDtoSchema).optional(),
  /** matrix[attackerKey][defenderKey] = cell, keyed by VARIANT on an expanded grid (species slug on
   * a legacy one). Attacker rows exist only for real-team-backed builds. Includes same-species pairs
   * and the mirror — both are real matchups. */
  matrix: z.record(z.string(), z.record(z.string(), OppCellDtoSchema)),
});
export type OppCacheDto = z.infer<typeof OppCacheDtoSchema>;

/** Lazy detail shard for one species and all of its builds. Contains its outgoing cells and the
 * reverse cells needed for both damage directions, with identical variant keys and facts. Names
 * and processed builds come from the shared set catalog, not a duplicate copy in each shard. */
export const OppDetailsDtoSchema = OppCacheDtoSchema.pick({
  teamEvidenceExpiresAt: true, format: true, matrix: true,
});
export type OppDetailsDto = z.infer<typeof OppDetailsDtoSchema>;

// --- lean KO overview -------------------------------------------------------------------------

/** The facts needed to paint one KO cell before its detail panel is opened. The full offense,
 * speed line load on demand through `OppDetailsDto`; processed sets use the shared catalog.
 * Keeping this overview separate avoids parsing the multi-megabyte detail matrix on the page. */
export const OppKoSummaryDtoSchema = z.tuple([
  z.number(),                    // 0 minPercent
  z.number(),                    // 1 maxPercent
  z.number().int().nullable(),   // 2 koPossible
  z.number().int().nullable(),   // 3 koGuaranteed
  z.number().int().nullable(),   // 4 recovery-aware koChance.n
  z.boolean().nullable(),        // 5 recovery-aware koChance.guaranteed
  z.number().nullable(),         // 6 recovery-aware koChance.chancePct
]);
export type OppKoSummaryDto = z.infer<typeof OppKoSummaryDtoSchema>;

/** Lean KO overview keyed exactly like `OppCacheDto.matrix`. A selected cell can therefore switch
 * to the full cache without coordinate translation or recalculation. */
export const OppKoGridDtoSchema = z.object({
  teamEvidenceExpiresAt: z.string().datetime({ offset: true }).optional(),
  format: FormatIdSchema,
  confidence: z.string(),
  confidenceReason: z.string(),
  species: z.array(SpeciesRowDtoSchema),
  grid: z.record(z.string(), z.record(z.string(), OppKoSummaryDtoSchema.nullable())),
});
export type OppKoGridDto = z.infer<typeof OppKoGridDtoSchema>;

// --- derived check view ------------------------------------------------------------------------

/** The lean UI-facing slice of the skill's rich `check` object: the ordinal grade + the few
 * qualifiers the grid colors/labels by. The full engagement lines stay in the skill (facts-only). */
export const OppCheckDtoSchema = z.object({
  grade: CheckGradeSchema,
  c1Mode: z.string().nullable(),
  c0Kind: z.enum(["loss", "wall_no_ko"]).nullable(),
  resolvability: z.enum(["clean", "contested"]),
  /** Language-invariant coordinates for the legacy English `caveats` below. */
  caveatDetails: z.array(z.object({
    code: z.string().min(1),
    params: z.record(z.string(), z.union([
      z.string(), z.number(), z.boolean(), z.null(),
    ])),
  })).default([]),
  /** Backward-compatible diagnostic prose; localized clients render `caveatDetails`. */
  caveats: z.array(z.string()),
});
export type OppCheckDto = z.infer<typeof OppCheckDtoSchema>;

/** One graded ordered BUILD pair. Deliberately lean: damage/speed for the pair live in the KO
 * matrix (this grid is derived FROM it), so repeating them here would ship the same numbers twice. */
export const OppCheckGradeSchema = z.object({
  grade: CheckGradeSchema,
  c0Kind: z.string().optional(),
  contested: z.boolean().optional(),
});
export type OppCheckGrade = z.infer<typeof OppCheckGradeSchema>;

/** grid[attackerBuildKey][defenderBuildKey]. Consumers may render a species-sized representative
 * view first and switch either axis to another retained observed build without recalculation. */
export const OppCheckGridDtoSchema = z.object({
  teamEvidenceExpiresAt: z.string().datetime({ offset: true }).optional(),
  format: FormatIdSchema,
  confidence: z.string(),
  confidenceReason: z.string(),
  species: z.array(SpeciesRowDtoSchema),
  grid: z.record(z.string(), z.record(z.string(), OppCheckGradeSchema)),
});
export type OppCheckGridDto = z.infer<typeof OppCheckGridDtoSchema>;

// --- actual registered-set battery -------------------------------------------------------------

export const BattleConditionsDtoSchema = z.object({
  weather: z.string().min(1).optional(),
  terrain: z.string().min(1).optional(),
  trick_room: z.boolean().optional(),
}).strict();
export type BattleConditionsDto = z.infer<typeof BattleConditionsDtoSchema>;

export const SelectionFiltersDtoSchema = z.object({
  require_no_c0: z.boolean().optional(),
  must_cover: z.array(z.string().min(1)).max(60).optional(),
  require_member: z.array(z.union([z.number().int().min(0).max(5), z.string().min(1)])).max(6).optional(),
  active_mega: z.string().min(1).optional(),
}).strict();
export type SelectionFiltersDto = z.infer<typeof SelectionFiltersDtoSchema>;

export const FieldBucketMemberDtoSchema = z.object({
  species: z.string().min(1),
  item: z.string().nullable().optional(),
  ability: z.string().nullable().optional(),
  nature: z.string().nullable().optional(),
  moves: z.array(z.string()).optional(),
  spread: z.record(z.string(), z.number().int().nonnegative()).optional(),
  spread_source: z.string().optional(),
}).passthrough();
export type FieldBucketMemberDto = z.infer<typeof FieldBucketMemberDtoSchema>;

export const FieldBucketTeamDtoSchema = z.object({
  id: z.string().min(1),
  label: z.string().min(1),
  weight: z.number().positive(),
  observed_count: z.number().int().nonnegative().optional(),
  pokemon: z.array(FieldBucketMemberDtoSchema).min(1).max(6),
}).passthrough();
export type FieldBucketTeamDto = z.infer<typeof FieldBucketTeamDtoSchema>;

export const FieldBucketDtoSchema = z.object({
  schema_version: z.number().int().optional(),
  name: z.string().min(1),
  format: FormatIdSchema,
  rule: z.string().nullable().optional(),
  source: z.string().optional(),
  total_teams_scanned: z.number().int().nonnegative().optional(),
  unique_rosters_found: z.number().int().nonnegative().optional(),
  teams: z.array(FieldBucketTeamDtoSchema),
}).passthrough();
export type FieldBucketDto = z.infer<typeof FieldBucketDtoSchema>;

export const FieldBucketsResponseDtoSchema = z.object({
  schemaVersion: z.number().int().optional(),
  format: FormatIdSchema,
  rule: z.string().nullable().optional(),
  buckets: z.array(FieldBucketDtoSchema),
}).passthrough();
export type FieldBucketsResponseDto = z.infer<typeof FieldBucketsResponseDtoSchema>;

export const FieldPlanHoleDtoSchema = z.object({
  opponent: z.string(),
  floor: z.string(),
});

export const FieldPlanBroadestDtoSchema = z.object({
  lineup_id: z.string().nullable().optional(),
  members: z.array(z.string()),
  c2: z.number().int().nonnegative(),
  c1: z.number().int().nonnegative(),
  c0: z.number().int().nonnegative(),
  opponents_evaluated: z.number().int().nonnegative(),
  holes: z.array(FieldPlanHoleDtoSchema).default([]),
  tied_count: z.number().int().positive().optional(),
}).passthrough();
export type FieldPlanBroadestDto = z.infer<typeof FieldPlanBroadestDtoSchema>;

export const FieldPlanZeroC0DtoSchema = z.object({
  available: z.boolean(),
  same_as_broadest: z.boolean().optional(),
  lineup_id: z.string().nullable().optional(),
  members: z.array(z.string()).default([]),
  c2: z.number().int().nonnegative().optional(),
  c1: z.number().int().nonnegative().optional(),
  c0: z.number().int().nonnegative().optional(),
  min_c0_observed: z.number().int().nonnegative().optional(),
  holes: z.array(FieldPlanHoleDtoSchema).default([]),
}).passthrough();
export type FieldPlanZeroC0Dto = z.infer<typeof FieldPlanZeroC0DtoSchema>;

export const FieldPlanCounterSwitchDtoSchema = z.object({
  needed: z.boolean(),
  available: z.boolean().optional(),
  reason: z.string().optional(),
  trigger_opponent: z.string().optional(),
  baseline_grade: z.string().optional(),
  switch_grade: z.string().nullable().optional(),
  lineup_id: z.string().nullable().optional(),
  members: z.array(z.string()).optional(),
  c2: z.number().int().nonnegative().optional(),
  c1: z.number().int().nonnegative().optional(),
  c0: z.number().int().nonnegative().optional(),
  holes: z.array(FieldPlanHoleDtoSchema).optional(),
}).passthrough();
export type FieldPlanCounterSwitchDto = z.infer<typeof FieldPlanCounterSwitchDtoSchema>;

export const FieldPlanTeamRowDtoSchema = z.object({
  team_id: z.string(),
  label: z.string(),
  weight: z.number(),
  weight_share: z.number(),
  species: z.array(z.string()),
  member_variants: z.array(z.string()).optional(),
  bare_species: z.array(z.string()).optional(),
  broadest_coverage: FieldPlanBroadestDtoSchema.nullable(),
  zero_c0_floor: FieldPlanZeroC0DtoSchema.nullable(),
  counter_switch: FieldPlanCounterSwitchDtoSchema,
}).passthrough();
export type FieldPlanTeamRowDto = z.infer<typeof FieldPlanTeamRowDtoSchema>;

export const FieldPlanGroupDtoSchema = z.object({
  lineup_members: z.array(z.string()),
  team_count: z.number().int().nonnegative(),
  weight_share_sum: z.number(),
  teams: z.array(FieldPlanTeamRowDtoSchema),
}).passthrough();
export type FieldPlanGroupDto = z.infer<typeof FieldPlanGroupDtoSchema>;

export const FieldPlanDtoSchema = z.object({
  schema_version: z.number().int().optional(),
  bucket_name: z.string().nullable().optional(),
  bucket_source: z.string().nullable().optional(),
  format: FormatIdSchema.optional(),
  team_count: z.number().int().nonnegative(),
  per_team: z.array(FieldPlanTeamRowDtoSchema),
  grouped_by_lineup: z.array(FieldPlanGroupDtoSchema),
  note: z.string().optional(),
}).passthrough();
export type FieldPlanDto = z.infer<typeof FieldPlanDtoSchema>;

/** A stated 1..6 opponent roster as team-json (its other team-json keys are ignored). Each member is
 * a complete set or the species alone; a bare name, Mega forms included, stands for the observed
 * builds of that battle form. A half-filled set is refused (`partial_opponent`). */
export const ActualOpponentsDtoSchema = z.object({
  format: FormatIdSchema.optional(),
  pokemon: z.array(TeamMemberDocSchema.partial().required({ species: true })).min(1).max(6),
});
export type ActualOpponentsDto = z.infer<typeof ActualOpponentsDtoSchema>;

/** One UI request. Exactly one of `team` or `text` is accepted by the server; keeping the wire
 * shape small lets manual editors, text imports and cross-feature hand-offs share one endpoint. */
export const ActualMatchupRequestDtoSchema = z.object({
  format: FormatIdSchema,
  topK: z.number().int().min(1).max(60),
  team: z.unknown().optional(),
  text: z.string().max(16_000).optional(),
  /** Optional explicit opponent roster; exclusive with `opponentsText` and the field bucket. */
  opponents: ActualOpponentsDtoSchema.optional(),
  /** Optional free-form text for explicit 1..6 opponents. */
  opponentsText: z.string().max(16_000).optional(),
  /** Optional weighted field bucket (FieldBucketDto, mutually exclusive with opponents). */
  fieldPool: FieldBucketDtoSchema.optional(),
  /** Optional multi-team bucket text (`---` separated with optional `# Label xWeight`). */
  fieldPoolText: z.string().max(32_000).optional(),
  /** Optional battle field conditions (weather/terrain/trick_room). */
  conditions: BattleConditionsDtoSchema.optional(),
  /** When true, derive neutral selection enumeration + preview matrix over the same battery (0 extra NCP). */
  includeSelection: z.boolean().optional(),
  /** Optional declarative selection filters (no ranking/scoring). */
  selectionFilters: SelectionFiltersDtoSchema.optional(),
});
export type ActualMatchupRequestDto = z.infer<typeof ActualMatchupRequestDtoSchema>;

export const ActualDamageFactDtoSchema = z.object({
  move: z.string(),
  min_percent: z.number(),
  max_percent: z.number(),
  ko_possible: z.number().int().nullable().optional(),
  ko_guaranteed: z.number().int().nullable().optional(),
  // A damaging move can have no finite KO estimate (immunity/recovery/zero damage). The skill
  // emits the key with null in that case; rejecting it made every wider Top-K response fail at
  // the adapter boundary even though the deterministic calculation itself completed.
  ko: z.string().nullable().optional(),
  ko_exact: z.boolean().optional(),
  /** The RECOVERY-AWARE verdict the grade is computed from. Prefer it over the static rolls when
   * labelling a cell: Leftovers can turn a static 2HKO into an 87.5% chance. */
  ko_chance: z.object({
    text: z.string().optional(),
    n: z.number().int().nullable().optional(),
    guaranteed: z.boolean().nullable().optional(),
    chance_pct: z.number().nullable().optional(),
  }).passthrough().nullable().optional(),
  category: z.string().optional(),
  priority: z.number().int().optional(),
}).passthrough();
export type ActualDamageFactDto = z.infer<typeof ActualDamageFactDtoSchema>;

export const ActualCheckFactDtoSchema = z.object({
  grade: CheckGradeSchema.nullable().optional(),
  c1_mode: z.string().nullable().optional(),
  c0_kind: z.string().nullable().optional(),
  resolvability: z.string().nullable().optional(),
  contested: z.boolean().optional(),
  caveat_codes: z.array(z.string()).optional(),
}).passthrough();
export type ActualCheckFactDto = z.infer<typeof ActualCheckFactDtoSchema>;

export const ActualMatchupCellDtoSchema = z.object({
  cell_id: z.string().min(1),
  target_id: z.string().min(1),
  opponent: z.string().min(1),
  usage_rank: z.number().int().nullable(),
  /** Several cells share one `opponent`: a ranked species expands into one cell per real build, and
   * this names which build the numbers belong to. */
  opponent_variant: z.string().optional(),
  opponent_is_modal: z.boolean().optional(),
  opponent_coverage: z.number().nullable().optional(),
  opponent_cluster: z.object({ item: z.string().nullable().optional(),
                               ability: z.string().nullable().optional() }).nullable().optional(),
  opponent_run_form: z.string().nullable().optional(),
  set_confidence: z.string().nullable().optional(),
  speed: z.object({
    member: z.number().int().nullable(),
    opponent: z.number().int().nullable(),
    faster: z.enum(["member", "opponent", "tie"]).nullable(),
  }).passthrough(),
  defense_type: z.object({
    opponent_stab_types: z.array(z.string()).nullable().optional(),
    max_effectiveness_vs_member: z.number().nullable().optional(),
  }).passthrough(),
  offense: ActualDamageFactDtoSchema.nullable(),
  incoming: ActualDamageFactDtoSchema.nullable(),
  check: ActualCheckFactDtoSchema.nullable(),
  /** The same pair graded the other way round — "can the OPPONENT answer us". A separate reading
   * from `check`, not its complement, so the grid can swap sides without a second request. */
  reverse_check: ActualCheckFactDtoSchema.nullable().optional(),
  row_source: z.string().optional(),
  bucket_weight: z.number().optional(),
  bucket_teams: z.array(z.string()).optional(),
  spread_source: z.string().optional(),
  ko_route_reason: z.unknown().optional(),
}).passthrough();
export type ActualMatchupCellDto = z.infer<typeof ActualMatchupCellDtoSchema>;

export const ActualMatchupMemberDtoSchema = z.object({
  source_id: z.string().min(1),
  source_index: z.number().int().nonnegative(),
  member: z.string().min(1),
  /** Effective calculation form when a registered base species holds its matching Mega stone. */
  member_run_form: z.string().nullable().optional(),
  base_speed: z.number().int().nullable(),
  speed: z.number().int().nullable(),
  types: z.array(z.string()),
  speed_coverage: z.unknown().nullable().optional(),
  cells: z.array(ActualMatchupCellDtoSchema),
});
export type ActualMatchupMemberDto = z.infer<typeof ActualMatchupMemberDtoSchema>;

export const ActualMatchupResultDtoSchema = z.object({
  kind: z.literal("matchup"),
  format: FormatIdSchema,
  top_k: z.number().int().min(1).max(60),
  source_count: z.number().int().positive(),
  target_count: z.number().int().positive(),
  view: z.literal("summary"),
  members: z.array(ActualMatchupMemberDtoSchema),
  calculation: z.object({
    requested: z.number().int().nonnegative(),
    returned: z.number().int().nonnegative(),
    failed: z.number().int().nonnegative(),
  }),
  coverage: z.object({
    cells_total: z.number().int().nonnegative(),
    cells_with_offense: z.number().int().nonnegative(),
    cells_with_check: z.number().int().nonnegative(),
    complete: z.boolean(),
  }),
  confidence: z.string(),
  confidence_reason: z.string(),
}).passthrough();
export type ActualMatchupResultDto = z.infer<typeof ActualMatchupResultDtoSchema>;

export const SlotDutyMemberDtoSchema = z.object({
  slot: z.number().int().nonnegative(),
  species: z.string(),
  runForm: z.string().nullish(),
  opponentsConsidered: z.number().int().nonnegative(),
  essentialCount: z.number().int().nonnegative(),
  essentialOpponents: z.array(z.string()),
  eligibleCount: z.number().int().nonnegative(),
  eligibleOpponents: z.array(z.string()),
  unassigned: z.boolean(),
});
export type SlotDutyMemberDto = z.infer<typeof SlotDutyMemberDtoSchema>;

export const SlotDutyDtoSchema = z.object({
  pickSize: z.number().int().nonnegative(),
  opponentsTotal: z.number().int().nonnegative(),
  opponentsConsidered: z.number().int().nonnegative(),
  members: z.array(SlotDutyMemberDtoSchema),
  unassessed: z.object({
    allC0: z.array(z.string()),
    incomplete: z.array(z.string()),
    megaConflict: z.array(z.string()),
    pickSizeInsufficient: z.array(z.string()),
  }),
  megaBoundary: z.object({
    maxActiveMegas: z.number().int().nonnegative(),
    megaSlots: z.array(z.number().int().nonnegative()),
  }).optional(),
});
export type SlotDutyDto = z.infer<typeof SlotDutyDtoSchema>;

export const SlotDutyCompareDtoSchema = z.object({
  comparableOpponents: z.number().int().nonnegative(),
  uncomparedOpponents: z.array(z.string()),
  weakOpponentsAnchor: z.array(z.string()),
  slotDeltas: z.array(z.object({
    slot: z.number().int().nonnegative(),
    beforeSpecies: z.string().nullish(),
    afterSpecies: z.string().nullish(),
    essentialBefore: z.number().int().nonnegative(),
    essentialAfter: z.number().int().nonnegative(),
    essentialGained: z.array(z.string()),
    essentialLost: z.array(z.string()),
    eligibleBefore: z.number().int().nonnegative(),
    eligibleAfter: z.number().int().nonnegative(),
    eligibleGained: z.array(z.string()),
    eligibleLost: z.array(z.string()),
    unassignedBefore: z.boolean(),
    unassignedAfter: z.boolean(),
    weakEssentialGained: z.array(z.string()),
    weakEligibleGained: z.array(z.string()),
  })),
});
export type SlotDutyCompareDto = z.infer<typeof SlotDutyCompareDtoSchema>;

export const ActualSelectionComboDtoSchema = z.object({
  lineup_index: z.number().int().nonnegative(),
  lineup_id: z.string().optional(),
  member_slots: z.array(z.number().int().nonnegative()).optional(),
  legal_pick_complete: z.boolean().optional(),
  members: z.array(z.string()),
  mega_options: z.array(z.object({
    member: z.string(),
    form: z.string(),
    form_types: z.array(z.string()).optional(),
    form_base_speed: z.number().nullable().optional(),
  }).passthrough()).default([]),
  multiple_mega_brought: z.boolean().default(false),
  speed_order: z.array(z.object({
    member: z.string(),
    base_speed: z.number().nullable(),
  })).optional(),
  types_present: z.array(z.string()).optional(),
  check_coverage: z.object({
    grade_distribution: z.record(z.string(), z.number()).optional(),
    by_opponent: z.array(z.object({
      opponent: z.string(),
      observed_floor: z.object({
        grade: z.string().nullable().optional(),
        witness_variant_ids: z.array(z.string()).optional(),
      }).optional(),
      calculation_complete: z.boolean().optional(),
    }).passthrough()).optional(),
    holes: z.array(z.unknown()).optional(),
    calculation_verified: z.boolean().optional(),
    unverified_reasons: z.array(z.string()).optional(),
  }).passthrough().optional(),
  filter_result: z.object({
    passed: z.boolean(),
    exclusion_witnesses: z.array(z.record(z.string(), z.unknown())).default([]),
    selected_active_mega: z.string().nullable().optional(),
    calculation_verified: z.boolean().optional(),
    unverified_reasons: z.array(z.string()).optional(),
  }).passthrough().optional(),
}).passthrough();
export type ActualSelectionComboDto = z.infer<typeof ActualSelectionComboDtoSchema>;

export const PreviewMatrixCellDtoSchema = z.object({
  opponent_group_index: z.number().int().nonnegative(),
  opponents: z.array(z.string()),
  our_grade_distribution: z.record(z.string(), z.number()).nullable().optional(),
  our_observed_floor: z.string().nullable().optional(),
  our_c0_opponents: z.array(z.string()).default([]),
  witness_variant_ids: z.array(z.string()).default([]),
  calculation_complete: z.boolean(),
  calculation_verified: z.boolean().optional(),
  unverified_reasons: z.array(z.string()).optional(),
  reverse_grade_distribution: z.record(z.string(), z.number()).optional(),
  reverse_c2_threats: z.array(z.object({
    member: z.string(),
    by: z.array(z.object({ opponent: z.string().nullable().optional(), variant_id: z.string().optional() }).passthrough()),
  })).default([]),
  reverse_complete: z.boolean(),
  reverse_verified: z.boolean().optional(),
  reverse_unknown_members: z.array(z.string()).default([]),
}).passthrough();
export type PreviewMatrixCellDto = z.infer<typeof PreviewMatrixCellDtoSchema>;

export const PreviewMatrixDtoSchema = z.object({
  opponent_mode: z.enum(["pick_subsets", "per_opponent"]),
  opponent_legal_pick_complete: z.boolean(),
  opponents: z.array(z.string()),
  opponent_groups: z.array(z.object({
    opponent_group_index: z.number().int().nonnegative(),
    opponents: z.array(z.string()),
  })),
  rows: z.array(z.object({
    lineup_index: z.number().int().nonnegative(),
    lineup_id: z.string().optional(),
    member_slots: z.array(z.number().int().nonnegative()).optional(),
    members: z.array(z.string()),
    legal_pick_complete: z.boolean().optional(),
    calculation_verified: z.boolean().optional(),
    unverified_reasons: z.array(z.string()).optional(),
    cells: z.array(PreviewMatrixCellDtoSchema),
  })),
  note: z.string().optional(),
}).passthrough();
export type PreviewMatrixDto = z.infer<typeof PreviewMatrixDtoSchema>;

export const ActualSelectionDtoSchema = z.object({
  kind: z.literal("selection").optional(),
  format: FormatIdSchema,
  pick_size: z.number().int().positive(),
  bring_size: z.number().int().nonnegative(),
  legal_pick_complete: z.boolean().optional(),
  legal_combos_count: z.number().int().nonnegative().optional(),
  combos: z.array(ActualSelectionComboDtoSchema),
  mega_routes: z.array(z.record(z.string(), z.unknown())).optional(),
  filter_summary: z.object({
    filters_applied: z.record(z.string(), z.unknown()),
    total_combos: z.number().int().nonnegative(),
    matched_combos: z.number().int().nonnegative(),
    matched_lineup_indices: z.array(z.number().int().nonnegative()),
    matched_lineup_ids: z.array(z.string()).optional(),
    empty: z.boolean(),
  }).passthrough().optional(),
  preview_matrix: PreviewMatrixDtoSchema.optional(),
}).passthrough();
export type ActualSelectionDto = z.infer<typeof ActualSelectionDtoSchema>;

export const ActualMatchupResponseDtoSchema = z.object({
  /** Server-normalized editable team-json, especially useful after a free-form text import. */
  team: z.unknown(),
  result: ActualMatchupResultDtoSchema,
  /** Inclusion-minimal static CHECK duty per team slot (P2, zero extra NCP). */
  slotDuty: SlotDutyDtoSchema.optional(),
  /** Neutral selection enumeration, declarative filters, and 1..6 opponent preview matrix (P3a, 0 extra NCP). */
  selection: ActualSelectionDtoSchema.optional(),
  /** Normalized explicit opponent roster when calculated against stated 1..6 opponents. A stored
   * echo this schema cannot read is dropped rather than making the whole battery unreadable. */
  opponents: ActualOpponentsDtoSchema.optional().catch(undefined),
  /** Per-team & grouped-by-lineup neutral 3-column selection facts when calculated against a field bucket. */
  fieldPlan: FieldPlanDtoSchema.optional(),
  /** Summarized field-bucket metadata echoed back for Bring Sheet & history restoration. */
  fieldPool: z.unknown().optional(),
});
export type ActualMatchupResponseDto = z.infer<typeof ActualMatchupResponseDtoSchema>;
