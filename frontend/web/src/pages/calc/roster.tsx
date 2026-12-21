/** The roster every calc tool shares.
 *
 * Both teams with their builds, which mon each side has up, each side's selected move, and the
 * battle frame (format, weather, terrain, side conditions) live here, above the tabs, so a team
 * built or edited in one tool is the team the next tool opens on. Side "a" is ours (the
 * calculator's 我方队伍, the bulk tool's defender), side "b" the opponents'. Tools keep only their
 * own reading state locally — the calculator's roll and crit, the bulk tool's targets — and derive
 * whatever narrower view they need (the bulk tool reads only the conditions its solver carries).
 *
 * The environment auto-fill runs here too, once for every tool: two tools filling the same slot
 * would race each other and double the lookups.
 *
 * A future tool (the speed line) joins by reading `useRoster()` and mapping `MonState` onto its own
 * row shape; `swaps` tells any tool when the two sides changed places. */
import { STAT_KEYS, type NatureDto } from "@pokemon-champions/protocol";
import {
  createContext, useCallback, useContext, useEffect, useMemo, useRef, useState,
  type Dispatch, type ReactNode, type SetStateAction,
} from "react";
import { markTuneFillApplied, readTeamMembers, takeCalcTeams, takeTuneFill,
  type CalcMember } from "../../lib/team.ts";
import type { DexIndexEntry } from "../../runtime/adapter.ts";
import { useRuntime } from "../../runtime/context.tsx";
import type { ItemRef } from "../../runtime/projection.ts";
import { useBuildOptions } from "../../components/build/inputs.tsx";
import { autofillSig, buildConfigSig, sideIsBare } from "../../lib/buildState.ts";
import { cloneSps, type Baseline } from "./tune/model.ts";
import { TEAM_SIZE } from "../../lib/battle.ts";
import { loadRoster, saveRoster, type RosterSnapshot } from "./duel/persist.ts";
import type { DuelDraft } from "./duel/draft.ts";
import { applyEntryFields, entryFieldPlan, resolveEntryFields, type EntryFieldPlan, type EntryFields } from "./duel/entryFields.ts";
import {
  EMPTY_FIELD, applyBuildOption, makeMon, newMonUid, withMoves, type FieldState, type MonState,
  type SideId,
} from "./duel/state.ts";

type PerSide<T> = Record<SideId, T>;
const SIDES: SideId[] = ["a", "b"];
/** Our side's demo Pokémon and the opponent's (dex slugs). */
const DEMO_PAIR: PerSide<string> = { a: "garchomp", b: "mimikyu" };

interface RosterApi {
  draft?: DuelDraft;
  teams: PerSide<MonState[]>;
  active: PerSide<number>;
  /** Each side's selected move slot (the move that side's result reads). */
  slot: PerSide<number>;
  field: FieldState;
  /** Sources on the two active members, and the independently resolved weather/terrain result. */
  entryFields: { plan: EntryFieldPlan; choices: Partial<EntryFields> };
  /** Increments on every `swapSides()`; tools reset side-bound view state when it changes. */
  swaps: number;
  setTeams: Dispatch<SetStateAction<PerSide<MonState[]>>>;
  setActive: Dispatch<SetStateAction<PerSide<number>>>;
  setSlot: Dispatch<SetStateAction<PerSide<number>>>;
  setField: Dispatch<SetStateAction<FieldState>>;
  /** Attack and defence change places: teams, who is up, selected moves and side conditions. */
  swapSides: () => void;
  /** A fresh copy of this side's demo Pokemon (what a reset side starts from); blank until the
   * demo pair has loaded. */
  demoMon: (side: SideId) => MonState;
  /** The spread a Pokémon arrived with — an import, an environment build, or first sight — which
   * 还原 on the durability and Speed tools puts back. Kept here so both tools restore to one point. */
  baselineOf: (mon: MonState) => Baseline;
}

const RosterContext = createContext<RosterApi | null>(null);

export function useRoster(): RosterApi {
  const roster = useContext(RosterContext);
  if (!roster) throw new Error("useRoster outside RosterProvider");
  return roster;
}

export function fromCalcMember(member: CalcMember, dex: DexIndexEntry[]): MonState {
  // A member may name its species instead of a slug (a team-json carries canonical names); the dex
  // the page already holds is the resolver, so the hand-off never has to slugify by hand.
  const slug = member.slug ?? (member.species ? dex.find((e) => e.name === member.species)?.slug ?? "" : "");
  return withMoves({
    ...makeMon(slug), pinned: member.pinned === true,
    ability: member.ability ?? "", item: member.item ?? "", nature: member.nature ?? "",
    sps: (member.sps ?? {}) as MonState["sps"],
  }, member.moves ?? []);
}

/** Where the roster starts: an explicit hand-off outranks the saved workspace, which outranks the
 * demo pair. The calculator's hand-off names both teams; a build session's hand-off names ours.
 * `demo` marks a start with nothing to restore: its blank slots take the demo pair once it loads. */
function initialRoster(dex: DexIndexEntry[]): RosterSnapshot & { demo?: boolean } {
  const saved = loadRoster();
  const base: RosterSnapshot & { demo?: boolean } = saved ?? {
    teams: { a: [makeMon()], b: [makeMon()] },
    active: { a: 0, b: 0 }, slot: { a: 0, b: 0 },
    field: { ...EMPTY_FIELD, sides: { a: {}, b: {} } },
    demo: true,
  };
  const calcFill = takeCalcTeams();
  if (calcFill) {
    const side = (list: CalcMember[]): MonState[] =>
      list.length ? list.slice(0, TEAM_SIZE).map((member) => fromCalcMember(member, dex)) : [makeMon()];
    return {
      teams: { a: side(calcFill.attackers), b: side(calcFill.defenders) },
      active: { a: 0, b: 0 }, slot: { a: 0, b: 0 },
      field: { ...EMPTY_FIELD, format: calcFill.format, sides: { a: {}, b: {} } },
    };
  }
  const tuneFill = takeTuneFill();
  if (tuneFill && !tuneFill.applied) {
    const ours = readTeamMembers(tuneFill.team).flatMap((member) => {
      if (!dex.some((entry) => entry.name === member.species)) return [];
      return [fromCalcMember({
        species: member.species, pinned: true,
        ability: member.ability ?? undefined, item: member.item ?? undefined,
        nature: member.nature ?? undefined, sps: member.spread ?? undefined, moves: member.moves,
      }, dex)];
    }).slice(0, TEAM_SIZE);
    markTuneFillApplied();
    if (ours.length) {
      const format = (tuneFill.team as { format?: unknown } | null)?.format === "double" ? "double" : "single";
      return { ...base, teams: { ...base.teams, a: ours }, active: { ...base.active, a: 0 },
        field: { ...base.field, format } };
    }
  }
  return base;
}

export function RosterProvider({ dex, items, natures, children, draft }: {
  draft?: DuelDraft;
  dex: DexIndexEntry[]; items: ItemRef[]; natures: NatureDto[]; children: ReactNode;
}) {
  const { adapter } = useRuntime();
  const [initial] = useState<RosterSnapshot & { demo?: boolean }>(() => draft?.roster ?? initialRoster(dex));
  const [teams, setTeams] = useState(initial.teams);
  const [active, setActive] = useState(initial.active);
  const [slot, setSlot] = useState(initial.slot);
  const [field, setField] = useState(initial.field);
  const [swaps, setSwaps] = useState(0);
  const loadBuildOptions = useBuildOptions();

  // Trigger only on a changed entry source or (for a conflict) a changed speed input. Manual field
  // picks and tab navigation are not new switch-ins and must not immediately reapply the default.
  const neutral = natures.find((nature) => nature.upStat === nature.downStat)?.name ?? "Serious";
  const entryPlan = entryFieldPlan(teams, active, field, dex, items, neutral);
  const entryKey = JSON.stringify([entryPlan.weather.key, entryPlan.terrain.key]);
  // A replay already observed its field. Loading it is not a fresh switch-in.
  const appliedEntries = useRef({ weather: draft ? entryPlan.weather.key : "", terrain: draft ? entryPlan.terrain.key : "" });
  const [resolvedEntries, setResolvedEntries] = useState<{
    weather?: { key: string; choice: EntryFields["weather"] };
    terrain?: { key: string; choice: EntryFields["terrain"] };
  }>({});
  useEffect(() => {
    const weatherChanged = appliedEntries.current.weather !== entryPlan.weather.key;
    const terrainChanged = appliedEntries.current.terrain !== entryPlan.terrain.key;
    if (!weatherChanged && !terrainChanged) return;
    let live = true;
    void resolveEntryFields(adapter, entryPlan).then((choices) => {
      if (!live) return;
      const updates: Partial<EntryFields> = {};
      if (weatherChanged) {
        appliedEntries.current.weather = entryPlan.weather.key;
        updates.weather = choices.weather;
      }
      if (terrainChanged) {
        appliedEntries.current.terrain = entryPlan.terrain.key;
        updates.terrain = choices.terrain;
      }
      setResolvedEntries((previous) => ({ ...previous,
        ...(weatherChanged ? { weather: { key: entryPlan.weather.key, choice: choices.weather } } : {}),
        ...(terrainChanged ? { terrain: { key: entryPlan.terrain.key, choice: choices.terrain } } : {}),
      }));
      // A user may have made a manual choice while the speed worker was answering. Do not let
      // that older automatic comparison overwrite it, and keep the other channel independent.
      setField((previous) => applyEntryFields(previous, {
        ...(previous.weather === field.weather ? { weather: updates.weather } : {}),
        ...(previous.terrain === field.terrain ? { terrain: updates.terrain } : {}),
      }));
    });
    return () => { live = false; };
  }, [adapter, entryKey]);
  const entryFields = { plan: entryPlan, choices: {
    ...(resolvedEntries.weather?.key === entryPlan.weather.key ? { weather: resolvedEntries.weather.choice } : {}),
    ...(resolvedEntries.terrain?.key === entryPlan.terrain.key ? { terrain: resolvedEntries.terrain.choice } : {}),
  } };

  // The demo pair: Garchomp against Mimikyu, each with its first singles build (the highest-share
  // real joint configuration). The species are fixed because the pair demonstrates the tools well;
  // the builds are read from the live data, so they follow the environment instead of freezing one
  // period's sets into code. They are singles builds whatever format the page opens in, and they
  // are not auto-fills, so a format switch leaves them as they are.
  const [demo, setDemo] = useState<PerSide<MonState | null>>({ a: null, b: null });
  const demoSlots = useRef(initial.demo ? { a: initial.teams.a[0]!.uid, b: initial.teams.b[0]!.uid } : null);
  const loadOptions = useRef(loadBuildOptions);
  loadOptions.current = loadBuildOptions;
  useEffect(() => {
    let live = true;
    (async () => {
      const [a, b] = await Promise.all(SIDES.map(async (side) => {
        const slug = DEMO_PAIR[side];
        const option = (await loadOptions.current(slug, "single"))[0];
        return option ? applyBuildOption(makeMon(slug), option, 0) : makeMon(slug);
      }));
      if (!live || !a || !b) return;
      const pair = { a, b };
      setDemo(pair);
      const slots = demoSlots.current;
      demoSlots.current = null;
      if (!slots) return;
      // Only a slot still exactly as it started takes the demo: anything picked meanwhile stays.
      setTeams((previous) => {
        let next = previous;
        for (const side of SIDES) {
          const team = next[side];
          if (team.length === 1 && team[0]!.uid === slots[side] && !team[0]!.slug) {
            next = { ...next, [side]: [{ ...pair[side], uid: newMonUid() }] };
          }
        }
        return next;
      });
    })().catch((error) => console.error("demo roster failed:", error));
    return () => { live = false; };
  }, []);
  const demoMon = useCallback((side: SideId): MonState => {
    const template = demo[side];
    return template ? { ...template, uid: newMonUid() } : makeMon();
  }, [demo]);

  useEffect(() => {
    if (!draft) saveRoster({ teams, active, slot, field });
  }, [teams, active, slot, field, draft]);

  // Observed-build-first environment auto-fill. A fresh pick is seeded from the first card (the
  // highest-share joint configuration, Meta only without an aggregate). A FORMAT switch re-seeds
  // only mons still carrying an untouched auto-fill; hand-edited and handed-over (pinned) builds
  // are never overwritten.
  const fillTokens = useRef(new Set<string>());
  // A Mega picked by name holds its stone and its one ability from the first render (the cards pin
  // them); those are the form, not a build, so such a mon still counts as bare and takes the fill.
  const bare = (mon: MonState) => sideIsBare(dex.find((entry) => entry.slug === mon.slug)?.isMega
    ? { ...mon, item: "", ability: "" } : mon);
  const seedable = (mon: MonState) =>
    bare(mon) || (mon.autoSig != null && autofillSig(mon, mon.moves) === mon.autoSig);
  useEffect(() => {
    for (const side of SIDES) {
      for (const mon of teams[side]) {
        if (!mon.slug || mon.pinned || !seedable(mon)) continue;
        // One attempt per (format, mon, species): once seeded, a re-run must not fire a second fill
        // just because the build now matches its own signature.
        const token = `${field.format}:${mon.uid}:${mon.slug}`;
        if (fillTokens.current.has(token)) continue;
        fillTokens.current.add(token);
        void loadBuildOptions(mon.slug, field.format).then((options) => {
          const option = options[0];
          if (!option) return;
          // Re-check at APPLY time: the mon may have moved sides (a swap), changed species or been
          // edited while the lookup was in flight.
          setTeams((previous) => {
            for (const at of SIDES) {
              const index = previous[at].findIndex((candidate) => candidate.uid === mon.uid);
              const current = previous[at][index];
              if (!current) continue;
              if (current.slug !== mon.slug || current.pinned || !seedable(current)) return previous;
              const next = [...previous[at]];
              next[index] = applyBuildOption(current, option, 0, true);
              return { ...previous, [at]: next };
            }
            return previous;
          });
        });
      }
    }
  }, [field.format, teams]);

  const swapSides = useCallback(() => {
    setTeams((current) => ({ a: current.b, b: current.a }));
    setActive((current) => ({ a: current.b, b: current.a }));
    setSlot((current) => ({ a: current.b, b: current.a }));
    // A screen belongs to the side that set it, so it travels with that team.
    setField((current) => ({ ...current, sides: { a: current.sides.b, b: current.sides.a } }));
    setSwaps((count) => count + 1);
  }, []);

  // A mon that is exactly an environment card right now (picked or auto-filled, on any tab) takes
  // that card as its point; hand edits after that do not move it.
  const baselines = useRef(new Map<string, Baseline>());
  const baselineOf = useCallback((mon: MonState): Baseline => {
    const exact = !!mon.buildRef && mon.buildRef.signature === buildConfigSig(mon);
    let baseline = baselines.current.get(mon.uid);
    if (!baseline || (exact && (baseline.nature !== mon.nature
      || STAT_KEYS.some((key) => (baseline!.sps[key] ?? 0) !== (mon.sps[key] ?? 0))))) {
      baseline = { sps: cloneSps(mon.sps), nature: mon.nature };
      baselines.current.set(mon.uid, baseline);
    }
    return baseline;
  }, []);

  const value = useMemo<RosterApi>(() => ({
    teams, active, slot, field, entryFields, swaps, setTeams, setActive, setSlot, setField, swapSides, demoMon,
    baselineOf, draft,
  }), [teams, active, slot, field, resolvedEntries, swaps, swapSides, demoMon, baselineOf, draft]);
  return <RosterContext.Provider value={value}>{children}</RosterContext.Provider>;
}
