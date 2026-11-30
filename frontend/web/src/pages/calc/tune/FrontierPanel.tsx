/** 66-SP Speed-Conditioned Decomposable Pareto Frontier & Flip Ledger panel (P1).
 *
 * Calls `adapter.tuneFrontier()` (capability-gated by `team.tune`), renders semantically labelled
 * Pareto representatives (no composite score / no single optimal spread), optional parallel
 * scenario envelopes (dual-Mega un-Mega, self-weather/terrain), subsidiary nature branches with
 * explicit opportunity costs, and expandable per-entry verifiable Flip Ledgers. */
import type {
  FlipLedgerDto, FrontierRepresentativeDto, FrontierScenarioResultDto, NatureDto,
  TuneFrontierConditionsDto, TuneFrontierRequestDto, TuneFrontierResultDto,
} from "@pokemon-champions/protocol";
import { STAT_KEYS } from "@pokemon-champions/protocol";
import { useMemo, useState } from "react";
import { useAbilitiesByName, useItemsByName } from "../../../hooks.ts";
import { displayName, useLang, type Lang } from "../../../i18n.ts";
import { natureLabel } from "../../../lib/buildLabels.ts";
import { HttpError, type DexIndexEntry, type RuntimeAdapter } from "../../../runtime/adapter.ts";
import type { FieldState, MonState } from "../duel/state.ts";
import { optionalCalcKey, useCalcT, type CalcMsgKey } from "../messages.ts";
import {
  flipLedgerSummary, frontierSpreadToMonSps,
  type GoalTarget, type Hits, type Spread,
} from "./model.ts";
import "./styles.frontier.css";

const TOP_K_OPTIONS = [8, 15, 20] as const;

const STAT_KEY_MSG: Record<string, CalcMsgKey> = {
  hp: "stat.hp", atk: "stat.atk", def: "stat.def", spa: "stat.spa", spd: "stat.spd", spe: "stat.spe",
};

function sameSpread(a: Spread, b: Spread): boolean {
  return STAT_KEYS.every((k) => (a[k] ?? 0) === (b[k] ?? 0));
}

function fmtDelta(n: number): string {
  return n > 0 ? `+${n}` : n < 0 ? `${n}` : "±0";
}

function formatScenarioLabel(
  sc: FrontierScenarioResultDto,
  dexByName: Map<string, DexIndexEntry>,
  lang: Lang,
  t: (k: CalcMsgKey) => string,
): string {
  const params = sc.params ?? {};
  const mon = (name: unknown) => {
    const raw = typeof name === "string" ? name : "";
    const entry = dexByName.get(raw);
    return entry ? displayName(entry, lang) : raw;
  };
  if (sc.kind === "dual_mega_unmega") {
    return t("tune.frontier.scenario.dual_mega_unmega")
      .replace("{base}", mon(params.base_form ?? sc.member_form));
  }
  if (sc.kind === "team_weather") {
    const w = String(params.weather ?? "").toLowerCase();
    const wKey = optionalCalcKey(`tune.frontier.weather.${w}`);
    return t("tune.frontier.scenario.team_weather")
      .replace("{weather}", wKey ? t(wKey) : w)
      .replace("{setter}", mon(params.setter));
  }
  if (sc.kind === "team_terrain") {
    const tr = String(params.terrain ?? "").toLowerCase();
    const tKey = optionalCalcKey(`tune.frontier.terrain.${tr}`);
    return t("tune.frontier.scenario.team_terrain")
      .replace("{terrain}", tKey ? t(tKey) : tr)
      .replace("{setter}", mon(params.setter));
  }
  return sc.label;
}

function formatOppSetBrief(
  oppSet: { item?: string | null; ability?: string | null; nature?: string | null } | undefined,
  itemLabelOf: (name: string) => string,
  abilityLabelOf: (name: string) => string,
  natureLabelOf: (name: string) => string,
): string {
  if (!oppSet) return "";
  const parts: string[] = [];
  if (oppSet.item) parts.push(itemLabelOf(oppSet.item));
  if (oppSet.ability) parts.push(abilityLabelOf(oppSet.ability));
  if (oppSet.nature) parts.push(natureLabelOf(oppSet.nature));
  return parts.join(" · ");
}

function FlipLedgerView({
  ledger, dexByName, moveLabelOf, itemLabelOf, abilityLabelOf, natureLabelOf,
}: {
  ledger: FlipLedgerDto;
  dexByName: Map<string, DexIndexEntry>;
  moveLabelOf: (move: string) => string;
  itemLabelOf: (item: string) => string;
  abilityLabelOf: (ability: string) => string;
  natureLabelOf: (nature: string) => string;
}) {
  const t = useCalcT();
  const { lang } = useLang();
  const counts = flipLedgerSummary(ledger);

  const monLabel = (name: string) => {
    const entry = dexByName.get(name);
    return entry ? displayName(entry, lang) : name;
  };
  const caveatLabel = (kind: string) => {
    const key = optionalCalcKey(`tune.frontier.caveat.${kind}`);
    return key ? t(key) : kind.replace(/_/g, " ");
  };
  const orderLabel = (order: string) => {
    const key = optionalCalcKey(`tune.frontier.order.${order}`);
    return key ? t(key) : order;
  };

  if (counts.total === 0) {
    return <div className="tw-note">{t("tune.frontier.noChanges")}</div>;
  }

  return (
    <div className="tw-flip-ledger">
      {(["gained_survive", "lost_survive"] as const).map((bucket) => {
        const items = ledger[bucket];
        if (!items.length) return null;
        const pos = bucket === "gained_survive";
        return (
          <div key={bucket} className="tw-flip-group">
            <div className={`tw-flip-group-title ${pos ? "pos" : "neg"}`}>
              {t(pos ? "tune.frontier.gainedSurvive" : "tune.frontier.lostSurvive")} ({items.length})
            </div>
            {items.map((item, idx) => {
              const setBrief = formatOppSetBrief(item.opponent_set, itemLabelOf, abilityLabelOf, natureLabelOf);
              return (
                <div key={`${item.variant_id}:${item.move}:${idx}`} className="tw-flip-row">
                  <span className="tw-flip-main">
                    <b>{monLabel(item.opponent)}</b>
                    {setBrief && <span className="muted">({setBrief})</span>}
                    <span>· {moveLabelOf(item.move)}</span>
                    {item.ko_caveats.map((c, ci) => (
                      <span key={ci} className="tw-flip-caveat" title={t("tune.frontier.rawCaveat")}>
                        {caveatLabel(c.kind)}
                      </span>
                    ))}
                  </span>
                  <span className="num muted">
                    {item.before.min_pct}–{item.before.max_pct}% ({item.before.survive_pct ?? 0}%)
                    {" → "}
                    <b>{item.after.min_pct}–{item.after.max_pct}% ({item.after.survive_pct ?? 0}%)</b>
                  </span>
                </div>
              );
            })}
          </div>
        );
      })}

      {(["gained_ko", "lost_ko"] as const).map((bucket) => {
        const items = ledger[bucket];
        if (!items.length) return null;
        const pos = bucket === "gained_ko";
        return (
          <div key={bucket} className="tw-flip-group">
            <div className={`tw-flip-group-title ${pos ? "pos" : "neg"}`}>
              {t(pos ? "tune.frontier.gainedKo" : "tune.frontier.lostKo")} ({items.length})
            </div>
            {items.map((item, idx) => {
              const setBrief = formatOppSetBrief(item.opponent_set, itemLabelOf, abilityLabelOf, natureLabelOf);
              return (
                <div key={`${item.variant_id}:${item.move}:${idx}`} className="tw-flip-row">
                  <span className="tw-flip-main">
                    <b>{monLabel(item.opponent)}</b>
                    {setBrief && <span className="muted">({setBrief})</span>}
                    <span>· {moveLabelOf(item.move)}</span>
                    {item.ko_caveats.map((c, ci) => (
                      <span key={ci} className="tw-flip-caveat" title={t("tune.frontier.rawCaveat")}>
                        {caveatLabel(c.kind)}
                      </span>
                    ))}
                  </span>
                  <span className="num muted">
                    {item.before.min_pct}–{item.before.max_pct}% ({item.before.ko_pct ?? 0}%)
                    {" → "}
                    <b>{item.after.min_pct}–{item.after.max_pct}% ({item.after.ko_pct ?? 0}%)</b>
                  </span>
                </div>
              );
            })}
          </div>
        );
      })}

      {([
        ["gained_first_action", "pos", "tune.frontier.gainedFirstAction"],
        ["lost_first_action", "neg", "tune.frontier.lostFirstAction"],
        ["speed_ties", "", "tune.frontier.speedTies"],
      ] as const).map(([bucket, tone, titleKey]) => {
        const items = ledger[bucket] ?? [];
        if (!items.length) return null;
        return (
          <div key={bucket} className="tw-flip-group">
            <div className={`tw-flip-group-title ${tone}`}>
              {t(titleKey)} ({items.length})
            </div>
            {items.map((item, idx) => {
              const setBrief = formatOppSetBrief(item.opponent_set, itemLabelOf, abilityLabelOf, natureLabelOf);
              return (
                <div key={`${item.variant_id}:${idx}`} className="tw-flip-row">
                  <span className="tw-flip-main">
                    <b>{monLabel(item.opponent)}</b>
                    {setBrief && <span className="muted">({setBrief})</span>}
                    <span className="num muted">({t("tune.frontier.speedVal").replace("{n}", String(item.opponent_speed ?? "—"))})</span>
                    {item.speed_inverted && <span className="tw-flip-caveat">{t("tune.frontier.trInverted")}</span>}
                    {(bucket === "speed_ties" || item.after_order === "tie" || item.before_order === "tie") && (
                      <span className="tw-flip-caveat">
                        {orderLabel(item.before_order)} → {orderLabel(item.after_order)}
                      </span>
                    )}
                  </span>
                  <span className="num muted">
                    {item.before_speed ?? "—"} → <b>{item.after_speed ?? "—"}</b>
                  </span>
                </div>
              );
            })}
          </div>
        );
      })}
    </div>
  );
}

function RepresentativeCard({
  rep, current, natures, dexByName, moveLabelOf, itemLabelOf, abilityLabelOf, natureLabelOf, koTier, onApply, isNatureBranch,
}: {
  rep: FrontierRepresentativeDto;
  current: MonState | null;
  natures: NatureDto[];
  dexByName: Map<string, DexIndexEntry>;
  moveLabelOf: (move: string) => string;
  itemLabelOf: (item: string) => string;
  abilityLabelOf: (ability: string) => string;
  natureLabelOf: (nature: string) => string;
  koTier: "ohko" | "2hko";
  onApply: (spread: Spread, nature: string) => void;
  isNatureBranch?: boolean;
}) {
  const t = useCalcT();
  const { lang } = useLang();
  const [open, setOpen] = useState(false);

  const spread = frontierSpreadToMonSps(rep.spread);
  const applied = !!current && current.nature === rep.nature && sameSpread(current.sps, spread);
  const counts = flipLedgerSummary(rep.flip_ledger);
  const natureObj = natures.find((n) => n.name === rep.nature);

  const statName = (k: string) => {
    const key = STAT_KEY_MSG[k];
    return key ? t(key) : k.toUpperCase();
  };
  const labelText = (raw: string) => {
    const key = optionalCalcKey(`tune.frontier.label.${raw}`);
    return key ? t(key) : raw.replace(/_/g, " ");
  };

  const nonZero = STAT_KEYS.filter((k) => (rep.spread[k] ?? 0) > 0);
  const koLabel = t(koTier === "2hko" ? "tune.kind.2hko" : "tune.kind.ohko");
  const spSum = rep.species_summary;
  const spDel = rep.species_deltas;

  return (
    <article className={`tw-frontier-card${isNatureBranch ? " nature" : ""}`}>
      <div className="tw-frontier-card-head">
        <div className="tw-frontier-tags">
          {rep.labels.map((lb) => (
            <span key={lb} className="tw-frontier-tag">{labelText(lb)}</span>
          ))}
        </div>
        {applied ? (
          <span className="tw-lane-current">{t("tune.ws.applied")}</span>
        ) : (
          <button type="button" className="ghost-btn tiny" onClick={() => onApply(spread, rep.nature)}>
            {t("tune.ws.apply")}
          </button>
        )}
      </div>

      <div className="tw-frontier-spread num">
        <strong>{natureObj ? natureLabel(natureObj, lang) : rep.nature}</strong>
        <span>
          {nonZero.length
            ? nonZero.map((k) => `${statName(k)} ${rep.spread[k]}`).join(" / ")
            : "0 SP"}
        </span>
        <span className="muted">({rep.total_sp}/66 SP · {t("tune.frontier.speedVal").replace("{n}", String(rep.speed ?? "—"))})</span>
      </div>

      <div className="tw-frontier-metrics num">
        <span className="tw-frontier-metric">
          {t("tune.frontier.survive")} <b>{rep.survive_count}/{rep.survive_total}</b>{" "}
          <span className={`tw-frontier-delta${rep.deltas.survive > 0 ? " pos" : rep.deltas.survive < 0 ? " neg" : ""}`}>
            ({fmtDelta(rep.deltas.survive)})
          </span>
        </span>
        <span className="tw-frontier-metric">
          {koLabel} <b>{rep.ko_count}/{rep.ko_total}</b>{" "}
          <span className={`tw-frontier-delta${rep.deltas.ko > 0 ? " pos" : rep.deltas.ko < 0 ? " neg" : ""}`}>
            ({fmtDelta(rep.deltas.ko)})
          </span>
        </span>
        <span className="tw-frontier-metric">
          {t("tune.frontier.actFirst")} <b>{rep.outspeed_count}/{rep.outspeed_total}</b>{" "}
          <span className={`tw-frontier-delta${rep.deltas.outspeed > 0 ? " pos" : rep.deltas.outspeed < 0 ? " neg" : ""}`}>
            ({fmtDelta(rep.deltas.outspeed)})
          </span>
        </span>
      </div>

      {spSum && (
        <div className="tw-frontier-metrics muted num">
          <span>{t("tune.frontier.speciesShort")}:</span>
          <span>
            {t("tune.frontier.survive")} {spSum.survive_count}/{spSum.survive_total}
            {spDel ? ` (${fmtDelta(spDel.survive)})` : ""}
          </span>
          <span>
            · {koLabel} {spSum.ko_count}/{spSum.ko_total}
            {spDel ? ` (${fmtDelta(spDel.ko)})` : ""}
          </span>
          <span>
            · {t("tune.frontier.actFirst")} {spSum.outspeed_count}/{spSum.outspeed_total}
            {spDel ? ` (${fmtDelta(spDel.outspeed)})` : ""}
          </span>
        </div>
      )}

      {rep.scenario_results && rep.scenario_results.length > 0 && (
        <div className="tw-frontier-scenarios">
          {rep.scenario_results.map((sc) => (
            <span key={sc.scenario_id} className="tw-frontier-sc-pill num">
              {formatScenarioLabel(sc, dexByName, lang, t)}: {t("tune.frontier.survive")} {sc.survive_count}/{sc.survive_total} ({fmtDelta(sc.deltas.survive)})
              {" · "}{koLabel} {sc.ko_count}/{sc.ko_total} ({fmtDelta(sc.deltas.ko)})
            </span>
          ))}
        </div>
      )}

      <div className="tw-frontier-flip-badges">
        {counts.gainedSurvive > 0 && <span className="tw-flip-badge pos">+{counts.gainedSurvive} {t("tune.frontier.survive")}</span>}
        {counts.lostSurvive > 0 && <span className="tw-flip-badge neg">-{counts.lostSurvive} {t("tune.frontier.survive")}</span>}
        {counts.gainedKo > 0 && <span className="tw-flip-badge pos">+{counts.gainedKo} {koLabel}</span>}
        {counts.lostKo > 0 && <span className="tw-flip-badge neg">-{counts.lostKo} {koLabel}</span>}
        {counts.gainedFirstAction > 0 && <span className="tw-flip-badge pos">+{counts.gainedFirstAction} {t("tune.frontier.actFirst")}</span>}
        {counts.lostFirstAction > 0 && <span className="tw-flip-badge neg">-{counts.lostFirstAction} {t("tune.frontier.actFirst")}</span>}
        {counts.speedTies > 0 && <span className="tw-flip-badge">{counts.speedTies} {t("tune.frontier.speedTie")}</span>}
        <button type="button" className="tw-more" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          {open ? "▾" : "▸"} {t("tune.frontier.flipLedger")} ({counts.total})
        </button>
      </div>

      {open && (
        <FlipLedgerView
          ledger={rep.flip_ledger}
          dexByName={dexByName}
          moveLabelOf={moveLabelOf}
          itemLabelOf={itemLabelOf}
          abilityLabelOf={abilityLabelOf}
          natureLabelOf={natureLabelOf}
        />
      )}
    </article>
  );
}

export function FrontierPanel({
  adapter, available, teams, mine, field, hits, target, dex, natures, moveLabelOf, onApply,
}: {
  adapter: RuntimeAdapter;
  available: boolean;
  teams: { a: MonState[]; b: MonState[] };
  mine: MonState;
  field: FieldState;
  hits: Hits;
  target: GoalTarget;
  dex: DexIndexEntry[];
  natures: NatureDto[];
  moveLabelOf: (move: string) => string;
  onApply: (mineId: string, spread: Spread, nature: string) => void;
}) {
  const t = useCalcT();
  const { lang } = useLang();
  const itemVocab = useItemsByName();
  const abilityVocab = useAbilitiesByName();
  const [poolMode, setPoolMode] = useState<"meta" | "roster">("meta");
  const [topK, setTopK] = useState<number>(15);
  const [koTier, setKoTier] = useState<"ohko" | "2hko">("ohko");
  const [anchorCurrentSpeed, setAnchorCurrentSpeed] = useState(false);
  const [includeNatures, setIncludeNatures] = useState(false);
  const [includeMulti, setIncludeMulti] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<TuneFrontierResultDto | null>(null);
  const [openBranch, setOpenBranch] = useState<string | null>(null);

  const dexByName = useMemo(() => new Map(dex.map((e) => [e.name, e])), [dex]);
  const slugToName = useMemo(() => new Map(dex.map((e) => [e.slug, e.name])), [dex]);
  const natureByName = useMemo(() => new Map(natures.map((n) => [n.name, n])), [natures]);

  const itemLabelOf = (name: string) => {
    const ref = itemVocab.get(name);
    return ref ? displayName(ref, lang) : name;
  };
  const abilityLabelOf = (name: string) => {
    const ref = abilityVocab.get(name);
    return ref ? displayName(ref, lang) : name;
  };
  const natureLabelOf = (name: string) => {
    const n = natureByName.get(name);
    return n ? natureLabel(n, lang) : name;
  };

  const toMemberDoc = (mon: MonState) => {
    const species = slugToName.get(mon.slug);
    if (!species) return null;
    const spread: Record<string, number> = {};
    for (const key of STAT_KEYS) if (mon.sps[key]) spread[key] = mon.sps[key]!;
    return {
      species,
      moves: mon.moves.filter(Boolean),
      spread,
      ...(mon.item ? { item: mon.item } : {}),
      ...(mon.ability ? { ability: mon.ability } : {}),
      ...(mon.nature ? { nature: mon.nature } : {}),
    };
  };

  const foeDocs = useMemo(
    () => teams.b.map(toMemberDoc).filter((x): x is NonNullable<typeof x> => x !== null),
    [teams.b, slugToName],
  );
  const incompleteFoe = useMemo(
    () => foeDocs.some((f) => !f.moves.length || !f.ability || !f.nature),
    [foeDocs],
  );
  const mineSpecies = slugToName.get(mine.slug);
  const blocked = !mineSpecies
    ? t("tune.frontier.needMember")
    : poolMode === "roster" && !foeDocs.length
      ? t("tune.frontier.needFoe")
      : poolMode === "roster" && incompleteFoe
        ? t("tune.frontier.needFoeComplete")
        : null;

  const statName = (k: string) => {
    const key = STAT_KEY_MSG[k];
    return key ? t(key) : k.toUpperCase();
  };

  const runScan = async () => {
    if (blocked || !available) return;
    const pokemon = teams.a.map(toMemberDoc).filter((x): x is NonNullable<typeof x> => x !== null);
    const mineSlot = teams.a
      .filter((m) => slugToName.has(m.slug))
      .findIndex((m) => m.uid === mine.uid);
    if (!pokemon.length || mineSlot < 0) return;

    const conditions: TuneFrontierConditionsDto = {};
    if (field.weather) {
      conditions.weather = field.weather.toLowerCase() as TuneFrontierConditionsDto["weather"];
    }
    if (field.terrain) {
      conditions.terrain = field.terrain.toLowerCase() as TuneFrontierConditionsDto["terrain"];
    }
    if (field.trickRoom) conditions.trick_room = true;
    const walls = field.sides.a;
    const screens = walls.aurora_veil || (walls.reflect && walls.light_screen)
      ? "aurora_veil"
      : walls.reflect ? "reflect" : walls.light_screen ? "light_screen" : "";
    if (screens) conditions.my_screens = screens;

    const req: TuneFrontierRequestDto = {
      team: { format: field.format, pokemon },
      member: mineSlot,
      format: field.format,
      koTier,
      surviveHits: hits,
      probability: target,
      includeNatureBranches: includeNatures,
      includeMultiScenarios: includeMulti,
      ...(poolMode === "roster" ? { opponents: foeDocs } : { topK }),
      ...(Object.keys(conditions).length ? { conditions } : {}),
      ...(anchorCurrentSpeed ? { speedAnchor: { spe_sp: mine.sps.spe ?? 0 } } : {}),
    };

    setBusy(true);
    setError(null);
    try {
      const out = await adapter.tuneFrontier(req);
      setResult(out);
      setOpenBranch(null);
    } catch (err) {
      console.error("frontier scan failed:", err);
      if (err instanceof HttpError && err.status === 429) {
        setError(t(err.code === "busy" ? "tune.ws.busy" : "tune.ws.limit"));
      } else if (err instanceof HttpError && err.status === 400 && err.message) {
        setError(err.message);
      } else {
        setError(t("calc.error"));
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="panel tw-frontier">
      <header className="tw-section-head">
        <div>
          <h2>{t("tune.frontier.title")}</h2>
          <p>{t("tune.frontier.hint")}</p>
        </div>
        {field.trickRoom && <span className="tw-frontier-tr">{t("tune.frontier.trBadge")}</span>}
      </header>

      <div className="tw-frontier-controls">
        <div className="tw-frontier-group">
          <span>{t("tune.frontier.pool")}</span>
          <div className="tw-frontier-pills">
            {TOP_K_OPTIONS.map((k) => (
              <button key={k} type="button"
                className={`tw-frontier-pill${poolMode === "meta" && topK === k ? " on" : ""}`}
                onClick={() => { setPoolMode("meta"); setTopK(k); }}>
                {t("tune.frontier.poolMeta").replace("{n}", String(k))}
              </button>
            ))}
            <button type="button"
              className={`tw-frontier-pill${poolMode === "roster" ? " on" : ""}`}
              onClick={() => setPoolMode("roster")}>
              {t("tune.frontier.poolRoster").replace("{n}", String(foeDocs.length))}
            </button>
          </div>
        </div>

        <div className="tw-frontier-group">
          <span>{t("tune.frontier.koTier")}</span>
          <div className="tw-frontier-pills">
            {(["ohko", "2hko"] as const).map((tier) => (
              <button key={tier} type="button"
                className={`tw-frontier-pill${koTier === tier ? " on" : ""}`}
                onClick={() => setKoTier(tier)}>
                {t(tier === "ohko" ? "tune.kind.ohko" : "tune.kind.2hko")}
              </button>
            ))}
          </div>
        </div>

        <label className="tw-frontier-check">
          <input type="checkbox" checked={anchorCurrentSpeed}
            onChange={(e) => setAnchorCurrentSpeed(e.target.checked)} />
          {t("tune.frontier.anchorSpeed")}
        </label>
        <label className="tw-frontier-check">
          <input type="checkbox" checked={includeNatures}
            onChange={(e) => setIncludeNatures(e.target.checked)} />
          {t("tune.frontier.includeNatures")}
        </label>
        <label className="tw-frontier-check">
          <input type="checkbox" checked={includeMulti}
            onChange={(e) => setIncludeMulti(e.target.checked)} />
          {t("tune.frontier.includeMulti")}
        </label>
      </div>

      <div className="tw-frontier-bar">
        <span className="tw-note">
          {blocked ?? (available ? t("tune.frontier.applyDraftNote") : t("tune.ws.solveUnavailable"))}
        </span>
        <button type="button" className="tw-action primary"
          disabled={!available || busy || !!blocked}
          onClick={() => void runScan()}>
          {busy ? t("tune.frontier.scanning") : t("tune.frontier.scan")}
        </button>
      </div>

      {error && <div className="notice mono">{error}</div>}

      {result && (
        <>
          <div className="tw-frontier-summary">
            <div className="tw-frontier-summary-row num">
              <strong>{t("tune.frontier.baseline")}</strong>
              <span>
                {(() => {
                  const e = dexByName.get(result.member.run_form);
                  return e ? displayName(e, lang) : result.member.run_form;
                })()}
                {" · "}
                {(() => {
                  const n = natures.find((x) => x.name === result.baseline.nature);
                  return n ? natureLabel(n, lang) : result.baseline.nature;
                })()}
                {" · "}
                {result.baseline.total_sp}/66 SP · {t("tune.frontier.speedVal").replace("{n}", String(result.baseline.speed ?? "—"))}
              </span>
              <span>
                {t("tune.frontier.survive")} <b>{result.baseline.survive_count}/{result.baseline.survive_total}</b>
                {" · "}
                {t(result.objective.ko_tier === "2hko" ? "tune.kind.2hko" : "tune.kind.ohko")} <b>{result.baseline.ko_count}/{result.baseline.ko_total}</b>
                {" · "}
                {t("tune.frontier.actFirst")} <b>{result.baseline.outspeed_count}/{result.baseline.outspeed_total}</b>
              </span>
            </div>
            <div className="tw-frontier-summary-row muted num">
              {result.baseline.species_summary && (
                <span>
                  {t("tune.frontier.speciesFloor")
                    .replace("{s}", String(result.baseline.species_summary.survive_count))
                    .replace("{st}", String(result.baseline.species_summary.survive_total))
                    .replace("{ko}", t(result.objective.ko_tier === "2hko" ? "tune.kind.2hko" : "tune.kind.ohko"))
                    .replace("{k}", String(result.baseline.species_summary.ko_count))
                    .replace("{kt}", String(result.baseline.species_summary.ko_total))
                    .replace("{f}", String(result.baseline.species_summary.outspeed_count))
                    .replace("{ft}", String(result.baseline.species_summary.outspeed_total))}
                </span>
              )}
              <span>
                {t("tune.frontier.unitNote")
                  .replace("{variants}", String(result.pool_summary.variants_evaluated))
                  .replace("{species}", String(result.pool_summary.species_count))
                  .replace("{min}", String(result.pool_summary.variants_per_species_min ?? 1))
                  .replace("{max}", String(result.pool_summary.variants_per_species_max ?? 1))}
              </span>
            </div>
            <div className="tw-frontier-summary-row muted num">
              <span>
                {t("tune.frontier.pruning")
                  .replace("{dp}", String(result.pruning_stats.defense_checks_pruned))
                  .replace("{dt}", String(result.pruning_stats.defense_checks_total))
                  .replace("{op}", String(result.pruning_stats.offense_checks_pruned))
                  .replace("{ot}", String(result.pruning_stats.offense_checks_total))
                  .replace("{calls}", String(result.pruning_stats.engine_damage_calls))
                  .replace("{naive}", String(result.pruning_stats.naive_full_sweep_calls))}
              </span>
              <span>
                {t("tune.frontier.repsCount")
                  .replace("{n}", String(result.representatives.length))
                  .replace("{total}", String(result.frontier_points?.length ?? result.representatives.length))}
              </span>
            </div>
          </div>

          <div className="tw-frontier-cards">
            {result.representatives.map((rep, idx) => (
              <RepresentativeCard key={`${rep.nature}:${idx}`} rep={rep} current={mine}
                natures={natures} dexByName={dexByName} moveLabelOf={moveLabelOf}
                itemLabelOf={itemLabelOf} abilityLabelOf={abilityLabelOf} natureLabelOf={natureLabelOf}
                koTier={result.objective.ko_tier}
                onApply={(spread, nature) => onApply(mine.uid, spread, nature)} />
            ))}
          </div>

          {result.nature_branches.length > 0 && (
            <div className="tw-frontier-branches">
              <h3>{t("tune.frontier.natureBranches")}</h3>
              {result.nature_branches.map((branch) => {
                const natObj = natures.find((n) => n.name === branch.nature);
                const costText = branch.plus_stat && branch.penalty_stat
                  ? t("tune.frontier.natureCost")
                    .replace("{plus}", statName(branch.plus_stat))
                    .replace("{minus}", statName(branch.penalty_stat))
                  : t("tune.frontier.natureNeutral");
                const expanded = openBranch === branch.nature;
                return (
                  <div key={branch.nature} className="tw-frontier-branch">
                    <div className="tw-frontier-branch-head">
                      <span>
                        <strong>{natObj ? natureLabel(natObj, lang) : branch.nature}</strong>
                        {" · "}
                        <span className="muted">{costText}</span>
                        {branch.meta_pct != null && (
                          <span className="muted"> · {t("tune.ws.metaPct").replace("{n}", String(branch.meta_pct))}</span>
                        )}
                      </span>
                      <button type="button" className="tw-more" aria-expanded={expanded}
                        onClick={() => setOpenBranch(expanded ? null : branch.nature)}>
                        {expanded ? "▾" : "▸"} {t("tune.frontier.repsCount")
                          .replace("{n}", String(branch.representatives.length))
                          .replace("{total}", String(branch.frontier_count))}
                      </button>
                    </div>
                    {expanded && (
                      <div className="tw-frontier-cards">
                        {branch.representatives.map((rep, idx) => (
                          <RepresentativeCard key={`${branch.nature}:${idx}`} rep={rep} current={mine}
                            natures={natures} dexByName={dexByName} moveLabelOf={moveLabelOf}
                            itemLabelOf={itemLabelOf} abilityLabelOf={abilityLabelOf} natureLabelOf={natureLabelOf}
                            koTier={result.objective.ko_tier} isNatureBranch
                            onApply={(spread, nature) => onApply(mine.uid, spread, nature)} />
                        ))}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}
    </section>
  );
}
