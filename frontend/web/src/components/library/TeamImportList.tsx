/** The reader's saved teams as a pick list: defaults to the page's current format while letting the
 * reader freely switch between Single and Double shelves (adapting the picked TeamDoc to the page's
 * format). Loaded only when the list opens, so the page itself never pays for the library store. */
import type { FormatId, TeamDoc } from "@pokemon-champions/protocol";
import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { SegmentedControl } from "../SegmentedControl.tsx";
import { useDexByName } from "../../hooks.ts";
import { useLang } from "../../i18n.ts";
import { useLibrary } from "../../lib/library/hooks.ts";
import { boxById, teamDocOf } from "../../lib/library/repo.ts";
import { fill, useLibraryT } from "./messages.ts";
import { SpriteRow, useTeamLabel } from "./shared.tsx";
import "./styles.team-import.css";
import { TeamImageImport } from "./TeamImageImport.tsx";

export default function TeamImportList(props: Parameters<typeof SavedTeams>[0]) {
  return <div className="team-import-list"><TeamImageImport format={props.format} replaceCurrent={props.replaceCurrent}
    onPick={doc => props.onPick(doc, "")} /><SavedTeams {...props} /></div>;
}

function SavedTeams({ format, onPick, autoFocus = false, initialLimit = Infinity }: {
  format: FormatId;
  onPick: (doc: TeamDoc, name: string) => void;
  autoFocus?: boolean;
  initialLimit?: number;
  replaceCurrent?: boolean;
}) {
  const t = useLibraryT();
  const { lang } = useLang();
  const dex = useDexByName();
  const teamLabel = useTeamLabel(dex, lang);
  const state = useLibrary();
  const list = useRef<HTMLDivElement>(null);
  const listId = useId();
  const [browseFormat, setBrowseFormat] = useState<FormatId>(format);
  const [expanded, setExpanded] = useState(false);
  const ready = state !== undefined && state !== "unavailable";
  useEffect(() => setBrowseFormat(format), [format]);
  useEffect(() => setExpanded(false), [browseFormat, initialLimit]);
  useEffect(() => {
    if (autoFocus) list.current?.querySelector<HTMLElement>("button:not(:disabled), a")?.focus();
  }, [autoFocus, ready, format]);
  if (state === undefined) return <p className="team-import-note muted">{t("lib.loading")}</p>;
  if (state === "unavailable") return <p className="team-import-note muted">{t("lib.unavailable")}</p>;
  const byId = boxById(state);
  const countByFormat = (target: FormatId) =>
    state.teams.filter((team) => team.format === target && teamDocOf(team, byId)).length;
  const teams = state.teams
    .filter((team) => team.format === browseFormat)
    .sort((a, b) => a.slot - b.slot)
    .flatMap((team) => {
      const doc = teamDocOf(team, byId);
      return doc ? [{ team, doc }] : [];
    });
  const totalSaved = countByFormat("single") + countByFormat("double");
  return (
    <div ref={list} className="team-import-choices">
      {totalSaved > 0 && (
        <div className="team-import-format-bar">
          <SegmentedControl kind="radio" value={browseFormat} onChange={setBrowseFormat} className="seg"
            ariaLabel={t("lib.formatPick")}
            items={(["single", "double"] as const).map((id) => ({
              id,
              label: <>{t(`format.${id}`)} <span className="num">({countByFormat(id)})</span></>,
            }))} />
        </div>
      )}
      {!teams.length ? (
        <p className="team-import-note muted">
          {fill(t("lib.import.none"), { format: t(`format.${browseFormat}`) })}
          {totalSaved > 0 && <> {t("lib.import.otherFormatHint")}</>}
          {" "}<Link to="/teams">{t("dock.openPage")} →</Link>
        </p>
      ) : (
        <>
          <div id={listId}>
          {teams.slice(0, expanded ? undefined : initialLimit).map(({ team, doc }) => {
            const label = teamLabel(team.name, doc);
            const adapted = doc.format === format ? doc : { ...doc, format };
            return (
              <button key={team.id} type="button" role="menuitem" className="team-import-row"
                      onClick={() => onPick(adapted, label.text)}>
                <span className="team-import-no num">{team.slot + 1}</span>
                <span className="team-import-main">
                  <span className={`team-import-name${label.auto ? " auto" : ""}`}>{label.text}</span>
                  <SpriteRow species={doc.pokemon.map((mon) => mon.species)} dex={dex} lang={lang}
                             className="team-import-sprites" />
                </span>
                <span className="team-import-count num">{doc.pokemon.length}/6</span>
              </button>
            );
          })}
          </div>
          {teams.length > initialLimit && <button type="button" className="team-import-more" role="menuitem"
            aria-expanded={expanded} aria-controls={listId}
            onClick={() => setExpanded(!expanded)}>
            {expanded ? t("lib.import.less") : fill(t("lib.import.more"), { n: teams.length - initialLimit })}
          </button>}
        </>
      )}
    </div>
  );
}
