/** Local battle log (`/api/local/battles/v1/*`, local Console only; `frontend/replay-records-plan.md` M1).
 * Rows are derived from replay sessions; a reader may only set perspective, note, and the winner. */
import { z } from "zod";

export const BattlePerspectiveSchema = z.enum(["self", "spectate"]);
export type BattlePerspective = z.infer<typeof BattlePerspectiveSchema>;
export const BattleWinnerSchema = z.enum(["mine", "foe", "tie", "unknown"]);
export type BattleWinner = z.infer<typeof BattleWinnerSchema>;

export const BattleLogMemberDtoSchema = z.object({
  side: z.enum(["mine", "foe"]),
  species: z.string(),
  baseSpecies: z.string(),
  brought: z.boolean(),
  lead: z.boolean(),
  fainted: z.boolean(),
  mega: z.boolean(),
  item: z.string().nullable(),
  ability: z.string().nullable(),
  moves: z.array(z.string()),
  /** Most likely set from inference (foe Pokémon that were brought); never an observed fact. */
  inferred: z.record(z.string(), z.unknown()).nullable(),
});
export type BattleLogMemberDto = z.infer<typeof BattleLogMemberDtoSchema>;

export const BattleLogEntryDtoSchema = z.object({
  id: z.string().min(1),
  sessionId: z.string().nullable(),
  playedAt: z.number(),
  updatedAt: z.number(),
  perspective: BattlePerspectiveSchema,
  source: z.object({
    kind: z.string(),
    label: z.string(),
    ref: z.string(),
    mediaStartSec: z.number().nullable(),
    mediaEndSec: z.number().nullable(),
  }),
  format: z.string(),
  season: z.string().nullable(),
  rule: z.string().nullable(),
  uiLanguage: z.string().nullable(),
  mineKnowledgeLevel: z.string().nullable(),
  winner: BattleWinnerSchema,
  winnerSource: z.enum(["recognized", "user"]),
  endReason: z.string().nullable(),
  turns: z.number().int(),
  integrity: z.object({ status: z.string().nullable(), taintedTurns: z.number().int() }),
  mineTrainer: z.string(),
  /** Opponent's displayed name ("" when hidden, not captured, or purged). */
  foeTrainer: z.string(),
  note: z.string(),
  revision: z.number().int(),
  mine: z.array(BattleLogMemberDtoSchema),
  foe: z.array(BattleLogMemberDtoSchema),
});
export type BattleLogEntryDto = z.infer<typeof BattleLogEntryDtoSchema>;

export const BattleLogListDtoSchema = z.object({
  total: z.number().int(),
  items: z.array(BattleLogEntryDtoSchema),
});
export type BattleLogListDto = z.infer<typeof BattleLogListDtoSchema>;

export const BattleLogSettingsDtoSchema = z.object({
  autoSave: z.boolean(),
  captureFoeName: z.boolean(),
});
export type BattleLogSettingsDto = z.infer<typeof BattleLogSettingsDtoSchema>;

export const BattleLogEditDtoSchema = z.object({
  perspective: BattlePerspectiveSchema.optional(),
  winner: BattleWinnerSchema.optional(),
  note: z.string().max(2000).optional(),
});
export type BattleLogEditDto = z.infer<typeof BattleLogEditDtoSchema>;

export const BattleLogExportDtoSchema = z.object({
  schema: z.literal("quark_drive_battle_log.v1"),
  exportedAt: z.number(),
  battles: z.array(BattleLogEntryDtoSchema.extend({ snapshot: z.unknown() })),
});
export type BattleLogExportDto = z.infer<typeof BattleLogExportDtoSchema>;

const NamedCountSchema = z.object({ name: z.string(), count: z.number().int() });
const SpeciesSetCountSchema = z.object({ species: z.array(z.string()), count: z.number().int() });

/** History against one foe team and trainer, aggregated from the log on read (plan M2). */
export const BattleIntelDtoSchema = z.object({
  query: z.object({ foe: z.array(z.string()), trainer: z.string(), teamKey: z.string() }),
  perspective: z.enum(["self", "spectate", "all"]),
  /** Team matches plus the same trainer's battles with other teams. */
  total: z.number().int(),
  sameTeam: z.number().int(),
  similar: z.number().int(),
  sameTrainer: z.number().int(),
  /** Matching battles outside the requested perspective (e.g. spectated ones when asking for "self"). */
  otherScope: z.number().int(),
  /** Results over team matches only. */
  record: z.object({ mine: z.number().int(), foe: z.number().int(), tie: z.number().int(), unknown: z.number().int() }),
  members: z.array(z.object({
    species: z.string(),
    seen: z.number().int(),
    brought: z.number().int(),
    lead: z.number().int(),
    moves: z.array(NamedCountSchema),
    items: z.array(NamedCountSchema),
    abilities: z.array(NamedCountSchema),
  })),
  leads: z.array(SpeciesSetCountSchema),
  picks: z.array(SpeciesSetCountSchema),
  lastLoss: z.object({ id: z.string(), playedAt: z.number() }).nullable(),
  matches: z.array(z.object({
    id: z.string(),
    playedAt: z.number(),
    winner: BattleWinnerSchema,
    rule: z.string().nullable(),
    format: z.string(),
    turns: z.number().int(),
    foeTrainer: z.string(),
    overlap: z.number().int(),
    sameTeam: z.boolean(),
    sameTrainer: z.boolean(),
    foeBrought: z.array(z.string()),
    foeLeads: z.array(z.string()),
    note: z.string(),
  })),
  teamNote: z.string(),
});
export type BattleIntelDto = z.infer<typeof BattleIntelDtoSchema>;

export const BattleIntelQuerySchema = z.object({
  foe: z.array(z.string()).max(6),
  trainer: z.string().max(64).optional(),
  perspective: z.enum(["self", "spectate", "all"]).optional(),
  /** The session being watched, so it never counts as its own history. */
  excludeSessionId: z.string().optional(),
});
export type BattleIntelQuery = z.infer<typeof BattleIntelQuerySchema>;

export const BattleTeamNoteDtoSchema = z.object({ teamKey: z.string(), note: z.string() });
export type BattleTeamNoteDto = z.infer<typeof BattleTeamNoteDtoSchema>;

/** Every stored foe-team note, newest first. */
export const BattleTeamNotesDtoSchema = z.object({ notes: z.array(BattleTeamNoteDtoSchema) });
export type BattleTeamNotesDto = z.infer<typeof BattleTeamNotesDtoSchema>;

/** A rate with its 95% Wilson interval (`rate` is null when `n` is 0). */
export const BattleRateDtoSchema = z.object({
  k: z.number().int(),
  n: z.number().int(),
  rate: z.number().nullable(),
  lo: z.number(),
  hi: z.number(),
});
export type BattleRateDto = z.infer<typeof BattleRateDtoSchema>;

const RankedSetSchema = BattleRateDtoSchema.extend({ species: z.array(z.string()) });

export const BattleStatsFoeRowSchema = z.object({
  species: z.string(),
  seen: BattleRateDtoSchema,
  brought: BattleRateDtoSchema,
  winWhenBrought: BattleRateDtoSchema,
  moves: z.array(NamedCountSchema),
  items: z.array(NamedCountSchema),
});
export type BattleStatsFoeRow = z.infer<typeof BattleStatsFoeRowSchema>;

/** Personal stats over the log (plan M3): decided games only, rankings by interval bound. */
export const BattleStatsDtoSchema = z.object({
  perspective: BattlePerspectiveSchema,
  rule: z.string().nullable(),
  rules: z.array(z.string()),
  teamKey: z.string().nullable(),
  /** The reader's own teams (order-free species sets) in scope, most played first. */
  teams: z.array(z.object({ teamKey: z.string(), species: z.array(z.string()), games: z.number().int(), lastPlayedAt: z.number() })),
  minGames: z.number().int(),
  overall: z.object({
    games: z.number().int(),
    decided: z.number().int(),
    wins: z.number().int(),
    losses: z.number().int(),
    ties: z.number().int(),
    unknown: z.number().int(),
    winRate: BattleRateDtoSchema,
    avgTurns: z.number().nullable(),
    streak: z.object({ kind: z.enum(["win", "loss"]).nullable(), count: z.number().int() }),
    bestWinStreak: z.number().int(),
  }),
  mine: z.array(z.object({
    species: z.string(),
    games: z.number().int(),
    brought: BattleRateDtoSchema,
    lead: BattleRateDtoSchema,
    winWhenBrought: BattleRateDtoSchema,
  })),
  leads: z.array(RankedSetSchema),
  cores2: z.array(RankedSetSchema),
  cores3: z.array(RankedSetSchema),
  foe: z.array(BattleStatsFoeRowSchema),
  /** Lowest upper bound of the win rate when that foe was brought (n >= minGames). */
  hardest: z.array(BattleStatsFoeRowSchema),
  /** Highest lower bound. */
  easiest: z.array(BattleStatsFoeRowSchema),
});
export type BattleStatsDto = z.infer<typeof BattleStatsDtoSchema>;

export const BattleLogFieldPoolMemberDtoSchema = z.object({
  species: z.string(),
  item: z.string().nullable().optional(),
  ability: z.string().nullable().optional(),
  nature: z.string().nullable().optional(),
  moves: z.array(z.string()).optional(),
  spread: z.record(z.string(), z.number()).optional(),
  spread_source: z.string(),
  /** What it revealed across the team's battles, whether or not that adds up to a set. */
  revealed: z.object({
    item: z.string().nullable(),
    ability: z.string().nullable(),
    moves: z.array(z.string()),
  }).optional(),
});
export type BattleLogFieldPoolMemberDto = z.infer<typeof BattleLogFieldPoolMemberDtoSchema>;

export const BattleLogFieldPoolTeamDtoSchema = z.object({
  id: z.string(),
  teamKey: z.string(),
  label: z.string(),
  weight: z.number().positive(),
  games: z.number().int().positive(),
  record: z.object({
    mine: z.number().int(),
    foe: z.number().int(),
    tie: z.number().int(),
    unknown: z.number().int(),
  }),
  topLeads: z.array(SpeciesSetCountSchema),
  topPicks: z.array(SpeciesSetCountSchema),
  teamNote: z.string(),
  pokemon: z.array(BattleLogFieldPoolMemberDtoSchema),
});
export type BattleLogFieldPoolTeamDto = z.infer<typeof BattleLogFieldPoolTeamDtoSchema>;

/** Weighted Field Bucket aggregated from observed local battle-log opponents (#1 / #4). */
export const BattleLogFieldPoolDtoSchema = z.object({
  schemaVersion: z.literal(1),
  name: z.string(),
  format: z.enum(["single", "double"]),
  perspective: z.enum(["self", "spectate", "all"]),
  rule: z.string().nullable(),
  source: z.literal("battle_log"),
  battlesScanned: z.number().int().nonnegative(),
  uniqueTeams: z.number().int().nonnegative(),
  truncatedFrom: z.number().int().nullable(),
  teams: z.array(BattleLogFieldPoolTeamDtoSchema),
  text: z.string(),
});
export type BattleLogFieldPoolDto = z.infer<typeof BattleLogFieldPoolDtoSchema>;
