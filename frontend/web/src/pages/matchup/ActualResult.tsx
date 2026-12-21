/** Completed matchup tables and cell inspection. Requests and history stay in the workspace. */
import type { ActualDamageFactDto, ActualMatchupCellDto, ActualMatchupResponseDto, ActualSelectionDto, FieldPlanDto, FormatId, OppSetDto, SpeciesRowDto } from "@pokemon-champions/protocol";
import { memo, useEffect, useMemo, useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { useCellHistory } from "../../lib/useCellHistory.ts";
import { GameImage } from "../../components/GameImage.tsx";
import { SegmentedControl } from "../../components/SegmentedControl.tsx";
import { useDexByName, useOppSets } from "../../hooks.ts";
import { displayName, useLang } from "../../i18n.ts";
import { useMatchupT } from "./messages.ts";
import { koTone } from "../../lib/ko.ts";
import { readTeamMembers, stashCalcTeams, stashDamageFill, teamToCalcMembers, type TeamMemberish } from "../../lib/team.ts";
import { buildMatchupSheet, filterFieldPlanForCombos, renderBringSheetMarkdown } from "../../lib/bringSheet.ts";
import { saveMarkdown } from "../../lib/download.ts";
import { useEntityLabels, variantFacts } from "../../lib/entityLabels.ts";
import { evaluateCombo, NO_SELECTION_FILTERS, selectionFiltersToParams, summarizeSelectionFilters, type SelectionFilters, type SelectionWitness } from "../../lib/selectionFilters.ts";
import { useSharedT } from "../../components/messages.ts";
import type { AssistSnapshot } from "../../lib/runRecords.ts";
import { CellInspector, InspectorMon, InspectorToolbar, type InspectorBuild, type InspectorDamage } from "../../components/CellInspector.tsx";
import { activeKey, ColHead } from "../../components/MatchupHeads.tsx";
import { slugify } from "../../components/team/MonChip.tsx";

/** The skill emits the lossless canonical key and the bridge deliberately preserves it. */
const variantKey = (cell: { opponent_variant?: string }, fallback: string): string =>
  cell.opponent_variant ?? fallback;

type ResultView = "check" | "ko" | "selection";
const actualCellKey = (cell: { sourceId: string; cellId: string }) => JSON.stringify([cell.sourceId, cell.cellId]);

/** Grouped Field-Pool neutral 3-column selection table (0 extra NCP). */
function FieldPlanView({ fieldPlan, mon }: {
  fieldPlan: FieldPlanDto;
  mon: (name: string) => { slug: string; label: string };
}) {
  const t = useMatchupT();
  if (!fieldPlan.grouped_by_lineup.length) return null;
  // A built-in pool labels a team by its members' canonical names; they read in the page's language
  // like every other name here. A label the reader typed has no such names and stays as typed.
  const teamLabel = (label: string) => label.split(" / ").map((part) => mon(part.trim()).label).join(" / ");
  return (
    <section className="actual-field-plan">
      <div className="actual-selection-head">
        <h3>{t("actual.fieldPlan.title")}</h3>
        <span className="muted num">
          {t("actual.fieldPlan.summary")
            .replace("{teams}", String(fieldPlan.team_count))
            .replace("{groups}", String(fieldPlan.grouped_by_lineup.length))}
        </span>
      </div>
      {fieldPlan.grouped_by_lineup.map((grp, gIdx) => (
        <div key={gIdx} className="actual-plan-group">
          <h4>
            {grp.lineup_members.map((m) => mon(m).label).join(" / ")}{" "}
            <span className="muted num">({grp.team_count} · {Math.round(grp.weight_share_sum * 1000) / 10}%)</span>
          </h4>
          <div className="matchup-scroll">
            <table className="data-table actual-plan-table">
              <colgroup><col /><col /><col /><col /><col /></colgroup>
              <thead>
                <tr>
                  <th>{t("actual.fieldPlan.colTeam")}</th>
                  <th>{t("actual.fieldPlan.colWeight")}</th>
                  <th>{t("actual.fieldPlan.colBroadest")}</th>
                  <th>{t("actual.fieldPlan.colZeroC0")}</th>
                  <th>{t("actual.fieldPlan.colSwitch")}</th>
                </tr>
              </thead>
              <tbody>
                {grp.teams.map((tm) => (
                  <tr key={tm.team_id}>
                    <td><strong>{teamLabel(tm.label)}</strong></td>
                    <td className="num">{Math.round(tm.weight_share * 1000) / 10}% (x{tm.weight})</td>
                    <td>
                      {tm.broadest_coverage ? (
                        <>
                          <strong>{tm.broadest_coverage.members.map((m) => mon(m).label).join(" / ")}</strong>{" "}
                          <span className="muted num">(C2 {tm.broadest_coverage.c2} · C1 {tm.broadest_coverage.c1} · C0 {tm.broadest_coverage.c0})</span>
                        </>
                      ) : "—"}
                    </td>
                    <td>
                      {!tm.zero_c0_floor ? "—" : !tm.zero_c0_floor.available
                        ? <span className="muted">{t("actual.fieldPlan.noZeroC0").replace("{n}", String(tm.zero_c0_floor.min_c0_observed ?? "?"))}</span>
                        : tm.zero_c0_floor.same_as_broadest
                          ? <span className="muted">{t("actual.fieldPlan.sameBroadest")}</span>
                          : <span>{tm.zero_c0_floor.members.map((m) => mon(m).label).join(" / ")}</span>}
                    </td>
                    <td>
                      {!tm.counter_switch.needed
                        ? <span className="muted">{t("actual.fieldPlan.noSwitch")}</span>
                        : !tm.counter_switch.available
                          ? <span className="muted">{t("actual.fieldPlan.noAlt").replace("{opp}", mon(tm.counter_switch.trigger_opponent ?? "?").label)}</span>
                          : <>
                              <strong>{mon(tm.counter_switch.trigger_opponent ?? "?").label}</strong>{" "}
                              <span className="muted num">({tm.counter_switch.baseline_grade}→{tm.counter_switch.switch_grade}):</span>{" "}
                              {(tm.counter_switch.members ?? []).map((m) => mon(m).label).join(" / ")}
                            </>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ))}
    </section>
  );
}

/** P3a declarative selection filter & mobile-friendly bidirectional preview drill-down (neutral order). */
function SelectionView({ selection, fieldPlan, format, sourceTeam, opponentsTeam, mon, filters, onFiltersChange }: {
  selection: ActualSelectionDto;
  fieldPlan?: FieldPlanDto;
  format: FormatId;
  sourceTeam: unknown;
  opponentsTeam: unknown;
  mon: (name: string) => { slug: string; label: string };
  filters: SelectionFilters;
  onFiltersChange: (next: SelectionFilters) => void;
}) {
  const t = useMatchupT();
  const navigate = useNavigate();
  const labels = useEntityLabels();
  const { lang } = useLang();
  const listSep = lang === "en" ? ", " : "、";
  /** Builds read as their species, with a count when several builds of one species are listed;
   * the full build of each sits in the line's tooltip. */
  const bySpecies = (keys: string[]) => {
    const counts = new Map<string, number>();
    for (const key of keys) {
      const species = variantFacts(key).species ?? key;
      counts.set(species, (counts.get(species) ?? 0) + 1);
    }
    return [...counts].map(([species, n]) => (n > 1 ? `${mon(species).label} ×${n}` : mon(species).label)).join(listSep);
  };
  const { requireNoC0, mustCover, requireMembers, activeMega } = filters;
  const setRequireNoC0 = (v: boolean) => onFiltersChange({ ...filters, requireNoC0: v });
  const setMustCover = (v: string[]) => onFiltersChange({ ...filters, mustCover: v });
  const setRequireMembers = (v: string[]) => onFiltersChange({ ...filters, requireMembers: v });
  const setActiveMega = (v: string) => onFiltersChange({ ...filters, activeMega: v });
  const [oppQuery, setOppQuery] = useState("");
  const [showAllOpps, setShowAllOpps] = useState(false);
  const [pickedLineup, setPickedLineup] = useState<number | null>(null);

  const allMembers = useMemo(() => {
    const s = new Set<string>();
    for (const c of selection.combos) for (const m of c.members) s.add(m);
    return [...s];
  }, [selection]);

  const allOpponents = useMemo(() => {
    const first = selection.combos.find((c) => c.check_coverage?.by_opponent?.length);
    return (first?.check_coverage?.by_opponent ?? []).map((r) => r.opponent);
  }, [selection]);

  const megaChoices = useMemo(() => {
    const map = new Map<string, string>();
    for (const c of selection.combos) {
      for (const o of c.mega_options ?? []) map.set(o.form, o.member);
    }
    return [...map.entries()];
  }, [selection]);

  const evaluated = useMemo(() => selection.combos.map((combo) => ({
    combo,
    evalResult: evaluateCombo(combo, { requireNoC0, mustCover, requireMembers, activeMega }),
  })), [selection, requireNoC0, mustCover, requireMembers, activeMega]);

  const matched = evaluated.filter((e) => e.evalResult.passed);
  const excluded = evaluated.filter((e) => !e.evalResult.passed);
  const pm = selection.preview_matrix;
  const activeLineupIdx = pickedLineup !== null && matched.some((e) => e.combo.lineup_index === pickedLineup)
    ? pickedLineup : (matched[0]?.combo.lineup_index ?? null);
  const activePmRow = pm?.rows.find((r) => r.lineup_index === activeLineupIdx) ?? null;

  const toggle = (list: string[], val: string, set: (next: string[]) => void) => {
    set(list.includes(val) ? list.filter((x) => x !== val) : [...list, val]);
  };

  const sendLineupToCalc = (ourMembers: string[], oppMembers: string[], memberSlots?: number[]) => {
    const allOurs = teamToCalcMembers(sourceTeam);
    // Index by exact slot when present so duplicate-species teams carry the exact chosen builds (audit #06).
    const chosenOurs = memberSlots && memberSlots.length > 0
      ? memberSlots.map((slot) => allOurs[slot]).filter((m): m is NonNullable<typeof m> => Boolean(m))
      : (() => {
          const ourSet = new Set(ourMembers);
          return allOurs.filter((m) => m.species && ourSet.has(m.species));
        })();
    const allOpps = opponentsTeam ? teamToCalcMembers(opponentsTeam) : [];
    const oppMap = new Map(allOpps.filter((m) => m.species).map((m) => [m.species!, m]));
    const chosenOpps = oppMembers.map((name) => oppMap.get(name) ?? { species: name });
    stashCalcTeams({ format, attackers: chosenOurs.length ? chosenOurs : allOurs, defenders: chosenOpps });
    navigate("/calc?tab=damage");
  };

  const witnessText = (w: SelectionWitness) => {
    const label = t(`actual.sel.witness.${w.kind}` as never);
    return w.names?.length ? `${label}${lang === "en" ? ": " : "："}${w.names.map((n) => mon(n).label).join(listSep)}` : label;
  };

  return (
    <div className="actual-selection-view">
      {fieldPlan && <FieldPlanView fieldPlan={fieldPlan} mon={mon} />}
      <div className="actual-selection-head">
        <h3>{t("actual.sel.title")}</h3>
        <span className="muted num">
          {t("actual.sel.summary")
            .replace("{matched}", String(matched.length))
            .replace("{total}", String(selection.combos.length))}
        </span>
      </div>
      {selection.legal_pick_complete === false && (
        <p className="notice">{t("actual.sel.undersized").replace("{pick}", String(selection.pick_size))}</p>
      )}
      <div className="actual-sel-filters">
        <label className="actual-sel-check">
          <input type="checkbox" checked={requireNoC0} onChange={(e) => setRequireNoC0(e.target.checked)} />{" "}
          <span>{t("actual.sel.noC0")}</span>
        </label>
        {megaChoices.length > 0 && (
          <label>
            <span>{t("actual.sel.activeMega")}</span>{" "}
            <select value={activeMega} onChange={(e) => setActiveMega(e.target.value)}>
              <option value="">{t("actual.sel.megaAny")}</option>
              <option value="none">{t("actual.sel.megaNone")}</option>
              {megaChoices.map(([form]) => <option key={form} value={form}>{mon(form).label}</option>)}
            </select>
          </label>
        )}
        {(requireNoC0 || mustCover.length > 0 || requireMembers.length > 0 || activeMega) && (
          <button type="button" className="linkish" onClick={() => {
            onFiltersChange(NO_SELECTION_FILTERS);
          }}>{t("actual.sel.reset")}</button>
        )}
      </div>
      {allMembers.length > 0 && (
        <div className="actual-sel-chip-group">
          <span className="muted">{t("actual.sel.requireMember")}:</span>
          {allMembers.map((m) => (
            <button type="button" key={m}
              className={`chip-toggle${requireMembers.includes(m) ? " on" : ""}`}
              onClick={() => toggle(requireMembers, m, setRequireMembers)}>{mon(m).label}</button>
          ))}
        </div>
      )}
      {allOpponents.length > 0 && (() => {
        const q = oppQuery.trim().toLowerCase();
        const filteredOpps = q
          ? allOpponents.filter((o) => o.toLowerCase().includes(q) || mon(o).label.toLowerCase().includes(q))
          : allOpponents;
        const visibleOpps = (showAllOpps || q) ? filteredOpps : filteredOpps.slice(0, 12);
        return (
          <div className="actual-sel-chip-group">
            <span className="muted">{t("actual.sel.mustCover")}:</span>
            {allOpponents.length > 12 && (
              <input type="search" className="actual-sel-search" value={oppQuery}
                onChange={(e) => setOppQuery(e.target.value)}
                placeholder={t("actual.sel.mustCoverSearch")} />
            )}
            {visibleOpps.map((o) => (
              <button type="button" key={o}
                className={`chip-toggle${mustCover.includes(o) ? " on" : ""}`}
                onClick={() => toggle(mustCover, o, setMustCover)}>{mon(o).label}</button>
            ))}
            {!q && filteredOpps.length > 12 && (
              <button type="button" className="linkish" onClick={() => setShowAllOpps((v) => !v)}>
                {showAllOpps ? t("actual.sel.showLessOpps")
                  : t("actual.sel.showMoreOpps").replace("{n}", String(filteredOpps.length))}
              </button>
            )}
          </div>
        );
      })()}
      {matched.length === 0 ? (
        <p className="notice">{t("actual.sel.empty")}</p>
      ) : (
        <div className="actual-sel-combos">
          {matched.map(({ combo, evalResult }) => {
            const dist = combo.check_coverage?.grade_distribution ?? {};
            const isPicked = pm && activeLineupIdx === combo.lineup_index;
            return (
              <div key={combo.lineup_id ?? combo.lineup_index}
                className={`actual-sel-row${isPicked ? " on" : ""}`}
                onClick={pm ? () => setPickedLineup(combo.lineup_index) : undefined}
                role={pm ? "button" : undefined} tabIndex={pm ? 0 : undefined}
                onKeyDown={pm ? (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setPickedLineup(combo.lineup_index); } } : undefined}>
                <div className="actual-sel-members">
                  <span className="muted num">#{combo.lineup_index + 1}</span>
                  {combo.members.map((m) => {
                    const info = mon(m);
                    return (
                      <span key={m} className="actual-duty-mon">
                        <GameImage assetKey={`pokemon:${info.slug}`} role="dense" alt="" className="mini" />
                        <span>{info.label}</span>
                      </span>
                    );
                  })}
                </div>
                <div className="actual-sel-meta">
                  {combo.check_coverage && (
                    <span className="num">C2 {dist.C2 ?? 0} · C1 {dist.C1 ?? 0} · C0 {dist.C0 ?? 0}</span>
                  )}
                  {combo.multiple_mega_brought && (
                    <span className="badge-note">{t("actual.sel.multiMegaWarn")}</span>
                  )}
                  {!combo.multiple_mega_brought && !evalResult.calcVerified && (
                    <span className="badge-note">{t("actual.sel.unverifiedWarn")}</span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {pm && activePmRow && (
        <section className="actual-preview-drilldown">
          <h4>{t("actual.sel.previewTitle")}: {activePmRow.members.map((m) => mon(m).label).join(" + ")}</h4>
          {!pm.opponent_legal_pick_complete && (
            <p className="muted">{t("actual.sel.previewPartialOpp").replace("{pick}", String(selection.pick_size))}</p>
          )}
          <div className="actual-preview-cards">
            {activePmRow.cells.map((cell) => {
              const ourDist = cell.our_grade_distribution ?? {};
              const revDist = cell.reverse_grade_distribution ?? {};
              const comboObj = selection.combos.find((c) => c.lineup_index === activePmRow.lineup_index);
              const cellVerified = cell.calculation_verified ?? activePmRow.calculation_verified ?? !(comboObj?.multiple_mega_brought);
              return (
                <article key={cell.opponent_group_index} className="actual-preview-card">
                  <header className="actual-preview-card-head">
                    <strong>{cell.opponents.map((o) => mon(o).label).join(" + ")}</strong>
                    <button type="button" className="linkish"
                      onClick={() => sendLineupToCalc(activePmRow.members, cell.opponents, activePmRow.member_slots ?? comboObj?.member_slots)}>
                      {t("actual.sel.sendCalc")}
                    </button>
                  </header>
                  {!cellVerified && (
                    <p className="badge-note">{t("actual.sel.multiMegaWarn")}</p>
                  )}
                  <div className="actual-preview-pair">
                    <div>
                      <span className="muted">{t("actual.sel.ourSide")}:</span>{" "}
                      <span className={`diag-grade diag-grade-${cell.our_observed_floor ?? "unknown"}`}>
                        {cell.our_observed_floor ?? "?"}
                      </span>{" "}
                      <span className="num muted">C2 {ourDist.C2 ?? 0} · C1 {ourDist.C1 ?? 0} · C0 {ourDist.C0 ?? 0}</span>
                      {cell.witness_variant_ids.length > 0 && (
                        <div className="muted small" title={cell.witness_variant_ids.map(labels.variant).join("\n")}>
                          {t("actual.sel.witnessVariants")}: {bySpecies(cell.witness_variant_ids)}
                        </div>
                      )}
                    </div>
                    <div>
                      <span className="muted">{t("actual.sel.theirSide")}:</span>{" "}
                      <span className="num">C2 {revDist.C2 ?? 0} · C1 {revDist.C1 ?? 0} · C0 {revDist.C0 ?? 0}</span>
                      {!cell.reverse_complete && (
                        <span className="badge-note"> {t("actual.sel.revUnknown")}</span>
                      )}
                      {cell.reverse_c2_threats.length > 0 && (
                        <div className="muted small" title={cell.reverse_c2_threats.map((th) =>
                          `${mon(th.member).label} ← ${th.by.map((b) => (b.variant_id ? labels.variant(b.variant_id) : b.opponent ?? "?")).join(" / ")}`,
                        ).join("\n")}>
                          {t("actual.sel.revC2Threats")}:{" "}
                          {cell.reverse_c2_threats.map((th) =>
                            `${mon(th.member).label} ← ${bySpecies(th.by.map((b) => b.variant_id ?? b.opponent ?? "?"))}`,
                          ).join("; ")}
                        </div>
                      )}
                      {cell.reverse_unknown_members.length > 0 && (
                        <div className="muted small">
                          {t("actual.sel.revUnknownMembers")}: {cell.reverse_unknown_members.map((m) => mon(m).label).join(", ")}
                        </div>
                      )}
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        </section>
      )}

      {excluded.length > 0 && (
        <details className="actual-sel-excluded">
          <summary>{t("actual.sel.excluded").replace("{n}", String(excluded.length))}</summary>
          <ul>
            {excluded.map(({ combo, evalResult }) => (
              <li key={combo.lineup_id ?? combo.lineup_index}>
                <strong>{combo.members.map((m) => mon(m).label).join(" + ")}</strong>
                {" — "}
                <span className="muted">{evalResult.witnesses.map(witnessText).join(" · ")}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/** Same markup as the reference grids' DetailMon (sprite + localized name in one hover chip), so a
 * cell inspector looks the same wherever it was opened. */
function DetailMon({ name, lang, build }: { name: string; lang: string; build: InspectorBuild }) {
  const dex = useDexByName();
  const row = dex.get(name);
  return (
    <InspectorMon build={build}>
      <span className="prose-mon">
        <GameImage assetKey={`pokemon:${row?.slug ?? slugify(name)}`} role="dense" alt=""
                   className="prose-mon-img" />
        {row ? displayName(row, lang as Parameters<typeof displayName>[1]) : name}
      </span>
    </InspectorMon>
  );
}

/** An actual-battery damage fact in the inspector's shape.
 *
 * The skill emits snake_case; `damageText.ko` reads camelCase, so `chance_pct` silently never
 * reached it and every uncertain kill lost its percentage. It also prefers the engine's
 * recovery-aware verdict over the static rolls: Leftovers turns a static 2HKO into an 87.5%
 * chance, and the grade is computed from that number — labelling the same cell 确2 contradicted it.
 */
function actualDamage(fact: ActualDamageFactDto | null | undefined,
                      t: (k: never) => string): InspectorDamage | null {
  if (!fact) return null;
  const rich = fact.ko_chance;
  const g = fact.ko_guaranteed, p = fact.ko_possible;
  const staticGuaranteed = g != null && (p == null || g === p);
  const ko = rich
    ? { text: rich.text, n: rich.n ?? p ?? g, guaranteed: rich.guaranteed ?? staticGuaranteed,
        chancePct: rich.chance_pct }
    : { text: fact.ko, n: staticGuaranteed ? g : (p ?? g), guaranteed: staticGuaranteed };
  const caveats = fact.ko_exact === false ? [t("matchup.staticApprox" as never)] : [];
  return { move: fact.move, minPercent: fact.min_percent, maxPercent: fact.max_percent,
           ko, caveats };
}

/** The member's own registered set, in the shape the shared build card renders. */
function sourceAsSet(source: TeamMemberish | null | undefined,
                     row: { member_run_form?: string | null; member: string }): OppSetDto | undefined {
  if (!source) return undefined;
  return {
    species: row.member, runForm: row.member_run_form ?? null,
    ability: source.ability ?? null, item: source.item ?? null, nature: source.nature ?? null,
    moves: (source.moves ?? []).filter(Boolean),
    sps: (source.spread ?? null) as Record<string, number> | null,
  };
}

function koTurns(fact: ActualDamageFactDto | null): { turns: number | null; certain: boolean } {
  if (!fact) return { turns: null, certain: false };
  // Prefer the recovery-aware verdict over the static rolls. A defender holding Leftovers can turn
  // a static 2HKO into an 87.5% chance, and the check grade already treats that kill as uncertain —
  // labelling the same cell 确2 made the two tables contradict each other.
  const chance = (fact as { ko_chance?: { n?: number; guaranteed?: boolean } }).ko_chance;
  if (chance && (chance.guaranteed != null || chance.n != null)) {
    return { turns: chance.n ?? fact.ko_possible ?? null, certain: chance.guaranteed === true };
  }
  const guaranteed = fact.ko_guaranteed ?? null;
  const possible = fact.ko_possible ?? null;
  const certain = guaranteed != null && (possible == null || possible === guaranteed);
  return { turns: certain ? guaranteed : possible, certain };
}

export const ActualResult = memo(function ActualResult({ response, format, sourceTeam, initialView, recordId, snapshot, conditions }: {
  response: ActualMatchupResponseDto; format: FormatId; sourceTeam: unknown; initialView?: ResultView;
  recordId?: string; snapshot?: AssistSnapshot; conditions?: Record<string, unknown>;
}) {
  const t = useMatchupT();
  const sharedT = useSharedT();
  const { lang } = useLang();
  const navigate = useNavigate();
  const dex = useDexByName();
  const opp = useOppSets(format);
  const sets = opp.status === "ready" ? opp.data.sets : undefined;
  const hasSelection = !!response.selection && response.selection.combos.length > 0;
  const [view, setView] = useState<ResultView>(() =>
    (initialView === "selection" || Boolean(response.fieldPlan)) && hasSelection
      ? "selection"
      : initialView === "check" ? "check" : "ko",
  );
  useEffect(() => {
    if (view === "selection" && !hasSelection) setView("ko");
  }, [view, hasSelection]);
  // Which side is ATTACKING. Both directions are already computed per cell (`offense` = ours,
  // `incoming` = theirs), so this is a pure re-read — no second request, no second table. A second
  // table would also be the wrong shape here: sources are few and targets many, so the transpose
  // is very tall and very narrow.
  const [dir, setDir] = useState<"out" | "in">("out");
  const history = useCellHistory<{ sourceId: string; cellId: string; view: ResultView; dir: "out" | "in" }>(response, actualCellKey);
  const selected = history.selected;
  const selectCell = (sourceId: string, cellId: string) => history.append({ sourceId, cellId, view, dir });
  // Which BUILD each opponent column is read as, keyed by dex slug — same model as the reference
  // grids. A ranked opponent expands into one cell per real build; showing them as adjacent columns
  // made the table several times wider and buried the species, so one species is one column and the
  // head switches which of its builds that column shows.
  const [colPicks, setColPicks] = useState<Record<string, string>>({});
  const [openCol, setOpenCol] = useState<string | null>(null);
  const result = response.result;
  const targets = result.members[0]?.cells ?? [];
  const byTarget = useMemo(() => new Map(result.members.map((row) =>
    [row.source_id, new Map(row.cells.map((c) => [c.target_id, c]))])), [result]);
  // One column per SPECIES; its builds become the head's switchable options. Order follows the
  // backend's usage-rank order of first appearance.
  const columns = useMemo(() => {
    const roster = new Map((opp.status === "ready" ? opp.data.species : []).map((r) => [r.slug, r]));
    const at = new Map<string, number>();
    const out: { slug: string; row: SpeciesRowDto; cells: ActualMatchupCellDto[] }[] = [];
    for (const target of targets) {
      const dexRow = dex.get(target.opponent);
      const slug = dexRow?.slug ?? slugify(target.opponent);
      const seen = at.get(slug);
      if (seen != null) { out[seen]!.cells.push(target); continue; }
      at.set(slug, out.length);
      const base = roster.get(slug);
      out.push({
        slug, cells: [target],
        row: base ?? {
          rank: target.usage_rank ?? null, slug, name: target.opponent,
          nameZh: dexRow?.nameZh, nameJa: dexRow?.nameJa, realTeamBacked: false,
        },
      });
    }
    // Offer only the builds this battery actually computed — the cache may know builds that were
    // never run here, and a head listing one would switch the column to an empty cell.
    // Both sides use the skill's lossless canonical variant id unchanged.
    return out.map((c) => {
      const known = new Map((roster.get(c.slug)?.variants ?? []).map((v) => [v.key, v]));
      const variants = c.cells.map((cell) => {
        const key = variantKey(cell, c.slug);
        return known.get(key) ?? {
          key, isModal: cell.opponent_is_modal ?? c.cells.length === 1,
          item: cell.opponent_cluster?.item ?? null,
          ability: cell.opponent_cluster?.ability ?? null,
          runForm: cell.opponent_run_form ?? undefined,
          coverage: null,
        };
      });
      return { ...c, row: { ...c.row, variants } };
    });
  }, [targets, opp, dex]);

  const selectedTarget = selected ? result.members.find((row) => row.source_id === selected.sourceId)
    ?.cells.find((cell) => cell.cell_id === selected.cellId)?.target_id : undefined;

  const [selFilters, setSelFilters] = useState<SelectionFilters>(NO_SELECTION_FILTERS);
  useEffect(() => { setSelFilters(NO_SELECTION_FILTERS); }, [response]);

  const activeBringFilters = useMemo(
    () => (response.selection ? summarizeSelectionFilters(response.selection.combos, selFilters) : undefined),
    [response.selection, selFilters],
  );

  const effectiveFieldPlan = useMemo(
    () => filterFieldPlanForCombos(
      response.fieldPlan,
      response.selection,
      result.members,
      activeBringFilters?.passedIndices ? new Set(activeBringFilters.passedIndices) : null,
    ),
    [response.fieldPlan, response.selection, result.members, activeBringFilters],
  );

  const printSheetUrl = useMemo(() => {
    if (!recordId) return null;
    const qs = selectionFiltersToParams(selFilters).toString();
    return qs ? `/sheet/matchup/${recordId}?${qs}` : `/sheet/matchup/${recordId}`;
  }, [recordId, selFilters]);

  const mon = (name: string) => {
    const row = dex.get(name);
    return { row, slug: row?.slug ?? slugify(name), label: row ? displayName(row, lang) : name };
  };
  return <section className="actual-results" aria-live="polite">
    <div className="actual-results-head">
      <div><span className="eyebrow">{t("actual.resultEyebrow")}</span><h2>{t("actual.resultTitle")}</h2>
        <p>{response.fieldPlan
          ? t("actual.resultScopeFieldPool")
              .replace("{sources}", String(result.source_count))
              .replace("{name}", String(response.fieldPlan.bucket_name ?? "Field Bucket"))
              .replace("{targets}", String(result.target_count))
          : t(response.opponents ? "actual.resultScopeRoster" : "actual.resultScope")
              .replace("{sources}", String(result.source_count))
              .replace("{targets}", String(result.top_k))}</p></div>
      <div className="actual-result-tools">
        <span className={`actual-complete ${result.coverage.complete ? "ok" : "warn"}`}>
          {result.coverage.complete ? "✓" : "!"} {t(result.coverage.complete ? "actual.complete" : "actual.partial")}</span>
        <button type="button" className="second-btn" onClick={() => {
          const sheet = buildMatchupSheet(response, snapshot, { conditions, activeFilters: activeBringFilters });
          saveMarkdown(renderBringSheetMarkdown(sheet, lang), `bring-sheet_matchup_${format}_${sheet.inputDigest.slice(0, 8)}.md`);
        }}>{sharedT("sheet.download")}</button>
        {printSheetUrl && (
          <button type="button" className="ghost-btn" onClick={() => navigate(printSheetUrl)}>
            {sharedT("sheet.print")}
          </button>
        )}
        <SegmentedControl<ResultView> kind="radio" value={view} onChange={setView} ariaLabel={t("actual.resultView")} className="seg"
          items={[
            { id: "ko", label: t("matchup.ko") },
            { id: "check", label: t("matchup.check") },
            ...(hasSelection ? [{ id: "selection" as const, label: t("matchup.selection") }] : []),
          ]} />
      </div>
    </div>
    {view === "selection" && response.selection ? (
      <SelectionView selection={response.selection} fieldPlan={effectiveFieldPlan} format={format} sourceTeam={sourceTeam}
        opponentsTeam={response.opponents} mon={mon} filters={selFilters} onFiltersChange={setSelFilters} />
    ) : <>
    <div className="matchup-scroll actual-grid-scroll"><table className="matchup-grid actual-grid">
      {/* A check GRADE already folds both directions in (C2 = survives the switch-in AND kills), so
        * the direction toggle belongs to the KO view only. Layout stays members-as-rows in both
        * directions: a real transpose would be very tall and very narrow (few sources, many targets),
        * so only the damage fact being read changes. */}
      <thead><tr><th className="corner corner-swap">
        {/* Applies to BOTH views: on KO it picks which damage fact to read, on the check view it
          * reads the reverse grade (can the opponent answer US) — two different, both-valid
          * readings. Layout stays members-as-rows either way; a real transpose here would be very
          * tall and very narrow (few sources, many targets). */}
        <button type="button" className="dir-swap"
                onClick={() => { setDir((d) => d === "out" ? "in" : "out"); }}
                title={t("actual.swapHint")} aria-label={t("actual.swap")}>
          <span className="dir-side">{t(dir === "out" ? "matchup.member" : "matchup.opponent")}</span>
          <span className="dir-arrow" aria-hidden>⇄</span>
          <span className="dir-side">{t(dir === "out" ? "matchup.opponent" : "matchup.member")}</span>
        </button>
      </th>
        {columns.map((col) => <ColHead selected={!!selected && col.cells.some((cell) => cell.target_id === selectedTarget)} key={col.slug} s={col.row} lang={lang} picks={colPicks}
          sets={sets} setsBusy={opp.status === "loading"}
          open={openCol === col.slug}
          onToggle={() => setOpenCol((k) => (k === col.slug ? null : col.slug))}
          onClose={() => setOpenCol(null)}
          onPick={(key) => { setColPicks((m) => ({ ...m, [col.slug]: key })); }} />)}
      </tr></thead>
      <tbody>{result.members.map((row) => { const info = mon(row.member_run_form ?? row.member); return <tr key={row.source_id}>
        <th className={`row-head${selected?.sourceId === row.source_id ? " axis-selected" : ""}`} title={row.member_run_form ? `${row.member} → ${info.label}` : info.label}><span className="row-head-inner">
          <GameImage assetKey={`pokemon:${info.slug}`} role="dense" alt="" className="mini" />
          {/* No MEGA badge: the battery substitutes the Mega form silently, so `info.label` ALREADY
            * names it. Badging it again is a marker the reference grids don't carry. */}
          <span className="nm">{info.label}</span>
          </span></th>
        {columns.map((col) => {
          // Read the build this column is switched to, then index BY TARGET, never by array
          // position: the column set comes from members[0], so a row missing one cell (an
          // uncomputable pair) used to shift every later cell one column left and silently
          // mislabel the whole rest of that row.
          const key = activeKey(col.row, colPicks);
          const target = col.cells.find((c) => variantKey(c, col.slug) === key) ?? col.cells[0];
          const item = target && byTarget.get(row.source_id)?.get(target.target_id);
          if (!item) return <td key={col.slug} className="ko-none" />;
          const on = selected?.cellId === item.cell_id && selected.sourceId === row.source_id;
          const activeCheck = dir === "in" ? item.reverse_check : item.check;
          const grade = activeCheck?.grade;
          const wall = grade === "C0" && activeCheck?.c0_kind === "wall_no_ko";
          const contested = !!activeCheck?.contested;
          // Both directions are computed per cell; the swap only chooses which one to read.
          const dmg = dir === "in" ? item.incoming : item.offense;
          const ko = koTurns(dmg);
          const tone = koTone(ko.turns, ko.certain, dmg?.max_percent ?? null);
          const label = view === "check" ? grade ?? "" : ko.turns == null ? "" : ko.certain
            ? lang === "en" ? String(ko.turns) : lang === "ja" ? `確${ko.turns}` : `确${ko.turns}`
            : lang === "en" ? `~${ko.turns}` : `乱${ko.turns}`;
          const cls = view === "check" ? (grade ? `grade-${grade}` : "ko-none") : `ko-${tone}`;
          return <td key={col.slug}
            className={`${cls}${view === "check" && wall ? " wall" : ""}${view === "check" && contested ? " contested" : ""}${on ? " on" : ""}`}
            title={view === "check" && contested ? t("matchup.contested") : undefined}
            role="button" tabIndex={0}
            aria-pressed={on} onClick={() => selectCell(row.source_id, item.cell_id)}
            onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") {
              e.preventDefault(); selectCell(row.source_id, item.cell_id);
            } }}>{label}</td>;
        })}</tr>; })}</tbody>
    </table></div>
    <InspectorToolbar onClear={history.clear} empty={!history.entries.length}>
    {view === "check" ? <div className="legend"><span className="chip grade-C2">C2</span><span className="muted">{t("matchup.c2")}</span>
      <span className="chip grade-C1">C1</span><span className="muted">{t("matchup.c1")}</span>
      <span className="chip grade-C0">C0</span><span className="muted">{t("matchup.c0")}</span></div>
      : <div className="legend"><span className="muted">{t("matchup.koLegend")}:</span>{["ohkoG", "2hko", "3hko", "4hko", "slow"].map((tone, i) =>
        <span key={tone} className={`chip ko-${tone}`}>{i === 0 ? "OHKO" : i === 4 ? "5+" : `${i + 1}HKO`}</span>)}</div>}
    </InspectorToolbar>
    {response.slotDuty && response.slotDuty.members.length > 0 && (
      <details className="actual-duty-box">
        <summary>
          <strong>{t("actual.slotDuty.title")}</strong>{" "}
          <span className="muted num">
            {t("actual.slotDuty.denom")
              .replace("{considered}", String(response.slotDuty.opponentsConsidered))
              .replace("{total}", String(response.slotDuty.opponentsTotal))}
          </span>
        </summary>
        <div className="actual-duty-list">
          {response.slotDuty.members.map((dm) => {
            const info = mon(dm.runForm ?? dm.species);
            return (
              <div key={`${dm.slot}-${dm.species}`} className="actual-duty-row">
                <span className="actual-duty-mon">
                  <GameImage assetKey={`pokemon:${info.slug}`} role="dense" alt="" className="mini" />
                  <span>{info.label}</span>
                </span>
                <span>
                  {dm.unassigned ? (
                    <span className="muted">{t("actual.slotDuty.unassigned")}</span>
                  ) : (
                    <>
                      {dm.essentialCount > 0 && (
                        <span className="badge-ok">
                          {t("actual.slotDuty.essential").replace("{n}", String(dm.essentialCount))}
                        </span>
                      )}
                      {dm.essentialCount > 0 && dm.eligibleCount > 0 ? " " : ""}
                      {dm.eligibleCount > 0 && (
                        <span className="badge-note">
                          {t("actual.slotDuty.eligible").replace("{n}", String(dm.eligibleCount))}
                        </span>
                      )}
                      {dm.essentialCount === 0 && dm.eligibleCount === 0 && <span className="muted">—</span>}
                    </>
                  )}
                </span>
              </div>
            );
          })}
        </div>
        <p className="muted">{t("actual.slotDuty.note").replace("{pick}", String(response.slotDuty.pickSize))}</p>
      </details>
    )}
    <div className="matchup-details">{history.entries.map(({ id, value: selected }) => {
      const { view, dir } = selected;
      const selectedRow = result.members.find((row) => row.source_id === selected.sourceId);
      const cell = selectedRow?.cells.find((item) => item.cell_id === selected.cellId) ?? null;
      // Keep the reading captured by this click, even if the table direction later changes.
      const detailCheck = cell ? (dir === "in" ? cell.reverse_check : cell.check) : null;
      const source = selectedRow ? readTeamMembers(sourceTeam)[selectedRow.source_index] : null;
      const selectedMemberName = selectedRow?.member_run_form ?? selectedRow?.member;
      if (!cell || !selectedRow) return null;
      const ours = mon(selectedMemberName!), theirs = mon(cell.opponent);
      const targetKey = variantKey(cell, theirs.slug);
      const targetSet = sets?.[targetKey];
      const sourceSet = sourceAsSet(source, selectedRow);
      const targetSpecies = columns.find((column) => column.slug === theirs.slug)?.row;
      const rawTargetIndex = targetSpecies?.variants?.findIndex(
        (variant) => variant.key === targetKey,
      ) ?? -1;
      const targetIndex = Math.max(0, rawTargetIndex);
      const targetVariant = rawTargetIndex >= 0
        ? targetSpecies?.variants?.[rawTargetIndex] : undefined;
      const builds: InspectorBuild[] = [
        {
          label: ours.label,
          option: sourceSet ? {
            key: "custom:" + selectedRow.source_id,
            source: "custom",
            coverage: null,
            isModal: true,
            set: sourceSet,
          } : null,
        },
        {
          label: theirs.label,
          index: targetIndex,
          option: targetSet ? {
            key: targetKey,
            source: "aggregate",
            coverage: targetVariant?.coverage ?? targetSet.coverage ?? null,
            isModal: targetVariant?.isModal ?? targetSet.isModal ?? false,
            set: targetSet,
            labelIndex: targetIndex,
          } : null,
        },
      ];
      const dirs = [
        { label: t("matchup.ourKo"), damage: actualDamage(cell.offense, t) },
        { label: t("matchup.incoming"), damage: actualDamage(cell.incoming, t) },
      ];
      return (
        <CellInspector
          key={id} onRemove={() => history.remove(id)}
          panelRef={id === history.activeId ? history.panelRef : undefined}
          head={<><DetailMon name={selectedMemberName!} lang={lang} build={builds[0]!} />
                 <span>{t("matchup.vs")}</span>
                 <DetailMon name={cell.opponent} lang={lang} build={builds[1]!} /></>}
          grade={view === "check" ? detailCheck?.grade ?? null : null}
          gradeFacts={view === "check" ? ([
            detailCheck?.c0_kind === "wall_no_ko"
              ? <>· {t("matchup.c0Kind.wall_no_ko")}</> : null,
            detailCheck?.contested ? <>· {t("matchup.resolvability.contested")}</> : null,
          ].filter(Boolean) as ReactNode[]) : undefined}
          directions={dirs}
          speed={{ mine: cell.speed.member, theirs: cell.speed.opponent,
            fasterName: cell.speed.faster === "member" ? ours.label
              : cell.speed.faster === "opponent" ? theirs.label : null }}
          builds={builds}
          calculate={
            <button type="button" className="second-btn md-verify" onClick={() => {
                  const ourSet = { slug: ours.slug,
                    ...(source?.ability && !selectedRow.member_run_form ? { ability: source.ability } : {}),
                    ...(source?.item ? { item: source.item } : {}),
                    ...(source?.nature ? { nature: source.nature } : {}),
                    ...(source?.spread ? { sps: source.spread } : {}) };
                  const theirSet = { slug: theirs.slug,
                    ...(targetSet?.ability ? { ability: targetSet.ability } : {}),
                    ...(targetSet?.item ? { item: targetSet.item } : {}),
                    ...(targetSet?.nature ? { nature: targetSet.nature } : {}),
                    ...(targetSet?.sps ? { sps: targetSet.sps } : {}) };
                  const incoming = cell.incoming;
                  stashDamageFill(dir === "in"
                    ? { format, attackerSlug: theirs.slug, attacker: theirSet, defender: ourSet,
                        ...(incoming?.move ? { move: incoming.move } : {}) }
                    : { format, attackerSlug: ours.slug, attacker: ourSet, defender: theirSet,
                        ...(cell.offense?.move ? { move: cell.offense.move } : {}) });
                  navigate("/calc?tab=damage");
                }}>{t("matchup.calculate")}</button>
          }
        />
      );
    })}</div>
    </>}
  </section>;
});
