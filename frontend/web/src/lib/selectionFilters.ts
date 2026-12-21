/** P3a declarative selection filters over the matchup's legal lineups. One evaluation serves the
 * `/matchup?mode=actual` selection view, its Markdown export and the printed `/sheet/matchup/...`
 * route (which re-reads the filters from the URL), so all three always agree on the same lineups. */
import type { ActualSelectionComboDto } from "@pokemon-champions/protocol";
import type { BringSheetActiveFilters } from "./bringSheet.ts";

export interface SelectionFilters {
  requireNoC0: boolean;
  mustCover: string[];
  requireMembers: string[];
  /** "" = any, "none" = no Mega activation, else the Mega form (or its holder) that is active. */
  activeMega: string;
}

export const NO_SELECTION_FILTERS: SelectionFilters = { requireNoC0: false, mustCover: [], requireMembers: [], activeMega: "" };

export type SelectionWitnessKind =
  | "incomplete_or_illegal_lineup" | "missing_member" | "missing_active_mega" | "missing_check_evidence"
  | "unverified_mega_branch" | "incomplete_calculation" | "c0_opponents" | "opponent_not_in_battery"
  | "uncovered_opponent";

/** Why a lineup fails the filters; `names` are canonical species or Mega forms. */
export interface SelectionWitness { kind: SelectionWitnessKind; names?: string[] }

export function hasSelectionFilters(f: SelectionFilters): boolean {
  return f.requireNoC0 || f.mustCover.length > 0 || f.requireMembers.length > 0 || Boolean(f.activeMega);
}

/** The canonical, language-free form used in Markdown exports. */
export function witnessCode(w: SelectionWitness): string {
  return w.names?.length ? `${w.kind}:${w.names.join(",")}` : w.kind;
}

export function evaluateCombo(combo: ActualSelectionComboDto, f: SelectionFilters): {
  passed: boolean; witnesses: SelectionWitness[]; calcVerified: boolean;
} {
  const witnesses: SelectionWitness[] = [];
  if (combo.legal_pick_complete === false) witnesses.push({ kind: "incomplete_or_illegal_lineup" });
  const megaOpts = combo.mega_options ?? [];
  const names = new Set([...combo.members, ...megaOpts.map((o) => o.form)]);
  for (const req of f.requireMembers) {
    if (!names.has(req)) witnesses.push({ kind: "missing_member", names: [req] });
  }
  const active = f.activeMega;
  if (active && active !== "none" && !megaOpts.some((o) => o.member === active || o.form === active)) {
    witnesses.push({ kind: "missing_active_mega", names: [active] });
  }

  // The battery computes every stone holder in its Mega form. The engine's own flag says whether
  // that matches what is brought; a stated activation narrows it: holders left in base form are
  // not what was computed.
  let calcVerified = combo.check_coverage?.calculation_verified ?? !combo.multiple_mega_brought;
  let unverified: string[] = calcVerified ? [] : megaOpts.map((o) => o.member);
  if (active === "none" && megaOpts.length > 0) {
    calcVerified = false;
    unverified = megaOpts.map((o) => o.member);
  } else if (active && active !== "none") {
    const others = megaOpts.filter((o) => o.member !== active && o.form !== active);
    if (others.length > 0) {
      calcVerified = false;
      unverified = others.map((o) => o.member);
    }
  }

  if (f.requireNoC0 || f.mustCover.length > 0) {
    const rows = combo.check_coverage?.by_opponent ?? [];
    const byOpp = new Map(rows.map((r) => [r.opponent, r]));
    if (rows.length === 0) {
      witnesses.push({ kind: "missing_check_evidence" });
    } else {
      if (!calcVerified) witnesses.push({ kind: "unverified_mega_branch", names: unverified });
      if (f.requireNoC0) {
        const incomplete = rows.filter((r) => r.calculation_complete === false).map((r) => r.opponent);
        const c0 = rows.filter((r) => r.calculation_complete !== false && r.observed_floor?.grade === "C0").map((r) => r.opponent);
        if (incomplete.length) witnesses.push({ kind: "incomplete_calculation", names: incomplete });
        if (c0.length) witnesses.push({ kind: "c0_opponents", names: c0 });
      }
      for (const opp of f.mustCover) {
        const row = byOpp.get(opp);
        if (!row) witnesses.push({ kind: "opponent_not_in_battery", names: [opp] });
        else if (row.calculation_complete === false) witnesses.push({ kind: "incomplete_calculation", names: [opp] });
        else if (row.observed_floor?.grade !== "C1" && row.observed_floor?.grade !== "C2") {
          witnesses.push({ kind: "uncovered_opponent", names: [opp] });
        }
      }
    }
  }
  return { passed: witnesses.length === 0, witnesses, calcVerified };
}

/** What the Bring Sheet records about an active filter; undefined when no filter is set. */
export function summarizeSelectionFilters(
  combos: ActualSelectionComboDto[], f: SelectionFilters,
): BringSheetActiveFilters | undefined {
  if (!hasSelectionFilters(f)) return undefined;
  const passedIndices: number[] = [];
  const excluded: Array<{ members: string[]; witnesses: string[] }> = [];
  for (const combo of combos) {
    const ev = evaluateCombo(combo, f);
    if (ev.passed) passedIndices.push(combo.lineup_index);
    else excluded.push({ members: combo.members, witnesses: ev.witnesses.map(witnessCode) });
  }
  return {
    ...(f.requireNoC0 ? { requireNoC0: true } : {}),
    ...(f.mustCover.length ? { mustCover: f.mustCover } : {}),
    ...(f.requireMembers.length ? { requireMembers: f.requireMembers } : {}),
    ...(f.activeMega ? { activeMega: f.activeMega } : {}),
    matchedCombos: passedIndices.length,
    passedIndices,
    excluded,
  };
}

export function selectionFiltersToParams(f: SelectionFilters): URLSearchParams {
  const qp = new URLSearchParams();
  if (f.requireNoC0) qp.set("noC0", "1");
  for (const o of f.mustCover) qp.append("mustCover", o);
  for (const m of f.requireMembers) qp.append("requireMember", m);
  if (f.activeMega) qp.set("activeMega", f.activeMega);
  return qp;
}

export function selectionFiltersFromParams(params: URLSearchParams): SelectionFilters {
  return {
    requireNoC0: params.get("noC0") === "1",
    mustCover: params.getAll("mustCover").filter(Boolean),
    requireMembers: params.getAll("requireMember").filter(Boolean),
    activeMega: params.get("activeMega") || "",
  };
}
