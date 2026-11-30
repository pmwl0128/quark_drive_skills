"""Unified 4-channel foe set inference: damage + official HP color + HP clues + speed order + hard exclusions.

Reuses the vendored NCP calculator (`ncp_pool`) and the shared inference core's exact mechanic
classification (`classify`, `survival`, `frame-support`) so survival censoring (Focus Sash / Sturdy /
Klutz), unsupported mechanics, and roll calculations remain 100% faithful to the shipped skill,
while adding:
  - Official-game foe bar-color boundary tightening (`green`/`yellow`/`red` + `tolerance`)
  - 33-bit `hp_sp_mask` from non-direct HP chip / heal / berry clues
  - Coupled Speed SP bounds `[lo_sp, hi_sp]` from multi-source speed-order observations under the
    joint 66-SP budget (`hp + atk + def + spa + spd + spe <= 66`)
  - Logical & cross-member exclusions (Item Clause, Choice lock broken, Assault Vest, Levitate, etc.)
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import numpy as np

from .dex_runtime import DexRuntime, get_dex_runtime
from .hp_clue_infer import HpClueResult, evaluate_hp_clues
from .hp_reading import HpReading, hp_interval, reading_matches
from .mechanics import get_dex_mechanics
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .speed_infer import SpeedInferResult, evaluate_speed_orders, project_current_speed_bounds
from .state import DamageObservation, HpClueObservation, MemberState, SpeedOrderObservation
from .team_index import FormatReplayIndex

SP_MAX = 32
SP_W = 33
SP_BUDGET = 66
DAMAGE_STATS = ("hp", "atk", "def", "spa", "spd")

# Process-wide pure-function cache for survival mechanics (Focus Sash / Sturdy / Klutz / Mold Breaker)
_SURVIVAL_CACHE: dict[tuple[str, bool, str, str, bool, str], bool] = {}
_ESCALATING_HIT_MOVES = frozenset(("Triple Axel", "Triple Kick"))
_VARIABLE_HIT_MOVES = frozenset(("Population Bomb",))

# Passive partner abilities that silently modify an ally's damage without announcing on switch-in.
_SILENT_PARTNER_BULK_ABILITIES = ("Friend Guard", "Flower Gift")
_SILENT_PARTNER_OFFENSE_ABILITIES = ("Power Spot", "Battery", "Steely Spirit", "Flower Gift")


def _partner_ability_hyps(
    partner_snap: dict[str, Any] | None,
    kind: str,
    dex: DexRuntime,
    index: FormatReplayIndex,
) -> list[tuple[str | None, float]]:
    """Return weighted partner-ability hypotheses when an opponent partner's ability is unrevealed.

    Returns `[(None, 1.0)]` when the snapshot already has a known ability (or has no relevant silent
    damage-modifying ability), avoiding any extra sweeps in the common case.
    """
    if not partner_snap or partner_snap.get("ability"):
        return [(None, 1.0)]
    p_name = str(partner_snap.get("name") or "")
    if not p_name:
        return [(None, 1.0)]
    pf = dex.pokemon(p_name)
    if pf is None or len(pf.abilities) <= 1:
        return [(None, 1.0)]
    targets = _SILENT_PARTNER_BULK_ABILITIES if kind == "bulk" else _SILENT_PARTNER_OFFENSE_ABILITIES
    relevant = [ab for ab in pf.abilities if ab in targets]
    if not relevant:
        return [(None, 1.0)]

    meta = index.meta_prior_for(p_name, dex)
    panels = meta.inference_prior["panels"] if meta is not None else {}
    ab_pcts = {r["name"]: float(r["percentage"]) / 100.0 for r in (panels.get("abilities") or [])}
    hyps: list[tuple[str | None, float]] = []
    rel_sum = 0.0
    for ab in relevant:
        w = ab_pcts.get(ab)
        if w is None:
            w = 1.0 / len(pf.abilities)
        if w > 0.0:
            hyps.append((ab, w))
            rel_sum += w
    other_w = max(0.0, 1.0 - rel_sum)
    if other_w <= 0.0 and len(pf.abilities) > len(relevant):
        other_w = 0.05
    if other_w > 0.0:
        hyps.append(("", other_w))
    tot = sum(w for _, w in hyps)
    if tot <= 0.0:
        return [(None, 1.0)]
    return [(ab, w / tot) for ab, w in hyps]


def _foe_roll_fits_iv(
    damage: int,
    max_hp: int,
    before_iv: tuple[int, int] | None,
    after_iv: tuple[int, int] | None,
    stop_at_one: bool,
) -> bool:
    if before_iv is None or after_iv is None:
        return False
    blo, bhi = before_iv
    alo, ahi = after_iv
    if not stop_at_one or bhi < max_hp:
        p_lo = blo - damage
        if p_lo < 0:
            p_lo = 0
        p_hi = bhi - damage
        if p_hi < 0:
            p_hi = 0
        return p_lo <= ahi and p_hi >= alo
    # stop_at_one and bhi == max_hp: check cur == max_hp separately from cur < max_hp.
    post_full = max_hp - damage
    if post_full < 1:
        post_full = 1
    if alo <= post_full <= ahi:
        return True
    if blo < max_hp:
        p_lo = blo - damage
        if p_lo < 0:
            p_lo = 0
        p_hi = (max_hp - 1) - damage
        if p_hi < 0:
            p_hi = 0
        return p_lo <= ahi and p_hi >= alo
    return False


def _precompute_reading_intervals(reading: HpReading, hp_table: list[int]) -> list[tuple[int, int] | None]:
    if reading.is_fainted and reading.color is not None:
        return [None] * len(hp_table)
    return [hp_interval(reading, mhp) for mhp in hp_table]


def _foe_roll_fits(damage: int, max_hp: int, before: HpReading, after: HpReading, stop_at_one: bool) -> bool:
    if after.is_fainted and after.color is not None:
        return False
    return _foe_roll_fits_iv(damage, max_hp, hp_interval(before, max_hp), hp_interval(after, max_hp), stop_at_one)


def _mine_roll_fits(damage: int, before: HpReading, after: HpReading, stop_at_one: bool) -> bool:
    if before.kind != "exact" or after.kind != "exact" or before.current is None or after.current is None:
        return False
    b, a = before.current, after.current
    if stop_at_one:
        return max(1, b - damage) == a
    return (b - damage == a) if a > 0 else (damage >= b)


def _share_fit(rolls: list[int], pred) -> float:
    if not rolls:
        return 0.0
    hits = sum(1 for r in rolls if pred(r))
    return hits / len(rolls)


def _build_foe_space(
    *,
    foe: MemberState,
    index: FormatReplayIndex,
    foe_mega_used: bool,
    dex: DexRuntime,
) -> dict[str, Any]:
    fact = dex.pokemon(foe.battle_form)
    if fact is None:
        raise ValueError(f"unknown foe form: {foe.battle_form}")
    meta = index.meta_prior_for(foe.battle_form, dex)
    panels = (meta.inference_prior["panels"] if meta is not None else {"natures": [], "items": [], "abilities": []})

    # Natures
    if foe.nature:
        natures = [{"name": foe.nature, "prior": 1.0}]
    else:
        natures = [{"name": r["name"], "prior": r["percentage"] / 100.0} for r in panels.get("natures") or []]
        if not natures:
            natures = [{"name": n, "prior": 1.0 / max(1, len(dex.nature_map))} for n in sorted(dex.nature_map)]
    for row in natures:
        nf = dex.nature(row["name"])
        row["mult"] = {s: (nf.mult(s) if nf else 1.0) for s in ("atk", "def", "spa", "spd")}

    # Items & abilities
    if fact.is_mega:
        req_stone = fact.required_item or ""
        items = [{"name": req_stone, "prior": 1.0}]
        abilities = [{"name": fact.abilities[0], "prior": 1.0}] if fact.abilities else [{"name": "", "prior": 1.0}]
    else:
        if foe.confirmed_item is not None and not foe.item_swapped:
            items = [{"name": foe.confirmed_item, "prior": 1.0}]
        else:
            raw_items = [{"name": r["name"], "prior": r["percentage"] / 100.0} for r in panels.get("items") or []]
            filtered_items = []
            for r in raw_items:
                it_fact = dex.item(r["name"])
                # Non-Mega form excludes Mega stones (and any Item-Clause / logically excluded items).
                if it_fact and it_fact.required_by:
                    continue
                if r["name"] in foe.excluded_items:
                    continue
                soft_m = max(0.005, float(foe.soft_item_factors.get(r["name"], 1.0)))
                filtered_items.append({"name": r["name"], "prior": r["prior"] * soft_m})
            if not filtered_items:
                filtered_items = [{"name": "", "prior": 1.0}]
            items = filtered_items

        if foe.confirmed_ability:
            abilities = [{"name": foe.confirmed_ability, "prior": 1.0}]
        else:
            raw_abs = [{"name": r["name"], "prior": r["percentage"] / 100.0} for r in panels.get("abilities") or []]
            filtered_abs = [
                {
                    "name": r["name"],
                    "prior": r["prior"] * max(0.005, float(foe.soft_ability_factors.get(r["name"], 1.0))),
                }
                for r in raw_abs
                if r["name"] in fact.abilities and r["name"] not in foe.excluded_abilities
            ]
            if not filtered_abs:
                legal = [a for a in fact.abilities if a not in foe.excluded_abilities] or list(fact.abilities)
                filtered_abs = [
                    {
                        "name": a,
                        "prior": (1.0 / max(1, len(legal))) * max(0.005, float(foe.soft_ability_factors.get(a, 1.0))),
                    }
                    for a in legal
                ]
            abilities = filtered_abs

    return {
        "base": {s: fact.stats[s] for s in DAMAGE_STATS},
        "natures": natures,
        "items": items,
        "abilities": abilities,
        "foeMegaUsed": foe_mega_used and not fact.is_mega,
    }


def _convolve_1d(a: list[float], b: list[float], cap: int) -> list[float]:
    la, lb = len(a), len(b)
    out = [0.0] * (min(cap, la + lb - 2) + 1)
    for i, va in enumerate(a):
        if va == 0.0:
            continue
        max_j = min(lb - 1, cap - i)
        if max_j < 0:
            break
        for j in range(max_j + 1):
            vb = b[j]
            if vb != 0.0:
                out[i + j] += va * vb
    return out


def _solve_combo_dp(
    *,
    hp_mask: tuple[bool, ...],
    bulk_def: list[list[float]] | None,  # [33][33]
    bulk_spd: list[list[float]] | None,  # [33][33]
    off_atk: list[float] | None,         # [33]
    off_spa: list[float] | None,         # [33]
    spe_lo: int,
    spe_hi: int,
    prior_weight: float = 1.0,
) -> dict[str, Any] | None:
    """Exact 6-axis (HP/Atk/Def/SpA/SpD + Speed lower/upper bound) 66-SP budget marginalization.

    Analytically collapses unobserved bulk axes (def and/or spd) via 1D simplex convolutions and
    precomputes prefix-best offense tuples so typical foes solve in <0.2 ms with bit-exact marginals.
    """
    budget = SP_BUDGET - spe_lo
    if budget < 0 or spe_lo > spe_hi:
        return None

    ones = [1.0] * SP_W
    w_atk = off_atk if off_atk is not None else ones
    w_spa = off_spa if off_spa is not None else ones
    atk_nz = [i for i, v in enumerate(w_atk) if v > 0.0]
    spa_nz = [i for i, v in enumerate(w_spa) if v > 0.0]
    if not atk_nz or not spa_nz:
        return None
    min_off = atk_nz[0] + spa_nz[0]
    if min_off > budget:
        return None

    hp_valid = [h for h in range(SP_W) if hp_mask[h] and budget - h >= min_off]
    if not hp_valid:
        return None

    # Precompute offense sum distribution and cumulative prefix sum for O(1) budget lookup.
    off_sum = _convolve_1d(w_atk, w_spa, budget)
    off_prefix = [0.0] * (budget + 1)
    run = 0.0
    for s in range(budget + 1):
        run += off_sum[s] if s < len(off_sum) else 0.0
        off_prefix[s] = run

    # Exact unweighted feasibility count using binary masks.
    c_atk = [1.0 if v > 0.0 else 0.0 for v in w_atk]
    c_spa = [1.0 if v > 0.0 else 0.0 for v in w_spa]
    c_off_sum = _convolve_1d(c_atk, c_spa, budget)
    c_off_prefix = [0.0] * (budget + 1)
    crun = 0.0
    for s in range(budget + 1):
        crun += c_off_sum[s] if s < len(c_off_sum) else 0.0
        c_off_prefix[s] = crun

    # Precompute prefix-best (max_score, atk_sp, spa_sp) for offense sum <= s in O(1) per lookup.
    best_off_by_sum: dict[int, tuple[float, int, int]] = {}
    for a in atk_nz:
        va = w_atk[a]
        for sa in spa_nz:
            s = a + sa
            if s > budget:
                break
            sc = va * w_spa[sa]
            prev = best_off_by_sum.get(s)
            if prev is None or sc > prev[0]:
                best_off_by_sum[s] = (sc, a, sa)
    best_off_prefix: list[tuple[float, int, int] | None] = [None] * (budget + 1)
    cur_bo: tuple[float, int, int] | None = None
    for s in range(budget + 1):
        bo = best_off_by_sum.get(s)
        if bo is not None and (cur_bo is None or bo[0] > cur_bo[0]):
            cur_bo = bo
        best_off_prefix[s] = cur_bo

    total_weight = 0.0
    total_count = 0
    min_dmg_sp = SP_BUDGET + 1
    hp_mass = [0.0] * SP_W
    def_mass = [0.0] * SP_W
    spd_mass = [0.0] * SP_W
    bulk_for_exact_off = [0.0] * (budget + 1)
    best_score = -1.0
    best_tuple: tuple[int, int, int, int, int] | None = None

    if bulk_def is None and bulk_spd is None:
        # Case A: Neither defensive bulk axis observed -> O(66) analytical convolution!
        u2 = _convolve_1d(ones, ones, budget)
        u2_off = _convolve_1d(u2, off_prefix, budget)
        u2_c_off = _convolve_1d(u2, c_off_prefix, budget)
        u1_off = _convolve_1d(ones, off_prefix, budget)

        for hp in hp_valid:
            rem = budget - hp
            hw = u2_off[rem]
            if hw <= 0.0:
                continue
            hp_mass[hp] = hw
            total_weight += hw
            total_count += int(u2_c_off[rem])
            max_d = min(SP_MAX, rem - min_off)
            for d in range(max_d + 1):
                def_mass[d] += u1_off[rem - d]
        spd_mass = list(def_mass)

        h_vec = [1.0 if (hp_mask[h] and budget - h >= min_off) else 0.0 for h in range(SP_W)]
        h_u2 = _convolve_1d(h_vec, u2, budget)
        acc = 0.0
        for s in range(budget, -1, -1):
            b_sum = budget - s
            if b_sum < len(h_u2):
                acc += h_u2[b_sum]
            bulk_for_exact_off[s] = acc

        first_hp = hp_valid[0]
        min_dmg_sp = first_hp + min_off
        bo = best_off_prefix[budget - first_hp]
        if bo is not None:
            best_score = bo[0]
            best_tuple = (first_hp, bo[1], 0, bo[2], 0)

    elif bulk_def is None or bulk_spd is None:
        # Case B: Exactly one defensive bulk axis observed -> O(33*33) analytical collapse of the other!
        obs_is_def = bulk_def is not None
        obs_bulk = bulk_def if obs_is_def else bulk_spd
        assert obs_bulk is not None
        obs_mass = [0.0] * SP_W
        unobs_mass = [0.0] * SP_W
        u1_off = _convolve_1d(ones, off_prefix, budget)
        u1_c_off = _convolve_1d(ones, c_off_prefix, budget)
        rem_u_weight = [0.0] * (budget + 1)

        for hp in hp_valid:
            rem_after_hp = budget - hp
            w_obs = obs_bulk[hp]
            max_o = min(SP_MAX, rem_after_hp - min_off)
            hp_w = 0.0
            for o in range(max_o + 1):
                vo = w_obs[o]
                if vo <= 0.0:
                    continue
                rem_u = rem_after_hp - o
                uw = u1_off[rem_u]
                if uw <= 0.0:
                    continue
                contrib = vo * uw
                hp_w += contrib
                obs_mass[o] += contrib
                rem_u_weight[rem_u] += vo
                total_count += int(u1_c_off[rem_u])
                dmg_sp_here = hp + o + min_off
                if dmg_sp_here < min_dmg_sp:
                    min_dmg_sp = dmg_sp_here
                bo = best_off_prefix[rem_u]
                if bo is not None:
                    cand_sc = vo * bo[0]
                    if cand_sc > best_score:
                        best_score = cand_sc
                        best_tuple = (hp, bo[1], o, bo[2], 0) if obs_is_def else (hp, bo[1], 0, bo[2], o)
            hp_mass[hp] = hp_w
            total_weight += hp_w

        if total_count > 0 and total_weight > 0.0:
            for r in range(min_off, budget + 1):
                rw = rem_u_weight[r]
                if rw <= 0.0:
                    continue
                max_u = min(SP_MAX, r - min_off)
                for u in range(max_u + 1):
                    unobs_mass[u] += rw * off_prefix[r - u]
                for s in range(min_off, r + 1):
                    u_ways = r - s + 1
                    if u_ways > SP_W:
                        u_ways = SP_W
                    bulk_for_exact_off[s] += rw * u_ways

        if obs_is_def:
            def_mass, spd_mass = obs_mass, unobs_mass
        else:
            def_mass, spd_mass = unobs_mass, obs_mass

    else:
        # Case C: Both def and spd observed -> sparse 3D loop with O(1) prefix-best lookup!
        rem_off_weight = [0.0] * (budget + 1)
        for hp in hp_valid:
            rem_after_hp = budget - hp
            w_def = bulk_def[hp]
            w_spd = bulk_spd[hp]
            max_axis = min(SP_MAX, rem_after_hp - min_off)
            def_nz = [d for d in range(max_axis + 1) if w_def[d] > 0.0]
            spd_nz = [sd for sd in range(max_axis + 1) if w_spd[sd] > 0.0]
            if not def_nz or not spd_nz:
                continue

            hp_w = 0.0
            for d in def_nz:
                vd = w_def[d]
                max_sd = rem_after_hp - d - min_off
                if max_sd < 0:
                    break
                d_w = 0.0
                for sd in spd_nz:
                    if sd > max_sd:
                        break
                    vsd = w_spd[sd]
                    pair_w = vd * vsd
                    rem_off = rem_after_hp - d - sd
                    ow = off_prefix[rem_off]
                    if ow <= 0.0:
                        continue
                    contrib = pair_w * ow
                    hp_w += contrib
                    d_w += contrib
                    spd_mass[sd] += contrib
                    rem_off_weight[rem_off] += pair_w
                    total_count += int(c_off_prefix[rem_off])
                    dmg_sp_here = hp + d + sd + min_off
                    if dmg_sp_here < min_dmg_sp:
                        min_dmg_sp = dmg_sp_here
                    bo = best_off_prefix[rem_off]
                    if bo is not None:
                        cand_sc = pair_w * bo[0]
                        if cand_sc > best_score:
                            best_score = cand_sc
                            best_tuple = (hp, bo[1], d, bo[2], sd)
                def_mass[d] += d_w
            hp_mass[hp] = hp_w
            total_weight += hp_w

        acc = 0.0
        for s in range(budget, -1, -1):
            acc += rem_off_weight[s]
            bulk_for_exact_off[s] = acc

    if total_count == 0 or total_weight <= 0.0:
        return None

    atk_mass = [0.0] * SP_W
    spa_mass = [0.0] * SP_W
    for a in atk_nz:
        va = w_atk[a]
        for sa in spa_nz:
            s = a + sa
            if s > budget:
                break
            bw = bulk_for_exact_off[s]
            if bw > 0.0:
                w = va * w_spa[sa] * bw
                atk_mass[a] += w
                spa_mass[sa] += w

    eff_spe_hi = min(spe_hi, SP_BUDGET - min_dmg_sp)
    if eff_spe_hi < spe_lo:
        return None

    scale = prior_weight
    return {
        "count": total_count,
        "weight": total_weight * scale,
        "min_dmg_sp": min_dmg_sp,
        "spe_bound": (spe_lo, eff_spe_hi),
        "hp_mass": [x * scale for x in hp_mass],
        "atk_mass": [x * scale for x in atk_mass],
        "def_mass": [x * scale for x in def_mass],
        "spa_mass": [x * scale for x in spa_mass],
        "spd_mass": [x * scale for x in spd_mass],
        "best_score": best_score * scale,
        "best_sps": {
            "hp": best_tuple[0],
            "atk": best_tuple[1],
            "def": best_tuple[2],
            "spa": best_tuple[3],
            "spd": best_tuple[4],
            "spe": min(eff_spe_hi, max(spe_lo, SP_BUDGET - sum(best_tuple))),
        } if best_tuple is not None else None,
    }


@dataclass
class FoeInferenceReport:
    foe_index: int
    battle_form: str
    state: str  # "ready" | "conflict"
    surviving_damage_states: int
    space: dict[str, Any]
    nature_shares: list[dict[str, Any]]
    item_shares: list[dict[str, Any]]
    ability_shares: list[dict[str, Any]]
    stat_ranges: dict[str, dict[str, Any]]
    effective_spe_bounds: list[tuple[int, int] | None]
    live_speed: dict[str, Any]
    most_likely: dict[str, Any] | None
    hp_clues: dict[str, Any]
    speed_orders: dict[str, Any]
    damage_accepted: list[str]
    damage_impossible: list[dict[str, Any]]
    damage_unsupported: list[dict[str, Any]]

    def to_dict(self, *, detail_level: str = "standard") -> dict[str, Any]:
        out: dict[str, Any] = {
            "state": self.state,
            "survivingDamageStates": self.surviving_damage_states,
            "natureShares": self.nature_shares,
            "itemShares": self.item_shares,
            "abilityShares": self.ability_shares,
            "statRanges": self.stat_ranges,
            "liveSpeed": self.live_speed,
            "mostLikelyModelState": self.most_likely,
            "damageEvidence": {
                "accepted": self.damage_accepted,
                "impossible": self.damage_impossible,
                "unsupported": self.damage_unsupported,
            },
            "hpClues": self.hp_clues,
            "speedOrders": self.speed_orders,
        }
        if detail_level == "compact":
            out["statRanges"] = {
                k: {"observed": v["observed"], "lo": v["lo"], "hi": v["hi"]}
                for k, v in self.stat_ranges.items()
            }
            out["speedOrders"] = {
                "state": self.speed_orders["state"],
                "speSpRange": self.speed_orders["speSpRange"],
                "acceptedCount": len(self.speed_orders["accepted"]),
                "excludedItemsBySpeed": self.speed_orders["excludedItemsBySpeed"],
            }
        return out


def _damage_obs_digest(
    rec: DamageObservation,
    *,
    eval_form: str,
    stat_key: str,
    backend: str,
    fmt: str,
    partner_hyps: list[tuple[str | None, float]],
) -> str:
    """Content-addressed digest of a single damage observation (independent of session obs_id)."""
    payload = {
        "b": backend,
        "fmt": fmt,
        "k": rec.kind,
        "sk": stat_key,
        "ef": eval_form,
        "mv": rec.move,
        "cr": bool(rec.crit),
        "st": bool(rec.single_target),
        "hc": rec.hit_count,
        "bef": rec.before.to_dict(),
        "aft": rec.after.to_dict(),
        "ms": rec.mine_snapshot,
        "fs": rec.foe_snapshot,
        "fld": rec.field,
        "mp": rec.mine_partner_snapshot,
        "fp": rec.foe_partner_snapshot,
        "ph": [[p, round(w, 6)] for p, w in partner_hyps],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def reproject_foe_live_speed(
    *,
    report: FoeInferenceReport,
    foe: MemberState,
    field_state: dict[str, Any],
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
) -> FoeInferenceReport:
    """Fast §7.2 Measure 2 projection-only update when only field/status/boost/ability_on changed."""
    if report.state != "ready":
        return report
    dex = dex or get_dex_runtime()
    ncp = ncp or get_ncp_pool()
    report.live_speed = project_current_speed_bounds(
        foe_member=foe,
        space_natures=report.space["natures"],
        space_items=report.space["items"],
        space_abilities=report.space["abilities"],
        effective_spe_bounds=report.effective_spe_bounds,
        field_state=field_state,
        dex=dex,
        ncp=ncp,
    )
    return report


def infer_foe_member(
    *,
    foe: MemberState,
    mine_team: list[MemberState],
    damage_obs: list[DamageObservation],
    speed_obs: list[SpeedOrderObservation],
    hp_clues: list[HpClueObservation],
    field_state: dict[str, Any],
    foe_mega_used: bool,
    index: FormatReplayIndex,
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
    obs_cache: dict[Any, Any] | None = None,
) -> FoeInferenceReport:
    dex = dex or get_dex_runtime()
    ncp = ncp or get_ncp_pool()

    space = _build_foe_space(foe=foe, index=index, foe_mega_used=foe_mega_used, dex=dex)
    natures = space["natures"]
    items = space["items"]
    abilities = space["abilities"]
    N, I, A = len(natures), len(items), len(abilities)
    hp_table = ncp.stat_hp_table(space["base"]["hp"])

    # Channel 1: Non-direct HP chip / heal / berry clues -> 33-bit hp_sp_mask
    hp_clue_res: HpClueResult = evaluate_hp_clues(space["base"]["hp"], hp_clues, ncp=ncp)
    hp_mask = hp_clue_res.hp_sp_mask if hp_clue_res.state == "ready" else tuple([True] * SP_W)

    # Channel 2: Multi-source speed-order constraints -> per-combo (lo_sp, hi_sp)
    speed_res: SpeedInferResult = evaluate_speed_orders(
        foe_member=foe,
        mine_team=mine_team,
        observations=speed_obs,
        space_natures=natures,
        space_items=items,
        space_abilities=abilities,
        dex=dex,
        ncp=ncp,
    )
    combo_spe_bounds = speed_res.combo_bounds if speed_res.state != "conflict" else tuple([None] * (N * I * A))

    # Channel 3: Direct damage observations with content-addressed atomic likelihood cache (§7.2 Measure 1 & 6)
    bulk_tables_np: dict[str, dict[tuple[str, str, float], np.ndarray | None]] = {"def": {}, "spd": {}}
    off_tables_np: dict[str, dict[tuple[str, str, float], np.ndarray | None]] = {"atk": {}, "spa": {}}
    observed_axes: set[str] = set()
    if hp_clue_res.state == "ready":
        observed_axes.add("hp")
    if speed_res.state == "ready":
        observed_axes.add("spe")

    dmg_accepted: list[str] = []
    dmg_impossible: list[dict[str, Any]] = []
    dmg_unsupported: list[dict[str, Any]] = []
    mechanics = get_dex_mechanics()

    hp_arr = np.asarray(hp_table, dtype=np.int32).reshape(SP_W, 1)

    for rec in damage_obs:
        if rec.foe_snapshot.get("name") != foe.battle_form:
            dmg_unsupported.append({"id": rec.obs_id, "reason": "recorded opponent battle form differs from current form"})
            continue
        if rec.kind == "bulk" and rec.foe_snapshot.get("typeChanged"):
            dmg_unsupported.append({"id": rec.obs_id, "reason": "protean/libero type changed"})
            continue
        mv_fact = dex.move(rec.move)
        if mv_fact is None:
            dmg_unsupported.append({"id": rec.obs_id, "reason": f"unknown move: {rec.move}"})
            continue
        mv_mech = mechanics.move_info(rec.move)
        mv_mh = mv_mech.get("multihit")
        is_escalating_unknown = (rec.move in _ESCALATING_HIT_MOVES and rec.hit_count is None)
        if (
            rec.hit_count is None
            and not is_escalating_unknown
            and (isinstance(mv_mh, list) or rec.move in _VARIABLE_HIT_MOVES)
        ):
            dmg_unsupported.append({"id": rec.obs_id, "reason": "variable multi-hit count unknown"})
            continue
        cls = ncp.run_inference({"op": "classify", "kind": rec.kind, "move": rec.move, "category": mv_fact.category})
        if "key" not in cls:
            if (
                ncp.backend == "showdown"
                and cls.get("reason") in ("multi_hit", "multihit")
                and mv_fact.category in ("Physical", "Special")
                and (rec.hit_count is not None or mv_fact.is_multihit)
            ):
                key = (
                    ("def" if mv_fact.category == "Physical" else "spd")
                    if rec.kind == "bulk"
                    else ("atk" if mv_fact.category == "Physical" else "spa")
                )
            else:
                dmg_unsupported.append({"id": rec.obs_id, "reason": cls.get("reason", "unsupported_move")})
                continue
        else:
            key = str(cls["key"])
        frame_issue = ncp.run_inference({
            "op": "frame-support",
            "frame": {
                "kind": rec.kind,
                "foeAbilities": [a["name"] for a in abilities],
                "foeBaseHP": space["base"]["hp"],
                "foeCurrentHP": rec.foe_snapshot.get("curHP"),
            },
        }).get("reason")
        if frame_issue:
            dmg_unsupported.append({"id": rec.obs_id, "reason": frame_issue})
            continue
        if rec.kind == "offense" and (rec.before.kind != "exact" or rec.after.kind != "exact"):
            dmg_unsupported.append({"id": rec.obs_id, "reason": "offense observation requires exact mine HP"})
            continue

        mults = tuple(sorted({float(n["mult"][key]) for n in natures}))
        partner_hyps = (
            _partner_ability_hyps(rec.foe_partner_snapshot, rec.kind, dex, index)
            if ncp.backend == "showdown"
            else [(None, 1.0)]
        )
        obs_digest = _damage_obs_digest(
            rec,
            eval_form=foe.battle_form,
            stat_key=key,
            backend=ncp.backend,
            fmt=index.format,
            partner_hyps=partner_hyps,
        )

        refused_cached = obs_cache.get((obs_digest, "__refused__")) if obs_cache is not None else None
        if refused_cached is not None:
            dmg_unsupported.append({"id": rec.obs_id, "reason": refused_cached})
            continue

        item_gone_obs = bool(rec.foe_snapshot.get("itemGone"))
        desired_triples = [
            (it["name"], ab["name"], mult)
            for it in items
            for ab in abilities
            for mult in mults
        ]
        if obs_cache is not None:
            missing_triples = [
                tk for tk in desired_triples
                if (obs_digest, tk[0], tk[1], tk[2]) not in obs_cache
            ]
        else:
            missing_triples = list(desired_triples)

        local_computed: dict[tuple[str, str, float], np.ndarray | None] = {}
        if missing_triples:
            miss_items = list(dict.fromkeys(tk[0] for tk in missing_triples))
            sweep_items = [""] if item_gone_obs else miss_items
            miss_abs = list(dict.fromkeys(tk[1] for tk in missing_triples))
            miss_mults = sorted({tk[2] for tk in missing_triples})
            mine_snap = deepcopy(rec.mine_snapshot)
            mine_max_hp = rec.before.max_hp if (rec.kind == "offense" and rec.before.max_hp) else None

            stop_map: dict[tuple[str, str], bool] = {}
            for ab_name in miss_abs:
                for it_name in sweep_items:
                    foe_actor_base = {**rec.foe_snapshot, "ability": ab_name, "item": it_name}
                    atk_a, def_a = (mine_snap, foe_actor_base) if rec.kind == "bulk" else (foe_actor_base, mine_snap)
                    skey = (
                        str(atk_a.get("ability", "")),
                        bool(atk_a.get("abilityOn", True)),
                        str(def_a.get("item", "")),
                        str(def_a.get("ability", "")),
                        bool(def_a.get("abilityOn", True)),
                        rec.move,
                    )
                    if skey not in _SURVIVAL_CACHE:
                        _SURVIVAL_CACHE[skey] = bool(ncp.run_inference({
                            "op": "survival",
                            "attackerAbility": skey[0],
                            "attackerAbilityOn": skey[1],
                            "defenderItem": skey[2],
                            "defenderAbility": skey[3],
                            "defenderAbilityOn": skey[4],
                            "move": skey[5],
                        })["stopAtOne"])
                    surv = _SURVIVAL_CACHE[skey]
                    if rec.kind == "offense" and mine_max_hp is not None:
                        surv = surv and (rec.before.current == mine_max_hp)
                    stop_map[(it_name, ab_name)] = surv

            hit_count_list = (1, 2, 3) if (is_escalating_unknown and ncp.backend == "showdown") else (rec.hit_count,)
            weighted_batches_by_hc: list[list[tuple[float, list[tuple[str, str, float, int]], list[dict[str, Any]]]]] = []
            refused_reason: str | None = None

            if ncp.backend == "showdown":
                foe_base_sweep = dict(rec.foe_snapshot)
                mine_sweep = dict(mine_snap)
                if rec.kind == "bulk":
                    foe_base_sweep.pop("curHP", None)
                    if not rec.before.is_full:
                        foe_base_sweep["curHP"] = max(1, hp_table[0] - 1)
                else:
                    if rec.before.current is not None:
                        mine_sweep["curHP"] = rec.before.current
                nat_specs = [
                    {"mult": mult, "name": next(n["name"] for n in natures if float(n["mult"][key]) == mult)}
                    for mult in miss_mults
                ]
                fld_spec = {
                    "format": rec.field.get("format", index.format),
                    "weather": rec.field.get("weather", ""),
                    "terrain": rec.field.get("terrain", ""),
                    "trickRoom": bool(rec.field.get("trickRoom", False)),
                    "gravity": bool(rec.field.get("gravity", False)),
                    "magicRoom": bool(rec.field.get("magicRoom", False)),
                    "wonderRoom": bool(rec.field.get("wonderRoom", False)),
                    "mineSide": rec.field.get("mineSide", {}),
                    "foeSide": rec.field.get("foeSide", {}),
                }
                for hc_val in hit_count_list:
                    hc_batches: list[tuple[float, list[tuple[str, str, float, int]], list[dict[str, Any]]]] = []
                    for p_ab_override, p_weight in partner_hyps:
                        fp_snap = rec.foe_partner_snapshot
                        if fp_snap is not None and p_ab_override is not None:
                            fp_snap = {**fp_snap, "ability": p_ab_override}
                        sweep_out = ncp.calc_sweep({
                            "kind": rec.kind,
                            "statKey": key,
                            "move": rec.move,
                            "mine": mine_sweep,
                            "foe": foe_base_sweep,
                            "minePartner": rec.mine_partner_snapshot,
                            "foePartner": fp_snap,
                            "isCrit": rec.crit,
                            "singleTarget": rec.single_target,
                            "hitCount": hc_val,
                            "field": fld_spec,
                            "abilities": miss_abs,
                            "items": sweep_items,
                            "natures": nat_specs,
                        })
                        if not isinstance(sweep_out, dict) or not sweep_out.get("ok"):
                            refused_reason = str((sweep_out or {}).get("error") or "showdown sweep refused frame")
                            break
                        b_meta: list[tuple[str, str, float, int]] = []
                        b_out: list[dict[str, Any]] = []
                        if sweep_out.get("compact"):
                            u_recs = sweep_out.get("unique") or []
                            for it_i, ab_i, nat_i, sp_v, u_i in (sweep_out.get("entries") or []):
                                b_meta.append((sweep_items[it_i], miss_abs[ab_i], float(nat_specs[nat_i]["mult"]), int(sp_v)))
                                b_out.append(u_recs[u_i])
                        else:
                            for ent in sweep_out.get("entries") or []:
                                b_meta.append((ent["item"], ent["ability"], float(ent["mult"]), int(ent["sp"])))
                                b_out.append({"damage": ent["damage"], "hits": ent.get("hits", 1)})
                        hc_batches.append((p_weight, b_meta, b_out))
                    if refused_reason:
                        break
                    weighted_batches_by_hc.append(hc_batches)
            else:
                batch_meta: list[tuple[str, str, float, int]] = []
                batch_reqs: list[dict[str, Any]] = []
                for ab_name in miss_abs:
                    for it_name in sweep_items:
                        foe_actor_base = {**rec.foe_snapshot, "ability": ab_name, "item": it_name}
                        for mult in miss_mults:
                            rep_nature = next(n["name"] for n in natures if float(n["mult"][key]) == mult)
                            for sp in range(SP_W):
                                target = {**foe_actor_base, "nature": rep_nature, "sps": {key: sp}}
                                known = dict(mine_snap)
                                if rec.kind == "bulk":
                                    target.pop("curHP", None)
                                    if not rec.before.is_full:
                                        target["curHP"] = max(1, hp_table[0] - 1)
                                else:
                                    if rec.before.current is not None:
                                        known["curHP"] = rec.before.current
                                attacker, defender = (known, target) if rec.kind == "bulk" else (target, known)
                                mv_obj: dict[str, Any] = {"name": rec.move, "isCrit": rec.crit}
                                if rec.single_target:
                                    mv_obj["isSpread"] = False
                                attacker = {**attacker, "moves": [mv_obj]}
                                attack_side, defend_side = ("mineSide", "foeSide") if rec.kind == "bulk" else ("foeSide", "mineSide")
                                batch_reqs.append({
                                    "attacker": attacker,
                                    "defender": defender,
                                    "move": rec.move,
                                    "switch_in_drops": False,
                                    "field": {
                                        "format": rec.field.get("format", index.format),
                                        "weather": rec.field.get("weather", ""),
                                        "terrain": rec.field.get("terrain", ""),
                                        "gravity": bool(rec.field.get("gravity", False)),
                                        "foresight": bool(rec.field.get("foresight", False)),
                                        "attackerSide": rec.field.get(attack_side, {}),
                                        "defenderSide": rec.field.get(defend_side, {}),
                                    },
                                })
                                batch_meta.append((it_name, ab_name, mult, sp))

                batch_out = ncp.calc_batch(batch_reqs)
                for calc in batch_out:
                    if not isinstance(calc, dict) or calc.get("error"):
                        refused_reason = "calculator refused frame"
                        break
                    if calc.get("hits", 1) != 1 or calc.get("hits_range", [1, 1]) != [1, 1]:
                        refused_reason = "multi-hit observations are not supported"
                        break
                if not refused_reason:
                    weighted_batches_by_hc.append([(1.0, batch_meta, batch_out)])

            if refused_reason:
                if obs_cache is not None:
                    obs_cache[(obs_digest, "__refused__")] = refused_reason
                dmg_unsupported.append({"id": rec.obs_id, "reason": refused_reason})
                continue

            swept_keys = [
                (it_name, ab_name, mult)
                for it_name in miss_items
                for ab_name in miss_abs
                for mult in miss_mults
            ]
            if rec.kind == "bulk":
                before_ivs = _precompute_reading_intervals(rec.before, hp_table)
                after_ivs = _precompute_reading_intervals(rec.after, hp_table)
                blo_arr = np.asarray([iv[0] if iv is not None else 0 for iv in before_ivs], dtype=np.int32).reshape(SP_W, 1)
                bhi_arr = np.asarray([iv[1] if iv is not None else 0 for iv in before_ivs], dtype=np.int32).reshape(SP_W, 1)
                alo_arr = np.asarray([iv[0] if iv is not None else 0 for iv in after_ivs], dtype=np.int32).reshape(SP_W, 1)
                ahi_arr = np.asarray([iv[1] if iv is not None else 0 for iv in after_ivs], dtype=np.int32).reshape(SP_W, 1)
                valid_arr = np.asarray([(b is not None and a is not None) for b, a in zip(before_ivs, after_ivs)], dtype=bool).reshape(SP_W, 1)
                not_full_arr = bhi_arr < hp_arr
                blo_lt_mhp_arr = blo_arr < hp_arr
                rolls_col_memo: dict[tuple[tuple[int, ...], bool], np.ndarray | None] = {}

                def _bulk_col(rolls_t: tuple[int, ...], stop1: bool) -> np.ndarray | None:
                    ck = (rolls_t, stop1)
                    if ck in rolls_col_memo:
                        return rolls_col_memo[ck]
                    r_len = len(rolls_t)
                    if r_len == 0:
                        rolls_col_memo[ck] = None
                        return None
                    r_arr = np.asarray(rolls_t, dtype=np.int32).reshape(1, r_len)
                    p_lo = np.maximum(0, blo_arr - r_arr)
                    if not stop1:
                        p_hi = np.maximum(0, bhi_arr - r_arr)
                        fits = valid_arr & (p_lo <= ahi_arr) & (p_hi >= alo_arr)
                    else:
                        p_hi_nf = np.maximum(0, bhi_arr - r_arr)
                        fits_nf = (p_lo <= ahi_arr) & (p_hi_nf >= alo_arr)
                        post_full = np.maximum(1, hp_arr - r_arr)
                        fits_f1 = (alo_arr <= post_full) & (post_full <= ahi_arr)
                        p_hi_f2 = np.maximum(0, (hp_arr - 1) - r_arr)
                        fits_f2 = blo_lt_mhp_arr & (p_lo <= ahi_arr) & (p_hi_f2 >= alo_arr)
                        fits = valid_arr & np.where(not_full_arr, fits_nf, fits_f1 | fits_f2)
                    counts = fits.sum(axis=1)
                    if not counts.any():
                        rolls_col_memo[ck] = None
                        return None
                    col = counts.astype(np.float64) * (1.0 / r_len)
                    rolls_col_memo[ck] = col
                    return col

                merged_mats: dict[tuple[str, str, float], np.ndarray] = {}
                for hc_batches in weighted_batches_by_hc:
                    hc_mats: dict[tuple[str, str, float], np.ndarray] = {}
                    for p_weight, b_meta, b_out in hc_batches:
                        for (it_name, ab_name, mult, sp), calc in zip(b_meta, b_out):
                            rolls_t = tuple(int(x) for x in (calc.get("damage") or ()))
                            col = _bulk_col(rolls_t, stop_map[(it_name, ab_name)])
                            if col is None:
                                continue
                            tkey = (it_name, ab_name, mult)
                            mat = hc_mats.get(tkey)
                            if mat is None:
                                mat = np.zeros((SP_W, SP_W), dtype=np.float64)
                                hc_mats[tkey] = mat
                            mat[:, sp] += p_weight * col
                    for tkey, mat in hc_mats.items():
                        prev_m = merged_mats.get(tkey)
                        if prev_m is None:
                            merged_mats[tkey] = mat
                        else:
                            np.maximum(prev_m, mat, out=prev_m)

                for tk in swept_keys:
                    src_tk = ("", tk[1], tk[2]) if item_gone_obs else tk
                    val = merged_mats.get(src_tk)
                    local_computed[tk] = val
                    if obs_cache is not None:
                        obs_cache[(obs_digest, tk[0], tk[1], tk[2])] = val
            else:
                off_share_memo: dict[tuple[tuple[int, ...], bool], float] = {}
                merged_vecs: dict[tuple[str, str, float], np.ndarray] = {}
                for hc_batches in weighted_batches_by_hc:
                    hc_vecs: dict[tuple[str, str, float], np.ndarray] = {}
                    for p_weight, b_meta, b_out in hc_batches:
                        for (it_name, ab_name, mult, sp), calc in zip(b_meta, b_out):
                            rolls_t = tuple(int(x) for x in (calc.get("damage") or ()))
                            stop1 = stop_map[(it_name, ab_name)]
                            mk = (rolls_t, stop1)
                            sh = off_share_memo.get(mk)
                            if sh is None:
                                sh = _share_fit(rolls_t, lambda dmg, s1=stop1: _mine_roll_fits(dmg, rec.before, rec.after, s1))
                                off_share_memo[mk] = sh
                            if sh > 0.0:
                                tkey = (it_name, ab_name, mult)
                                vec = hc_vecs.get(tkey)
                                if vec is None:
                                    vec = np.zeros(SP_W, dtype=np.float64)
                                    hc_vecs[tkey] = vec
                                vec[sp] += p_weight * sh
                    for tkey, vec in hc_vecs.items():
                        prev_v = merged_vecs.get(tkey)
                        if prev_v is None:
                            merged_vecs[tkey] = vec
                        else:
                            np.maximum(prev_v, vec, out=prev_v)

                for tk in swept_keys:
                    src_tk = ("", tk[1], tk[2]) if item_gone_obs else tk
                    val = merged_vecs.get(src_tk)
                    local_computed[tk] = val
                    if obs_cache is not None:
                        obs_cache[(obs_digest, tk[0], tk[1], tk[2])] = val

        # Assemble current space's atomic likelihoods from cache/local results (vectorized numpy accumulation!)
        if obs_cache is not None:
            hit_vals = {tk: obs_cache[(obs_digest, tk[0], tk[1], tk[2])] for tk in desired_triples}
        else:
            hit_vals = {tk: local_computed.get(tk) for tk in desired_triples}

        if not any(v is not None for v in hit_vals.values()):
            dmg_impossible.append({"id": rec.obs_id, "turn": rec.turn, "move": rec.move, "kind": rec.kind})
            continue

        dmg_accepted.append(rec.obs_id)
        if rec.kind == "bulk":
            observed_axes.update(("hp", key))
            target_map = bulk_tables_np[key]
            first_obs = not target_map
            for tkey, mat in hit_vals.items():
                if first_obs:
                    target_map[tkey] = mat.copy() if mat is not None else None
                else:
                    prev = target_map.get(tkey)
                    if prev is None or mat is None:
                        target_map[tkey] = None
                    else:
                        prev *= mat
                        if not prev.any():
                            target_map[tkey] = None
        else:
            observed_axes.add(key)
            target_map_o = off_tables_np[key]
            first_obs = not target_map_o
            for tkey, vec in hit_vals.items():
                if first_obs:
                    target_map_o[tkey] = vec.copy() if vec is not None else None
                else:
                    prev_o = target_map_o.get(tkey)
                    if prev_o is None or vec is None:
                        target_map_o[tkey] = None
                    else:
                        prev_o *= vec
                        if not prev_o.any():
                            target_map_o[tkey] = None

    # Convert surviving numpy tables to compact Python lists once for fast inner scalar indexing in DP
    bulk_tables: dict[str, dict[tuple[str, str, float], list[list[float]] | None]] = {
        k: {tk: (arr.tolist() if arr is not None else None) for tk, arr in tbl.items()}
        for k, tbl in bulk_tables_np.items()
    }
    off_tables: dict[str, dict[tuple[str, str, float], list[float] | None]] = {
        k: {tk: (arr.tolist() if arr is not None else None) for tk, arr in tbl.items()}
        for k, tbl in off_tables_np.items()
    }

    # Channel 4: Joint 6-axis DP across all (nature, item, ability) combinations with unit-prior memoization
    total_count = 0
    total_weight = 0.0
    nature_w = [0.0] * N
    item_w = [0.0] * I
    ability_w = [0.0] * A
    stat_mass = {k: [0.0] * SP_W for k in ("hp", "atk", "def", "spa", "spd", "spe")}
    effective_spe_bounds: list[tuple[int, int] | None] = [None] * (N * I * A)
    best_overall: tuple[float, dict[str, Any]] | None = None

    has_def = bool(bulk_tables["def"])
    has_spd = bool(bulk_tables["spd"])
    has_atk = bool(off_tables["atk"])
    has_spa = bool(off_tables["spa"])
    dp_memo: dict[tuple[int, int, int, int, int, int], dict[str, Any] | None] = {}

    for n_idx, nat in enumerate(natures):
        for i_idx, it in enumerate(items):
            for a_idx, ab in enumerate(abilities):
                flat = (n_idx * I + i_idx) * A + a_idx
                sbound = combo_spe_bounds[flat]
                if sbound is None or hp_clue_res.state == "conflict":
                    continue
                b_def = bulk_tables["def"].get((it["name"], ab["name"], float(nat["mult"]["def"]))) if has_def else None
                if has_def and b_def is None:
                    continue
                b_spd = bulk_tables["spd"].get((it["name"], ab["name"], float(nat["mult"]["spd"]))) if has_spd else None
                if has_spd and b_spd is None:
                    continue
                o_atk = off_tables["atk"].get((it["name"], ab["name"], float(nat["mult"]["atk"]))) if has_atk else None
                if has_atk and o_atk is None:
                    continue
                o_spa = off_tables["spa"].get((it["name"], ab["name"], float(nat["mult"]["spa"]))) if has_spa else None
                if has_spa and o_spa is None:
                    continue
                prior_w = float(nat["prior"]) * float(it["prior"]) * float(ab["prior"])
                if prior_w <= 0.0:
                    prior_w = 1e-6

                dkey = (id(b_def), id(b_spd), id(o_atk), id(o_spa), sbound[0], sbound[1])
                if dkey not in dp_memo:
                    dp_memo[dkey] = _solve_combo_dp(
                        hp_mask=hp_mask,
                        bulk_def=b_def,
                        bulk_spd=b_spd,
                        off_atk=o_atk,
                        off_spa=o_spa,
                        spe_lo=sbound[0],
                        spe_hi=sbound[1],
                        prior_weight=1.0,
                    )
                res = dp_memo[dkey]
                if res is None:
                    continue
                effective_spe_bounds[flat] = res["spe_bound"]
                total_count += res["count"]
                w = res["weight"] * prior_w
                total_weight += w
                nature_w[n_idx] += w
                item_w[i_idx] += w
                ability_w[a_idx] += w
                for k in DAMAGE_STATS:
                    arr = res[f"{k}_mass"]
                    dst = stat_mass[k]
                    for sp in range(SP_W):
                        dst[sp] += arr[sp] * prior_w
                elo, ehi = res["spe_bound"]
                span = max(1, ehi - elo + 1)
                per_spe = w / span
                for sp in range(elo, ehi + 1):
                    stat_mass["spe"][sp] += per_spe
                if res["best_sps"] is not None:
                    cand_score = res["best_score"] * prior_w
                    if best_overall is None or cand_score > best_overall[0]:
                        best_overall = (cand_score, {
                            "species": foe.battle_form,
                            "nature": nat["name"],
                            "item": it["name"] or None,
                            "ability": ab["name"] or None,
                            "spread": res["best_sps"],
                        })

    def _norm_shares(entries: list[dict[str, Any]], weights: list[float]) -> list[dict[str, Any]]:
        if total_weight <= 0.0:
            return [{"name": e["name"], "share": 0.0, "prior": round(e["prior"], 4), "feasible": False} for e in entries]
        rows = [
            {
                "name": e["name"],
                "share": round(w / total_weight, 4),
                "prior": round(e["prior"], 4),
                "feasible": w > 0.0,
            }
            for e, w in zip(entries, weights)
        ]
        rows.sort(key=lambda r: (-r["share"], -r["prior"], r["name"]))
        return rows

    stat_ranges: dict[str, dict[str, Any]] = {}
    for k in ("hp", "atk", "def", "spa", "spd", "spe"):
        arr = stat_mass[k]
        nz = [sp for sp, v in enumerate(arr) if v > 0.0]
        mx = max(arr) if nz else 0.0
        stat_ranges[k] = {
            "observed": k in observed_axes,
            "lo": nz[0] if nz else None,
            "hi": nz[-1] if nz else None,
            "mass": [round(v / mx, 4) if mx > 0.0 else 0.0 for v in arr],
        }

    state_str = "ready" if total_count > 0 else "conflict"
    live_speed = (
        project_current_speed_bounds(
            foe_member=foe,
            space_natures=natures,
            space_items=items,
            space_abilities=abilities,
            effective_spe_bounds=effective_spe_bounds,
            field_state=field_state,
            dex=dex,
            ncp=ncp,
        )
        if state_str == "ready"
        else {"minSpeed": None, "maxSpeed": None, "byNature": {}}
    )

    return FoeInferenceReport(
        foe_index=foe.index,
        battle_form=foe.battle_form,
        state=state_str,
        surviving_damage_states=total_count,
        space=space,
        nature_shares=_norm_shares(natures, nature_w),
        item_shares=_norm_shares(items, item_w),
        ability_shares=_norm_shares(abilities, ability_w),
        stat_ranges=stat_ranges,
        effective_spe_bounds=effective_spe_bounds,
        live_speed=live_speed,
        most_likely=best_overall[1] if best_overall is not None else None,
        hp_clues=hp_clue_res.to_dict(),
        speed_orders=speed_res.to_summary(
            space_natures=natures, space_items=items, space_abilities=abilities,
        ),
        damage_accepted=dmg_accepted,
        damage_impossible=dmg_impossible,
        damage_unsupported=dmg_unsupported,
    )
