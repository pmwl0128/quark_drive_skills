import type { RosterSnapshot } from "./persist.ts";
import { makeMon, withMoves, type FieldState, type MonState } from "./state.ts";

type Build = Pick<MonState, "slug" | "ability" | "item" | "nature" | "moves" | "sps" | "boosts" | "status" | "curHP">;

/** Transient router state. Damage reads A → B, survival tuning reads B → A. */
export function duelDraft(tab: "damage" | "tune", attacker: Build, defender: Build, move: string,
  frame: FieldState, crit: boolean, note: string) {
  const tune = tab === "tune";
  const build = (m: Build, selected?: string) => withMoves({
    ...makeMon(m.slug), ability: m.ability, item: m.item, nature: m.nature, pinned: true,
    sps: { ...m.sps }, boosts: { ...m.boosts }, status: m.status, curHP: m.curHP,
  }, selected && !m.moves.includes(selected) ? [selected, ...m.moves] : m.moves);
  const atk = build(attacker, move), def = build(defender);
  const slot = Math.max(0, atk.moves.indexOf(move));
  const { single_target: singleA, ...a } = frame.sides.a;
  const { single_target: singleB, ...b } = frame.sides.b;
  const roster: RosterSnapshot = {
    teams: tune ? { a: [def], b: [atk] } : { a: [atk], b: [def] },
    active: { a: 0, b: 0 }, slot: tune ? { a: 0, b: slot } : { a: slot, b: 0 },
    field: { ...frame, sides: tune ? { a: b, b: a } : { a, b } },
  };
  return { roster, note, crit: { a: !tune && crit, b: tune && crit },
    single: { a: !!(tune ? singleB : singleA), b: !!(tune ? singleA : singleB) } };
}

export type DuelDraft = ReturnType<typeof duelDraft>;
