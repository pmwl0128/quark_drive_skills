/** The KO card: who this Pokemon knocks out, and who knocks it out.
 *
 * Its own card and stamp: backups or historical retention can use a different clock from usage.
 * Per-direction retained panels display their donor's original time.
 *
 * What the rendering refuses to do, each following a property of the data:
 *   - no share on an opponent. The public contract exposes an ORDERING; the tile shows the
 *     order and, separately, that opponent's own usage rank, which is what lets a reader discount a
 *     KO position that is really just exposure.
 *   - no green/red for the two directions. The matchup grid already owns the KO ramp and the check
 *     grades; direction here is the A/B build-label pair (blue outgoing, violet incoming) plus an
 *     arrow, which also survives grayscale and colour-vision deficiency.
 *   - no de-duplication. The same species can appear twice because the source drops the form; both
 *     entries stay and carry the `形` marker.
 *   - no disappearing move list. While `coverage.moveShare` is "absent" the move panel is null — not
 *     collected — and a placeholder of the same height says so, instead of reading as "knocks
 *     nothing out with anything".
 *
 * Opponent and move histories come from the KO axis's own trend document, fetched the first time a
 * reader opens one of those previews. */
import type {
  FormatId, KoDeathProfileDto, KoInsightsDto, KoMoveEntryDto, KoRelationEntryDto, MetaKoDto, MetaKoTrendDto,
} from "@pokemon-champions/protocol";
import { useState, type ReactNode } from "react";
import { EntityHover } from "../../components/EntityHover.tsx";
import { GameImage } from "../../components/GameImage.tsx";
import { CategoryBadge, TypeBadge } from "../../components/TypeBadge.tsx";
import type { Async } from "../../hooks.ts";
import { displayName, useLang } from "../../i18n.ts";
import { useMetaT } from "./messages.ts";
import { MonTile } from "./MonTile.tsx";
import { TrendAddon, UsageRow } from "./rows.tsx";

type Side = "koTargets" | "koedBy";

/** Local wall-clock "YYYY-MM-DD HH:mm" — the reader's own time zone, same form in every language. */
function stampTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function MoveList({ moves, trend, side, onPreviewOpen }: {
  moves: KoMoveEntryDto[];
  trend: Async<MetaKoTrendDto | null>;
  side: Side;
  onPreviewOpen?: () => void;
}) {
  const { lang } = useLang();
  const key = side === "koTargets" ? "koMoves" : "koedByMoves";
  const half = Math.ceil(moves.length / 2);
  const column = (list: KoMoveEntryDto[]) => (
    <div className="mc-ko-movecol">
      {list.map((m) => {
        const values = trend.status === "ready" && trend.data
          ? trend.data.panels[key].find((s) => s.name === m.name)?.values : undefined;
        return (
          <UsageRow key={`${m.rank}-${m.name}`} rank={m.rank} lead={m.rank === 1} pct={m.percentage}
                    hover={{ kind: "move", name: m.name, onOpen: onPreviewOpen,
                             addon: <TrendAddon trend={trend} values={values} kind="pct" /> }}>
            <TypeBadge type={m.type} iconOnly />
            <CategoryBadge category={m.category} />
            <span className="mc-text">{displayName(m, lang)}</span>
          </UsageRow>
        );
      })}
    </div>
  );
  return <div className="mc-ko-moves">{column(moves.slice(0, half))}{column(moves.slice(half))}</div>;
}

function KoSide({ ko, side, trend, format, onPreviewOpen }: {
  ko: MetaKoDto;
  side: Side;
  trend: Async<MetaKoTrendDto | null>;
  format: FormatId;
  onPreviewOpen?: () => void;
}) {
  const t = useMetaT();
  const outgoing = side === "koTargets";
  const retained = ko.coverage.panelReusedFrom?.[side];
  const moves = ko.coverage.moveShare === "absent" ? null
    : outgoing ? ko.panels.koMoves : ko.panels.koedByMoves;
  return (
    <div className={`mc-ko-side ${outgoing ? "out" : "in"}`}>
      <div className="mc-ko-dir">
        <span className="mc-ko-arrow" aria-hidden="true">{outgoing ? "→" : "←"}</span>
        {t(outgoing ? "ko.targets" : "ko.koedBy")}
      </div>
      {retained ? (
        <div className="mc-ko-stamp">
          {t("mc.ko.zeroRetained").replace("{season}", retained.season)
            .replace("{time}", stampTime(retained.updatedAt))}
        </div>
      ) : null}
      <div className="mc-tiles">
        {ko.panels[side].map((e) => {
          const ranks = trend.status === "ready" && trend.data
            ? trend.data.panels[side].find((s) => s.nationalDex === e.nationalDex)?.ranks : undefined;
          return (
            <MonTile key={`${e.rank}-${e.nationalDex}`} entry={e} format={format}
                     onPreviewOpen={onPreviewOpen}
                     addon={<TrendAddon trend={trend} values={ranks} kind="rank" />} />
          );
        })}
      </div>
      <div className="mc-ko-movehead">
        <span>{t(outgoing ? "ko.moves" : "ko.koedByMoves")}</span>
        <span>{t("mc.pct")}</span>
      </div>
      {moves === null
        // null = the tier was not collected. An empty list would claim the source reported none.
        ? <div className="mc-ko-absent"><span>{t("mc.ko.movesAbsent")}</span></div>
        : <MoveList moves={moves} trend={trend} side={side} onPreviewOpen={onPreviewOpen} />}
    </div>
  );
}

/** Rows a relation column shows before it offers the rest: singles lists can hold two dozen. */
const RELATION_LIMIT = 6;
/** Past this usage rank an opponent is a rare pick (same threshold as the portrait tiles). */
const RARE_USAGE_RANK = 60;

const relationKey = (item: KoRelationEntryDto) => `${item.slug}-${item.nationalDex ?? item.name}`;

/** One list position, in the direction's own colour; the top three are filled so the strongest
 * relations read first. An absent position is a dash, which is what makes the asymmetry visible. */
function Position({ value, dir }: { value: number | null; dir: "out" | "in" }) {
  const t = useMetaT();
  if (value == null) return <span className="mc-kr-pos none" aria-hidden="true">—</span>;
  return <span className={`mc-kr-pos ${dir}${value <= 3 ? " top" : ""}`}
               title={t(dir === "out" ? "ko.insights.colOutTitle" : "ko.insights.colInTitle").replace("{n}", String(value))}>{value}</span>;
}

function RelationRow({ item, format, overrep }: { item: KoRelationEntryDto; format: FormatId; overrep: boolean }) {
  const { lang } = useLang();
  const t = useMetaT();
  const rare = item.usageRank != null && item.usageRank > RARE_USAGE_RANK;
  // The other side's own lists confirm (or not) the relation; they explain a row, so they live in
  // its preview card rather than as more numbers on it.
  const notes = [
    overrep && t("ko.insights.overrepNote"),
    item.reverseTargetsPos != null && t("ko.insights.revTargets").replace("{n}", String(item.reverseTargetsPos)),
    item.reverseKoedByPos != null && t("ko.insights.revKoedBy").replace("{n}", String(item.reverseKoedByPos)),
    item.formCollapsed && t("ko.formCollapsed"),
  ].filter((note): note is string => Boolean(note));
  return (
    <EntityHover kind="pokemon" name={item.name} link={Boolean(item.slug)}
                 href={item.slug ? `/meta/${item.slug}?format=${format}` : undefined}
                 previewAddon={notes.length ? <div className="mc-kr-addon">{notes.map((note) => <span key={note}>{note}</span>)}</div> : undefined}>
      <span className="mc-kr-row">
        <GameImage assetKey={item.key ?? `pokemon:${item.slug}`} role="dense" alt="" className="mc-kr-img" />
        <span className="mc-kr-name">
          <span className="mc-text">{displayName(item, lang)}</span>
          {overrep && <span className="mc-ko-rel-tag warn">{t("ko.insights.overrep")}</span>}
          {item.reciprocalTop5 && <span className="mc-ko-rel-tag">{t("ko.insights.top5Mutual")}</span>}
          {item.formCollapsed && <span className="mc-ko-rel-tag" aria-label={t("ko.formCollapsed")}>形</span>}
        </span>
        <Position value={item.koTargetsPos} dir="out" />
        <Position value={item.koedByPos} dir="in" />
        <span className={`mc-kr-use num${rare ? " rare" : ""}`} title={t("ko.usageRank")}>
          {item.usageRank != null ? `#${item.usageRank}` : "—"}
        </span>
      </span>
    </EntityHover>
  );
}

function RelationRows({ items, format, overrep }: { items: KoRelationEntryDto[]; format: FormatId; overrep: Set<string> }) {
  const t = useMetaT();
  const [all, setAll] = useState(false);
  const shown = all ? items : items.slice(0, RELATION_LIMIT);
  return (
    <>
      {shown.map((item) => <RelationRow key={relationKey(item)} item={item} format={format} overrep={overrep.has(relationKey(item))} />)}
      {items.length > RELATION_LIMIT && (
        <button type="button" className="mc-kr-more" aria-expanded={all} onClick={() => setAll((v) => !v)}>
          {all ? t("ko.insights.showLess") : t("ko.insights.showAll").replace("{n}", String(items.length))}
        </button>
      )}
    </>
  );
}

type RelationTone = "fav" | "mutual" | "unfav";
const TONE_GLYPH: Record<RelationTone, string> = { fav: "→", mutual: "⇄", unfav: "←" };

function RelationColumn({ tone, title, note, items, format, overrep, children }: {
  tone: RelationTone; title: string; note: string; items: KoRelationEntryDto[];
  format: FormatId; overrep: Set<string>; children?: ReactNode;
}) {
  const t = useMetaT();
  return (
    <div className={`mc-kr-col ${tone}`}>
      <div className="mc-kr-colhead">
        <span className="mc-kr-glyph" aria-hidden="true">{TONE_GLYPH[tone]}</span>
        <strong>{title}</strong>
        <span className="mc-kr-count num">{items.length}</span>
        <p>{note}</p>
      </div>
      <div className="mc-kr-labels" aria-hidden="true">
        <span />
        <span>{t("ko.insights.colMon")}</span>
        <span>{t("ko.insights.colOut")}</span>
        <span>{t("ko.insights.colIn")}</span>
        <span>{t("ko.insights.colUse")}</span>
      </div>
      {items.length
        ? <RelationRows items={items} format={format} overrep={overrep} />
        : !children && <div className="mc-kr-empty">{t("ko.insights.none")}</div>}
      {children}
    </div>
  );
}

function DeathProfile({ profile }: { profile: KoDeathProfileDto }) {
  const t = useMetaT();
  if (!profile.available || profile.physicalShare == null || profile.specialShare == null) return null;
  const phys = Math.round(profile.physicalShare * 100);
  const spec = Math.round(profile.specialShare * 100);
  return (
    <div className="mc-kr-death">
      <span className="mc-kr-death-label">{t("ko.insights.deathSplit")}</span>
      <div className="mc-kr-split">
        <div className="mc-kr-split-labels num">
          <span className="phys"><CategoryBadge category="Physical" />{t("ko.insights.phys")} <b>{phys}%</b></span>
          <span className="spec">{t("ko.insights.spec")} <b>{spec}%</b><CategoryBadge category="Special" /></span>
        </div>
        <div className="mc-ko-split-track" aria-hidden="true">
          <i className="mc-ko-split-phys" style={{ width: `${phys}%` }} />
          <i className="mc-ko-split-spec" style={{ width: `${spec}%` }} />
        </div>
      </div>
      {profile.topTypes.length > 0 && (
        <div className="mc-kr-types">
          <span className="mc-kr-types-label">{t("ko.insights.deathTypes")}</span>
          {profile.topTypes.filter((row) => row.type).map((row) => (
            <span key={row.type} className="mc-kr-type num">
              <TypeBadge type={row.type!} iconOnly />{row.pctSum.toFixed(1)}%
            </span>
          ))}
        </div>
      )}
      <span className="mc-kr-death-note">
        {t("ko.insights.deathNote").replace("{sum}", String(profile.coverageSumPct ?? 0))}
      </span>
    </div>
  );
}

/** Derived from both directions' lists: who it beats, who it trades with, who beats it. The columns
 * run in the same order as the two direction panels below (outgoing left, incoming right) and use
 * their colours, so a row's two positions can be found again in those panels. */
function KoInsightsStrip({ insights, format }: { insights: KoInsightsDto; format: FormatId }) {
  const t = useMetaT();
  const { overrepresentedThreats: overrepList, asymmetricFavorable: fav, mutualExchanges: mutual,
    asymmetricUnfavorable: unfavBase, highExposureBaseline: highExp } = insights;
  // An over-represented threat is a property of a relation, not a fourth kind: mark it where it
  // already sits, and only append the rare one that no column holds.
  const overrep = new Set(overrepList.map(relationKey));
  const placed = new Set([...fav, ...mutual, ...unfavBase, ...highExp].map(relationKey));
  const unfav = [...unfavBase, ...overrepList.filter((item) => !placed.has(relationKey(item)))];
  const hasAnyRel = fav.length + mutual.length + unfav.length + highExp.length > 0;
  const dp = insights.deathProfile;
  if (!hasAnyRel && !dp?.available) return null;
  return (
    <div className="mc-ko-insights">
      <div className="mc-kr-head">
        <h3>{t("ko.insights.title")}</h3>
        <p>{t("ko.insights.disclaimer")}</p>
      </div>
      {hasAnyRel && (
        <div className="mc-kr-cols">
          <RelationColumn tone="fav" title={t("ko.insights.asymFav")} note={t("ko.insights.asymFavNote")}
                          items={fav} format={format} overrep={overrep} />
          <RelationColumn tone="mutual" title={t("ko.insights.mutual")} note={t("ko.insights.mutualNote")}
                          items={mutual} format={format} overrep={overrep} />
          <RelationColumn tone="unfav" title={t("ko.insights.asymUnfav")} note={t("ko.insights.asymUnfavNote")}
                          items={unfav} format={format} overrep={overrep}>
            {highExp.length > 0 && (
              <div className="mc-kr-sub">
                <div className="mc-kr-sub-head">
                  <strong>{t("ko.insights.highExp")}</strong>
                  <small>{t("ko.insights.highExpNote")}</small>
                </div>
                <RelationRows items={highExp} format={format} overrep={overrep} />
              </div>
            )}
          </RelationColumn>
        </div>
      )}
      {dp && <DeathProfile profile={dp} />}
    </div>
  );
}

export function KoCard({ ko, trend, format, onPreviewOpen }: {
  ko: Async<MetaKoDto>;
  /** The KO axis's own history. Lazy: `onPreviewOpen` is what starts the fetch. */
  trend: Async<MetaKoTrendDto | null>;
  format: FormatId;
  onPreviewOpen?: () => void;
}) {
  const t = useMetaT();
  if (ko.status === "loading") return null;
  if (ko.status === "error") {
    // 404 is the factual "this snapshot was not collected"; anything else is a real load failure
    // and must not be dressed up as a metagame fact.
    return (
      <section className="mc-card mc-ko mc-ko-missing">
        {ko.httpStatus === 404 ? t("ko.missing") : t("state.errorDetail")}
      </section>
    );
  }
  const data = ko.data;
  return (
    <section className="mc-card mc-ko" aria-label={t("ko.section")}>
      <header className="mc-ko-head">
        <h2>{t("ko.section")}</h2>
        <span className="mc-ko-note">{t("ko.hidden")} · {t("ko.orderOnly")}</span>
      </header>
      {/* The one provenance line that stays: a whole card borrowed from an earlier season must say so. */}
      {data.coverage.reusedFrom && (
        <p className="mc-ko-reused">{t("mc.ko.reusedFrom").replace("{season}", data.coverage.reusedFrom.season)}</p>
      )}
      {data.insights && <KoInsightsStrip insights={data.insights} format={format} />}
      <div className="mc-ko-sides">
        <KoSide ko={data} side="koTargets" trend={trend} format={format} onPreviewOpen={onPreviewOpen} />
        <KoSide ko={data} side="koedBy" trend={trend} format={format} onPreviewOpen={onPreviewOpen} />
      </div>
    </section>
  );
}
