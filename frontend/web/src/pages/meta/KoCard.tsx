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
  FormatId, KoInsightsDto, KoMoveEntryDto, KoRelationEntryDto, MetaKoDto, MetaKoTrendDto,
} from "@pokemon-champions/protocol";
import { Link } from "react-router-dom";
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

function RelationRow({ title, items, format }: {
  title: string;
  items: KoRelationEntryDto[];
  format: FormatId;
}) {
  const { lang } = useLang();
  const t = useMetaT();
  if (!items.length) return null;
  return (
    <div className="mc-ko-rel-row">
      <span className="mc-ko-rel-label">{title}</span>
      <div className="mc-ko-rel-chips">
        {items.slice(0, 6).map((item) => {
          const coords: string[] = [];
          if (item.koTargetsPos != null) coords.push(`→#${item.koTargetsPos}`);
          if (item.koedByPos != null) coords.push(`←#${item.koedByPos}`);
          if (item.usageRank != null) coords.push(`U#${item.usageRank}`);
          return (
            <Link
              key={`${item.slug}-${item.nationalDex ?? item.name}`}
              to={`/meta/${item.slug}?format=${format}`}
              className="mc-ko-rel-chip"
              title={`${displayName(item, lang)} (${coords.join(" · ")}${item.reverseTargetsPos != null ? ` · rev→#${item.reverseTargetsPos}` : ""}${item.reverseKoedByPos != null ? ` · rev←#${item.reverseKoedByPos}` : ""}${item.reverseSourceForm ? ` [${item.reverseSourceForm}]` : ""})`}
            >
              <span>{displayName(item, lang)}</span>
              <span className="mc-ko-rel-meta num">{coords.join(" ")}</span>
              {item.reciprocalTop5 && <span className="mc-ko-rel-tag">{t("ko.insights.top5Mutual")}</span>}
              {item.formCollapsed && <span className="mc-ko-rel-tag" title={t("ko.formCollapsed")} aria-label={t("ko.formCollapsed")}>形</span>}
            </Link>
          );
        })}
      </div>
    </div>
  );
}

function KoInsightsStrip({ insights, format }: { insights: KoInsightsDto; format: FormatId }) {
  const t = useMetaT();
  const dp = insights.deathProfile;
  const hasAnyRel = insights.overrepresentedThreats.length > 0
    || insights.asymmetricUnfavorable.length > 0
    || insights.asymmetricFavorable.length > 0
    || insights.mutualExchanges.length > 0
    || insights.highExposureBaseline.length > 0;
  if (!hasAnyRel && !dp?.available) return null;
  const physPct = dp?.available && dp.physicalShare != null ? Math.round(dp.physicalShare * 100) : null;
  const specPct = dp?.available && dp.specialShare != null ? Math.round(dp.specialShare * 100) : null;
  return (
    <div className="mc-ko-insights">
      <div className="mc-ko-insights-head">
        <strong>{t("ko.insights.title")}</strong>
        <span className="mc-ko-insights-disc">{t("ko.insights.disclaimer")}</span>
      </div>
      {hasAnyRel && (
        <div className="mc-ko-rel-grid">
          <RelationRow title={t("ko.insights.overrep")} items={insights.overrepresentedThreats} format={format} />
          <RelationRow title={t("ko.insights.asymUnfav")} items={insights.asymmetricUnfavorable} format={format} />
          <RelationRow title={t("ko.insights.asymFav")} items={insights.asymmetricFavorable} format={format} />
          <RelationRow title={t("ko.insights.mutual")} items={insights.mutualExchanges} format={format} />
          <RelationRow title={t("ko.insights.highExp")} items={insights.highExposureBaseline} format={format} />
        </div>
      )}
      {dp?.available && physPct != null && specPct != null && (
        <div className="mc-ko-death-bar">
          <span className="mc-ko-rel-label">{t("ko.insights.deathSplit")}</span>
          <div className="mc-ko-split-wrap">
            <div className="mc-ko-split-track" aria-hidden="true">
              <i className="mc-ko-split-phys" style={{ width: `${physPct}%` }} />
              <i className="mc-ko-split-spec" style={{ width: `${specPct}%` }} />
            </div>
            <span className="mc-ko-split-text num">
              {t("ko.insights.physSpec")
                .replace("{phys}", String(physPct))
                .replace("{spec}", String(specPct))
                .replace("{sum}", String(dp.coverageSumPct ?? 0))}
            </span>
          </div>
        </div>
      )}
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
