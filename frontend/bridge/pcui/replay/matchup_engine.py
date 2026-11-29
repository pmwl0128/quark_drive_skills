"""Live turn-by-turn matchup & damage matrix calculator powered by `@smogon/calc` gen 0.

Batches all bidirectional move damage calculations and speed lines for a turn into minimal
quickjs-ng calls, honoring:
  - Live active state (boosts, status, abilityOn, exact mine HP, foe percent+color HP interval)
  - Bench state for `brought` / `full_team` scopes (neutral boosts, retained HP/status, live field)
  - Doubles spread vs single-target accurately (`singleTarget` override without altering 2/3 screens)
  - Trick Room speed-order inversion and inferred speed-envelope comparison
  - Response size tiering (`full` / `standard` / `compact`) for desktop review vs public VPS API
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from .damage_infer import FoeInferenceReport
from .dex_runtime import DexRuntime, get_dex_runtime
from .hp_reading import hp_interval
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .speed_infer import _speed_payload
from .state import ChampionsBattleState, MemberState


def _current_hp_ko_against_foe(rolls: list[int], foe: MemberState, max_hp: int) -> dict[str, Any]:
    """Evaluate immediate KO probability against foe's current official HP reading (percent+color)."""
    if not rolls or max_hp <= 0:
        return {"possibleNow": False, "guaranteedNow": False, "pessimisticChance": 0.0, "optimisticChance": 0.0}
    if foe.fainted or foe.hp_reading.is_fainted:
        return {"possibleNow": True, "guaranteedNow": True, "pessimisticChance": 1.0, "optimisticChance": 1.0}
    iv = hp_interval(foe.hp_reading, max_hp)
    if iv is None:
        iv = (1, max_hp)
    lo_hp, hi_hp = iv
    # Optimistic = foe at lo_hp (lowest HP compatible with reading); pessimistic = foe at hi_hp.
    opt = sum(1 for r in rolls if r >= lo_hp) / len(rolls)
    pes = sum(1 for r in rolls if r >= hi_hp) / len(rolls)
    return {
        "possibleNow": opt > 0.0,
        "guaranteedNow": pes >= 1.0,
        "pessimisticChance": round(pes, 4),
        "optimisticChance": round(opt, 4),
        "foeHpInterval": [lo_hp, hi_hp],
    }


def _current_hp_ko_against_mine(rolls: list[int], mine: MemberState) -> dict[str, Any]:
    """Exact immediate KO probability against our exact remaining integer HP."""
    cur = mine.current_hp
    if not rolls or cur is None or cur <= 0:
        return {"possibleNow": False, "guaranteedNow": False, "chance": 0.0}
    chance = sum(1 for r in rolls if r >= cur) / len(rolls)
    return {
        "possibleNow": chance > 0.0,
        "guaranteedNow": chance >= 1.0,
        "chance": round(chance, 4),
        "mineCurrentHp": cur,
    }


def _actor_for_matchup(member: MemberState, *, on_field: bool) -> dict[str, Any]:
    actor = member.to_calc_actor()
    if not on_field:
        actor["boosts"] = {}
        actor["abilityOn"] = False
    return actor


def _foe_actor_from_rep(foe: MemberState, rep: dict[str, Any], *, on_field: bool, ncp: NcpEnginePool, dex: DexRuntime) -> dict[str, Any]:
    form = rep.get("battleForm") or foe.battle_form
    item = "" if (foe.item_consumed or foe.item_knocked_off) else (rep.get("item") or "")
    # If the battle form is Mega, always keep required stone.
    bf_fact = dex.pokemon(form)
    if bf_fact and bf_fact.is_mega and bf_fact.required_item:
        item = bf_fact.required_item
    spread = dict(rep.get("spread") or {"hp": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0, "spe": 0})
    actor: dict[str, Any] = {
        "name": form,
        "item": item,
        "ability": rep.get("ability") or "",
        "nature": rep.get("nature") or "Serious",
        "sps": spread,
        "moves": list(rep.get("moves") or []),
        "status": foe.status,
        "boosts": {k: v for k, v in foe.boosts.items() if k in ("atk", "def", "spa", "spd", "spe") and v != 0} if on_field else {},
        "abilityOn": foe.ability_on if on_field else False,
    }
    if bf_fact is not None:
        max_hp = ncp.stat_hp_table(bf_fact.stats["hp"])[int(spread.get("hp", 0))]
        iv = hp_interval(foe.hp_reading, max_hp)
        if iv is not None and iv[1] > 0:
            actor["curHP"] = (iv[0] + iv[1]) // 2
    return actor


def _summarize_check(offense_rows: list[dict[str, Any]], incoming_rows: list[dict[str, Any]], acts_first: str | None) -> dict[str, Any]:
    best_off = max(offense_rows, key=lambda r: r.get("maxPercent", 0.0), default=None)
    best_inc = max(incoming_rows, key=lambda r: r.get("maxPercent", 0.0), default=None)
    can_ko_now = bool(best_off and (best_off.get("currentHpKo") or {}).get("guaranteedNow"))
    can_possible_ko_now = bool(best_off and (best_off.get("currentHpKo") or {}).get("possibleNow"))
    foe_can_ko_now = bool(best_inc and (best_inc.get("currentHpKo") or {}).get("possibleNow"))
    foe_guaranteed_ko_now = bool(best_inc and (best_inc.get("currentHpKo") or {}).get("guaranteedNow"))
    safe_same_field = (acts_first == "mine" and can_ko_now) or (not foe_can_ko_now)
    return {
        "bestOffenseMove": best_off["move"] if best_off else None,
        "bestOffenseMaxPct": best_off["maxPercent"] if best_off else 0.0,
        "bestIncomingMove": best_inc["move"] if best_inc else None,
        "bestIncomingMaxPct": best_inc["maxPercent"] if best_inc else 0.0,
        "mineGuaranteedKoNow": can_ko_now,
        "minePossibleKoNow": can_possible_ko_now,
        "foePossibleKoNow": foe_can_ko_now,
        "foeGuaranteedKoNow": foe_guaranteed_ko_now,
        "sameFieldImmediateSafe": safe_same_field,
    }


def compute_matchup_matrix(
    *,
    state: ChampionsBattleState,
    per_foe_priors: dict[int, dict[str, Any]],
    inferences: dict[int, FoeInferenceReport],
    scope: str = "active",
    top_k_sets: int = 2,
    detail_level: str = "standard",
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
) -> dict[str, Any] | None:
    if scope == "none":
        return None
    dex = dex or get_dex_runtime()
    ncp = ncp or get_ncp_pool()

    active_mine = {m.index for m in state.mine_team if m.active_slot is not None and not m.fainted}
    active_foe = {m.index for m in state.foe_team if m.active_slot is not None and not m.fainted}

    if scope == "active":
        mine_list = [m for m in state.mine_team if m.index in active_mine]
        foe_list = [m for m in state.foe_team if m.index in active_foe]
    elif scope == "brought":
        mine_list = [m for m in state.mine_team if m.brought and not m.fainted]
        foe_list = [m for m in state.foe_team if m.brought and not m.fainted]
    else:  # full_team
        mine_list = [m for m in state.mine_team if not m.fainted]
        foe_list = [m for m in state.foe_team if not m.fainted]

    if not mine_list or not foe_list:
        return {"scope": scope, "field": state._field_snapshot(), "trickRoom": state.trick_room, "pairs": []}

    field_snap = state._field_snapshot()
    # Count alive targets on each side to detect doubles single-target situations accurately.
    foe_active_alive = len(active_foe)
    mine_active_alive = len(active_mine)

    # ---- Step 1: Collect all speed requests & damage requests for one batched pass ----
    speed_reqs: list[dict[str, Any]] = []
    mine_speed_idx: dict[int, int] = {}
    foe_speed_idx: dict[tuple[int, int], int] = {}

    for m in mine_list:
        on_f = m.index in active_mine
        st_dict = m.combat_state_dict() if on_f else {"boosts": {}, "status": m.status, "abilityOn": False}
        mine_speed_idx[m.index] = len(speed_reqs)
        speed_reqs.append(_speed_payload(
            name=m.battle_form,
            nature=m.nature or "Serious",
            spe_sp=int((m.spread or {}).get("spe", 0)),
            ability=m.ability or "",
            item="" if (m.item_consumed or m.item_knocked_off) else (m.item or ""),
            state=st_dict,
            field=field_snap,
            side_key="mineSide",
        ))

    foe_rep_actors: dict[tuple[int, int], tuple[dict[str, Any], dict[str, Any]]] = {}
    for f in foe_list:
        on_f = f.index in active_foe
        reps = (per_foe_priors.get(f.index) or {}).get("representativeSets") or []
        reps = reps[:top_k_sets]
        for r_idx, rep in enumerate(reps):
            actor = _foe_actor_from_rep(f, rep, on_field=on_f, ncp=ncp, dex=dex)
            foe_rep_actors[(f.index, r_idx)] = (rep, actor)
            foe_speed_idx[(f.index, r_idx)] = len(speed_reqs)
            st_dict = f.combat_state_dict() if on_f else {"boosts": {}, "status": f.status, "abilityOn": False}
            speed_reqs.append(_speed_payload(
                name=actor["name"],
                nature=actor["nature"],
                spe_sp=int((actor.get("sps") or {}).get("spe", 0)),
                ability=actor["ability"],
                item=actor["item"],
                state=st_dict,
                field=field_snap,
                side_key="foeSide",
            ))

    speed_out = ncp.speed_batch(speed_reqs)

    calc_reqs: list[dict[str, Any]] = []
    # (pair_key, rep_idx, direction, move_name, revealed_flag)
    calc_meta: list[tuple[tuple[int, int], int, str, str, bool]] = []

    # Build live active partner snapshots for Showdown doubles partner effects (Friend Guard, Ruin, Power Spot, etc.).
    mine_active_list = [m for m in state.mine_team if m.index in active_mine]
    foe_active_list = [f for f in state.foe_team if f.index in active_foe]

    def _mine_partner_for(m: MemberState) -> dict[str, Any] | None:
        if state.format != "double" or m.index not in active_mine:
            return None
        for other in mine_active_list:
            if other.index != m.index:
                return _actor_for_matchup(other, on_field=True)
        return None

    def _foe_partner_for(f: MemberState) -> dict[str, Any] | None:
        if state.format != "double" or f.index not in active_foe:
            return None
        for other in foe_active_list:
            if other.index != f.index:
                pair_actor = foe_rep_actors.get((other.index, 0))
                if pair_actor is not None:
                    return pair_actor[1]
        return None

    for m in mine_list:
        m_on = m.index in active_mine
        m_actor = _actor_for_matchup(m, on_field=m_on)
        m_partner = _mine_partner_for(m)
        m_dmg_moves = [mv for mv in m.moves if (dex.move(mv) and dex.move(mv).category != "Status")]
        for f in foe_list:
            f_on = f.index in active_foe
            f_partner = _foe_partner_for(f)
            reps = (per_foe_priors.get(f.index) or {}).get("representativeSets") or []
            reps = reps[:top_k_sets]
            revealed_set = set(f.revealed_moves)
            for r_idx, _ in enumerate(reps):
                rep, f_actor = foe_rep_actors[(f.index, r_idx)]
                # Mine -> Foe
                for mv in m_dmg_moves:
                    mv_fact = dex.move(mv)
                    single_t = bool(state.format == "double" and mv_fact and mv_fact.is_spread and foe_active_alive == 1 and f_on)
                    req_m2f: dict[str, Any] = {
                        "attacker": m_actor,
                        "defender": f_actor,
                        "move": mv,
                        "singleTarget": single_t,
                        "field": {
                            "format": state.format,
                            "weather": state.weather,
                            "terrain": state.terrain,
                            "trickRoom": state.trick_room,
                            "gravity": state.gravity,
                            "magicRoom": state.magic_room,
                            "wonderRoom": state.wonder_room,
                            "attackerSide": field_snap["mineSide"] if m_on else {},
                            "defenderSide": field_snap["foeSide"] if f_on else {},
                        },
                    }
                    if m_partner is not None:
                        req_m2f["attackerPartner"] = m_partner
                    if f_partner is not None:
                        req_m2f["defenderPartner"] = f_partner
                    calc_reqs.append(req_m2f)
                    calc_meta.append(((m.index, f.index), r_idx, "offense", mv, True))
                # Foe -> Mine
                f_moves = list(dict.fromkeys([*f.revealed_moves, *(rep.get("moves") or [])]))[:6]
                f_dmg_moves = [mv for mv in f_moves if (dex.move(mv) and dex.move(mv).category != "Status")]
                for mv in f_dmg_moves:
                    mv_fact = dex.move(mv)
                    single_t = bool(state.format == "double" and mv_fact and mv_fact.is_spread and mine_active_alive == 1 and m_on)
                    req_f2m: dict[str, Any] = {
                        "attacker": f_actor,
                        "defender": m_actor,
                        "move": mv,
                        "singleTarget": single_t,
                        "field": {
                            "format": state.format,
                            "weather": state.weather,
                            "terrain": state.terrain,
                            "trickRoom": state.trick_room,
                            "gravity": state.gravity,
                            "magicRoom": state.magic_room,
                            "wonderRoom": state.wonder_room,
                            "attackerSide": field_snap["foeSide"] if f_on else {},
                            "defenderSide": field_snap["mineSide"] if m_on else {},
                        },
                    }
                    if f_partner is not None:
                        req_f2m["attackerPartner"] = f_partner
                    if m_partner is not None:
                        req_f2m["defenderPartner"] = m_partner
                    calc_reqs.append(req_f2m)
                    calc_meta.append(((m.index, f.index), r_idx, "incoming", mv, mv in revealed_set))

    calc_out = ncp.calc_batch(calc_reqs) if calc_reqs else []

    # Group computed move rows back by (mine_idx, foe_idx, rep_idx, direction)
    grouped: dict[tuple[int, int, int, str], list[dict[str, Any]]] = {}
    mine_by_idx = {m.index: m for m in state.mine_team}
    foe_by_idx = {f.index: f for f in state.foe_team}

    for (pair_key, r_idx, direction, mv_name, rev_flag), out in zip(calc_meta, calc_out):
        if not isinstance(out, dict) or not out.get("ok"):
            continue
        m_idx, f_idx = pair_key
        rolls = [int(x) for x in (out.get("damage") or [])]
        def_hp = int(out.get("defenderHP") or 1)
        row: dict[str, Any] = {
            "move": mv_name,
            "min": int(out.get("min", 0)),
            "max": int(out.get("max", 0)),
            "minPercent": float(out.get("minPercent", 0.0)),
            "maxPercent": float(out.get("maxPercent", 0.0)),
            "isSpread": bool(out.get("is_spread", False)),
            "koChance": out.get("ko_chance"),
        }
        if direction == "offense":
            row["currentHpKo"] = _current_hp_ko_against_foe(rolls, foe_by_idx[f_idx], def_hp)
        else:
            row["revealed"] = rev_flag
            row["currentHpKo"] = _current_hp_ko_against_mine(rolls, mine_by_idx[m_idx])
        if int(out.get("hits") or 1) > 1:
            row["hits"] = int(out["hits"])
        if detail_level != "compact" and out.get("reactions"):
            row["reactions"] = out["reactions"]
        if detail_level == "full":
            row["rolls"] = rolls
            if out.get("per_hit_rolls"):
                row["perHitRolls"] = out["per_hit_rolls"]
            if out.get("description"):
                row["description"] = out.get("description")
        grouped.setdefault((m_idx, f_idx, r_idx, direction), []).append(row)

    # Assemble pair cards
    pairs: list[dict[str, Any]] = []
    for m in mine_list:
        m_on = m.index in active_mine
        ms_raw = speed_out[mine_speed_idx[m.index]]
        m_spd = int(ms_raw["finalSpeed"]) if isinstance(ms_raw, dict) and ms_raw.get("finalSpeed") is not None else None
        for f in foe_list:
            f_on = f.index in active_foe
            reps = (per_foe_priors.get(f.index) or {}).get("representativeSets") or []
            reps = reps[:top_k_sets]
            inf = inferences.get(f.index)
            inferred_spd_rel = None
            if inf and inf.live_speed.get("minSpeed") is not None and m_spd is not None:
                lo_s, hi_s = inf.live_speed["minSpeed"], inf.live_speed["maxSpeed"]
                if state.trick_room:
                    inferred_spd_rel = "mine_always_first" if m_spd < lo_s else ("foe_always_first" if m_spd > hi_s else "speed_overlap")
                else:
                    inferred_spd_rel = "mine_always_first" if m_spd > hi_s else ("foe_always_first" if m_spd < lo_s else "speed_overlap")

            variant_cards: list[dict[str, Any]] = []
            for r_idx, rep in enumerate(reps):
                fs_raw = speed_out[foe_speed_idx[(f.index, r_idx)]]
                f_spd = int(fs_raw["finalSpeed"]) if isinstance(fs_raw, dict) and fs_raw.get("finalSpeed") is not None else None
                acts_first: str | None = None
                if m_spd is not None and f_spd is not None:
                    if m_spd == f_spd:
                        acts_first = "tie"
                    elif state.trick_room:
                        acts_first = "mine" if m_spd < f_spd else "foe"
                    else:
                        acts_first = "mine" if m_spd > f_spd else "foe"

                off_rows = sorted(
                    grouped.get((m.index, f.index, r_idx, "offense"), []),
                    key=lambda r: (-r["maxPercent"], r["move"]),
                )
                inc_rows = sorted(
                    grouped.get((m.index, f.index, r_idx, "incoming"), []),
                    key=lambda r: (-r["maxPercent"], r["move"]),
                )
                if detail_level == "compact":
                    off_rows = off_rows[:2]
                    inc_rows = inc_rows[:2]

                variant_cards.append({
                    "variantRank": r_idx + 1,
                    "foeSet": {
                        "battleForm": rep.get("battleForm"),
                        "item": rep.get("item"),
                        "ability": rep.get("ability"),
                        "nature": rep.get("nature"),
                        "spread": rep.get("spread"),
                        "probability": rep.get("probability"),
                        "source": rep.get("source"),
                        "spreadSource": rep.get("spreadSource"),
                    },
                    "speed": {
                        "mine": m_spd,
                        "foe": f_spd,
                        "actsFirst": acts_first,
                        "trickRoom": state.trick_room,
                    },
                    "offense": off_rows,
                    "incoming": inc_rows,
                    "summary": _summarize_check(off_rows, inc_rows, acts_first),
                })

            pairs.append({
                "mineIndex": m.index,
                "mineSpecies": m.battle_form,
                "mineSlot": m.active_slot,
                "mineOnField": m_on,
                "foeIndex": f.index,
                "foeSpecies": f.battle_form,
                "foeSlot": f.active_slot,
                "foeOnField": f_on,
                "inferredSpeedRelation": inferred_spd_rel,
                "inferredFoeSpeedRange": (
                    [inf.live_speed["minSpeed"], inf.live_speed["maxSpeed"]]
                    if (inf and inf.live_speed.get("minSpeed") is not None)
                    else None
                ),
                "variants": variant_cards,
            })

    return {
        "scope": scope,
        "trickRoom": state.trick_room,
        "weather": state.weather,
        "terrain": state.terrain,
        "pairs": pairs,
    }
