"""Multi-source speed-order inference (Mega animations, entry abilities, switches, moves, residuals).

Computes exact legal Speed SP bounds `[lo_sp, hi_sp]` per candidate `(nature, item, ability)` tuple
via the in-process vendored NCP speed engine, respecting Trick Room, Tailwind, weather/terrain
speed abilities, paralysis, Choice Scarf, Iron Ball, stat stages, and pre-Mega speeds.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .dex_runtime import DexRuntime, get_dex_runtime
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .state import MemberState, SpeedOrderObservation

# Exhaustive passive-Speed-modifying items and abilities in Pokémon Showdown Champions.
# Any item/ability outside these sets produces bit-identical `finalSpeed` to `""`,
# allowing >10x query deduplication in `evaluate_speed_orders` and `project_current_speed_bounds`.
_SPEED_AFFECTING_ITEMS = frozenset((
    "Choice Scarf", "Iron Ball", "Macho Brace",
    "Power Anklet", "Power Band", "Power Belt", "Power Bracer", "Power Lens", "Power Weight",
    "Quick Powder",
))
_SPEED_AFFECTING_ABILITIES = frozenset((
    "Chlorophyll", "Swift Swim", "Sand Rush", "Slush Rush", "Surge Surfer",
    "Unburden", "Quick Feet", "Slow Start", "Protosynthesis", "Quark Drive",
))


def _norm_speed_item(item: str, field: dict[str, Any]) -> str:
    if field.get("magicRoom"):
        return ""
    return item if item in _SPEED_AFFECTING_ITEMS else ""


def _norm_speed_ability(ability: str) -> str:
    return ability if ability in _SPEED_AFFECTING_ABILITIES else ""


@dataclass(frozen=True)
class SpeedInferResult:
    state: str  # "none" | "ready" | "conflict"
    # Indexed by (n_idx * I + i_idx) * A + a_idx -> (lo_sp, hi_sp) or None if eliminated
    combo_bounds: tuple[tuple[int, int] | None, ...]
    accepted: tuple[str, ...]
    impossible: tuple[str, ...]
    observation_details: tuple[dict[str, Any], ...]

    def to_summary(self, *, space_natures: list[dict[str, Any]], space_items: list[dict[str, Any]], space_abilities: list[dict[str, Any]]) -> dict[str, Any]:
        surviving = [b for b in self.combo_bounds if b is not None]
        lo = min((b[0] for b in surviving), default=None)
        hi = max((b[1] for b in surviving), default=None)
        I, A = len(space_items), len(space_abilities)
        excluded_items = []
        for i_idx, it in enumerate(space_items):
            if not any(
                self.combo_bounds[(n_idx * I + i_idx) * A + a_idx] is not None
                for n_idx in range(len(space_natures))
                for a_idx in range(A)
            ):
                excluded_items.append(it["name"])
        return {
            "state": self.state,
            "speSpRange": [lo, hi] if lo is not None else None,
            "accepted": list(self.accepted),
            "impossible": list(self.impossible),
            "excludedItemsBySpeed": excluded_items,
            "observations": list(self.observation_details),
        }


def _speed_payload(
    *,
    name: str,
    nature: str,
    spe_sp: int,
    ability: str,
    item: str,
    state: dict[str, Any],
    field: dict[str, Any],
    side_key: str,
) -> dict[str, Any]:
    boosts = state.get("boosts") or {}
    side_flags = (field.get(side_key) or {})
    return {
        "name": name,
        "nature": nature,
        "sps": {"spe": spe_sp},
        "boosts": {"spe": int(boosts.get("spe", 0))},
        "ability": _norm_speed_ability(ability),
        "item": _norm_speed_item(item, field),
        "status": state.get("status", "Healthy"),
        "abilityOn": bool(state.get("abilityOn", False)),
        "field": {
            "weather": field.get("weather", ""),
            "terrain": field.get("terrain", ""),
            "tailwind": bool(side_flags.get("tailwind", False)),
            "swamp": bool(side_flags.get("swamp", False)),
        },
    }


def _speed_value(ncp: NcpEnginePool, payload: dict[str, Any]) -> int | None:
    out = ncp.speed_one(payload)
    if not isinstance(out, dict) or out.get("error") or out.get("finalSpeed") is None:
        return None
    return int(out["finalSpeed"])


def _feasible_sp_interval_for_combo(
    ncp: NcpEnginePool,
    *,
    foe_form: str,
    nature: str,
    item: str,
    ability: str,
    foe_state: dict[str, Any],
    field: dict[str, Any],
    mine_speed: int,
    foe_must_be_ge: bool,
) -> tuple[int, int] | None:
    """Find contiguous `[lo_sp, hi_sp]` in 0..32 where `foe_speed >= mine_speed` (or `<=`).

    Final speed is monotonic non-decreasing in `spe_sp`, so binary search needs <= 6 lookups.
    """
    def spd(sp: int) -> int | None:
        return _speed_value(ncp, _speed_payload(
            name=foe_form, nature=nature, spe_sp=sp, ability=ability, item=item,
            state=foe_state, field=field, side_key="foeSide",
        ))

    v0 = spd(0)
    v32 = spd(32)
    if v0 is None or v32 is None:
        return (0, 32)  # Engine could not compute; do not falsely eliminate.

    if foe_must_be_ge:
        if v32 < mine_speed:
            return None
        if v0 >= mine_speed:
            return (0, 32)
        lo, hi = 0, 32
        while lo < hi:
            mid = (lo + hi) // 2
            vm = spd(mid)
            if vm is not None and vm >= mine_speed:
                hi = mid
            else:
                lo = mid + 1
        return (lo, 32)
    else:
        if v0 > mine_speed:
            return None
        if v32 <= mine_speed:
            return (0, 32)
        lo, hi = 0, 32
        while lo < hi:
            mid = (lo + hi + 1) // 2
            vm = spd(mid)
            if vm is not None and vm <= mine_speed:
                lo = mid
            else:
                hi = mid - 1
        return (0, lo)


def evaluate_speed_orders(
    *,
    foe_member: MemberState,
    mine_team: list[MemberState],
    observations: list[SpeedOrderObservation],
    space_natures: list[dict[str, Any]],
    space_items: list[dict[str, Any]],
    space_abilities: list[dict[str, Any]],
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
) -> SpeedInferResult:
    dex = dex or get_dex_runtime()
    ncp = ncp or get_ncp_pool()
    N, I, A = len(space_natures), len(space_items), len(space_abilities)
    total = N * I * A
    if not observations or total == 0:
        return SpeedInferResult(
            state="none",
            combo_bounds=tuple([(0, 32)] * total),
            accepted=(),
            impossible=(),
            observation_details=(),
        )

    joint: list[tuple[int, int] | None] = [(0, 32)] * total
    accepted: list[str] = []
    impossible: list[str] = []
    details: list[dict[str, Any]] = []

    for obs in observations:
        if obs.faster_side == "foe":
            foe_must_be_ge = True
            mine_idx = obs.slower_index
            mine_form = obs.slower_form
            mine_state = obs.slower_state
            foe_form = obs.faster_form
            foe_state = obs.faster_state
        else:
            foe_must_be_ge = False
            mine_idx = obs.faster_index
            mine_form = obs.faster_form
            mine_state = obs.faster_state
            foe_form = obs.slower_form
            foe_state = obs.slower_state

        mine_mon = mine_team[mine_idx]
        mine_item = "" if (mine_mon.item_consumed or mine_mon.item_knocked_off) else (mine_mon.item or "")
        # Pre-Mega speed checks must use the pre-Mega ability if the mine member had a different base ability.
        mine_ability = (mine_mon.base_ability or mine_mon.ability or "") if obs.pre_mega else (mine_mon.ability or "")
        mine_spe_sp = int((mine_mon.spread or {}).get("spe", 0))
        mine_spd = _speed_value(ncp, _speed_payload(
            name=mine_form,
            nature=mine_mon.nature or "Serious",
            spe_sp=mine_spe_sp,
            ability=mine_ability,
            item=mine_item,
            state=mine_state,
            field=obs.field_state,
            side_key="mineSide",
        ))
        if mine_spd is None:
            details.append({"obsId": obs.obs_id, "ruleId": obs.rule_id, "status": "skipped", "reason": "mine_speed_unavailable"})
            continue

        # For pre-Mega foe checks, evaluate speed against the base species (Mega Stone doesn't modify speed).
        eval_foe_form = dex.base_species_of(foe_form) if obs.pre_mega else foe_form
        base_fact = dex.pokemon(eval_foe_form) if obs.pre_mega else None
        # Deduplicate natures by their Speed multiplier (0.9 / 1.0 / 1.1) and batch endpoint evaluations.
        nat_mult_rep: dict[float, str] = {}
        nat_spe_mults: list[float] = []
        for nat in space_natures:
            nf = dex.nature(nat["name"])
            m = float(nf.mult("spe")) if nf else 1.0
            nat_spe_mults.append(m)
            nat_mult_rep.setdefault(m, nat["name"])

        ab_modes: dict[str, str] = getattr(obs, "foe_ability_modes", None) or {}
        unique_keys: list[tuple[float, str, str]] = []
        key_set: set[tuple[float, str, str]] = set()
        for m in nat_mult_rep:
            for it in space_items:
                eval_it = _norm_speed_item(it["name"], obs.field_state)
                for ab in space_abilities:
                    mode = ab_modes.get(ab["name"], "constraint")
                    if mode != "constraint":
                        continue
                    eval_ab = ab["name"]
                    if obs.pre_mega and base_fact and eval_ab not in base_fact.abilities:
                        eval_ab = ""
                    eval_ab = _norm_speed_ability(eval_ab)
                    uk = (m, eval_it, eval_ab)
                    if uk not in key_set:
                        key_set.add(uk)
                        unique_keys.append(uk)

        ep_reqs: list[dict[str, Any]] = []
        for m, it_name, eval_ab in unique_keys:
            rep_nat = nat_mult_rep[m]
            ep_reqs.append(_speed_payload(
                name=eval_foe_form, nature=rep_nat, spe_sp=0, ability=eval_ab, item=it_name,
                state=foe_state, field=obs.field_state, side_key="foeSide",
            ))
            ep_reqs.append(_speed_payload(
                name=eval_foe_form, nature=rep_nat, spe_sp=32, ability=eval_ab, item=it_name,
                state=foe_state, field=obs.field_state, side_key="foeSide",
            ))
        ep_out = ncp.speed_batch(ep_reqs) if ep_reqs else []

        resolved: dict[tuple[float, str, str], tuple[int, int] | None] = {}
        straddling: list[tuple[tuple[float, str, str], int, int]] = []
        for idx_uk, uk in enumerate(unique_keys):
            r0, r32 = ep_out[2 * idx_uk], ep_out[2 * idx_uk + 1]
            v0 = int(r0["finalSpeed"]) if isinstance(r0, dict) and r0.get("finalSpeed") is not None else None
            v32 = int(r32["finalSpeed"]) if isinstance(r32, dict) and r32.get("finalSpeed") is not None else None
            if v0 is None or v32 is None:
                resolved[uk] = (0, 32)
            elif foe_must_be_ge:
                if v32 < mine_spd:
                    resolved[uk] = None
                elif v0 >= mine_spd:
                    resolved[uk] = (0, 32)
                else:
                    straddling.append((uk, 0, 32))
            else:
                if v0 > mine_spd:
                    resolved[uk] = None
                elif v32 <= mine_spd:
                    resolved[uk] = (0, 32)
                else:
                    straddling.append((uk, 0, 32))

        # Batched binary search across all straddling combos (at most 6 batch calls total).
        while straddling:
            mids: list[int] = []
            mid_reqs: list[dict[str, Any]] = []
            for uk, lo, hi in straddling:
                mid = (lo + hi) // 2 if foe_must_be_ge else (lo + hi + 1) // 2
                mids.append(mid)
                mid_reqs.append(_speed_payload(
                    name=eval_foe_form, nature=nat_mult_rep[uk[0]], spe_sp=mid, ability=uk[2], item=uk[1],
                    state=foe_state, field=obs.field_state, side_key="foeSide",
                ))
            mid_out = ncp.speed_batch(mid_reqs)
            next_straddling: list[tuple[tuple[float, str, str], int, int]] = []
            for (uk, lo, hi), mid, ro in zip(straddling, mids, mid_out):
                vm = int(ro["finalSpeed"]) if isinstance(ro, dict) and ro.get("finalSpeed") is not None else None
                if foe_must_be_ge:
                    if vm is not None and vm >= mine_spd:
                        hi = mid
                    else:
                        lo = mid + 1
                else:
                    if vm is not None and vm <= mine_spd:
                        lo = mid
                    else:
                        hi = mid - 1
                if lo < hi:
                    next_straddling.append((uk, lo, hi))
                else:
                    resolved[uk] = (lo, 32) if foe_must_be_ge else (0, lo)
            straddling = next_straddling

        obs_bounds: list[tuple[int, int] | None] = [None] * total
        any_ok = False
        for n_idx, nat in enumerate(space_natures):
            m = nat_spe_mults[n_idx]
            for i_idx, it in enumerate(space_items):
                eval_it = _norm_speed_item(it["name"], obs.field_state)
                for a_idx, ab in enumerate(space_abilities):
                    flat = (n_idx * I + i_idx) * A + a_idx
                    mode = ab_modes.get(ab["name"], "constraint")
                    if mode == "free":
                        iv: tuple[int, int] | None = (0, 32)
                    elif mode == "impossible":
                        iv = None
                    else:
                        eval_ab = ab["name"]
                        if obs.pre_mega and base_fact and eval_ab not in base_fact.abilities:
                            eval_ab = ""
                        iv = resolved[(m, eval_it, _norm_speed_ability(eval_ab))]
                    obs_bounds[flat] = iv
                    if iv is not None:
                        any_ok = True

        if not any_ok:
            impossible.append(obs.obs_id)
            details.append({
                "obsId": obs.obs_id,
                "turn": obs.turn,
                "ruleId": obs.rule_id,
                "status": "impossible",
                "mineForm": mine_form,
                "mineSpeed": mine_spd,
                "relation": ">=" if foe_must_be_ge else "<=",
                "trickRoom": obs.trick_room,
                "preMega": obs.pre_mega,
            })
            continue

        accepted.append(obs.obs_id)
        details.append({
            "obsId": obs.obs_id,
            "turn": obs.turn,
            "ruleId": obs.rule_id,
            "status": "accepted",
            "mineForm": mine_form,
            "mineSpeed": mine_spd,
            "relation": ">=" if foe_must_be_ge else "<=",
            "trickRoom": obs.trick_room,
            "preMega": obs.pre_mega,
            "residualGroup": obs.residual_group,
        })
        for flat in range(total):
            cur = joint[flat]
            nxt = obs_bounds[flat]
            if cur is None or nxt is None:
                joint[flat] = None
            else:
                lo = max(cur[0], nxt[0])
                hi = min(cur[1], nxt[1])
                joint[flat] = (lo, hi) if lo <= hi else None

    if not accepted:
        state = "none"
    elif not any(b is not None for b in joint):
        state = "conflict"
    else:
        state = "ready"
    return SpeedInferResult(
        state=state,
        combo_bounds=tuple(joint),
        accepted=tuple(accepted),
        impossible=tuple(impossible),
        observation_details=tuple(details),
    )


def project_current_speed_bounds(
    *,
    foe_member: MemberState,
    space_natures: list[dict[str, Any]],
    space_items: list[dict[str, Any]],
    space_abilities: list[dict[str, Any]],
    effective_spe_bounds: list[tuple[int, int] | None],
    field_state: dict[str, Any],
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
) -> dict[str, Any]:
    """Project surviving `(nature, item, ability, [lo_spe, hi_spe])` into live final speed range.

    Deduplicates natures by Speed multiplier and evaluates all unique endpoints in ONE `speed_batch`.
    """
    dex = dex or get_dex_runtime()
    ncp = ncp or get_ncp_pool()
    I, A = len(space_items), len(space_abilities)
    foe_state = foe_member.combat_state_dict()
    item_gone = bool(foe_member.item_consumed or foe_member.item_knocked_off)

    nat_mult_rep: dict[float, str] = {}
    nat_spe_mults: list[float] = []
    for nat in space_natures:
        nf = dex.nature(nat["name"])
        m = float(nf.mult("spe")) if nf else 1.0
        nat_spe_mults.append(m)
        nat_mult_rep.setdefault(m, nat["name"])

    query_idx: dict[tuple[float, str, str, int], int] = {}
    reqs: list[dict[str, Any]] = []
    norm_items = ["" if item_gone else _norm_speed_item(it["name"], field_state) for it in space_items]
    norm_abs = [_norm_speed_ability(ab["name"]) for ab in space_abilities]
    for n_idx in range(len(space_natures)):
        m = nat_spe_mults[n_idx]
        rep_nat = nat_mult_rep[m]
        for i_idx, cur_item in enumerate(norm_items):
            for a_idx, cur_ab in enumerate(norm_abs):
                bound = effective_spe_bounds[(n_idx * I + i_idx) * A + a_idx]
                if bound is None:
                    continue
                for sp in bound:
                    qk = (m, cur_item, cur_ab, sp)
                    if qk not in query_idx:
                        query_idx[qk] = len(reqs)
                        reqs.append(_speed_payload(
                            name=foe_member.battle_form,
                            nature=rep_nat,
                            spe_sp=sp,
                            ability=cur_ab,
                            item=cur_item,
                            state=foe_state,
                            field=field_state,
                            side_key="foeSide",
                        ))

    out = ncp.speed_batch(reqs) if reqs else []
    vals: list[int | None] = [
        int(r["finalSpeed"]) if isinstance(r, dict) and r.get("finalSpeed") is not None else None
        for r in out
    ]

    lo_all: int | None = None
    hi_all: int | None = None
    by_nature: dict[str, list[int]] = {}
    for n_idx, nat in enumerate(space_natures):
        m = nat_spe_mults[n_idx]
        n_lo: int | None = None
        n_hi: int | None = None
        for i_idx, cur_item in enumerate(norm_items):
            for a_idx, cur_ab in enumerate(norm_abs):
                bound = effective_spe_bounds[(n_idx * I + i_idx) * A + a_idx]
                if bound is None:
                    continue
                v_lo = vals[query_idx[(m, cur_item, cur_ab, bound[0])]]
                v_hi = vals[query_idx[(m, cur_item, cur_ab, bound[1])]]
                if v_lo is None or v_hi is None:
                    continue
                n_lo = v_lo if n_lo is None else min(n_lo, v_lo)
                n_hi = v_hi if n_hi is None else max(n_hi, v_hi)
                lo_all = v_lo if lo_all is None else min(lo_all, v_lo)
                hi_all = v_hi if hi_all is None else max(hi_all, v_hi)
        if n_lo is not None and n_hi is not None:
            by_nature[nat["name"]] = [n_lo, n_hi]
    return {
        "minSpeed": lo_all,
        "maxSpeed": hi_all,
        "byNature": by_nature,
    }
