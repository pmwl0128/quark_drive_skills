/**
 * Tune (SP cliff) Web DTOs — the `tune` operator's benchmark-ordered frontier cards, consumed by the web bulk-tune
 * tool's "precise" mode. Unlike the other domains this DTO is validated in the operator's NATIVE
 * snake_case shape (the card schema is deep, varied — survival vs speed cliffs — and evolving; it is
 * passed through and rendered rather than re-modeled into camelCase). `.passthrough()` keeps the
 * richer fields (evidence/nature/probability/field lanes/environment) the UI doesn't yet surface.
 */
import { z } from "zod";

/** Path-free request shared by the local and online precise-tune endpoints. The nested team and
 * benchmark contracts remain owned by the team skill; this Web boundary only enforces the public
 * cardinality/resource envelope before invoking it. */
export const TuneRequestDtoSchema = z.object({
  team: z.record(z.string(), z.unknown()),
  benchmarks: z.array(z.record(z.string(), z.unknown())).min(1).max(12),
});
export type TuneRequestDto = z.infer<typeof TuneRequestDtoSchema>;

const LaneSchema = z.object({
  stat: z.string().optional(),
  result: z.string(),
  delta_sp: z.number().optional(),
  need_total: z.number().optional(),
  note: z.string().optional(),
}).passthrough();

const ReallocationSchema = z.object({
  required_sp: z.number().nonnegative(),
  available_sp: z.number().nonnegative(),
  unused_sp: z.number().nonnegative(),
  candidate_donors: z.array(z.object({
    stat: z.string(),
    current_sp: z.number().positive(),
    opportunity_cost: z.string(),
    protected_sp: z.number().nonnegative().optional(),
    available_without_breaking: z.number().nonnegative().optional(),
    protected_by_benchmarks: z.array(z.number().nonnegative()).optional(),
  })),
  available_without_breaking: z.number().nonnegative().optional(),
  preserves_existing_benchmarks: z.boolean().optional(),
  protected_shortfall_sp: z.number().nonnegative().optional(),
  note: z.string(),
});

const AllocationStatSchema = z.object({
  current: z.number().nonnegative(),
  need_total: z.number().nonnegative(),
  delta_sp: z.number().nonnegative(),
});

const AllocationSchema = z.record(z.string(), AllocationStatSchema);

const ProbabilityLaneSchema = LaneSchema.extend({
  probability: z.string(),
  primary: z.boolean(),
  scope: z.string().optional(),
  ko_basis: z.string().optional(),
});

export const TuneCardDtoSchema = z.object({
  aspect: z.string(),                          // "defense" | "speed"
  kind: z.string(),                            // "survive" | "outspeed" | "ohko" | "2hko"
  member: z.string(),
  vs: z.union([z.string(), z.number()]),       // species, or a raw Speed number (outspeed)
  move: z.string().optional(),
  category: z.string().optional(),
  stat: z.string().optional(),
  probability: z.string().optional(),
  result: z.string(),                          // already | cliff | infeasible | unreachable | n/a | skipped
  delta_sp: z.number().optional(),
  need_total: z.number().optional(),
  slack_sp: z.number().optional(),
  reallocation: ReallocationSchema.optional(),
  allocation: AllocationSchema.optional(),
  selected_lane: z.string().optional(),
  combined_lane: LaneSchema.extend({ allocation: AllocationSchema.optional() }).nullable().optional(),
  allocation_lanes: z.array(LaneSchema).optional(),
  probability_lanes: z.array(ProbabilityLaneSchema).optional(),
  speed_basis: z.string().optional(),
  member_speed: z.number().nullable().optional(),
  target_speed: z.number().optional(),
  trickroom: z.boolean().optional(),
  direction: z.enum(["outspeed", "underspeed"]).optional(),
  action_order: z.enum(["member_first", "opponent_first", "tie", "unknown"]).optional(),
  max_speed_sp: z.number().int().nonnegative().optional(),
  pull_sp: z.number().int().nonnegative().optional(),
  headroom_sp: z.number().int().nonnegative().optional(),
  ceiling_lane: LaneSchema.extend({
    basis: z.string().optional(),
    target_speed: z.number().optional(),
    label: z.string().optional(),
  }).nullable().optional(),
  confidence: z.string().optional(),
  note: z.string(),                            // the full human-readable cliff summary (always present)
  survive_tiers: z.array(z.object({
    hits: z.number(),
    label: z.string(),
    result: z.string(),
    delta_sp: z.number(),
    need_total: z.number().optional(),
    slack_sp: z.number().optional(),
  })).optional(),
  hp_lane: LaneSchema.nullable().optional(),
  intimidate: z.object({
    stages: z.number(),
    result: z.string(),
    delta_sp: z.number().optional(),
    need_total: z.number().optional(),
  }).nullable().optional(),
  attacker: z.object({
    source: z.string().optional(),
    ability: z.string().nullable().optional(),
    item: z.string().nullable().optional(),
    nature: z.string().nullable().optional(),
  }).passthrough().optional(),
  assumptions: z.array(z.string()).optional(),
  nature_alternatives: z.array(LaneSchema.extend({
    nature: z.string(), plus_stat: z.string().nullable().optional(), penalty_stat: z.string().nullable().optional(),
    saves_sp: z.number().optional(), unlock: z.boolean().optional(),
  })).optional(),
}).passthrough();
export type TuneCardDto = z.infer<typeof TuneCardDtoSchema>;

export const TuneResultDtoSchema = z.object({
  kind: z.literal("tune").optional(),
  format: z.string().optional(),
  cards: z.array(TuneCardDtoSchema),
  notes: z.array(z.string()).optional(),
}).passthrough();
export type TuneResultDto = z.infer<typeof TuneResultDtoSchema>;

// -- 66-SP Decomposable Pareto Frontier & Flip Ledger (P1) ------------------------------

const SpreadMapSchema = z.record(z.string(), z.number().int().nonnegative());

const ScreenConditionSchema = z.union([
  z.boolean(),
  z.enum(["reflect", "light_screen", "aurora_veil"]),
]).nullable();

const SpikesConditionSchema = z.union([
  z.boolean(),
  z.number().int().min(0).max(3),
]);

export const TuneFrontierConditionsDtoSchema = z.object({
  weather: z.enum([
    "rain", "sun", "sand", "sandstorm", "snow", "hail",
    "harsh sun", "heavy rain", "strong winds",
    "Rain", "Sun", "Sand", "Snow",
  ]).nullable().optional(),
  terrain: z.enum([
    "electric", "grassy", "psychic", "misty",
    "Electric", "Grassy", "Psychic", "Misty",
  ]).nullable().optional(),
  tailwind: z.boolean().optional(),
  opponent_tailwind: z.boolean().optional(),
  trick_room: z.boolean().optional(),
  trickroom: z.boolean().optional(),
  screens: ScreenConditionSchema.optional(),
  my_screens: ScreenConditionSchema.optional(),
  opponent_screens: ScreenConditionSchema.optional(),
  stealth_rock: z.boolean().optional(),
  my_stealth_rock: z.boolean().optional(),
  opponent_stealth_rock: z.boolean().optional(),
  spikes: SpikesConditionSchema.optional(),
  my_spikes: SpikesConditionSchema.optional(),
  opponent_spikes: SpikesConditionSchema.optional(),
}).strict();
export type TuneFrontierConditionsDto = z.infer<typeof TuneFrontierConditionsDtoSchema>;

export const TuneFrontierScenarioSpecDtoSchema = z.object({
  id: z.string().min(1).max(40),
  label: z.string().min(1).max(120).optional(),
  kind: z.string().max(40).optional(),
  member_mega_active: z.boolean().optional(),
  conditions: TuneFrontierConditionsDtoSchema.optional(),
});

export const TuneFrontierRequestDtoSchema = z.object({
  team: z.record(z.string(), z.unknown()),
  member: z.union([z.string().min(1).max(100), z.number().int().min(0).max(5)]).optional(),
  format: z.enum(["single", "double"]).optional(),
  topK: z.number().int().min(1).max(50).optional(),
  opponents: z.array(z.record(z.string(), z.unknown())).min(1).max(12).optional(),
  fieldPool: z.unknown().optional(),
  conditions: TuneFrontierConditionsDtoSchema.optional(),
  koTier: z.enum(["ohko", "2hko"]).optional(),
  surviveHits: z.union([z.literal(1), z.literal(2)]).optional(),
  probability: z.enum(["guaranteed", "near_guaranteed", "likely", "three_quarters", "half", "any"]).optional(),
  speedAnchor: z.union([
    z.string().min(1).max(100),
    z.number().int().positive(),
    z.object({ spe_sp: z.number().int().min(0).max(32) }),
  ]).nullable().optional(),
  includeMultiScenarios: z.boolean().optional(),
  includeNatureBranches: z.boolean().optional(),
  scenarios: z.array(TuneFrontierScenarioSpecDtoSchema).max(4).optional(),
  preset: z.enum(["all", "improve"]).optional(),
});
export type TuneFrontierRequestDto = z.infer<typeof TuneFrontierRequestDtoSchema>;

const FlipCaveatSchema = z.object({
  kind: z.string().optional(),
  code: z.string().optional(),
  direction: z.string().optional(),
  cause: z.string().optional(),
  hits_range: z.tuple([z.number().int(), z.number().int()]).optional(),
}).passthrough().refine(
  (c) => typeof c.kind === "string" || typeof c.code === "string",
  { message: "caveat must carry kind or code" },
);

const FlipOpponentSetSchema = z.object({
  species: z.string().nullable().optional(),
  run_form: z.string().nullable().optional(),
  ability: z.string().nullable().optional(),
  item: z.string().nullable().optional(),
  nature: z.string().nullable().optional(),
  sps: SpreadMapSchema,
}).passthrough();

const FlipDamageReadingSchema = z.object({
  survive_pct: z.number().optional(),
  ko_pct: z.number().optional(),
  ko_basis: z.string().optional(),
  min_pct: z.number(),
  max_pct: z.number(),
  defender_hp: z.number().int().positive(),
  rolls: z.array(z.number().int().nonnegative()),
}).passthrough();

export const FlipLedgerSurviveItemDtoSchema = z.object({
  opponent: z.string(),
  variant_id: z.string(),
  usage_rank: z.number().int().optional(),
  coverage: z.number().nullable().optional(),
  source: z.string().optional(),
  opponent_set: FlipOpponentSetSchema,
  move: z.string(),
  category: z.string(),
  hits: z.number().int(),
  probability: z.string(),
  conditions: z.record(z.string(), z.unknown()),
  before: FlipDamageReadingSchema,
  after: FlipDamageReadingSchema,
  ko_caveats: z.array(FlipCaveatSchema),
  raw_threshold_only: z.boolean(),
  recompute: z.record(z.string(), z.unknown()).optional(),
}).passthrough();
export type FlipLedgerSurviveItemDto = z.infer<typeof FlipLedgerSurviveItemDtoSchema>;

export const FlipLedgerKoItemDtoSchema = z.object({
  opponent: z.string(),
  variant_id: z.string(),
  usage_rank: z.number().int().optional(),
  coverage: z.number().nullable().optional(),
  source: z.string().optional(),
  opponent_set: FlipOpponentSetSchema,
  move: z.string(),
  category: z.string(),
  tier: z.string(),
  probability: z.string(),
  conditions: z.record(z.string(), z.unknown()),
  before: FlipDamageReadingSchema,
  after: FlipDamageReadingSchema,
  ko_caveats: z.array(FlipCaveatSchema),
  raw_threshold_only: z.boolean(),
  recompute: z.record(z.string(), z.unknown()).optional(),
}).passthrough();
export type FlipLedgerKoItemDto = z.infer<typeof FlipLedgerKoItemDtoSchema>;

export const FlipLedgerSpeedItemDtoSchema = z.object({
  opponent: z.string(),
  variant_id: z.string(),
  usage_rank: z.number().int().optional(),
  coverage: z.number().nullable().optional(),
  source: z.string().optional(),
  opponent_set: FlipOpponentSetSchema,
  opponent_speed: z.number().int().nullable(),
  before_speed: z.number().int().nullable(),
  after_speed: z.number().int().nullable(),
  before_order: z.string(),
  after_order: z.string(),
  trick_room: z.boolean(),
  speed_inverted: z.boolean(),
  conditions: z.record(z.string(), z.unknown()),
}).passthrough();
export type FlipLedgerSpeedItemDto = z.infer<typeof FlipLedgerSpeedItemDtoSchema>;

export const FlipLedgerDtoSchema = z.object({
  gained_survive: z.array(FlipLedgerSurviveItemDtoSchema),
  lost_survive: z.array(FlipLedgerSurviveItemDtoSchema),
  gained_ko: z.array(FlipLedgerKoItemDtoSchema),
  lost_ko: z.array(FlipLedgerKoItemDtoSchema),
  gained_first_action: z.array(FlipLedgerSpeedItemDtoSchema),
  lost_first_action: z.array(FlipLedgerSpeedItemDtoSchema),
  speed_ties: z.array(FlipLedgerSpeedItemDtoSchema).default([]),
});
export type FlipLedgerDto = z.infer<typeof FlipLedgerDtoSchema>;

export const FrontierSpeciesSummaryDtoSchema = z.object({
  survive_count: z.number().int().nonnegative(),
  survive_total: z.number().int().nonnegative(),
  ko_count: z.number().int().nonnegative(),
  ko_total: z.number().int().nonnegative(),
  outspeed_count: z.number().int().nonnegative(),
  outspeed_total: z.number().int().nonnegative(),
});
export type FrontierSpeciesSummaryDto = z.infer<typeof FrontierSpeciesSummaryDtoSchema>;

export const FrontierSpeciesDeltasDtoSchema = z.object({
  survive: z.number().int(),
  ko: z.number().int(),
  outspeed: z.number().int(),
});

export const FrontierScenarioResultDtoSchema = z.object({
  scenario_id: z.string(),
  label: z.string(),
  kind: z.string(),
  params: z.record(z.string(), z.unknown()).optional(),
  member_form: z.string(),
  speed: z.number().int().nullable(),
  survive_count: z.number().int().nonnegative(),
  survive_total: z.number().int().nonnegative(),
  ko_count: z.number().int().nonnegative(),
  ko_total: z.number().int().nonnegative(),
  outspeed_count: z.number().int().nonnegative(),
  outspeed_total: z.number().int().nonnegative(),
  deltas: z.object({
    survive: z.number().int(),
    ko: z.number().int(),
    outspeed: z.number().int(),
  }),
  species_summary: FrontierSpeciesSummaryDtoSchema.optional(),
  species_deltas: FrontierSpeciesDeltasDtoSchema.optional(),
}).passthrough();
export type FrontierScenarioResultDto = z.infer<typeof FrontierScenarioResultDtoSchema>;

export const FrontierActionCoupledDtoSchema = z.object({
  first_strike_ko_count: z.number().int().nonnegative(),
  first_strike_ko_total: z.number().int().nonnegative(),
  slower_survive_count: z.number().int().nonnegative(),
  slower_exposure_count: z.number().int().nonnegative(),
  slower_total: z.number().int().nonnegative(),
  trick_room: z.boolean().optional(),
});
export type FrontierActionCoupledDto = z.infer<typeof FrontierActionCoupledDtoSchema>;

export const FrontierActionCoupledDeltasDtoSchema = z.object({
  first_strike_ko: z.number().int(),
  slower_exposure: z.number().int(),
  slower_survive: z.number().int(),
});

export const FrontierRepresentativeDtoSchema = z.object({
  labels: z.array(z.string()),
  strict_dominating_baseline: z.boolean().optional(),
  spread: SpreadMapSchema,
  total_sp: z.number().int().nonnegative(),
  nature: z.string(),
  speed: z.number().int().nullable(),
  survive_count: z.number().int().nonnegative(),
  survive_total: z.number().int().nonnegative(),
  ko_count: z.number().int().nonnegative(),
  ko_total: z.number().int().nonnegative(),
  outspeed_count: z.number().int().nonnegative(),
  outspeed_total: z.number().int().nonnegative(),
  deltas: z.object({
    survive: z.number().int(),
    ko: z.number().int(),
    outspeed: z.number().int(),
    total_sp: z.number().int(),
  }),
  species_summary: FrontierSpeciesSummaryDtoSchema.optional(),
  species_deltas: FrontierSpeciesDeltasDtoSchema.optional(),
  action_coupled: FrontierActionCoupledDtoSchema.optional(),
  action_coupled_deltas: FrontierActionCoupledDeltasDtoSchema.optional(),
  flip_ledger: FlipLedgerDtoSchema,
  scenario_results: z.array(FrontierScenarioResultDtoSchema).optional(),
}).passthrough();
export type FrontierRepresentativeDto = z.infer<typeof FrontierRepresentativeDtoSchema>;

export const FrontierPointSummaryDtoSchema = z.object({
  spread: SpreadMapSchema,
  total_sp: z.number().int().nonnegative(),
  speed: z.number().int().nullable(),
  survive_count: z.number().int().nonnegative(),
  ko_count: z.number().int().nonnegative(),
  outspeed_count: z.number().int().nonnegative(),
}).passthrough();
export type FrontierPointSummaryDto = z.infer<typeof FrontierPointSummaryDtoSchema>;

export const FrontierNatureBranchDtoSchema = z.object({
  nature: z.string(),
  plus_stat: z.string().nullable(),
  penalty_stat: z.string().nullable(),
  meta_pct: z.number().nullable().optional(),
  opportunity_cost: z.string(),
  frontier_count: z.number().int().nonnegative(),
  representatives: z.array(FrontierRepresentativeDtoSchema),
}).passthrough();
export type FrontierNatureBranchDto = z.infer<typeof FrontierNatureBranchDtoSchema>;

export const TuneFrontierResultDtoSchema = z.object({
  kind: z.literal("tune_frontier"),
  format: z.enum(["single", "double"]),
  member: z.object({
    slot: z.number().int().nonnegative(),
    species: z.string().nullable().optional(),
    run_form: z.string(),
    ability: z.string().nullable().optional(),
    item: z.string().nullable().optional(),
    nature: z.string(),
    moves: z.array(z.string()),
    spread: SpreadMapSchema,
    total_sp: z.number().int().nonnegative(),
  }).passthrough(),
  objective: z.object({
    ko_tier: z.enum(["ohko", "2hko"]),
    survive_hits: z.number().int(),
    probability: z.string(),
    speed_anchor: z.record(z.string(), z.unknown()).nullable().optional(),
    counting_basis: z.object({
      primary_unit: z.string(),
      survive_unit: z.string(),
      ko_unit: z.string(),
      speed_unit: z.string(),
      defense_move_selection: z.string(),
      species_floor_unit: z.string(),
    }).passthrough().optional(),
  }).passthrough(),
  conditions: z.record(z.string(), z.unknown()),
  pool_summary: z.object({
    source: z.string(),
    top_k: z.number().int().nonnegative().optional(),
    requested_opponents: z.number().int().nonnegative().optional(),
    evaluated_opponents: z.number().int().nonnegative().optional(),
    variants_evaluated: z.number().int().nonnegative(),
    skipped_variants: z.number().int().nonnegative(),
    species_count: z.number().int().nonnegative(),
    variants_per_species_min: z.number().int().nonnegative().optional(),
    variants_per_species_max: z.number().int().nonnegative().optional(),
    explicit_complete_count: z.number().int().nonnegative().optional(),
    species_only_fallback_count: z.number().int().nonnegative().optional(),
    skipped_uncached_species: z.array(z.string()).optional(),
    bucket_name: z.string().nullable().optional(),
    bucket_team_count: z.number().int().nonnegative().optional(),
    truncated_from: z.number().int().nonnegative().optional(),
    degraded_to_species_only: z.array(z.string()).optional(),
    meta_backfilled_count: z.number().int().nonnegative().optional(),
  }).passthrough(),
  pruning_stats: z.object({
    defense_checks_total: z.number().int().nonnegative(),
    defense_checks_pruned: z.number().int().nonnegative(),
    defense_checks_active: z.number().int().nonnegative(),
    offense_checks_total: z.number().int().nonnegative(),
    offense_checks_pruned: z.number().int().nonnegative(),
    offense_checks_active: z.number().int().nonnegative(),
    skipped_hp_dependent_moves: z.number().int().nonnegative(),
    skipped_offense_hp_moves: z.number().int().nonnegative().optional(),
    defense_move_selection: z.string().optional(),
    engine_damage_calls: z.number().int().nonnegative(),
    naive_full_sweep_calls: z.number().int().nonnegative(),
  }).passthrough(),
  confidence: z.string().optional(),
  baseline: z.object({
    spread: SpreadMapSchema,
    total_sp: z.number().int().nonnegative(),
    nature: z.string(),
    speed: z.number().int().nullable(),
    survive_count: z.number().int().nonnegative(),
    survive_total: z.number().int().nonnegative(),
    ko_count: z.number().int().nonnegative(),
    ko_total: z.number().int().nonnegative(),
    outspeed_count: z.number().int().nonnegative(),
    outspeed_total: z.number().int().nonnegative(),
    species_summary: FrontierSpeciesSummaryDtoSchema.optional(),
    action_coupled: FrontierActionCoupledDtoSchema.optional(),
    strict_improvement_count: z.number().int().nonnegative().optional(),
  }).passthrough(),
  representatives: z.array(FrontierRepresentativeDtoSchema),
  frontier_points: z.array(FrontierPointSummaryDtoSchema).optional(),
  scenarios: z.array(z.record(z.string(), z.unknown())).optional(),
  nature_branches: z.array(FrontierNatureBranchDtoSchema).default([]),
  note_codes: z.array(z.string()).optional(),
  notes: z.array(z.string()).optional(),
}).passthrough();
export type TuneFrontierResultDto = z.infer<typeof TuneFrontierResultDtoSchema>;
