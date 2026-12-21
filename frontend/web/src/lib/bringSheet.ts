/** Deterministic Pre-Match Bring Sheet builder & Markdown renderer (P3b).
 *
 * Covers all four Web/Console surfaces (matchup, diagnose, build, session) with:
 * - Five-tuple reproducibility watermark (`season`, `rule`, `asOf`, `sourceFingerprints`,
 *   `calcEngineDigest`). Missing fields are explicitly marked `incompleteIdentity = true` and are
 *   NEVER backfilled with live runtime values.
 * - Cross-end canonical SHA-256 `inputDigest` matching CLI `bring_sheet.py`, binding roster,
 *   opponents + variants, conditions, active filters, top-K, and operator version.
 * - Route-scoped guaranteed OHKO exposures and raw damage `ko_caveats` (no silent truncation;
 *   explicitly separates uncomputed from computed zero).
 * - P2 `slotDuty` paired with `roles` when available; P3a neutral selection facts + active filter
 *   witnesses; user notes & AI prose strictly separated.
 */
import type {
  ActualMatchupResponseDto, ActualSelectionDto, BuilderCandidateDto, BuilderResultDto, DiagnoseFactsDto,
  FieldPlanBroadestDto, FieldPlanCounterSwitchDto, FieldPlanDto, FieldPlanZeroC0Dto,
  FormatId, MatchupThreatAssessmentDto, SlotDutyDto, SourceFingerprints,
} from "@pokemon-champions/protocol";
import type { Lang } from "../i18n.ts";
import type { AssistSnapshot } from "./runRecords.ts";
import { readTeamMembers, type TeamMemberish } from "./team.ts";

export const BRING_SHEET_OPERATOR_VERSION = "bring-sheet-v1";

export type BringSheetKind = "matchup" | "diagnose" | "build" | "session";

export interface BringSheetWatermark {
  season: string | null;
  rule: string | null;
  asOf: string | Record<string, string> | null;
  sourceFingerprints: SourceFingerprints | Record<string, unknown> | null;
  calcEngineDigest: string | null;
  digestScope: string;
  incompleteIdentity: boolean;
  missingFields: string[];
}

export interface BringSheetOhkoRow {
  opponent: string;
  member: string;
  move: string;
  variant?: string | null;
  koCaveats?: string[];
}

export interface BringSheetCaveatRow {
  opponent: string;
  variant?: string | null;
  member: string;
  side: "offense" | "incoming";
  move?: string | null;
  caveat: string;
}

export interface BringSheetActiveFilters {
  requireNoC0?: boolean;
  mustCover?: string[];
  requireMembers?: string[];
  activeMega?: string;
  matchedCombos?: number;
  passedIndices?: number[];
  excluded?: Array<{ members: string[]; witnesses: string[] }>;
}

export interface BringSheetSelectionHighlights {
  broadest_coverage: FieldPlanBroadestDto;
  zero_c0_floor: FieldPlanZeroC0Dto;
  counter_switch: FieldPlanCounterSwitchDto;
}

export interface BringSheetDoc {
  kind: BringSheetKind;
  operatorVersion: string;
  format: FormatId;
  pickSize: 3 | 4;
  inputDigest: string;
  opponentScope?: string;
  opponentsCount?: number;
  topK?: number;
  conditions?: Record<string, unknown>;
  watermark: BringSheetWatermark;
  members: TeamMemberish[];
  speedOrder: Array<{ species: string; speed: number | null }>;
  speedOrderTr: Array<{ species: string; speed: number | null }>;
  ohkoComputed: boolean;
  ohkoExposures: BringSheetOhkoRow[];
  koCaveats: BringSheetCaveatRow[];
  roleSignals?: Record<string, string[]>;
  checkSummary?: {
    c2: number;
    c1: number;
    c0: number;
    holes: Array<{ opponent: string; floor: string }>;
  };
  slotDuty?: SlotDutyDto;
  selectionSummary?: {
    totalCombos: number;
    legalCombosCount: number;
    legalPickComplete: boolean;
    matchedCombos?: number;
    appliedFilters?: Record<string, unknown>;
    excludedSummaries?: Array<{ members: string[]; witnesses: string[] }>;
    previewMode?: string;
    previewOpponents?: string[];
  };
  fieldPlan?: FieldPlanDto;
  selectionHighlights?: BringSheetSelectionHighlights;
  sessionMeta?: {
    sessionId: string;
    artifactHash?: string;
    candidateIndex?: number;
    delivered: boolean;
  };
  aiNotes: string[];
  userNotes?: string;
}

const STAT_LABELS: Array<[string, string]> = [
  ["hp", "HP"], ["atk", "Atk"], ["def", "Def"], ["spa", "SpA"], ["spd", "SpD"], ["spe", "Spe"],
];

// Compact synchronous SHA-256 (FIPS 180-4, zero deps) so Web and CLI `bring_sheet.py` emit identical digests.
const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export function sha256Hex(input: string): string {
  const bytes = new TextEncoder().encode(input);
  const bitLen = bytes.length * 8;
  const padLen = ((bytes.length + 9 + 63) & ~63);
  const buf = new Uint8Array(padLen);
  buf.set(bytes);
  buf[bytes.length] = 0x80;
  const view = new DataView(buf.buffer);
  view.setUint32(padLen - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(padLen - 4, bitLen >>> 0, false);

  let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
  let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;
  const w = new Uint32Array(64);
  const rotr = (x: number, n: number) => (x >>> n) | (x << (32 - n));

  for (let off = 0; off < padLen; off += 64) {
    for (let i = 0; i < 16; i += 1) w[i] = view.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i += 1) {
      const s0 = rotr(w[i - 15]!, 7) ^ rotr(w[i - 15]!, 18) ^ (w[i - 15]! >>> 3);
      const s1 = rotr(w[i - 2]!, 17) ^ rotr(w[i - 2]!, 19) ^ (w[i - 2]! >>> 10);
      w[i] = (w[i - 16]! + s0 + w[i - 7]! + s1) >>> 0;
    }
    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
    for (let i = 0; i < 64; i += 1) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + SHA256_K[i]! + w[i]!) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + temp1) >>> 0;
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
    }
    h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
  }
  return [h0, h1, h2, h3, h4, h5, h6, h7].map((v) => v.toString(16).padStart(8, "0")).join("");
}

/** Deterministic canonical JSON with sorted object keys matching Python `json.dumps(..., sort_keys=True, separators=(",", ":"))`. */
export function canonicalJson(value: unknown): string {
  if (value === null || value === undefined) return "null";
  if (typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map((v) => canonicalJson(v)).join(",")}]`;
  const rec = value as Record<string, unknown>;
  const keys = Object.keys(rec).filter((k) => rec[k] !== undefined).sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(rec[k])}`).join(",")}}`;
}

function cleanMembers(team: unknown): TeamMemberish[] {
  return readTeamMembers(team).map((m) => ({
    species: m.species,
    item: m.item ?? null,
    ability: m.ability ?? null,
    nature: m.nature ?? null,
    moves: (m.moves ?? []).slice(0, 4),
    spread: m.spread ? Object.fromEntries(
      STAT_LABELS.flatMap(([k]) => {
        const v = Number(m.spread?.[k] ?? 0);
        return Number.isFinite(v) && v > 0 ? [[k, Math.trunc(v)]] : [];
      }),
    ) : {},
  }));
}

function rosterStatusOf(members: TeamMemberish[]): "complete" | "species_only" | "missing_team" {
  if (!members.length) return "missing_team";
  const allDetailed = members.every((m) =>
    Boolean(m.moves?.length || m.ability || m.nature || Object.keys(m.spread ?? {}).length),
  );
  return allDetailed ? "complete" : "species_only";
}

function formatSpread(spread: Record<string, number> | null | undefined): string {
  if (!spread) return "—";
  const parts = STAT_LABELS.flatMap(([k, label]) => (spread[k] && spread[k]! > 0 ? [`${label} ${spread[k]}`] : []));
  return parts.length > 0 ? parts.join(" / ") : "—";
}

function asObj(v: unknown): Record<string, unknown> | null {
  return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function watermarkFromSnapshot(
  snapshot: AssistSnapshot | null | undefined,
  format: FormatId,
  digestScope = "browser-capabilities/web-calc-engine",
): BringSheetWatermark {
  const season = snapshot?.season && snapshot.season !== "unknown" ? snapshot.season : null;
  const rule = snapshot?.rule && snapshot.rule !== "unknown" ? snapshot.rule : null;
  const asOf = snapshot?.asOf || null;
  const fp = snapshot?.data?.[format] ?? null;
  const sourceFingerprints = fp && fp.meta && fp.teamLibrary ? fp : null;
  const calcEngineDigest = snapshot?.calcEngineDigest || null;
  const missingFields: string[] = [];
  if (!season) missingFields.push("season");
  if (!rule) missingFields.push("rule");
  if (!asOf) missingFields.push("asOf");
  if (!sourceFingerprints) missingFields.push("sourceFingerprints");
  if (!calcEngineDigest) missingFields.push("calcEngineDigest");
  return {
    season, rule, asOf, sourceFingerprints, calcEngineDigest, digestScope,
    incompleteIdentity: missingFields.length > 0,
    missingFields,
  };
}

function watermarkFromArtifactEnv(rawEnv: unknown, defaultScope = "artifact"): BringSheetWatermark {
  const env = asObj(rawEnv);
  const season = typeof env?.season === "string" && env.season.trim() ? env.season.trim() : null;
  const rule = typeof env?.rule === "string" && env.rule.trim() ? env.rule.trim() : null;
  const rawAsOf = env?.as_of ?? env?.asOf ?? env?.updated_at ?? env?.generated_at;
  let asOf: string | Record<string, string> | null = null;
  if (typeof rawAsOf === "string" && rawAsOf.trim()) {
    asOf = rawAsOf.trim();
  } else if (asObj(rawAsOf)) {
    const cleaned = Object.fromEntries(
      Object.entries(rawAsOf as Record<string, unknown>)
        .filter(([, v]) => typeof v === "string" && v.trim())
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([k, v]) => [k, (v as string).trim()]),
    );
    if (Object.keys(cleaned).length > 0) asOf = cleaned;
  }
  const rawFp = asObj(env?.source_fingerprints ?? env?.sourceFingerprints);
  const sourceFingerprints = rawFp && Object.keys(rawFp).length > 0 ? rawFp : null;
  const rawDig = env?.calc_engine_digest ?? env?.calcEngineDigest ?? env?.engine_digest;
  const calcEngineDigest = typeof rawDig === "string" && rawDig.trim() ? rawDig.trim() : null;
  const digestScope = typeof env?.calc_engine_digest_scope === "string" && env.calc_engine_digest_scope.trim()
    ? env.calc_engine_digest_scope.trim()
    : defaultScope;
  const missingFields: string[] = [];
  if (!season) missingFields.push("season");
  if (!rule) missingFields.push("rule");
  if (!asOf) missingFields.push("asOf");
  if (!sourceFingerprints) missingFields.push("sourceFingerprints");
  if (!calcEngineDigest) missingFields.push("calcEngineDigest");
  return {
    season, rule, asOf, sourceFingerprints, calcEngineDigest, digestScope,
    incompleteIdentity: missingFields.length > 0,
    missingFields,
  };
}

function computeCanonicalInputDigest(params: {
  format: FormatId;
  members: TeamMemberish[];
  opponentScope?: string | null;
  topK?: number | null;
  opponents: Array<{ opponent: string; variants: string[] }>;
  conditions?: Record<string, unknown> | null;
  filters?: Record<string, unknown> | null;
  extra?: Record<string, unknown>;
}): string {
  const canonicalInput = {
    operator_version: BRING_SHEET_OPERATOR_VERSION,
    format: params.format,
    roster_status: rosterStatusOf(params.members),
    pokemon: params.members,
    opponent_scope: params.opponentScope ?? null,
    top_k: params.topK ?? null,
    opponents: params.opponents,
    conditions: params.conditions ?? {},
    filters: params.filters ?? {},
    ...(params.extra ?? {}),
  };
  return sha256Hex(canonicalJson(canonicalInput)).slice(0, 16);
}

function normalizeAppliedFilters(af: BringSheetActiveFilters | undefined): Record<string, unknown> | undefined {
  if (!af) return undefined;
  const out: Record<string, unknown> = {};
  if (af.requireNoC0) out.require_no_c0 = true;
  if (af.mustCover?.length) out.must_cover = [...af.mustCover].sort();
  if (af.requireMembers?.length) out.require_member = [...af.requireMembers].sort();
  if (af.activeMega) out.active_mega = af.activeMega;
  return Object.keys(out).length > 0 ? out : undefined;
}

function caveatsFromDamage(dmg: unknown): string[] {
  const raw = (dmg as { ko_caveats?: unknown; koCaveats?: unknown } | null | undefined);
  const list = Array.isArray(raw?.ko_caveats) ? raw.ko_caveats : Array.isArray(raw?.koCaveats) ? raw.koCaveats : [];
  const out: string[] = [];
  for (const item of list) {
    const c = asObj(item);
    if (!c) continue;
    const label = [c.code, c.cause ?? c.note].filter((x) => typeof x === "string" && x.trim()).join(": ");
    if (label && !out.includes(label)) out.push(label);
  }
  return out;
}

function threatsToOhko(assessment: MatchupThreatAssessmentDto | undefined): BringSheetOhkoRow[] {
  if (!assessment || assessment.skipped) return [];
  const rows: BringSheetOhkoRow[] = [];
  for (const opp of assessment.opponents) {
    for (const r of opp.routes) {
      rows.push({
        opponent: opp.opponent,
        member: r.member,
        move: r.move,
        variant: r.opponentVariant ?? null,
      });
    }
  }
  return rows;
}

function resolveWebWatermark(
  embeddedEnv: unknown,
  snapshot: AssistSnapshot | null | undefined,
  format: FormatId,
): BringSheetWatermark {
  // Prefer complete provenance embedded directly on the result artifact when present;
  // otherwise use the run-start browser capabilities snapshot (explicitly scoped as such).
  const embeddedObj = asObj(embeddedEnv);
  if (embeddedObj) {
    const embeddedWm = watermarkFromArtifactEnv(embeddedObj);
    if (!embeddedWm.incompleteIdentity) return embeddedWm;
  }
  return watermarkFromSnapshot(snapshot, format);
}

const GRADE_ORD: Record<string, number> = { C0: 0, C1: 1, C2: 2 };

function cmpCodepoint(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

function cmpStrArr(a: string[], b: string[]): number {
  const n = Math.min(a.length, b.length);
  for (let i = 0; i < n; i += 1) {
    const c = cmpCodepoint(a[i]!, b[i]!);
    if (c !== 0) return c;
  }
  return a.length - b.length;
}

/** Synthesize neutral 3-column lineup facts from `selection.combos` (0 extra NCP, mirrors `field_pool.py`). */
export function synthesizeSelectionHighlights(
  sel: ActualSelectionDto | undefined,
  allowedIndices?: Set<number> | null,
): BringSheetSelectionHighlights | undefined {
  if (!sel || !Array.isArray(sel.combos)) return undefined;
  const legal = sel.combos.filter(
    (c) => c.legal_pick_complete !== false
      && !c.multiple_mega_brought
      && c.filter_result?.passed !== false
      && c.check_coverage?.calculation_verified !== false
      && Boolean(c.check_coverage)
      && (!allowedIndices || allowedIndices.has(c.lineup_index)),
  );
  if (!legal.length) return undefined;

  const evals = legal.map((c) => {
    const cov = c.check_coverage ?? {};
    const dist = cov.grade_distribution ?? {};
    const byOpp: Record<string, string> = {};
    const holes: Array<{ opponent: string; floor: string }> = [];
    let incomplete = false;
    for (const row of cov.by_opponent ?? []) {
      if (row.calculation_complete === false) incomplete = true;
      const g = row.observed_floor?.grade;
      if (row.opponent && g) {
        byOpp[row.opponent] = g;
        if (g === "C0" || g === "C1") holes.push({ opponent: row.opponent, floor: g });
      } else if (row.opponent) {
        incomplete = true;
      }
    }
    if (!holes.length && Array.isArray(cov.holes)) {
      for (const h of cov.holes) {
        const ho = asObj(h);
        const g = asObj(ho?.observed_floor)?.grade;
        if (typeof ho?.opponent === "string" && typeof g === "string") {
          byOpp[ho.opponent] = g;
          holes.push({ opponent: ho.opponent, floor: g });
        }
      }
    }
    const c2 = Number(dist.C2 ?? 0);
    const c1 = Number(dist.C1 ?? 0);
    const c0 = Number(dist.C0 ?? 0);
    const opps = Object.keys(byOpp).length || (c2 + c1 + c0);
    const calcComplete = !incomplete && opps > 0 && cov.calculation_verified !== false;
    return { combo: c, c2, c1, c0, opps, calcComplete, holes, byOpp };
  });

  const sorted = [...evals].sort(
    (a, b) => (a.calcComplete ? 0 : 1) - (b.calcComplete ? 0 : 1)
      || a.c0 - b.c0 || b.c2 - a.c2 || b.c1 - a.c1 || cmpStrArr(a.combo.members, b.combo.members),
  );
  const top = sorted[0]!;
  const tiedCount = sorted.filter(
    (e) => e.calcComplete === top.calcComplete && e.c0 === top.c0 && e.c2 === top.c2 && e.c1 === top.c1,
  ).length;
  const broadest: FieldPlanBroadestDto = {
    lineup_id: top.combo.lineup_id ?? null,
    members: [...top.combo.members],
    c2: top.c2,
    c1: top.c1,
    c0: top.c0,
    opponents_evaluated: top.opps,
    holes: top.holes,
    tied_count: tiedCount,
  };

  const zCands = sorted.filter((e) => e.c0 === 0 && e.opps > 0 && e.calcComplete)
    .sort((a, b) => a.c1 - b.c1 || b.c2 - a.c2 || cmpStrArr(a.combo.members, b.combo.members));
  const zeroC0: FieldPlanZeroC0Dto = zCands.length > 0
    ? {
        available: true,
        same_as_broadest: cmpStrArr(zCands[0]!.combo.members, broadest.members) === 0,
        lineup_id: zCands[0]!.combo.lineup_id ?? null,
        members: [...zCands[0]!.combo.members],
        c2: zCands[0]!.c2,
        c1: zCands[0]!.c1,
        c0: zCands[0]!.c0,
        holes: zCands[0]!.holes,
      }
    : {
        available: false,
        same_as_broadest: false,
        members: [],
        min_c0_observed: top.c0,
        holes: top.holes,
      };

  let counterSwitch: FieldPlanCounterSwitchDto = { needed: false };
  if (top.holes.length > 0) {
    const targetHole = [...top.holes].sort(
      (a, b) => (GRADE_ORD[a.floor] ?? 0) - (GRADE_ORD[b.floor] ?? 0) || cmpCodepoint(a.opponent, b.opponent),
    )[0]!;
    const baseOrd = GRADE_ORD[targetHole.floor] ?? 0;
    const alts = sorted
      .filter((e) => cmpStrArr(e.combo.members, broadest.members) !== 0
        && (GRADE_ORD[e.byOpp[targetHole.opponent] ?? "C0"] ?? 0) > baseOrd)
      .sort((a, b) =>
        (GRADE_ORD[b.byOpp[targetHole.opponent] ?? "C0"] ?? 0) - (GRADE_ORD[a.byOpp[targetHole.opponent] ?? "C0"] ?? 0)
        || a.c0 - b.c0 || b.c2 - a.c2 || cmpStrArr(a.combo.members, b.combo.members));
    if (alts.length > 0) {
      const alt = alts[0]!;
      counterSwitch = {
        needed: true,
        available: true,
        trigger_opponent: targetHole.opponent,
        baseline_grade: targetHole.floor,
        switch_grade: alt.byOpp[targetHole.opponent] ?? null,
        lineup_id: alt.combo.lineup_id ?? null,
        members: [...alt.combo.members],
        c2: alt.c2,
        c1: alt.c1,
        c0: alt.c0,
        holes: alt.holes,
      };
    } else {
      counterSwitch = {
        needed: true,
        available: false,
        trigger_opponent: targetHole.opponent,
        baseline_grade: targetHole.floor,
      };
    }
  }
  return { broadest_coverage: broadest, zero_c0_floor: zeroC0, counter_switch: counterSwitch };
}

/** Re-slice a `FieldPlanDto` strictly over client-side filtered combos using the already-computed
 * grid cells (0 extra NCP). Keeps Selection tab, Markdown Bring Sheet, and Print Sheet consistent. */
export function filterFieldPlanForCombos(
  fieldPlan: FieldPlanDto | undefined,
  sel: ActualSelectionDto | undefined,
  gridMembers: ActualMatchupResponseDto["result"]["members"],
  allowedIndices: Set<number> | null | undefined,
): FieldPlanDto | undefined {
  if (!fieldPlan || !sel || !allowedIndices) return fieldPlan;
  const legal = sel.combos.filter(
    (c) => c.legal_pick_complete !== false
      && !c.multiple_mega_brought
      && c.filter_result?.passed !== false
      && c.check_coverage?.calculation_verified !== false
      && allowedIndices.has(c.lineup_index),
  );
  const bySlot = new Map<number, ActualMatchupResponseDto["result"]["members"][number][]>();
  gridMembers.forEach((row, idx) => {
    const k = typeof row.source_index === "number" ? row.source_index : idx;
    const arr = bySlot.get(k) ?? [];
    arr.push(row);
    bySlot.set(k, arr);
  });

  const groupsMap = new Map<string, { members: string[]; teams: FieldPlanDto["per_team"] }>();
  const perTeam: FieldPlanDto["per_team"] = fieldPlan.per_team.map((pt) => {
    if (!legal.length) {
      return {
        ...pt,
        broadest_coverage: null,
        zero_c0_floor: null,
        counter_switch: { needed: false, reason: "no_matching_combos" },
      };
    }
    const wantedVars = new Set(pt.member_variants ?? []);
    const wantedBare = new Set(pt.bare_species ?? (wantedVars.size === 0 ? pt.species : []));
    const expectedSp = new Set(pt.species);
    const evals = legal.map((c) => {
      const bestByOpp = new Map<string, string>();
      const seenOpps = new Set<string>();
      for (const slot of c.member_slots ?? []) {
        for (const row of bySlot.get(slot) ?? []) {
          for (const cell of row.cells) {
            const matchVar = Boolean(cell.opponent_variant && wantedVars.has(cell.opponent_variant));
            const spreadSrc = (cell as Record<string, unknown>).spread_source;
            const matchBare = wantedBare.has(cell.opponent) && (spreadSrc == null || spreadSrc === "species_only");
            if (!matchVar && !matchBare) continue;
            seenOpps.add(cell.opponent);
            const g = cell.check?.grade;
            if (!g) continue;
            const prev = bestByOpp.get(cell.opponent);
            if (!prev || (GRADE_ORD[g] ?? -1) > (GRADE_ORD[prev] ?? -1)) bestByOpp.set(cell.opponent, g);
          }
        }
      }
      let c2 = 0, c1 = 0, c0 = 0;
      const holes: Array<{ opponent: string; floor: string }> = [];
      const byOpp: Record<string, string> = {};
      for (const [opp, g] of bestByOpp.entries()) {
        byOpp[opp] = g;
        if (g === "C2") c2 += 1;
        else if (g === "C1") { c1 += 1; holes.push({ opponent: opp, floor: "C1" }); }
        else { c0 += 1; holes.push({ opponent: opp, floor: "C0" }); }
      }
      const opps = bestByOpp.size;
      const calcComplete = opps > 0 && opps >= expectedSp.size && seenOpps.size === opps;
      return { combo: c, c2, c1, c0, opps, calcComplete, holes, byOpp };
    });

    const sorted = [...evals].sort(
      (a, b) => (a.calcComplete ? 0 : 1) - (b.calcComplete ? 0 : 1)
        || a.c0 - b.c0 || b.c2 - a.c2 || b.c1 - a.c1 || cmpStrArr(a.combo.members, b.combo.members),
    );
    const top = sorted[0]!;
    const tiedCount = sorted.filter(
      (e) => e.calcComplete === top.calcComplete && e.c0 === top.c0 && e.c2 === top.c2 && e.c1 === top.c1,
    ).length;
    const broadest: FieldPlanBroadestDto = {
      lineup_id: top.combo.lineup_id ?? null,
      members: [...top.combo.members],
      c2: top.c2,
      c1: top.c1,
      c0: top.c0,
      opponents_evaluated: top.opps,
      holes: top.holes,
      tied_count: tiedCount,
    };
    const zCands = sorted.filter((e) => e.c0 === 0 && e.opps > 0 && e.calcComplete)
      .sort((a, b) => a.c1 - b.c1 || b.c2 - a.c2 || cmpStrArr(a.combo.members, b.combo.members));
    const zeroC0: FieldPlanZeroC0Dto = zCands.length > 0
      ? {
          available: true,
          same_as_broadest: cmpStrArr(zCands[0]!.combo.members, broadest.members) === 0,
          lineup_id: zCands[0]!.combo.lineup_id ?? null,
          members: [...zCands[0]!.combo.members],
          c2: zCands[0]!.c2,
          c1: zCands[0]!.c1,
          c0: zCands[0]!.c0,
          holes: zCands[0]!.holes,
        }
      : { available: false, same_as_broadest: false, members: [], min_c0_observed: top.c0, holes: top.holes };
    let counterSwitch: FieldPlanCounterSwitchDto = { needed: false };
    if (top.holes.length > 0) {
      const targetHole = [...top.holes].sort(
        (a, b) => (GRADE_ORD[a.floor] ?? 0) - (GRADE_ORD[b.floor] ?? 0) || cmpCodepoint(a.opponent, b.opponent),
      )[0]!;
      const baseOrd = GRADE_ORD[targetHole.floor] ?? 0;
      const alts = sorted
        .filter((e) => cmpStrArr(e.combo.members, broadest.members) !== 0
          && (GRADE_ORD[e.byOpp[targetHole.opponent] ?? "C0"] ?? 0) > baseOrd)
        .sort((a, b) =>
          (GRADE_ORD[b.byOpp[targetHole.opponent] ?? "C0"] ?? 0) - (GRADE_ORD[a.byOpp[targetHole.opponent] ?? "C0"] ?? 0)
          || a.c0 - b.c0 || b.c2 - a.c2 || cmpStrArr(a.combo.members, b.combo.members));
      counterSwitch = alts.length > 0
        ? {
            needed: true, available: true, trigger_opponent: targetHole.opponent,
            baseline_grade: targetHole.floor, switch_grade: alts[0]!.byOpp[targetHole.opponent] ?? null,
            lineup_id: alts[0]!.combo.lineup_id ?? null, members: [...alts[0]!.combo.members],
            c2: alts[0]!.c2, c1: alts[0]!.c1, c0: alts[0]!.c0, holes: alts[0]!.holes,
          }
        : { needed: true, available: false, trigger_opponent: targetHole.opponent, baseline_grade: targetHole.floor };
    }
    const nextRow = { ...pt, broadest_coverage: broadest, zero_c0_floor: zeroC0, counter_switch: counterSwitch };
    const gk = broadest.members.join("\0");
    const entry = groupsMap.get(gk) ?? { members: broadest.members, teams: [] };
    entry.teams.push(nextRow);
    groupsMap.set(gk, entry);
    return nextRow;
  });

  const grouped = [...groupsMap.values()]
    .sort((a, b) =>
      b.teams.reduce((s, t) => s + t.weight_share, 0) - a.teams.reduce((s, t) => s + t.weight_share, 0)
      || b.teams.length - a.teams.length
      || cmpStrArr(a.members, b.members))
    .map((g) => ({
      lineup_members: g.members,
      team_count: g.teams.length,
      weight_share_sum: Math.round(g.teams.reduce((s, t) => s + t.weight_share, 0) * 1e6) / 1e6,
      teams: g.teams,
    }));
  return { ...fieldPlan, per_team: perTeam, grouped_by_lineup: grouped };
}

export function buildMatchupSheet(
  response: ActualMatchupResponseDto,
  snapshot: AssistSnapshot | null | undefined,
  opts?: { userNotes?: string; conditions?: Record<string, unknown>; activeFilters?: BringSheetActiveFilters },
): BringSheetDoc {
  const format: FormatId = response.result.format === "double" ? "double" : "single";
  const pickSize: 3 | 4 = format === "double" ? 4 : 3;
  const members = cleanMembers(response.team);
  const speedOrder = [...response.result.members]
    .map((m) => ({ species: m.member_run_form ?? m.member, speed: m.speed ?? null }))
    .sort((a, b) => (b.speed ?? -1) - (a.speed ?? -1) || a.species.localeCompare(b.species));

  const ohkoExposures: BringSheetOhkoRow[] = [];
  const koCaveats: BringSheetCaveatRow[] = [];
  const seenCav = new Set<string>();
  const oppMap = new Map<string, Set<string>>();

  for (const mrow of response.result.members) {
    const me = mrow.member_run_form ?? mrow.member;
    for (const cell of mrow.cells) {
      const vid = cell.opponent_variant ?? cell.opponent;
      let vset = oppMap.get(cell.opponent);
      if (!vset) oppMap.set(cell.opponent, vset = new Set());
      vset.add(vid);

      const incCavs = caveatsFromDamage(cell.incoming);
      if (cell.incoming?.ko_guaranteed === 1 && cell.incoming.move) {
        ohkoExposures.push({
          opponent: cell.opponent,
          member: me,
          move: cell.incoming.move,
          variant: cell.opponent_variant ?? null,
          ...(incCavs.length ? { koCaveats: incCavs } : {}),
        });
      }
      for (const [side, dmg] of [["offense", cell.offense], ["incoming", cell.incoming]] as const) {
        const moveName = typeof dmg?.move === "string" ? dmg.move : null;
        for (const label of caveatsFromDamage(dmg)) {
          const key = `${cell.opponent}|${vid}|${me}|${side}|${moveName ?? ""}|${label}`;
          if (!seenCav.has(key)) {
            seenCav.add(key);
            koCaveats.push({ opponent: cell.opponent, variant: cell.opponent_variant ?? null, member: me, side, move: moveName, caveat: label });
          }
        }
      }
    }
  }
  for (const opp of response.selection?.preview_matrix?.opponents ?? []) {
    if (!oppMap.has(opp)) oppMap.set(opp, new Set());
  }
  const canonicalOpponents = [...oppMap.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([opponent, vids]) => ({ opponent, variants: [...vids].sort() }));

  const resultExtra = response.result as Record<string, unknown>;
  const resultConditions = asObj(resultExtra.conditions) ?? undefined;
  const effectiveConditions = (opts?.conditions && Object.keys(opts.conditions).length > 0)
    ? opts.conditions
    : resultConditions;
  const opponentScope = typeof resultExtra.opponent_scope === "string"
    ? resultExtra.opponent_scope
    : (response.opponents ? "stated_roster" : "meta_top_k");

  const cc = resultExtra.check_coverage as {
    grade_distribution?: Record<string, number>;
    holes?: Array<{ opponent?: string; observed_floor?: { grade?: string } }>;
  } | undefined;
  const checkSummary = cc?.grade_distribution ? {
    c2: cc.grade_distribution.C2 ?? 0,
    c1: cc.grade_distribution.C1 ?? 0,
    c0: cc.grade_distribution.C0 ?? 0,
    holes: (cc.holes ?? []).filter((h): h is { opponent: string; observed_floor?: { grade?: string } } => !!h.opponent)
      .map((h) => ({ opponent: h.opponent, floor: h.observed_floor?.grade ?? "?" })),
  } : undefined;

  const sel = response.selection;
  const clientFilters = normalizeAppliedFilters(opts?.activeFilters);
  const appliedFilters = clientFilters ?? (sel?.filter_summary?.filters_applied as Record<string, unknown> | undefined);
  const legalCombosCount = sel
    ? (typeof sel.legal_combos_count === "number"
      ? sel.legal_combos_count
      : sel.combos.filter((c) => c.legal_pick_complete !== false).length)
    : 0;
  const selectionSummary = sel ? {
    totalCombos: sel.combos.length,
    legalCombosCount,
    legalPickComplete: sel.legal_pick_complete !== false && legalCombosCount > 0,
    matchedCombos: opts?.activeFilters?.matchedCombos ?? sel.filter_summary?.matched_combos,
    appliedFilters,
    excludedSummaries: opts?.activeFilters?.excluded,
    previewMode: sel.preview_matrix?.opponent_mode,
    previewOpponents: sel.preview_matrix?.opponents,
  } : undefined;

  const allowedIndices = opts?.activeFilters?.passedIndices
    ? new Set(opts.activeFilters.passedIndices)
    : null;
  const fieldPlan = filterFieldPlanForCombos(response.fieldPlan, sel, response.result.members, allowedIndices);
  const selectionHighlights = fieldPlan ? undefined : synthesizeSelectionHighlights(sel, allowedIndices);
  const digestExtra = fieldPlan
    ? {
        field_pool_teams: fieldPlan.per_team.map((pt) => ({
          id: pt.team_id,
          label: pt.label,
          weight: Math.round(Number(pt.weight || 0) * 1e6) / 1e6,
          species: pt.species,
          ...(pt.member_variants?.length ? { member_variants: pt.member_variants } : {}),
        })),
      }
    : undefined;

  return {
    kind: "matchup",
    operatorVersion: BRING_SHEET_OPERATOR_VERSION,
    format,
    pickSize,
    opponentScope,
    opponentsCount: canonicalOpponents.length,
    inputDigest: computeCanonicalInputDigest({
      format,
      members,
      opponentScope,
      topK: response.result.top_k,
      opponents: canonicalOpponents,
      conditions: effectiveConditions,
      filters: appliedFilters,
      extra: digestExtra,
    }),
    topK: response.result.top_k,
    conditions: effectiveConditions,
    watermark: resolveWebWatermark(resultExtra.environment, snapshot, format),
    members,
    speedOrder,
    speedOrderTr: [],
    ohkoComputed: response.result.members.some((m) => m.cells.length > 0),
    ohkoExposures,
    koCaveats,
    checkSummary,
    slotDuty: response.slotDuty,
    selectionSummary,
    ...(fieldPlan ? { fieldPlan } : {}),
    ...(selectionHighlights ? { selectionHighlights } : {}),
    aiNotes: [],
    userNotes: opts?.userNotes,
  };
}

export function buildDiagnoseSheet(
  report: DiagnoseFactsDto,
  snapshot: AssistSnapshot | null | undefined,
  opts?: { userNotes?: string },
): BringSheetDoc {
  const format: FormatId = (report.team as { format?: string })?.format === "double" ? "double" : "single";
  const pickSize: 3 | 4 = format === "double" ? 4 : 3;
  const members = cleanMembers(report.team);
  const speedOrder = report.speed.order.map((o) => ({ species: o.species, speed: o.speed ?? null }));
  const speedOrderTr = report.speed.orderUnderTrickRoom.map((o) => ({ species: o.species, speed: o.speed ?? null }));
  const roleSignals: Record<string, string[]> = {};
  for (const rm of report.roles?.members ?? []) {
    if (rm.species) roleSignals[rm.species] = [...rm.signals];
  }

  const ohkoExposures: BringSheetOhkoRow[] = [];
  const koCaveats: BringSheetCaveatRow[] = [];
  const seenCav = new Set<string>();
  const oppMap = new Map<string, Set<string>>();
  let c2 = 0, c1 = 0, c0 = 0;
  const holes: Array<{ opponent: string; floor: string }> = [];
  let hasCells = false;

  for (const row of report.checks?.byOpponent ?? []) {
    let vset = oppMap.get(row.opponent);
    if (!vset) oppMap.set(row.opponent, vset = new Set());
    if (row.observedFloor === "C2") c2 += 1;
    else if (row.observedFloor === "C1") { c1 += 1; holes.push({ opponent: row.opponent, floor: "C1" }); }
    else if (row.observedFloor === "C0") { c0 += 1; holes.push({ opponent: row.opponent, floor: "C0" }); }
    for (const cell of row.cells ?? []) {
      hasCells = true;
      const vid = cell.variantId ?? row.opponent;
      vset.add(vid);
      const incCavs = caveatsFromDamage(cell.incoming);
      if (cell.incoming?.koGuaranteed === 1 && cell.incoming.move) {
        ohkoExposures.push({
          opponent: row.opponent,
          member: cell.member,
          move: cell.incoming.move,
          variant: cell.variantId,
          ...(incCavs.length ? { koCaveats: incCavs } : {}),
        });
      }
      for (const [side, dmg] of [["offense", cell.offense], ["incoming", cell.incoming]] as const) {
        const moveName = typeof dmg?.move === "string" ? dmg.move : null;
        for (const label of caveatsFromDamage(dmg)) {
          const key = `${row.opponent}|${vid}|${cell.member}|${side}|${moveName ?? ""}|${label}`;
          if (!seenCav.has(key)) {
            seenCav.add(key);
            koCaveats.push({ opponent: row.opponent, variant: cell.variantId, member: cell.member, side, move: moveName, caveat: label });
          }
        }
      }
    }
  }
  const canonicalOpponents = [...oppMap.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([opponent, vids]) => ({ opponent, variants: [...vids].sort() }));

  return {
    kind: "diagnose",
    operatorVersion: BRING_SHEET_OPERATOR_VERSION,
    format,
    pickSize,
    opponentScope: report.checks ? "meta_top_k" : undefined,
    opponentsCount: canonicalOpponents.length,
    inputDigest: computeCanonicalInputDigest({
      format,
      members,
      opponentScope: report.checks ? "meta_top_k" : null,
      topK: report.checks?.topK ?? null,
      opponents: canonicalOpponents,
    }),
    topK: report.checks?.topK,
    watermark: resolveWebWatermark((report as Record<string, unknown>).environment, snapshot, format),
    members,
    speedOrder,
    speedOrderTr,
    ohkoComputed: hasCells,
    ohkoExposures,
    koCaveats,
    ...(Object.keys(roleSignals).length > 0 ? { roleSignals } : {}),
    checkSummary: report.checks ? { c2, c1, c0, holes } : undefined,
    slotDuty: report.checks?.slotDuty,
    aiNotes: report.explanation ? [report.explanation] : [],
    userNotes: opts?.userNotes,
  };
}

export function buildBuilderSheet(
  full: BuilderResultDto,
  snapshot: AssistSnapshot | null | undefined,
  opts?: { format?: FormatId; candidateLabel?: string; userNotes?: string },
): BringSheetDoc | null {
  const candidates = full.candidates ?? [];
  let chosen: BuilderCandidateDto | BuilderResultDto | undefined;
  let resolvedLabel = opts?.candidateLabel ?? "A";
  if (candidates.length > 0) {
    if (opts?.candidateLabel) {
      chosen = candidates.find((c) => c.label === opts.candidateLabel);
      // Never silently substitute another candidate when an explicit candidate label does not exist (audit #04).
      if (!chosen) return null;
    } else {
      chosen = candidates[0];
      resolvedLabel = chosen?.label ?? "A";
    }
  } else {
    if (opts?.candidateLabel && opts.candidateLabel !== "A") return null;
    chosen = full;
  }
  if (!chosen) return null;

  const team = chosen.team;
  const format: FormatId = opts?.format ?? ((team as { format?: string })?.format === "double" ? "double" : "single");
  const pickSize: 3 | 4 = format === "double" ? 4 : 3;
  const members = cleanMembers(team);
  const ohkoExposures = threatsToOhko(chosen.matchupThreats);
  const ohkoComputed = Boolean(chosen.matchupThreats && !chosen.matchupThreats.skipped);

  const oppMap = new Map<string, Set<string>>();
  for (const opp of chosen.matchupThreats?.opponents ?? []) {
    let vset = oppMap.get(opp.opponent);
    if (!vset) oppMap.set(opp.opponent, vset = new Set());
    for (const r of opp.routes) vset.add(r.opponentVariant ?? opp.opponent);
  }
  const canonicalOpponents = [...oppMap.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([opponent, vids]) => ({ opponent, variants: [...vids].sort() }));

  return {
    kind: "build",
    operatorVersion: BRING_SHEET_OPERATOR_VERSION,
    format,
    pickSize,
    opponentScope: "meta_top_k",
    opponentsCount: canonicalOpponents.length,
    inputDigest: computeCanonicalInputDigest({
      format,
      members,
      opponentScope: "meta_top_k",
      topK: full.slateTopK,
      opponents: canonicalOpponents,
      extra: { candidate: resolvedLabel },
    }),
    topK: full.slateTopK,
    watermark: resolveWebWatermark((full as Record<string, unknown>).environment, snapshot, format),
    members,
    speedOrder: [],
    speedOrderTr: [],
    ohkoComputed,
    ohkoExposures,
    koCaveats: [],
    slotDuty: chosen.slotDuty,
    aiNotes: chosen.rationale ? [chosen.rationale] : [],
    userNotes: opts?.userNotes,
  };
}

function mapSnakeSlotDuty(raw: unknown): SlotDutyDto | undefined {
  const obj = asObj(raw);
  if (!obj || !Array.isArray(obj.members)) return undefined;
  const members = obj.members
    .map((item) => asObj(item))
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item.species === "string"))
    .map((m) => ({
      slot: Number(m.slot ?? 0),
      species: String(m.species),
      runForm: typeof m.run_form === "string" ? m.run_form : null,
      opponentsConsidered: Number(m.opponents_considered ?? 0),
      essentialCount: Number(m.essential_count ?? 0),
      essentialOpponents: Array.isArray(m.essential_opponents) ? m.essential_opponents.map(String) : [],
      eligibleCount: Number(m.eligible_count ?? 0),
      eligibleOpponents: Array.isArray(m.eligible_opponents) ? m.eligible_opponents.map(String) : [],
      unassigned: Boolean(m.unassigned),
    }));
  const unassessed = asObj(obj.unassessed);
  return {
    pickSize: Number(obj.pick_size ?? 3),
    opponentsTotal: Number(obj.opponents_total ?? 0),
    opponentsConsidered: Number(obj.opponents_considered ?? 0),
    members,
    unassessed: {
      allC0: Array.isArray(unassessed?.all_c0) ? unassessed.all_c0.map(String) : [],
      incomplete: Array.isArray(unassessed?.incomplete) ? unassessed.incomplete.map(String) : [],
      megaConflict: Array.isArray(unassessed?.mega_conflict) ? unassessed.mega_conflict.map(String) : [],
      pickSizeInsufficient: Array.isArray(unassessed?.pick_size_insufficient) ? unassessed.pick_size_insufficient.map(String) : [],
    },
  };
}

export function buildSessionSheet(
  sessionId: string,
  team: unknown,
  opts?: {
    aiNotes?: string[];
    userNotes?: string;
    slotDuty?: SlotDutyDto;
    snapshot?: AssistSnapshot | null;
    artifact?: Record<string, unknown> | null;
    artifactHash?: string;
    candidateIndex?: number;
    delivered?: boolean;
  },
): BringSheetDoc {
  const format: FormatId = (team as { format?: string })?.format === "double" ? "double" : "single";
  const pickSize: 3 | 4 = format === "double" ? 4 : 3;
  const members = cleanMembers(team);

  // Inspect the target session artifact (review / trial.after / diagnose / draft) to recover its own
  // recorded watermark, speed lines, roles, OHKO exposures, and slotDuty — NEVER backfilling live browser values.
  const rootArt = opts?.artifact ?? null;
  const innerArt = (rootArt?.kind === "try" || rootArt?.kind === "trial") && asObj(rootArt.after)
    ? asObj(rootArt.after)
    : rootArt;
  const diagObj = asObj(innerArt?.diagnose) ?? (innerArt?.speed ? innerArt : null);
  const matchObj = asObj(innerArt?.matchup);
  const selObj = asObj(innerArt?.selection);
  const covObj = asObj(matchObj?.check_coverage) ?? asObj(asObj(innerArt?.check_coverage)?.check_coverage);

  const wm = opts?.snapshot
    ? watermarkFromSnapshot(opts.snapshot, format, "console-session")
    : watermarkFromArtifactEnv(innerArt?.environment ?? rootArt?.environment, "console-session");

  const spdObj = asObj(diagObj?.speed);
  const readSpeed = (arr: unknown) => (Array.isArray(arr) ? arr : [])
    .map((r) => asObj(r))
    .filter((r): r is Record<string, unknown> => Boolean(r && typeof (r.species ?? r.member) === "string"))
    .map((r) => ({ species: String(r.species ?? r.member), speed: typeof r.speed === "number" ? r.speed : null }));
  const speedOrder = readSpeed(spdObj?.order);
  const speedOrderTr = readSpeed(spdObj?.order_under_trick_room);

  const roleSignals: Record<string, string[]> = {};
  const rolesObj = asObj(diagObj?.roles);
  if (Array.isArray(rolesObj?.members)) {
    for (const item of rolesObj.members) {
      const m = asObj(item);
      if (m && typeof m.species === "string" && Array.isArray(m.signals)) {
        roleSignals[m.species] = m.signals.filter((s): s is string => typeof s === "string");
      }
    }
  }

  const ohkoExposures: BringSheetOhkoRow[] = [];
  const koCaveats: BringSheetCaveatRow[] = [];
  const seenCav = new Set<string>();
  const oppMap = new Map<string, Set<string>>();
  const matchMembers = Array.isArray(matchObj?.members) ? matchObj.members : [];
  let hasCells = false;
  for (const rawRow of matchMembers) {
    const mrow = asObj(rawRow);
    if (!mrow) continue;
    const me = String(mrow.member_run_form ?? mrow.member ?? "");
    for (const rawCell of Array.isArray(mrow.cells) ? mrow.cells : []) {
      const cell = asObj(rawCell);
      if (!cell || typeof cell.opponent !== "string") continue;
      hasCells = true;
      const vid = typeof cell.opponent_variant === "string" ? cell.opponent_variant : cell.opponent;
      let vset = oppMap.get(cell.opponent);
      if (!vset) oppMap.set(cell.opponent, vset = new Set());
      vset.add(vid);
      const dd = asObj(cell.defense_damage);
      const worst = asObj(dd?.worst) ?? asObj(cell.incoming);
      const incCavs = caveatsFromDamage(worst);
      if (worst && worst.ko_guaranteed === 1 && typeof worst.move === "string") {
        ohkoExposures.push({
          opponent: cell.opponent, member: me, move: worst.move, variant: vid,
          ...(incCavs.length ? { koCaveats: incCavs } : {}),
        });
      }
      for (const [side, dmg] of [["offense", cell.offense], ["incoming", worst]] as const) {
        const moveName = typeof asObj(dmg)?.move === "string" ? String(asObj(dmg)!.move) : null;
        for (const label of caveatsFromDamage(dmg)) {
          const key = `${cell.opponent}|${vid}|${me}|${side}|${moveName ?? ""}|${label}`;
          if (!seenCav.has(key)) {
            seenCav.add(key);
            koCaveats.push({ opponent: cell.opponent, variant: vid, member: me, side, move: moveName, caveat: label });
          }
        }
      }
    }
  }

  const dist = asObj(covObj?.grade_distribution);
  const checkSummary = dist ? {
    c2: Number(dist.C2 ?? 0),
    c1: Number(dist.C1 ?? 0),
    c0: Number(dist.C0 ?? 0),
    holes: (Array.isArray(covObj?.holes) ? covObj.holes : [])
      .map((h) => asObj(h))
      .filter((h): h is Record<string, unknown> => Boolean(h && typeof h.opponent === "string"))
      .map((h) => ({ opponent: String(h.opponent), floor: String(asObj(h.observed_floor)?.grade ?? "?") })),
  } : undefined;
  const slotDuty = opts?.slotDuty ?? mapSnakeSlotDuty(selObj?.slot_duty ?? covObj?.slot_duty);
  const rawFieldPlan = asObj(matchObj?.field_plan) ?? asObj(selObj?.field_plan);
  const sessionFieldPlan = rawFieldPlan && Array.isArray(rawFieldPlan.per_team)
    ? (rawFieldPlan as unknown as FieldPlanDto)
    : undefined;
  const sessionHighlights = !sessionFieldPlan && selObj && Array.isArray(selObj.combos)
    ? synthesizeSelectionHighlights(selObj as unknown as ActualSelectionDto)
    : undefined;
  const conditions = asObj(matchObj?.conditions) ?? undefined;
  const topK = typeof matchObj?.top_k === "number" ? matchObj.top_k : undefined;
  const canonicalOpponents = [...oppMap.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([opponent, vids]) => ({ opponent, variants: [...vids].sort() }));

  return {
    kind: "session",
    operatorVersion: BRING_SHEET_OPERATOR_VERSION,
    format,
    pickSize,
    topK,
    conditions,
    opponentsCount: canonicalOpponents.length,
    inputDigest: computeCanonicalInputDigest({
      format,
      members,
      topK: topK ?? null,
      opponents: canonicalOpponents,
      conditions,
      extra: {
        session_id: sessionId,
        ...(opts?.artifactHash ? { artifact_hash: opts.artifactHash } : {}),
        ...(opts?.candidateIndex !== undefined ? { candidate_index: opts.candidateIndex } : {}),
      },
    }),
    watermark: wm,
    members,
    speedOrder,
    speedOrderTr,
    ohkoComputed: hasCells,
    ohkoExposures,
    koCaveats,
    ...(Object.keys(roleSignals).length > 0 ? { roleSignals } : {}),
    checkSummary,
    slotDuty,
    ...(sessionFieldPlan ? { fieldPlan: sessionFieldPlan } : {}),
    ...(sessionHighlights ? { selectionHighlights: sessionHighlights } : {}),
    sessionMeta: {
      sessionId,
      ...(opts?.artifactHash ? { artifactHash: opts.artifactHash } : {}),
      ...(opts?.candidateIndex !== undefined ? { candidateIndex: opts.candidateIndex } : {}),
      delivered: Boolean(opts?.delivered),
    },
    aiNotes: opts?.aiNotes ?? [],
    userNotes: opts?.userNotes,
  };
}

export function renderBringSheetMarkdown(doc: BringSheetDoc, lang: Lang = "zh"): string {
  const t = (z: string, e: string, j: string) => (lang === "zh" ? z : lang === "ja" ? j : e);
  const wm = doc.watermark;
  const lines: string[] = [
    `# ${t("赛前 Bring Sheet", "Pre-Match Bring Sheet", "試合前 Bring Sheet")} (${doc.format.toUpperCase()} · ${t(`选出 ${doc.pickSize}`, `Pick ${doc.pickSize}`, `${doc.pickSize}体選出`)})`,
    "",
    `## ${t("可复算五元组水印", "Reproducibility Watermark (5-Tuple)", "再現性ウォーターマーク（5要素）")}`,
  ];
  if (wm.incompleteIdentity) {
    lines.push(
      `> ⚠️ **${t("身份不完整", "Incomplete Identity", "識別情報不完全")}**：`
      + t(
        `缺少 ${wm.missingFields.join(", ")}；本单未回填当前环境值，不可称原样复算。`,
        `Missing ${wm.missingFields.join(", ")}; live values are NOT backfilled and this sheet cannot claim exact recomputation.`,
        `${wm.missingFields.join(", ")} が欠損しています。現在値で補完していないため同一再計算とは見なせません。`,
      ),
      "",
    );
  }
  const asOfStr = wm.asOf && typeof wm.asOf === "object"
    ? canonicalJson(wm.asOf)
    : (wm.asOf ?? "—");
  const fpStr = wm.sourceFingerprints
    ? ("meta" in wm.sourceFingerprints && "teamLibrary" in wm.sourceFingerprints
      ? `meta:${String(wm.sourceFingerprints.meta)} / teamLibrary:${String(wm.sourceFingerprints.teamLibrary)}`
      : canonicalJson(wm.sourceFingerprints))
    : "—";
  const condStr = doc.conditions && Object.keys(doc.conditions).length > 0
    ? ` · **conditions**: \`${canonicalJson(doc.conditions)}\`` : "";
  const sessionStr = doc.sessionMeta
    ? ` · **session**: \`${doc.sessionMeta.sessionId}\`${doc.sessionMeta.artifactHash ? ` · **artifact**: \`${doc.sessionMeta.artifactHash.slice(0, 12)}\`` : ""} · **status**: \`${doc.sessionMeta.delivered ? "delivered" : "draft"}\``
    : "";
  lines.push(
    `- **season**: \`${wm.season ?? "—"}\``,
    `- **rule**: \`${wm.rule ?? "—"}\``,
    `- **asOf**: \`${asOfStr}\``,
    `- **sourceFingerprints**: \`${fpStr}\``,
    `- **calcEngineDigest**: \`${wm.calcEngineDigest ?? "—"}\` (${wm.digestScope})`,
    ...(wm.digestScope.startsWith("browser-capabilities")
      ? [`- _${t("水印来源：记录发起时浏览器 capabilities 快照（缺原环境或原输入时按当前条件重算，不作原样复算承诺）。", "Watermark source: browser capabilities snapshot captured when the run started (re-run under current conditions if original inputs/environment differ).", "ウォーターマーク出典：実行開始時のブラウザ capabilities スナップショット（元環境がない場合は現在条件で再計算）。")}_`]
      : []),
    `- **inputDigest**: \`${doc.inputDigest}\` · **operator**: \`${doc.operatorVersion}\` · **source**: \`${doc.kind}\`${doc.opponentScope ? ` · **scope**: \`${doc.opponentScope}\`` : ""}${doc.topK ? ` · **topK**: \`${doc.topK}\`` : ""}${condStr}${sessionStr}`,
    "",
    `## ${t("登记队伍与 SP 配置", "Registered Roster & SP Spreads", "登録パーティと SP 配分")}`,
  );
  if (doc.members.length > 0) {
    lines.push(
      `| # | ${t("宝可梦", "Pokémon", "ポケモン")} | ${t("道具", "Item", "持ち物")} | ${t("特性", "Ability", "特性")} | ${t("性格", "Nature", "性格")} | SP | ${t("招式", "Moves", "わざ")} |`,
      "|---:|---|---|---|---|---|---|",
    );
    doc.members.forEach((m, idx) => {
      lines.push(
        `| ${idx + 1} | **${m.species}** | ${m.item ?? "—"} | ${m.ability ?? "—"} | ${m.nature ?? "—"} | ${formatSpread(m.spread)} | ${(m.moves ?? []).join(", ") || "—"} |`,
      );
    });
  } else {
    lines.push(`_${t("无成员数据", "No members present", "メンバーなし")}_`);
  }

  if (doc.speedOrder.length > 0) {
    lines.push("", `## ${t("队内速度线", "Team Speed Lines", "チーム素早さライン")}`);
    lines.push(`- ${t("常规速度：", "Normal: ", "通常：")}${doc.speedOrder.map((s) => `${s.species} **${s.speed ?? "?"}**`).join(" > ")}`);
    if (doc.speedOrderTr.length > 0) {
      lines.push(`- ${t("戏法空间：", "Trick Room: ", "トリル：")}${doc.speedOrderTr.map((s) => `${s.species} **${s.speed ?? "?"}**`).join(" > ")}`);
    }
  }

  lines.push("", `## ${t("确定 OHKO 暴露与伤害边界", "Guaranteed OHKO Exposure & KO Caveats", "確定一発露出とダメージ注記")}`);
  if (!doc.ohkoComputed && doc.ohkoExposures.length === 0 && doc.koCaveats.length === 0) {
    lines.push(`- _${t("当前工件未包含逐格伤害明细，无法判定 OHKO 暴露与伤害边界（非零风险）。", "Per-cell damage details are not present in this artifact; OHKO exposure and caveats are uncomputed (not zero risk).", "本データにはセル別のダメージ詳細が含まれないため、確定一発露出と注記は未算出です（リスクゼロではありません）。")}_`);
  } else {
    if (doc.ohkoExposures.length > 0) {
      lines.push(`- ${t(`共 ${doc.ohkoExposures.length} 条确定 OHKO 路线（需结合下方伤害边界判读）`, `${doc.ohkoExposures.length} guaranteed OHKO route(s) (read with the KO caveats below)`, `確定一発ルート ${doc.ohkoExposures.length} 件（注記と併せて確認）`)}:`);
      for (const row of doc.ohkoExposures) {
        const ctag = row.koCaveats?.length ? ` [${row.koCaveats.join("; ")}]` : "";
        lines.push(`  - **${row.opponent}**${row.variant ? ` (${row.variant})` : ""} · \`${row.move}\` → **${row.member}**${ctag}`);
      }
    } else {
      lines.push(`- ${t("当前电池未发现对手确定 OHKO 路线（已计算，结果为 0）。", "No guaranteed incoming OHKO routes in this battery (computed: 0).", "本範囲で相手の確定一発ルートは検出されませんでした（算出結果 0）。")}`);
    }
    if (doc.koCaveats.length > 0) {
      lines.push(`- **${t("伤害边界", "KO caveats", "ダメージ注記")} (${doc.koCaveats.length})**:`);
      for (const c of doc.koCaveats) {
        const vtag = c.variant ? ` (${c.variant})` : "";
        const mtag = c.move ? ` \`${c.move}\`` : "";
        lines.push(`  - [${c.side}] **${c.opponent}**${vtag}${mtag} ↔ **${c.member}**: ${c.caveat}`);
      }
    }
  }

  if (doc.checkSummary || doc.slotDuty) {
    lines.push("", `## ${t("静态 CHECK 覆盖与成员承担（非选出率）", "Static CHECK Coverage & Member Duty (Not Bring Rate)", "静的 CHECK カバーと担当（選出率ではない）")}`);
    if (doc.checkSummary) {
      lines.push(`- **CHECK**: C2 \`${doc.checkSummary.c2}\` · C1 \`${doc.checkSummary.c1}\` · C0 \`${doc.checkSummary.c0}\``);
      if (doc.checkSummary.holes.length > 0) {
        lines.push(`- **${t("静态缺口（C0/C1）", "Static Holes (C0/C1)", "静的穴（C0/C1）")} (${doc.checkSummary.holes.length})**: ${doc.checkSummary.holes.map((h) => `${h.opponent} (${h.floor})`).join(", ")}`);
      }
    }
    if (doc.slotDuty && doc.slotDuty.members.length > 0) {
      const hasRoles = Boolean(doc.roleSignals && Object.keys(doc.roleSignals).length > 0);
      lines.push(
        "",
        hasRoles
          ? `| ${t("成员", "Member", "メンバー")} | ${t("队伍职能", "Team Roles", "役割")} | ${t("静态 CHECK 承担", "Static CHECK Duty", "静的 CHECK 担当")} (${doc.slotDuty.opponentsConsidered}/${doc.slotDuty.opponentsTotal}) |`
          : `| ${t("成员", "Member", "メンバー")} | ${t("静态 CHECK 承担", "Static CHECK Duty", "静的 CHECK 担当")} (${doc.slotDuty.opponentsConsidered}/${doc.slotDuty.opponentsTotal}) |`,
        hasRoles ? "|---|---|---|" : "|---|---|",
      );
      for (const dm of doc.slotDuty.members) {
        const desc = dm.unassigned
          ? t("静态 CHECK 无承担", "No static CHECK duty", "静的CHECK担当なし")
          : [
              dm.essentialCount > 0 ? `${t("必需", "Essential", "必須")} ${dm.essentialCount} (${dm.essentialOpponents.join(", ")})` : null,
              dm.eligibleCount > 0 ? `${t("可替", "Replaceable", "代替可")} ${dm.eligibleCount} (${dm.eligibleOpponents.join(", ")})` : null,
            ].filter(Boolean).join(" · ") || "—";
        if (hasRoles) {
          const rtxt = (doc.roleSignals?.[dm.species] ?? []).join(", ") || "—";
          lines.push(`| **${dm.species}** | ${rtxt} | ${desc} |`);
        } else {
          lines.push(`| **${dm.species}** | ${desc} |`);
        }
      }
      if (!hasRoles) {
        lines.push("", `_${t("说明：静态 CHECK 承担仅反映 1v1 应对，不含辅助/掩护职能，非选出率或强度评分。", "Note: static CHECK duty reflects 1v1 checks only (support roles not included here), never a bring rate or score.", "注：静的 CHECK 担当は 1対1 の対応のみを示し、選出率や強さの評価ではありません。")}_`);
      }
    }
  }

  if (doc.selectionSummary) {
    const s = doc.selectionSummary;
    lines.push("", `## ${t("合法选出事实（中性排序，不指定首发）", "Legal Selection Facts (Neutral Order, No Lead Claim)", "合法選出事実（中立順・先発指定なし）")}`);
    if (!s.legalPickComplete || s.legalCombosCount !== s.totalCombos) {
      lines.push(`- ${t("合法完整组合数", "Legal complete lineups", "合法完全選出数")}: \`${s.legalCombosCount}\` (${t("枚举组数", "enumerated", "列挙数")}: \`${s.totalCombos}\`)`);
    } else {
      lines.push(`- ${t("合法组合数", "Legal pick subsets", "合法選出数")}: \`${s.legalCombosCount}\``);
    }
    if (s.appliedFilters && Object.keys(s.appliedFilters).length > 0) {
      lines.push(`- ${t("已应用筛选", "Applied filters", "適用フィルタ")}: \`${canonicalJson(s.appliedFilters)}\``);
    }
    if (s.matchedCombos !== undefined) {
      lines.push(`- ${t("筛选命中", "Filter matches", "フィルタ一致")}: \`${s.matchedCombos}/${s.totalCombos}\``);
    }
    if (s.excludedSummaries && s.excludedSummaries.length > 0) {
      lines.push(`- ${t("排除依据", "Exclusion witnesses", "除外根拠")} (${s.excludedSummaries.length}):`);
      for (const ex of s.excludedSummaries) {
        lines.push(`  - ${ex.members.join(" + ")}: ${ex.witnesses.join("; ")}`);
      }
    }
    if (s.previewMode) {
      lines.push(`- ${t("对手预览", "Opponent preview", "相手プレビュー")}: \`${s.previewMode}\` (${(s.previewOpponents ?? []).join(", ")})`);
    }
  }

  const fmtComboCol = (col: FieldPlanBroadestDto | null | undefined): string => {
    if (!col || !col.members.length) return "—";
    return `${col.members.join(" / ")} (C2 ${col.c2} · C1 ${col.c1} · C0 ${col.c0})`;
  };
  const fmtZeroC0 = (z: FieldPlanZeroC0Dto | null | undefined): string => {
    if (!z) return "—";
    if (!z.available) return t(`无 0-C0 组合（最少 C0=${z.min_c0_observed ?? "?"}）`, `None (min C0=${z.min_c0_observed ?? "?"})`, `0-C0 なし（最小 C0=${z.min_c0_observed ?? "?"}）`);
    if (z.same_as_broadest) return t("同最广覆盖", "Same as broadest", "最大カバーと同一");
    return `${z.members.join(" / ")} (C2 ${z.c2 ?? 0} · C1 ${z.c1 ?? 0} · C0 ${z.c0 ?? 0})`;
  };
  const fmtSwitch = (cs: FieldPlanCounterSwitchDto | null | undefined): string => {
    if (!cs || !cs.needed) return t("无需变阵（全员覆盖）", "No switch needed", "変更不要");
    const trig = cs.trigger_opponent ?? "?";
    if (!cs.available) return t(`缺口 ${trig} (${cs.baseline_grade ?? "?"}) 无更高静态覆盖替代`, `Hole ${trig} (${cs.baseline_grade ?? "?"}): no higher static alt`, `穴 ${trig} (${cs.baseline_grade ?? "?"})：上位代替なし`);
    return `${t("若针对", "If targeting", "対策時")} **${trig}** (${cs.baseline_grade ?? "?"}→${cs.switch_grade ?? "?"}): ${(cs.members ?? []).join(" / ")}`;
  };

  if (doc.fieldPlan && doc.fieldPlan.grouped_by_lineup.length > 0) {
    lines.push(
      "",
      `## ${t("对手池按选出分组对照表（三列中性事实）", "Grouped Field-Pool Matchup Plan (Neutral 3-Column Facts)", "相手プール選出グループ別対照表（中立3列事実）")}`,
      `- **${t("对手池", "Bucket", "プール")}**: \`${doc.fieldPlan.bucket_name ?? "—"}\` (${t(`共 ${doc.fieldPlan.team_count} 支构筑，按最广覆盖选出合并为 ${doc.fieldPlan.grouped_by_lineup.length} 组`, `${doc.fieldPlan.team_count} teams grouped into ${doc.fieldPlan.grouped_by_lineup.length} base lineups`, `${doc.fieldPlan.team_count}構築を${doc.fieldPlan.grouped_by_lineup.length}選出グループに統合`)})`,
      "",
    );
    doc.fieldPlan.grouped_by_lineup.forEach((grp, idx) => {
      const pct = Math.round(grp.weight_share_sum * 1000) / 10;
      lines.push(
        `### ${t(`选出组 ${idx + 1}`, `Lineup Group ${idx + 1}`, `選出グループ ${idx + 1}`)}: **${grp.lineup_members.join(" / ")}** (${grp.team_count} ${t("队", "teams", "構築")} · ${pct}%)`,
        `| ${t("对手构筑", "Opponent Team", "相手構築")} | ${t("权重占比", "Weight", "重み")} | ${t("最广覆盖（最少 C0 / 最多 C2）", "Broadest Coverage", "最大カバー")} | ${t("无 C0 兜底", "Zero-C0 Floor", "0-C0 保険")} | ${t("针对变阵（触发条件）", "Counter-Switch (Trigger)", "対策スイッチ（条件）")} |`,
        "|---|---:|---|---|---|",
      );
      for (const tm of grp.teams) {
        const wPct = `${Math.round(tm.weight_share * 1000) / 10}% (x${tm.weight})`;
        lines.push(`| **${tm.label}** | ${wPct} | ${fmtComboCol(tm.broadest_coverage)} | ${fmtZeroC0(tm.zero_c0_floor)} | ${fmtSwitch(tm.counter_switch)} |`);
      }
      lines.push("");
    });
    lines.push(`_${t("说明：三列均由静态 1v1 CHECK 覆盖计数派生，按字典序中性打破平局；不输出推荐首发或胜率。", "Note: All three columns derive from static 1v1 CHECK coverage counts with neutral tie-breaking; never lead order or win rates.", "注：3列とも静的1対1 CHECKカバー数から算出し、推奨先発や勝率は出しません。")}_`);
  } else if (doc.selectionHighlights) {
    lines.push(
      "",
      `## ${t("选出三列中性摘要（基于当前电池静态 CHECK）", "Neutral 3-Column Selection Facts (Static CHECK)", "中立3列選出サマリー（静的 CHECK）")}`,
      `- **${t("最广覆盖", "Broadest Coverage", "最大カバー")}**: ${fmtComboCol(doc.selectionHighlights.broadest_coverage)}`,
      `- **${t("无 C0 兜底", "Zero-C0 Floor", "0-C0 保険")}**: ${fmtZeroC0(doc.selectionHighlights.zero_c0_floor)}`,
      `- **${t("针对变阵", "Counter-Switch", "対策スイッチ")}**: ${fmtSwitch(doc.selectionHighlights.counter_switch)}`,
    );
  }

  lines.push(
    "",
    `## ${t("用户临场笔记（手填，非确定性算子结论）", "User Notes (Hand-Authored, Non-Authoritative)", "ユーザーメモ（手入力・非公式）")}`,
    doc.userNotes?.trim()
      ? doc.userNotes.trim()
      : `_${t("（此处可记录首发/后排计划与临场应对笔记；确定性工具不生成推荐首发。）", "(Record your own lead/backline notes here; deterministic operators never fabricate recommended leads.)", "（先発・裏選出のメモ欄。確定的ツールは推奨先発を生成しません。）")}_`,
  );

  if (doc.aiNotes.length > 0) {
    lines.push(
      "",
      `## ${t("AI 辅助说明（非权威散文，以确定性事实为准）", "AI Commentary (Non-Authoritative Prose)", "AI解説（非権威テキスト・確定事実優先）")}`,
      ...doc.aiNotes,
    );
  }

  return `${lines.join("\n").trimEnd()}\n`;
}
