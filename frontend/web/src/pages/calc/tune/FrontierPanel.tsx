/** 66-SP Spread Trade-off Scan & Matchup Change Ledger panel.
 *
 * Calls `adapter.tuneFrontier()` (capability-gated by `team.tune`), presents player-readable
 * non-dominated spread trade-offs (never a composite score or single optimal verdict), optional
 * team-synergy scenario checks (dual-Mega un-Mega, auto-weather/terrain), alternative nature
 * branches with ±10% trade-offs, and expandable per-matchup change details. */
import type {
  FieldBucketDto, FlipLedgerDto, FrontierRepresentativeDto, FrontierScenarioResultDto, MetaKoDto, NatureDto,
  TuneFrontierConditionsDto, TuneFrontierRequestDto, TuneFrontierResultDto,
} from "@pokemon-champions/protocol";
import { STAT_KEYS } from "@pokemon-champions/protocol";
import { useEffect, useMemo, useState } from "react";
import { useAbilitiesByName, useItemsByName } from "../../../hooks.ts";
import { loadCustomBuckets, type SavedCustomBucket } from "../../../lib/fieldBuckets.ts";
import { displayName, useLang, type Lang } from "../../../i18n.ts";
import { natureLabel } from "../../../lib/buildLabels.ts";
import { useDamageText } from "../../../lib/damageText.tsx";
import { HttpError, type DexIndexEntry, type RuntimeAdapter } from "../../../runtime/adapter.ts";
import type { FieldState, MonState } from "../duel/state.ts";
import { optionalCalcKey, useCalcT, type CalcMsgKey } from "../messages.ts";
import {
  flipLedgerSummary, frontierSpreadToMonSps,
  type GoalTarget, type Hits, type Spread,
} from "./model.ts";
import { TARGET_LABEL } from "./Verdict.tsx";
import "./styles.frontier.css";

const TOP_K_OPTIONS = [10, 30, 50] as const;

const STAT_KEY_MSG: Record<string, CalcMsgKey> = {
  hp: "stat.hp", atk: "stat.atk", def: "stat.def", spa: "stat.spa", spd: "stat.spd", spe: "stat.spe",
};

interface FrontierRun {
  result: TuneFrontierResultDto;
  sig: string;
}

interface RawCaveat {
  kind?: string;
  code?: string;
  direction?: string;
  cause?: string;
  hits_range?: [number, number];
}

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
  const damageText = useDamageText();
  const counts = flipLedgerSummary(ledger);

  const monLabel = (name: string) => {
    const entry = dexByName.get(name);
    return entry ? displayName(entry, lang) : name;
  };

  const describeCaveats = (caveats: RawCaveat[]): Array<{ label: string; title: string }> => {
    const seen = new Set<string>();
    const out: Array<{ label: string; title: string }> = [];
    for (const c of caveats) {
      let label = "";
      let title = t("tune.frontier.rawCaveat");
      if (c.kind === "multi_hit") {
        const hr = c.hits_range;
        if (Array.isArray(hr) && hr.length === 2) {
          if (hr[1] <= 1 && hr[0] <= 1) continue;
          label = hr[0] === hr[1]
            ? t("tune.frontier.caveat.multi_hit_exact").replace("{n}", String(hr[0]))
            : t("tune.frontier.caveat.multi_hit_range")
              .replace("{lo}", String(hr[0]))
              .replace("{hi}", String(hr[1]));
        } else {
          label = t("tune.frontier.caveat.multi_hit");
        }
      } else if (c.code) {
        const shortKey = optionalCalcKey(`tune.frontier.caveat.code.${c.code}`);
        const full = damageText.caveat({
          code: c.code,
          direction: c.direction ?? "",
          cause: c.cause,
        });
        label = shortKey ? t(shortKey) : full;
        title = full;
      } else if (c.kind) {
        const kindKey = optionalCalcKey(`tune.frontier.caveat.${c.kind}`);
        label = kindKey ? t(kindKey) : c.kind.replace(/_/g, " ");
      }
      if (!label || seen.has(label)) continue;
      seen.add(label);
      out.push({ label, title });
    }
    return out;
  };

  const orderLabel = (order: string) => {
    const key = optionalCalcKey(`tune.frontier.order.${order}`);
    return key ? t(key) : order;
  };

  if (counts.total === 0) {
    return <div className="tw-note tw-flip-empty">{t("tune.frontier.noChanges")}</div>;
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
              const badges = describeCaveats(item.ko_caveats as RawCaveat[]);
              return (
                <div key={`${item.variant_id}:${item.move}:${idx}`} className="tw-flip-row">
                  <div className="tw-flip-row-top">
                    <span className="tw-flip-head">
                      <b>{monLabel(item.opponent)}</b>
                      <span className="tw-flip-move">· {moveLabelOf(item.move)}</span>
                    </span>
                    <span className="tw-flip-val num muted">
                      {item.before.min_pct}–{item.before.max_pct}% ({item.before.survive_pct ?? 0}%)
                      {" → "}
                      <b>{item.after.min_pct}–{item.after.max_pct}% ({item.after.survive_pct ?? 0}%)</b>
                    </span>
                  </div>
                  {(setBrief || badges.length > 0) && (
                    <div className="tw-flip-row-sub">
                      {setBrief && <span className="tw-flip-set muted">{setBrief}</span>}
                      {badges.map((b, ci) => (
                        <span key={ci} className="tw-flip-caveat" title={b.title}>
                          {b.label}
                        </span>
                      ))}
                    </div>
                  )}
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
              const badges = describeCaveats(item.ko_caveats as RawCaveat[]);
              return (
                <div key={`${item.variant_id}:${item.move}:${idx}`} className="tw-flip-row">
                  <div className="tw-flip-row-top">
                    <span className="tw-flip-head">
                      <b>{monLabel(item.opponent)}</b>
                      <span className="tw-flip-move">· {moveLabelOf(item.move)}</span>
                    </span>
                    <span className="tw-flip-val num muted">
                      {item.before.min_pct}–{item.before.max_pct}% ({item.before.ko_pct ?? 0}%)
                      {" → "}
                      <b>{item.after.min_pct}–{item.after.max_pct}% ({item.after.ko_pct ?? 0}%)</b>
                    </span>
                  </div>
                  {(setBrief || badges.length > 0) && (
                    <div className="tw-flip-row-sub">
                      {setBrief && <span className="tw-flip-set muted">{setBrief}</span>}
                      {badges.map((b, ci) => (
                        <span key={ci} className="tw-flip-caveat" title={b.title}>
                          {b.label}
                        </span>
                      ))}
                    </div>
                  )}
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
              const showTieBadge = bucket === "speed_ties" || item.after_order === "tie" || item.before_order === "tie";
              return (
                <div key={`${item.variant_id}:${idx}`} className="tw-flip-row">
                  <div className="tw-flip-row-top">
                    <span className="tw-flip-head">
                      <b>{monLabel(item.opponent)}</b>
                      <span className="num muted">· {t("tune.frontier.speedVal").replace("{n}", String(item.opponent_speed ?? "—"))}</span>
                    </span>
                    <span className="tw-flip-val num muted">
                      {item.before_speed ?? "—"} → <b>{item.after_speed ?? "—"}</b>
                    </span>
                  </div>
                  {(setBrief || item.speed_inverted || showTieBadge) && (
                    <div className="tw-flip-row-sub">
                      {setBrief && <span className="tw-flip-set muted">{setBrief}</span>}
                      {item.speed_inverted && <span className="tw-flip-caveat">{t("tune.frontier.trInverted")}</span>}
                      {showTieBadge && (
                        <span className="tw-flip-caveat">
                          {orderLabel(item.before_order)} → {orderLabel(item.after_order)}
                        </span>
                      )}
                    </div>
                  )}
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
  const spareSp = Math.max(0, 66 - rep.total_sp);
  const koLabel = t(koTier === "2hko" ? "tune.kind.2hko" : "tune.kind.ohko");
  const spSum = rep.species_summary;
  const spDel = rep.species_deltas;
  const showSpecies = !!spSum && spSum.survive_total !== rep.survive_total;

  const kpis = [
    {
      key: "survive",
      label: t("tune.frontier.survive"),
      count: rep.survive_count,
      total: rep.survive_total,
      delta: rep.deltas.survive,
      spCount: spSum?.survive_count,
      spTotal: spSum?.survive_total,
      spDelta: spDel?.survive,
    },
    {
      key: "ko",
      label: koLabel,
      count: rep.ko_count,
      total: rep.ko_total,
      delta: rep.deltas.ko,
      spCount: spSum?.ko_count,
      spTotal: spSum?.ko_total,
      spDelta: spDel?.ko,
    },
    {
      key: "speed",
      label: t("tune.frontier.actFirst"),
      count: rep.outspeed_count,
      total: rep.outspeed_total,
      delta: rep.deltas.outspeed,
      spCount: spSum?.outspeed_count,
      spTotal: spSum?.outspeed_total,
      spDelta: spDel?.outspeed,
    },
  ];

  return (
    <article className={`tw-frontier-card${isNatureBranch ? " nature" : ""}${applied ? " applied" : ""}`}>
      <div className="tw-frontier-card-head">
        <div className="tw-frontier-tags">
          {rep.labels.map((lb, idx) => (
            <span key={lb} className={`tw-frontier-tag${idx === 0 ? " primary" : ""}`}>
              {labelText(lb)}
            </span>
          ))}
        </div>
        <div className="tw-frontier-card-act">
          {applied ? (
            <span className="tw-lane-current">{t("tune.ws.applied")}</span>
          ) : (
            <button type="button" className="ghost-btn tiny" onClick={() => onApply(spread, rep.nature)}>
              {t("tune.ws.apply")}
            </button>
          )}
        </div>
      </div>

      <div className="tw-frontier-spread num">
        <div className="tw-frontier-spread-main">
          <strong title={natureObj ? natureLabel(natureObj, lang) : rep.nature}>
            {natureObj ? displayName(natureObj, lang) : rep.nature}
          </strong>
          <span>
            {nonZero.length
              ? nonZero.map((k) => `${statName(k)} ${rep.spread[k]}`).join(" / ")
              : "0 SP"}
          </span>
        </div>
        <div className="tw-frontier-spread-meta muted">
          <span>{rep.total_sp}/66 SP</span>
          {spareSp > 0 && (
            <span className="tw-frontier-spare">
              {t("tune.frontier.spSpare").replace("{n}", String(spareSp))}
            </span>
          )}
          <span>· {t("tune.frontier.speedVal").replace("{n}", String(rep.speed ?? "—"))}</span>
        </div>
      </div>

      <div className="tw-frontier-kpis num">
        {kpis.map((k) => (
          <div key={k.key} className="tw-frontier-kpi">
            <span className="tw-frontier-kpi-label">{k.label}</span>
            <div className="tw-frontier-kpi-val">
              <b>{k.count}/{k.total}</b>
              <span className={`tw-frontier-delta${k.delta > 0 ? " pos" : k.delta < 0 ? " neg" : ""}`}>
                {fmtDelta(k.delta)}
              </span>
            </div>
            {showSpecies && k.spCount != null && k.spTotal != null && (
              <span className="tw-frontier-kpi-sub" title={t("tune.frontier.speciesHint")}>
                {t("tune.frontier.speciesShort")
                  .replace("{c}", String(k.spCount))
                  .replace("{t}", String(k.spTotal))}
                {k.spDelta != null && k.spDelta !== 0 ? ` (${fmtDelta(k.spDelta)})` : ""}
              </span>
            )}
          </div>
        ))}
      </div>

      {rep.action_coupled && (
        <div className="tw-frontier-coupled num muted" title={t("tune.frontier.actionCoupledHint")}>
          <span>
            {t("tune.frontier.firstStrikeKo")}{" "}
            <b>{rep.action_coupled.first_strike_ko_count}/{rep.action_coupled.first_strike_ko_total}</b>
            {rep.action_coupled_deltas && rep.action_coupled_deltas.first_strike_ko !== 0 && (
              <span className={`tw-frontier-delta${rep.action_coupled_deltas.first_strike_ko > 0 ? " pos" : " neg"}`}>
                {" "}{fmtDelta(rep.action_coupled_deltas.first_strike_ko)}
              </span>
            )}
          </span>
          <span>
            {t("tune.frontier.slowerExposure")}{" "}
            <b>{rep.action_coupled.slower_exposure_count}/{rep.action_coupled.slower_total}</b>
            {rep.action_coupled_deltas && rep.action_coupled_deltas.slower_exposure !== 0 && (
              <span className={`tw-frontier-delta${rep.action_coupled_deltas.slower_exposure < 0 ? " pos" : " neg"}`}>
                {" "}{fmtDelta(rep.action_coupled_deltas.slower_exposure)}
              </span>
            )}
          </span>
        </div>
      )}

      {rep.scenario_results && rep.scenario_results.length > 0 && (
        <div className="tw-frontier-scenarios">
          {rep.scenario_results.map((sc) => (
            <span key={sc.scenario_id} className="tw-frontier-sc-pill num">
              <b>{formatScenarioLabel(sc, dexByName, lang, t)}</b>
              <span>
                {t("tune.frontier.survive")} {sc.survive_count}/{sc.survive_total} ({fmtDelta(sc.deltas.survive)})
                {" · "}{koLabel} {sc.ko_count}/{sc.ko_total} ({fmtDelta(sc.deltas.ko)})
              </span>
            </span>
          ))}
        </div>
      )}

      <div className="tw-frontier-card-foot">
        <div className="tw-frontier-flip-badges">
          {counts.gainedSurvive > 0 && <span className="tw-flip-badge pos">+{counts.gainedSurvive} {t("tune.frontier.survive")}</span>}
          {counts.lostSurvive > 0 && <span className="tw-flip-badge neg">-{counts.lostSurvive} {t("tune.frontier.survive")}</span>}
          {counts.gainedKo > 0 && <span className="tw-flip-badge pos">+{counts.gainedKo} {koLabel}</span>}
          {counts.lostKo > 0 && <span className="tw-flip-badge neg">-{counts.lostKo} {koLabel}</span>}
          {counts.gainedFirstAction > 0 && <span className="tw-flip-badge pos">+{counts.gainedFirstAction} {t("tune.frontier.actFirst")}</span>}
          {counts.lostFirstAction > 0 && <span className="tw-flip-badge neg">-{counts.lostFirstAction} {t("tune.frontier.actFirst")}</span>}
          {counts.speedTies > 0 && <span className="tw-flip-badge">{counts.speedTies} {t("tune.frontier.speedTie")}</span>}
        </div>
        <button type="button" className="tw-more tw-frontier-ledger-btn" aria-expanded={open}
          onClick={() => setOpen((v) => !v)}>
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
  const [poolMode, setPoolMode] = useState<"meta" | "roster" | "field_pool">("meta");
  const [topK, setTopK] = useState<number>(30);
  const [builtinBuckets, setBuiltinBuckets] = useState<FieldBucketDto[]>([]);
  const [bucketsLoaded, setBucketsLoaded] = useState(false);
  const [customBuckets, setCustomBuckets] = useState<SavedCustomBucket[]>(() => loadCustomBuckets(field.format));
  const [selectedBucketKey, setSelectedBucketKey] = useState<string>("builtin:0");

  useEffect(() => {
    setCustomBuckets(loadCustomBuckets(field.format));
    setBucketsLoaded(false);
    let live = true;
    adapter.fieldBuckets?.(field.format).then((res) => {
      if (live) { setBuiltinBuckets(res.buckets ?? []); setBucketsLoaded(true); }
    }, () => {
      if (live) { setBuiltinBuckets([]); setBucketsLoaded(true); }
    });
    return () => { live = false; };
  }, [adapter, field.format]);

  useEffect(() => {
    if (!bucketsLoaded && selectedBucketKey.startsWith("builtin:")) return;
    const validBuiltin = selectedBucketKey.startsWith("builtin:")
      && Number(selectedBucketKey.slice("builtin:".length)) < builtinBuckets.length;
    const validCustom = selectedBucketKey.startsWith("custom:")
      && customBuckets.some((b) => b.id === selectedBucketKey.slice("custom:".length));
    if (validBuiltin || validCustom) return;
    if (builtinBuckets.length > 0) setSelectedBucketKey("builtin:0");
    else if (customBuckets.length > 0) setSelectedBucketKey(`custom:${customBuckets[0]!.id}`);
  }, [selectedBucketKey, builtinBuckets, customBuckets, bucketsLoaded]);

  const selectedFieldPool: FieldBucketDto | string | null = useMemo(() => {
    if (selectedBucketKey.startsWith("builtin:")) {
      return builtinBuckets[Number(selectedBucketKey.slice("builtin:".length))] ?? null;
    }
    if (selectedBucketKey.startsWith("custom:")) {
      const id = selectedBucketKey.slice("custom:".length);
      return customBuckets.find((b) => b.id === id)?.text ?? null;
    }
    return null;
  }, [selectedBucketKey, builtinBuckets, customBuckets]);
  const [koTier, setKoTier] = useState<"ohko" | "2hko">("ohko");
  const [anchorCurrentSpeed, setAnchorCurrentSpeed] = useState(false);
  const [includeNatures, setIncludeNatures] = useState(false);
  const [includeMulti, setIncludeMulti] = useState(false);
  const [guideOpen, setGuideOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [runsByUid, setRunsByUid] = useState<Record<string, FrontierRun>>({});
  const [openBranch, setOpenBranch] = useState<string | null>(null);
  const [repFilter, setRepFilter] = useState<"all" | "improve">("all");
  const [memberKo, setMemberKo] = useState<MetaKoDto | null>(null);

  useEffect(() => {
    if (!mine.slug) { setMemberKo(null); return; }
    let live = true;
    const koSlug = mine.slug.startsWith("mega-")
      ? mine.slug.slice("mega-".length).replace(/-(x|y|z)$/, "")
      : mine.slug;
    adapter.ko(field.format, mine.slug).then(
      (doc) => { if (live) setMemberKo(doc); },
      () => {
        if (!live) return;
        if (koSlug && koSlug !== mine.slug) {
          adapter.ko(field.format, koSlug).then(
            (doc) => { if (live) setMemberKo(doc); },
            () => { if (live) setMemberKo(null); },
          );
        } else {
          setMemberKo(null);
        }
      },
    );
    return () => { live = false; };
  }, [adapter, field.format, mine.slug]);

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
    return n ? displayName(n, lang) : name;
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
        : poolMode === "field_pool" && !selectedFieldPool
          ? t("tune.frontier.needBucket")
          : null;

  /** Everything a frontier scan depends on except our active member's SP/nature (so clicking Apply
   * never marks the fresh scan stale, while changing moves/item/field/pool options does). */
  const scanSig = useMemo(() => JSON.stringify([
    mine.uid, mine.slug, mine.item, mine.ability, mine.moves,
    teams.a.map((m) => [m.uid, m.slug, m.item, m.ability]),
    field, hits, target, poolMode,
    poolMode === "roster" ? foeDocs : poolMode === "field_pool" ? selectedBucketKey : topK,
    koTier, anchorCurrentSpeed ? (mine.sps.spe ?? 0) : null,
    includeNatures, includeMulti,
  ]), [
    mine.uid, mine.slug, mine.item, mine.ability, mine.moves, mine.sps.spe,
    teams.a, field, hits, target, poolMode, foeDocs, selectedBucketKey, topK, koTier,
    anchorCurrentSpeed, includeNatures, includeMulti,
  ]);

  const activeRun = runsByUid[mine.uid] ?? null;
  const result = activeRun?.result ?? null;
  const stale = !!activeRun && activeRun.sig !== scanSig;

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
      ...(poolMode === "roster"
        ? { opponents: foeDocs }
        : poolMode === "field_pool" && selectedFieldPool
          ? { fieldPool: selectedFieldPool }
          : { topK }),
      ...(Object.keys(conditions).length ? { conditions } : {}),
      ...(anchorCurrentSpeed ? { speedAnchor: { spe_sp: mine.sps.spe ?? 0 } } : {}),
    };

    const targetUid = mine.uid;
    const sigAtRun = scanSig;
    setBusy(true);
    setError(null);
    try {
      const out = await adapter.tuneFrontier(req);
      setRunsByUid((prev) => ({ ...prev, [targetUid]: { result: out, sig: sigAtRun } }));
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

  const surviveBasisText = `${t(hits === 1 ? "tune.h1" : "tune.h2")} · ${t(TARGET_LABEL[target])}`;
  const curSpeSp = mine.sps.spe ?? 0;

  return (
    <section className="panel tw-frontier">
      <header className="tw-section-head tw-frontier-head">
        <div className="tw-frontier-title-wrap">
          <h2>
            {t("tune.frontier.title")}
            <span className="num">{t("tune.frontier.badge")}</span>
          </h2>
          <p className="tw-frontier-lead">{t("tune.frontier.hint")}</p>
        </div>
        <div className="tw-frontier-head-right">
          {field.trickRoom && <span className="tw-frontier-tr">{t("tune.frontier.trBadge")}</span>}
          <button
            type="button"
            className={`tw-frontier-guide-btn${guideOpen ? " on" : ""}`}
            aria-expanded={guideOpen}
            onClick={() => setGuideOpen((v) => !v)}
          >
            {guideOpen ? t("tune.frontier.guideClose") : `? ${t("tune.frontier.guideToggle")}`}
          </button>
        </div>
      </header>

      {guideOpen && (
        <div className="tw-frontier-guide">
          <div className="tw-frontier-guide-item">
            <strong>{t("tune.frontier.guideWhatTitle")}</strong>
            <p>{t("tune.frontier.guideWhatBody")}</p>
          </div>
          <div className="tw-frontier-guide-item">
            <strong>{t("tune.frontier.guideMetricsTitle")}</strong>
            <p>{t("tune.frontier.guideMetricsBody")}</p>
          </div>
          <div className="tw-frontier-guide-item">
            <strong>{t("tune.frontier.guideCaveatTitle")}</strong>
            <p>{t("tune.frontier.guideCaveatBody")}</p>
          </div>
        </div>
      )}

      {memberKo?.insights?.deathProfile?.available && memberKo.insights.deathProfile.physicalShare != null && (
        <div className="tw-frontier-ko-hint muted num">
          <strong>{t("tune.frontier.koDeathHintTitle")}:</strong>{" "}
          <span>
            {t("tune.frontier.koDeathHintSplit")
              .replace("{phys}", String(Math.round(memberKo.insights.deathProfile.physicalShare * 100)))
              .replace("{spec}", String(Math.round((memberKo.insights.deathProfile.specialShare ?? 0) * 100)))}
          </span>
          {memberKo.insights.deathProfile.topMoves.length > 0 && (
            <span>
              {" · "}
              {memberKo.insights.deathProfile.topMoves.slice(0, 3).map(
                (mv) => `${displayName(mv, lang)} ${mv.percentage}%`,
              ).join(" / ")}
            </span>
          )}
        </div>
      )}

      <div className="tw-frontier-controls">
        <div className="tw-frontier-primary-row">
          <div className="tw-frontier-group">
            <span className="tw-frontier-group-label">{t("tune.frontier.pool")}</span>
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
              <button type="button"
                className={`tw-frontier-pill${poolMode === "field_pool" ? " on" : ""}`}
                onClick={() => setPoolMode("field_pool")}>
                {t("tune.frontier.poolBucket")}
              </button>
            </div>
            {poolMode === "field_pool" && (builtinBuckets.length > 0 || customBuckets.length > 0) && (
              <select
                className="tw-frontier-bucket-select"
                value={selectedBucketKey}
                onChange={(e) => setSelectedBucketKey(e.target.value)}
              >
                {builtinBuckets.map((b, idx) => (
                  <option key={`builtin:${idx}`} value={`builtin:${idx}`}>
                    {b.name} ({b.teams.length})
                  </option>
                ))}
                {customBuckets.map((b) => (
                  <option key={`custom:${b.id}`} value={`custom:${b.id}`}>
                    ★ {b.name}
                  </option>
                ))}
              </select>
            )}
          </div>

          <div className="tw-frontier-group">
            <span className="tw-frontier-group-label">{t("tune.frontier.koTier")}</span>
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

          <div className="tw-frontier-basis" title={t("tune.frontier.surviveBasisHint")}>
            <span className="tw-frontier-group-label">{t("tune.frontier.surviveBasis")}</span>
            <span className="tw-frontier-basis-val">{surviveBasisText}</span>
          </div>
        </div>

        <div className="tw-frontier-options">
          <label className={`tw-frontier-opt${anchorCurrentSpeed ? " on" : ""}`}>
            <input type="checkbox" checked={anchorCurrentSpeed}
              onChange={(e) => setAnchorCurrentSpeed(e.target.checked)} />
            <span className="tw-frontier-opt-body">
              <strong>{t("tune.frontier.anchorSpeed").replace("{n}", String(curSpeSp))}</strong>
              <small>{t("tune.frontier.anchorSpeedDesc")}</small>
            </span>
          </label>
          <label className={`tw-frontier-opt${includeNatures ? " on" : ""}`}>
            <input type="checkbox" checked={includeNatures}
              onChange={(e) => setIncludeNatures(e.target.checked)} />
            <span className="tw-frontier-opt-body">
              <strong>{t("tune.frontier.includeNatures")}</strong>
              <small>{t("tune.frontier.includeNaturesDesc")}</small>
            </span>
          </label>
          <label className={`tw-frontier-opt${includeMulti ? " on" : ""}`}>
            <input type="checkbox" checked={includeMulti}
              onChange={(e) => setIncludeMulti(e.target.checked)} />
            <span className="tw-frontier-opt-body">
              <strong>{t("tune.frontier.includeMulti")}</strong>
              <small>{t("tune.frontier.includeMultiDesc")}</small>
            </span>
          </label>
        </div>
      </div>

      <div className="tw-frontier-bar">
        <div className="tw-frontier-bar-copy">
          {stale && <span className="tw-state warn">{t("tune.ws.stalePill")}</span>}
          <span className="tw-note">
            {blocked ?? (stale
              ? t("tune.frontier.stale")
              : available ? t("tune.frontier.applyDraftNote") : t("tune.ws.solveUnavailable"))}
          </span>
        </div>
        <button type="button" className="tw-action primary"
          disabled={!available || busy || !!blocked}
          onClick={() => void runScan()}>
          {busy ? t("tune.frontier.scanning") : t("tune.frontier.scan")}
        </button>
      </div>

      {error && <div className="notice mono">{error}</div>}

      {result && (
        <div className={`tw-frontier-results${busy ? " busy" : ""}`}>
          <div className="tw-frontier-summary">
            <div className="tw-frontier-summary-top num">
              <div className="tw-frontier-summary-id">
                <span className="tw-frontier-base-pill">{t("tune.frontier.baseline")}</span>
                <strong>
                  {(() => {
                    const e = dexByName.get(result.member.run_form);
                    return e ? displayName(e, lang) : result.member.run_form;
                  })()}
                </strong>
                <span className="muted">
                  {(() => {
                    const n = natures.find((x) => x.name === result.baseline.nature);
                    return n ? natureLabel(n, lang) : result.baseline.nature;
                  })()}
                  {" · "}
                  {result.baseline.total_sp}/66 SP
                  {" · "}
                  {t("tune.frontier.speedVal").replace("{n}", String(result.baseline.speed ?? "—"))}
                </span>
              </div>
              <div className="tw-frontier-summary-nums">
                <span>
                  {t("tune.frontier.survive")} <b>{result.baseline.survive_count}/{result.baseline.survive_total}</b>
                </span>
                <span>
                  {t(result.objective.ko_tier === "2hko" ? "tune.kind.2hko" : "tune.kind.ohko")}{" "}
                  <b>{result.baseline.ko_count}/{result.baseline.ko_total}</b>
                </span>
                <span>
                  {t("tune.frontier.actFirst")} <b>{result.baseline.outspeed_count}/{result.baseline.outspeed_total}</b>
                </span>
                {result.baseline.action_coupled && (
                  <>
                    <span title={t("tune.frontier.actionCoupledHint")}>
                      {t("tune.frontier.firstStrikeKo")}{" "}
                      <b>{result.baseline.action_coupled.first_strike_ko_count}/{result.baseline.action_coupled.first_strike_ko_total}</b>
                    </span>
                    <span title={t("tune.frontier.actionCoupledHint")}>
                      {t("tune.frontier.slowerExposure")}{" "}
                      <b>{result.baseline.action_coupled.slower_exposure_count}/{result.baseline.action_coupled.slower_total}</b>
                    </span>
                  </>
                )}
              </div>
            </div>

            <div className="tw-frontier-summary-sub muted num">
              <span>
                {result.pool_summary.source === "field_pool" ? (
                  <>
                    {t("tune.frontier.poolSummaryBucket")
                      .replace("{bucket}", String(result.pool_summary.bucket_name ?? t("tune.frontier.poolBucket")))
                      .replace("{species}", String(result.pool_summary.species_count))
                      .replace("{variants}", String(result.pool_summary.variants_evaluated))
                      .replace("{n}", String(result.representatives.length))}
                    {result.pool_summary.truncated_from ? (
                      t("tune.frontier.poolSummaryBucketTrunc")
                        .replace("{total}", String(result.pool_summary.truncated_from))
                        .replace("{kept}", String(
                          result.pool_summary.requested_opponents
                          ?? result.pool_summary.top_k
                          ?? result.pool_summary.variants_evaluated,
                        ))
                    ) : null}
                    {result.pool_summary.degraded_to_species_only?.length ? (
                      t("tune.frontier.poolSummaryDegraded")
                        .replace("{n}", String(result.pool_summary.degraded_to_species_only.length))
                    ) : null}
                    {result.pool_summary.skipped_uncached_species?.length ? (() => {
                      const skipped = result.pool_summary.skipped_uncached_species;
                      const names = skipped.map((sp) => {
                        const e = dexByName.get(sp);
                        return e ? displayName(e, lang) : sp;
                      }).join(lang === "en" ? ", " : "、");
                      const covered = result.pool_summary.evaluated_opponents
                        ?? ((result.pool_summary.explicit_complete_count ?? 0)
                          + (result.pool_summary.species_only_fallback_count ?? 0));
                      const requested = result.pool_summary.requested_opponents
                        ?? result.pool_summary.top_k
                        ?? (covered + skipped.length);
                      return t("tune.frontier.poolSummarySkippedUncached")
                        .replace("{n}", String(skipped.length))
                        .replace("{names}", names)
                        .replace("{covered}", String(covered))
                        .replace("{requested}", String(requested));
                    })() : null}
                  </>
                ) : (
                  (result.pool_summary.source === "explicit"
                    ? t("tune.frontier.poolSummaryRoster")
                    : t("tune.frontier.poolSummary"))
                    .replace("{species}", String(result.pool_summary.species_count))
                    .replace("{variants}", String(result.pool_summary.variants_evaluated))
                    .replace("{n}", String(result.representatives.length))
                )}
              </span>
              {result.baseline.species_summary
                && result.baseline.species_summary.survive_total !== result.baseline.survive_total && (
                <span title={t("tune.frontier.speciesHint")}>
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
            </div>
          </div>

          {(() => {
            const strictReps = result.representatives.filter((r) => r.strict_dominating_baseline || r.labels.includes("strict_improve"));
            const shownReps = repFilter === "improve" ? strictReps : result.representatives;
            return (
              <>
                <div className="tw-frontier-pills" style={{ marginBottom: 8 }}>
                  <button type="button"
                    className={`tw-frontier-pill${repFilter === "all" ? " on" : ""}`}
                    onClick={() => setRepFilter("all")}>
                    {t("tune.frontier.filterAll").replace("{n}", String(result.representatives.length))}
                  </button>
                  <button type="button"
                    className={`tw-frontier-pill${repFilter === "improve" ? " on" : ""}`}
                    onClick={() => setRepFilter("improve")}>
                    {t("tune.frontier.filterImprove").replace("{n}", String(strictReps.length))}
                  </button>
                </div>
                {repFilter === "improve" && shownReps.length === 0 ? (
                  <div className="tw-note">{t("tune.frontier.noStrictImprove")}</div>
                ) : (
                  <div className="tw-frontier-cards">
                    {shownReps.map((rep) => {
                      const spreadKey = STAT_KEYS.map((k) => rep.spread[k] ?? 0).join("/");
                      return (
                        <RepresentativeCard key={`${rep.nature}:${spreadKey}`} rep={rep} current={mine}
                          natures={natures} dexByName={dexByName} moveLabelOf={moveLabelOf}
                          itemLabelOf={itemLabelOf} abilityLabelOf={abilityLabelOf} natureLabelOf={natureLabelOf}
                          koTier={result.objective.ko_tier}
                          onApply={(spread, nature) => onApply(mine.uid, spread, nature)} />
                      );
                    })}
                  </div>
                )}
              </>
            );
          })()}

          {(() => {
            const visibleBranches = result.nature_branches
              .map((branch) => ({
                ...branch,
                representatives: repFilter === "improve"
                  ? branch.representatives.filter((r) => r.strict_dominating_baseline || r.labels.includes("strict_improve"))
                  : branch.representatives,
              }))
              .filter((branch) => repFilter !== "improve" || branch.representatives.length > 0);
            if (!visibleBranches.length) return null;
            return (
              <div className="tw-frontier-branches">
                <div className="tw-frontier-branches-head">
                  <h3>{t("tune.frontier.natureBranches")}</h3>
                  <span className="tw-note">{t("tune.frontier.natureBranchesHint")}</span>
                </div>
                {visibleBranches.map((branch) => {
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
                        <span className="tw-frontier-branch-title">
                          <strong>{natObj ? displayName(natObj, lang) : branch.nature}</strong>
                          <span className="muted">{costText}</span>
                          {branch.meta_pct != null && (
                            <span className="muted">· {t("tune.ws.metaPct").replace("{n}", String(branch.meta_pct))}</span>
                          )}
                        </span>
                        <button type="button" className="tw-more" aria-expanded={expanded}
                          onClick={() => setOpenBranch(expanded ? null : branch.nature)}>
                          {expanded ? "▾" : "▸"} {t("tune.frontier.repsCount")
                            .replace("{n}", String(branch.representatives.length))}
                        </button>
                      </div>
                      {expanded && (
                        <div className="tw-frontier-cards">
                          {branch.representatives.map((rep) => {
                            const spreadKey = STAT_KEYS.map((k) => rep.spread[k] ?? 0).join("/");
                            return (
                              <RepresentativeCard key={`${branch.nature}:${spreadKey}`} rep={rep} current={mine}
                                natures={natures} dexByName={dexByName} moveLabelOf={moveLabelOf}
                                itemLabelOf={itemLabelOf} abilityLabelOf={abilityLabelOf} natureLabelOf={natureLabelOf}
                                koTier={result.objective.ko_tier} isNatureBranch
                                onApply={(spread, nature) => onApply(mine.uid, spread, nature)} />
                            );
                          })}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            );
          })()}
        </div>
      )}
    </section>
  );
}
