/** Dual-side handoff from /calc (teams.a + teams.b + field) to /matchup?mode=actual. It sits beside
 * the all-pairs grid's compute control: both answer "what do these two teams do to each other". */
import { useNavigate } from "react-router-dom";
import { HintButton } from "../../components/HintButton.tsx";
import { stashMatchupFill, type MatchupConditionsFill } from "../../lib/team.ts";
import type { DexIndexEntry } from "../../runtime/adapter.ts";
import { useRuntime } from "../../runtime/context.tsx";
import { sideTeamDoc } from "./LibraryTransfers.tsx";
import { useCalcT } from "./messages.ts";
import { useRoster } from "./roster.tsx";

export function CalcMatchupHandoff({ dex }: { dex: DexIndexEntry[] }) {
  const { can } = useRuntime();
  const t = useCalcT();
  const navigate = useNavigate();
  const { teams, field } = useRoster();
  if (!can("team.matchup")) return null;
  const teamA = sideTeamDoc(teams.a, field.format, dex);
  const teamB = sideTeamDoc(teams.b, field.format, dex);
  const send = () => {
    if (!teamA) return;
    const conditions: MatchupConditionsFill = {};
    if (field.weather) conditions.weather = field.weather;
    if (field.terrain) conditions.terrain = field.terrain;
    if (field.trickRoom) conditions.trick_room = true;
    stashMatchupFill({
      source: "calc",
      label: t("calc.title"),
      format: field.format,
      team: teamA,
      ...(teamB ? { opponents: teamB } : {}),
      ...(Object.keys(conditions).length > 0 ? { conditions } : {}),
      initialView: teamB ? "selection" : "check",
    });
    navigate("/matchup?mode=actual");
  };
  return (
    <HintButton className="ghost-btn calc-matchup-handoff" hint={t("calc.sendMatchupHint")}
      disabled={!teamA} onClick={send}>
      {t("calc.sendMatchup")}
    </HintButton>
  );
}
