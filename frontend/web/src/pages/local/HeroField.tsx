/** The home hero's right side: the current environment's front line — singles and doubles, top five
 * each — as sprites that open their environment page. It reads the same ranking the environment page
 * reads, keeps its size while loading (no layout shift), and leaves a failed format out. */
import type { FormatId } from "@pokemon-champions/protocol";
import { Link } from "react-router-dom";
import { GameImage } from "../../components/GameImage.tsx";
import { useRanking } from "../../hooks.ts";
import { displayName, useLang, useT } from "../../i18n.ts";
import { useLocalT } from "./messages.ts";

const FIELD_TOP = 5;
const FORMATS: readonly FormatId[] = ["single", "double"];

function FieldRow({ format }: { format: FormatId }) {
  const st = useT();
  const { lang } = useLang();
  const ranking = useRanking(format);
  if (ranking.status === "error") return null;
  const rows = ranking.status === "ready" ? ranking.data.rows.slice(0, FIELD_TOP) : [];
  return (
    <div className="console-field-row" data-format={format}>
      <Link className="console-field-format" to={`/ranking?format=${format}`}>{st(`format.${format}`)}</Link>
      <ol className="console-field-mons">
        {Array.from({ length: FIELD_TOP }, (_, index) => {
          const row = rows[index];
          if (!row) return <li key={index} className="console-field-slot" aria-hidden />;
          const name = displayName(row, lang);
          return (
            <li key={row.slug}>
              <Link className="console-field-mon" to={`/meta/${row.slug}?format=${format}`} title={`#${row.rank} ${name}`}>
                <GameImage assetKey={row.key ?? `pokemon:${row.slug}`} role="card" alt="" />
                <span className="console-field-rank num" aria-hidden>{row.rank}</span>
                <span className="sr-only">{`#${row.rank} ${name}`}</span>
              </Link>
            </li>
          );
        })}
      </ol>
    </div>
  );
}

export function HeroField() {
  const t = useLocalT();
  return (
    <aside className="console-field" aria-label={t("fieldTitle")}>
      <p className="console-field-title">{t("fieldTitle")}</p>
      {FORMATS.map((format) => <FieldRow key={format} format={format} />)}
    </aside>
  );
}
