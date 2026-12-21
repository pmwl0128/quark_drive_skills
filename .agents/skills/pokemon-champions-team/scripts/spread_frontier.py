#!/usr/bin/env python
"""Speed-conditioned decomposable 66-SP Pareto frontier scanner & flip ledger (P1).

Pure, deterministic, facts-only operator backing `team.py tune --frontier`:
- Endpoint pruning: evaluates each candidate check at [0, SP_CAP] SP first and skips the
  intermediate 31 points whenever endpoints agree (always-pass, always-fail, or invariant rolls).
  By default, defensive checks select the most threatening physical and special move per retained
  opponent variant at 0 Def/SpD SP (keeping any speed-coupled opponent moves separately); pass
  `all_opponent_moves=True` to evaluate every opponent move without selection approximation.
- Exact axis decomposition conditioned on Speed SP e in [0..SP_CAP]:
  fixing e decouples 3D bulk (hp, def, spd) from 2D offense (atk, spa) and handles cross-axis
  moves (Body Press) plus speed-coupled moves in BOTH defending and attacking directions
  (Gyro Ball / Electro Ball) via exact secondary conditioning within sum(SP) <= 66.
- Directional field conditions: screens and entry hazards are strictly separated by side
  (`my_*` on defending checks only, `opponent_*` on attacking checks only); invalid keys, types,
  or format-unsupported conditions fail closed.
- Native Trick Room support: reverses equal-priority action order (slower acts first) without
  rewriting numeric Speed values.
- Explicit multi-scenario envelopes (e.g. dual-Mega un-Mega fallback, team weather/terrain, or
  caller-supplied parallel field conditions) and opportunity-cost nature branches.
- Structured per-candidate Flip Ledger (`gained_survive`, `lost_survive`, `gained_ko`, `lost_ko`,
  `gained_first_action`, `lost_first_action`, `speed_ties`) bound to exact opponent builds, moves,
  directional field conditions, and raw-damage caveats for single-cell recomputation.

No composite score, no usage-weighted objective, and no single "optimal spread" verdict.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any, Callable

import cliffs
import completeness
import matchup
import team_i18n as i18n
from cliffs import (
    NATURE_MOD, PROB_TARGETS, SP_CAP, effective_speed, meets_target,
    survival_prob_hits,
)
from diagnose import _stat_orientation
from rules import get_ruleset
from stat_keys import ENGINE_STATS, canonical_spread, engine_spread
from tune import (
    DEF_SPREAD, DEF_SPS, HP_DEPENDENT_MOVES, OFF_SPREAD, OFF_SPS,
    PHYS_DEF_SPECIAL_MOVES, SP_TOTAL_CAP,
    _base_form_facts, _calc_member, _damage_field, _dex_facts,
    _effective_form, _form_record,
    _hazard_abilities_for_modeled_set, _invested_stats, _member_completeness,
    _member_ncp, _norm_terrain, _norm_weather, _spikes_chip, _spikes_layers,
    _sps_from_spread, _sr_chip,
)

STATS_ORDER = ("hp", "atk", "def", "spa", "spd", "spe")
SPEED_COUPLED_MOVES = frozenset({"Gyro Ball", "Electro Ball"})
OFFENSE_HP_DEPENDENT_MOVES = frozenset(HP_DEPENDENT_MOVES) | {"Final Gambit"}
AUTO_WEATHER_ABILITIES = {
    "Drought": "sun",
    "Drizzle": "rain",
    "Sand Stream": "sand",
    "Snow Warning": "snow",
}
AUTO_TERRAIN_ABILITIES = {
    "Electric Surge": "electric",
    "Grassy Surge": "grassy",
    "Psychic Surge": "psychic",
    "Misty Surge": "misty",
}
FRONTIER_CONDITION_KEYS = frozenset({
    "weather", "terrain",
    "tailwind", "opponent_tailwind",
    "trick_room", "trickroom",
    "screens", "my_screens", "opponent_screens",
    "stealth_rock", "my_stealth_rock", "opponent_stealth_rock",
    "spikes", "my_spikes", "opponent_spikes",
})
_WEATHER_MAP = {
    "rain": "rain", "sun": "sun", "sand": "sand", "sandstorm": "sand",
    "snow": "snow", "hail": "snow", "harsh sun": "harsh sun",
    "heavy rain": "heavy rain", "strong winds": "strong winds",
}
_TERRAIN_MAP = {
    "electric": "electric", "grassy": "grassy", "psychic": "psychic", "misty": "misty",
}
_SCREEN_VALUES = frozenset({"reflect", "light_screen", "aurora_veil"})
BATCH_CHUNK = 512


def _spread_tuple(spread: dict[str, Any] | None) -> tuple[int, int, int, int, int, int]:
    c = canonical_spread(spread or {})
    return tuple(int(c.get(k) or 0) for k in STATS_ORDER)  # type: ignore[return-value]


def _tuple_to_spread(t: tuple[int, int, int, int, int, int]) -> dict[str, int]:
    return {k: int(v) for k, v in zip(STATS_ORDER, t)}


def _tuple_to_engine_sps(t: tuple[int, int, int, int, int, int]) -> dict[str, int]:
    return {ENGINE_STATS[k]: int(v) for k, v in zip(STATS_ORDER, t)}


def _l1_dist(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    return sum(abs(x - y) for x, y in zip(a, b))


def _action_order(my_speed: int | None, opp_speed: int | None, trick_room: bool) -> str:
    if my_speed is None or opp_speed is None:
        return "unknown"
    if my_speed == opp_speed:
        return "tie"
    if trick_room:
        return "member_first" if my_speed < opp_speed else "opponent_first"
    return "member_first" if my_speed > opp_speed else "opponent_first"


def _parse_bool_cond(conds: dict[str, Any], key: str, path: str) -> bool:
    val = conds.get(key)
    if val is None:
        return False
    if type(val) is not bool:
        raise ValueError(f"{path}.{key} must be a boolean")
    return val


def _parse_screen_cond(conds: dict[str, Any], key: str, path: str) -> bool | str:
    val = conds.get(key)
    if val is None or val is False:
        return False
    if val is True:
        return True
    if isinstance(val, str):
        norm = val.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in _SCREEN_VALUES:
            return norm
    raise ValueError(f"{path}.{key} must be a boolean or one of {sorted(_SCREEN_VALUES)}")


def _parse_spikes_cond(conds: dict[str, Any], key: str, path: str) -> int:
    val = conds.get(key)
    if val is None or val is False:
        return 0
    if val is True:
        return 1
    if type(val) is int and 0 <= val <= 3:
        return val
    raise ValueError(f"{path}.{key} must be a boolean or integer 0..3")


def validate_frontier_conditions(raw: Any, fmt: str, *, path: str = "conditions") -> dict[str, Any]:
    """Validate and normalize frontier field conditions with strict directional separation.

    Refuses unknown keys, wrong types (e.g. string "false"), conflicting alias keys, and
    format-unsupported conditions (opponent_tailwind in singles; stealth_rock in doubles).
    Bare `screens`/`stealth_rock`/`spikes` are explicit aliases for `my_*` (our defending side).
    """
    if raw is None:
        conds: dict[str, Any] = {}
    elif isinstance(raw, dict):
        conds = raw
    else:
        raise ValueError(f"{path} must be a JSON object")

    unknown = sorted(set(conds) - FRONTIER_CONDITION_KEYS)
    if unknown:
        raise ValueError(
            f"{path} has unsupported key(s): {', '.join(unknown)}; "
            f"allowed: {', '.join(sorted(FRONTIER_CONDITION_KEYS))}"
        )

    # Reject conflicting alias pairs
    if "trick_room" in conds and "trickroom" in conds and conds["trick_room"] is not None and conds["trickroom"] is not None:
        tr_a = _parse_bool_cond(conds, "trick_room", path)
        tr_b = _parse_bool_cond(conds, "trickroom", path)
        if tr_a != tr_b:
            raise ValueError(f"{path}.trick_room and {path}.trickroom disagree")
    for bare, directional in (
        ("screens", "my_screens"),
        ("stealth_rock", "my_stealth_rock"),
        ("spikes", "my_spikes"),
    ):
        if bare in conds and directional in conds and conds[bare] is not None and conds[directional] is not None:
            raise ValueError(f"{path} cannot specify both {bare} and {directional}")

    weather_raw = conds.get("weather")
    weather: str | None = None
    if weather_raw is not None:
        if not isinstance(weather_raw, str) or not weather_raw.strip():
            raise ValueError(f"{path}.weather must be a weather name string or null")
        wkey = weather_raw.strip().lower().replace("_", " ").replace("-", " ")
        if wkey not in _WEATHER_MAP:
            raise ValueError(f"{path}.weather unsupported value: {weather_raw!r}")
        weather = _WEATHER_MAP[wkey]

    terrain_raw = conds.get("terrain")
    terrain: str | None = None
    if terrain_raw is not None:
        if not isinstance(terrain_raw, str) or not terrain_raw.strip():
            raise ValueError(f"{path}.terrain must be a terrain name string or null")
        tkey = terrain_raw.strip().lower().replace("_", " ").replace("-", " ").removesuffix(" terrain").strip()
        if tkey not in _TERRAIN_MAP:
            raise ValueError(f"{path}.terrain unsupported value: {terrain_raw!r}")
        terrain = _TERRAIN_MAP[tkey]

    trick_room = _parse_bool_cond(conds, "trick_room", path) or _parse_bool_cond(conds, "trickroom", path)
    tailwind = _parse_bool_cond(conds, "tailwind", path)
    opp_tailwind = _parse_bool_cond(conds, "opponent_tailwind", path)
    my_screens = (
        _parse_screen_cond(conds, "my_screens", path)
        if conds.get("my_screens") is not None
        else _parse_screen_cond(conds, "screens", path)
    )
    opp_screens = _parse_screen_cond(conds, "opponent_screens", path)
    my_sr = (
        _parse_bool_cond(conds, "my_stealth_rock", path)
        if conds.get("my_stealth_rock") is not None
        else _parse_bool_cond(conds, "stealth_rock", path)
    )
    opp_sr = _parse_bool_cond(conds, "opponent_stealth_rock", path)
    my_spikes = (
        _parse_spikes_cond(conds, "my_spikes", path)
        if conds.get("my_spikes") is not None
        else _parse_spikes_cond(conds, "spikes", path)
    )
    opp_spikes = _parse_spikes_cond(conds, "opponent_spikes", path)

    # Refuse format-unsupported conditions instead of silently dropping them (frontend/design.md §7.5)
    if fmt == "single" and opp_tailwind:
        raise ValueError(f"{path}.opponent_tailwind is not supported in single format")
    if fmt == "double" and (my_sr or opp_sr):
        raise ValueError(f"{path}.stealth_rock is not supported in double format")

    return {
        "format": fmt,
        "weather": weather,
        "terrain": terrain,
        "my_screens": my_screens,
        "opponent_screens": opp_screens,
        "tailwind": tailwind,
        "opponent_tailwind": opp_tailwind,
        "trick_room": trick_room,
        "my_stealth_rock": my_sr,
        "opponent_stealth_rock": opp_sr,
        "my_spikes": my_spikes,
        "opponent_spikes": opp_spikes,
    }


def _conds_for_damage_field(norm_conds: dict[str, Any], side: str) -> dict[str, Any]:
    """Build single-direction ncp damage field conditions (`side` is 'defending' or 'attacking').

    `defending`: opponent hits US -> defender is US -> apply `my_screens` / `my_stealth_rock` / `my_spikes`.
    `attacking`: WE hit opponent -> defender is OPPONENT -> apply `opponent_screens` / `opponent_stealth_rock` / `opponent_spikes`.
    """
    out: dict[str, Any] = {}
    if norm_conds.get("weather"):
        out["weather"] = norm_conds["weather"]
    if norm_conds.get("terrain"):
        out["terrain"] = norm_conds["terrain"]
    if side == "defending":
        if norm_conds.get("my_screens"):
            out["screens"] = norm_conds["my_screens"]
        if norm_conds.get("my_stealth_rock"):
            out["stealth_rock"] = True
        if norm_conds.get("my_spikes"):
            out["spikes"] = norm_conds["my_spikes"]
    elif side == "attacking":
        if norm_conds.get("opponent_screens"):
            out["screens"] = norm_conds["opponent_screens"]
        if norm_conds.get("opponent_stealth_rock"):
            out["stealth_rock"] = True
        if norm_conds.get("opponent_spikes"):
            out["spikes"] = norm_conds["opponent_spikes"]
    else:
        raise ValueError(f"unknown damage side: {side!r}")
    return out


def _merge_scenario_conditions(base_norm: dict[str, Any], override_raw: Any, fmt: str,
                               path: str) -> dict[str, Any]:
    """Strictly validate scenario condition overrides and merge canonical keys onto `base_norm`."""
    if override_raw is None:
        return dict(base_norm)
    over_norm = validate_frontier_conditions(override_raw, fmt, path=path)
    merged = dict(base_norm)
    alias_to_canon = {
        "trickroom": "trick_room",
        "screens": "my_screens",
        "stealth_rock": "my_stealth_rock",
        "spikes": "my_spikes",
    }
    for k in override_raw:
        ck = alias_to_canon.get(k, k)
        if ck in over_norm:
            merged[ck] = over_norm[ck]
    return merged


def _batch_damage(damage_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
                  requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not requests:
        return []
    out: list[dict[str, Any]] = []
    for start in range(0, len(requests), BATCH_CHUNK):
        chunk = requests[start:start + BATCH_CHUNK]
        got = damage_batch_fn(chunk) or []
        if len(got) < len(chunk):
            got = list(got) + [{}] * (len(chunk) - len(got))
        out.extend(got)
    return out


def _speed_input(actor: dict[str, Any], norm_conds: dict[str, Any], tailwind: bool) -> dict[str, Any]:
    sps = canonical_spread(actor.get("sps") or actor.get("spread") or {})
    out: dict[str, Any] = {
        "name": actor.get("name") or actor.get("run_form") or actor.get("species"),
        "nature": actor.get("nature") or "Hardy",
        "sps": {k: int(sps.get(k) or 0) for k in STATS_ORDER},
    }
    if actor.get("item"):
        out["item"] = actor["item"]
    if actor.get("ability"):
        out["ability"] = actor["ability"]
    if actor.get("boosts"):
        out["boosts"] = actor["boosts"]
    if actor.get("status"):
        out["status"] = actor["status"]
    field: dict[str, Any] = {}
    if norm_conds.get("weather"):
        field["weather"] = _norm_weather(norm_conds["weather"])
    if norm_conds.get("terrain"):
        field["terrain"] = _norm_terrain(norm_conds["terrain"])
    if tailwind:
        field["tailwind"] = True
    out["field"] = field
    return out


def _compute_speeds(actors: list[dict[str, Any]], norm_conds: dict[str, Any],
                    tailwind_flags: list[bool], *,
                    dex_fn: Callable,
                    speed_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None
                    ) -> list[int | None]:
    if not actors:
        return []
    if speed_batch_fn is not None:
        reqs = [_speed_input(a, norm_conds, tw) for a, tw in zip(actors, tailwind_flags)]
        docs: list[dict[str, Any]] = []
        for start in range(0, len(reqs), BATCH_CHUNK):
            chunk = reqs[start:start + BATCH_CHUNK]
            got = speed_batch_fn(chunk) or []
            if len(got) < len(chunk):
                got = list(got) + [{}] * (len(chunk) - len(got))
            docs.extend(got)
        speeds = [d.get("finalSpeed") if isinstance(d, dict) and isinstance(d.get("finalSpeed"), int) else None
                  for d in docs]
        if all(s is not None for s in speeds):
            return speeds
    # Pure formula fallback (used by hermetic tests without a speed worker)
    names = list({a.get("name") or a.get("run_form") or a.get("species") for a in actors if a})
    facts = dex_fn([n for n in names if n]) or {}
    out: list[int | None] = []
    for actor, tw in zip(actors, tailwind_flags):
        name = actor.get("name") or actor.get("run_form") or actor.get("species")
        base = ((facts.get(name) or {}).get("stats") or {}).get("spe")
        sps = canonical_spread(actor.get("sps") or actor.get("spread") or {})
        spe_sp = int(sps.get("spe") or 0)
        out.append(effective_speed(
            base, spe_sp, actor.get("nature") or "Hardy",
            item=actor.get("item"), ability=actor.get("ability"),
            weather=norm_conds.get("weather"), terrain=norm_conds.get("terrain"),
            tailwind=tw,
        ))
    return out


# --------------------------------------------------------------------------- #
# Pure exact decomposable Pareto solver (unit-testable against brute force)
# --------------------------------------------------------------------------- #

def _pareto_filter_3d(points: list[dict[str, Any]],
                      baseline: tuple[int, int, int, int, int, int]) -> list[dict[str, Any]]:
    """Return exact non-dominated Pareto points over (survive, ko, outspeed) maximizing all three,
    and minimizing total_sp on equal objective triples. Deterministic tie-break by L1 distance to
    baseline then spread tuple.
    """
    best_by_obj: dict[tuple[int, int, int], dict[str, Any]] = {}
    for pt in points:
        obj = (pt["survive_count"], pt["ko_count"], pt["outspeed_count"])
        prev = best_by_obj.get(obj)
        if prev is None:
            best_by_obj[obj] = pt
            continue
        k_new = (pt["total_sp"], _l1_dist(pt["spread_tuple"], baseline), pt["spread_tuple"])
        k_old = (prev["total_sp"], _l1_dist(prev["spread_tuple"], baseline), prev["spread_tuple"])
        if k_new < k_old:
            best_by_obj[obj] = pt

    # Sort descending by (outspeed, survive, ko), ascending by total_sp so dominators appear earlier.
    ordered = sorted(
        best_by_obj.values(),
        key=lambda p: (-p["outspeed_count"], -p["survive_count"], -p["ko_count"], p["total_sp"], p["spread_tuple"]),
    )
    frontier: list[dict[str, Any]] = []
    for cand in ordered:
        cs, ck, cv, ct = cand["survive_count"], cand["ko_count"], cand["outspeed_count"], cand["total_sp"]
        dominated = False
        for kept in frontier:
            if (kept["survive_count"] >= cs and kept["ko_count"] >= ck and kept["outspeed_count"] >= cv):
                if (kept["survive_count"] > cs or kept["ko_count"] > ck or kept["outspeed_count"] > cv
                        or kept["total_sp"] < ct):
                    dominated = True
                    break
        if not dominated:
            frontier.append(cand)
    return frontier


def _is_better_entry(new_cnt: int, new_cost: int, new_tuple: tuple[int, ...],
                     old: tuple[int, int, tuple[int, ...], int] | None,
                     base_sub: tuple[int, ...]) -> bool:
    if old is None:
        return True
    old_cnt, old_cost, old_tuple, _old_mask = old
    if new_cnt != old_cnt:
        return new_cnt > old_cnt
    if new_cost != old_cost:
        return new_cost < old_cost
    d_new, d_old = _l1_dist(new_tuple, base_sub), _l1_dist(old_tuple, base_sub)
    if d_new != d_old:
        return d_new < d_old
    return new_tuple < old_tuple


def _axis_masks(reqs: list[int | None], sp_cap: int) -> tuple[list[int], list[int]]:
    """Build bitmask[sp] for 0..sp_cap and strictly-changing breakpoint SP indices (always incl. 0)."""
    masks = [0] * (sp_cap + 1)
    for idx, req in enumerate(reqs):
        if req is not None and 0 <= req <= sp_cap:
            bit = 1 << idx
            for sp in range(req, sp_cap + 1):
                masks[sp] |= bit
    bps = [0]
    for sp in range(1, sp_cap + 1):
        if masks[sp] != masks[sp - 1]:
            bps.append(sp)
    return masks, bps


def _min_req(a: int | None, b: int | None) -> int | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a <= b else b


def solve_decomposable_frontier(
    *,
    sp_cap: int = SP_CAP,
    total_cap: int = SP_TOTAL_CAP,
    baseline_sps: tuple[int, int, int, int, int, int],
    phys_def_reqs: list[list[int | None]],
    spec_def_reqs: list[list[int | None]],
    offense_reqs: list[tuple[int | None, int | None, int | None]],
    speed_masks: list[int],
    speed_coupled_def_reqs: list[tuple[str, list[list[int | None]]]] | None = None,
    speed_coupled_off_reqs: list[tuple[int, list[tuple[int | None, int | None]]]] | None = None,
    anchor_e: int | None = None,
) -> dict[str, Any]:
    """Exact 6D Pareto frontier over 0..sp_cap per stat and sum <= total_cap via speed-conditioned
    axis decomposition.

    Parameters
    ----------
    phys_def_reqs : list of [min_def_at_hp for hp in 0..sp_cap]
    spec_def_reqs : list of [min_spd_at_hp for hp in 0..sp_cap]
    offense_reqs  : list of (min_atk, min_spa, min_def) per opponent target (satisfied if ANY axis meets its req)
    speed_masks   : bitmask of opponent speed targets won at each spe SP e in 0..sp_cap
    speed_coupled_def_reqs : optional list of (dstat in {'def','spd'}, [e][hp] -> min_dstat) for opponent Gyro/Electro Ball
    speed_coupled_off_reqs : optional list of (off_idx, [(min_atk, min_spa) for e in 0..sp_cap]) for our Gyro/Electro Ball
    anchor_e      : optional Speed SP anchor (for anchored_speed_frontier representative points)
    """
    hp0, atk0, def0, spa0, spd0, spe0 = baseline_sps
    n_phys = len(phys_def_reqs)
    n_spec = len(spec_def_reqs)
    coupled_def = speed_coupled_def_reqs or []
    n_coupled_def = len(coupled_def)
    coupled_off_by_idx: dict[int, list[tuple[int | None, int | None]]] = {}
    for off_idx, rows in (speed_coupled_off_reqs or []):
        if off_idx not in coupled_off_by_idx:
            coupled_off_by_idx[off_idx] = list(rows)
        else:
            prev_rows = coupled_off_by_idx[off_idx]
            coupled_off_by_idx[off_idx] = [
                (_min_req(prev_rows[e][0], rows[e][0]), _min_req(prev_rows[e][1], rows[e][1]))
                for e in range(sp_cap + 1)
            ]
    n_coupled_off = len(coupled_off_by_idx)
    has_body_press = any(r[2] is not None for r in offense_reqs)

    # Baseline bitmasks (bit positions: phys [0..n_phys), spec [n_phys..n_phys+n_spec), coupled [..])
    def _eval_masks(sps: tuple[int, int, int, int, int, int]) -> tuple[int, int, int]:
        hp, atk, df, spa, sd, spe = sps
        dmask = 0
        for i, row in enumerate(phys_def_reqs):
            req = row[hp]
            if req is not None and df >= req:
                dmask |= 1 << i
        for j, row in enumerate(spec_def_reqs):
            req = row[hp]
            if req is not None and sd >= req:
                dmask |= 1 << (n_phys + j)
        for k, (axis, grid) in enumerate(coupled_def):
            req = grid[spe][hp]
            val = df if axis == "def" else sd
            if req is not None and val >= req:
                dmask |= 1 << (n_phys + n_spec + k)
        omask = 0
        for idx, (ra, rsa, rdf) in enumerate(offense_reqs):
            if idx in coupled_off_by_idx:
                ca, csa = coupled_off_by_idx[idx][spe]
                ra = _min_req(ra, ca)
                rsa = _min_req(rsa, csa)
            if ((ra is not None and atk >= ra)
                    or (rsa is not None and spa >= rsa)
                    or (rdf is not None and df >= rdf)):
                omask |= 1 << idx
        smask = speed_masks[spe]
        return dmask, omask, smask

    base_dmask, base_omask, base_smask = _eval_masks(baseline_sps)
    base_phys_mask = base_dmask & ((1 << n_phys) - 1)
    base_spec_mask = (base_dmask >> n_phys) & ((1 << n_spec) - 1)
    base_obj = (base_dmask.bit_count(), base_omask.bit_count(), base_smask.bit_count())

    static_off_atk_spa: tuple[tuple[int | None, int | None], ...] = tuple(
        (r[0], r[1]) for r in offense_reqs
    )
    base_off_sub = (atk0, spa0)

    def _eff_off_for_e(e: int) -> tuple[tuple[int | None, int | None], ...]:
        if not coupled_off_by_idx:
            return static_off_atk_spa
        out = list(static_off_atk_spa)
        for idx, rows in coupled_off_by_idx.items():
            ca, csa = rows[e]
            sa, ssa = out[idx]
            out[idx] = (_min_req(sa, ca), _min_req(ssa, csa))
        return tuple(out)

    off_tables_cache: dict[tuple[tuple[tuple[int | None, int | None], ...], int], tuple[list[Any], list[Any]]] = {}

    def _build_off_tables(
        off_atk_spa: tuple[tuple[int | None, int | None], ...],
        extra_omask: int = 0,
    ) -> tuple[list[Any], list[Any]]:
        cache_key = (off_atk_spa, extra_omask)
        cached = off_tables_cache.get(cache_key)
        if cached is not None:
            return cached
        atk_masks, atk_bps = _axis_masks([r[0] for r in off_atk_spa], sp_cap)
        spa_masks, spa_bps = _axis_masks([r[1] for r in off_atk_spa], sp_cap)
        exact_all: list[Any] = [None] * (total_cap + 1)
        exact_keep: list[Any] = [None] * (total_cap + 1)
        for a in atk_bps:
            am = atk_masks[a] | extra_omask
            for sa in spa_bps:
                cost = a + sa
                if cost > total_cap:
                    continue
                mask = am | spa_masks[sa]
                cnt = mask.bit_count()
                tup = (a, sa)
                if _is_better_entry(cnt, cost, tup, exact_all[cost], base_off_sub):
                    exact_all[cost] = (cnt, cost, tup, mask)
                if (mask & base_omask) == base_omask:
                    if _is_better_entry(cnt, cost, tup, exact_keep[cost], base_off_sub):
                        exact_keep[cost] = (cnt, cost, tup, mask)
        pref_all: list[Any] = [None] * (total_cap + 1)
        pref_keep: list[Any] = [None] * (total_cap + 1)
        cur_a = None
        cur_k = None
        for c in range(total_cap + 1):
            if exact_all[c] is not None and _is_better_entry(
                exact_all[c][0], exact_all[c][1], exact_all[c][2], cur_a, base_off_sub
            ):
                cur_a = exact_all[c]
            pref_all[c] = cur_a
            if exact_keep[c] is not None and _is_better_entry(
                exact_keep[c][0], exact_keep[c][1], exact_keep[c][2], cur_k, base_off_sub
            ):
                cur_k = exact_keep[c]
            pref_keep[c] = cur_k
        off_tables_cache[cache_key] = (pref_all, pref_keep)
        return pref_all, pref_keep

    # Speed breakpoints: minimal e for each distinct speed_mask, every transition in speed_masks,
    # anchor_e, and every transition in speed-coupled defense OR offense requirements.
    min_e_by_mask: dict[int, int] = {}
    for e in range(sp_cap + 1):
        m = speed_masks[e]
        if m not in min_e_by_mask:
            min_e_by_mask[m] = e
    e_candidates_set = set(min_e_by_mask.values()) | {0}
    for e in range(1, sp_cap + 1):
        if speed_masks[e] != speed_masks[e - 1]:
            e_candidates_set.add(e)
    if anchor_e is not None and 0 <= anchor_e <= sp_cap:
        e_candidates_set.add(anchor_e)
    if n_coupled_def > 0:
        for _axis, grid in coupled_def:
            for e in range(1, sp_cap + 1):
                if grid[e] != grid[e - 1]:
                    e_candidates_set.add(e)
    if n_coupled_off > 0:
        for rows in coupled_off_by_idx.values():
            for e in range(1, sp_cap + 1):
                if rows[e] != rows[e - 1]:
                    e_candidates_set.add(e)
    e_candidates = sorted(e_candidates_set)

    # Helper to construct one point dict
    def _make_pt(hp: int, atk: int, df: int, spa: int, sd: int, spe: int,
                 dmask: int, omask: int, smask: int) -> dict[str, Any]:
        tup = (hp, atk, df, spa, sd, spe)
        return {
            "spread_tuple": tup,
            "spread": _tuple_to_spread(tup),
            "total_sp": sum(tup),
            "survive_count": dmask.bit_count(),
            "ko_count": omask.bit_count(),
            "outspeed_count": smask.bit_count(),
            "def_mask": dmask,
            "off_mask": omask,
            "spe_mask": smask,
            "preserves_survive": (dmask & base_dmask) == base_dmask,
            "preserves_ko": (omask & base_omask) == base_omask,
            "preserves_speed": (smask & base_smask) == base_smask,
        }

    # --- Path 1: Fully decoupled (no Body Press, no speed-coupled defense or offense) ---
    all_candidates: list[dict[str, Any]] = []
    anchored_candidates: list[dict[str, Any]] = []
    preserve_off_candidates: list[dict[str, Any]] = []
    preserve_def_candidates: list[dict[str, Any]] = []
    preserve_both_candidates: list[dict[str, Any]] = []

    target_anchor_e = anchor_e if (anchor_e is not None and 0 <= anchor_e <= sp_cap) else min_e_by_mask.get(base_smask, spe0)

    if not has_body_press and n_coupled_def == 0 and n_coupled_off == 0:
        base_bulk_sub = (hp0, def0, spd0)
        exact_bulk_all: list[Any] = [None] * (total_cap + 1)
        exact_bulk_keep: list[Any] = [None] * (total_cap + 1)
        for hp in range(sp_cap + 1):
            p_masks, p_bps = _axis_masks([row[hp] for row in phys_def_reqs], sp_cap)
            s_masks, s_bps = _axis_masks([row[hp] for row in spec_def_reqs], sp_cap)
            for df in p_bps:
                pm = p_masks[df]
                p_keep = (pm & base_phys_mask) == base_phys_mask
                for sd in s_bps:
                    cost = hp + df + sd
                    if cost > total_cap:
                        continue
                    sm = s_masks[sd]
                    dmask = pm | (sm << n_phys)
                    cnt = dmask.bit_count()
                    tup = (hp, df, sd)
                    if _is_better_entry(cnt, cost, tup, exact_bulk_all[cost], base_bulk_sub):
                        exact_bulk_all[cost] = (cnt, cost, tup, dmask)
                    if p_keep and (sm & base_spec_mask) == base_spec_mask:
                        if _is_better_entry(cnt, cost, tup, exact_bulk_keep[cost], base_bulk_sub):
                            exact_bulk_keep[cost] = (cnt, cost, tup, dmask)

        bulk_all: list[Any] = [None] * (total_cap + 1)
        bulk_keep: list[Any] = [None] * (total_cap + 1)
        cur_ba = None
        cur_bk = None
        for c in range(total_cap + 1):
            if exact_bulk_all[c] is not None and _is_better_entry(
                exact_bulk_all[c][0], exact_bulk_all[c][1], exact_bulk_all[c][2], cur_ba, base_bulk_sub
            ):
                cur_ba = exact_bulk_all[c]
            bulk_all[c] = cur_ba
            if exact_bulk_keep[c] is not None and _is_better_entry(
                exact_bulk_keep[c][0], exact_bulk_keep[c][1], exact_bulk_keep[c][2], cur_bk, base_bulk_sub
            ):
                cur_bk = exact_bulk_keep[c]
            bulk_keep[c] = cur_bk

        off_all, off_keep = _build_off_tables(static_off_atk_spa, 0)

        # Strictly-improving cost steps in bulk_all / off_all
        def _step_costs(pref: list[Any]) -> list[int]:
            steps: list[int] = []
            prev_cnt = -1
            for c, entry in enumerate(pref):
                if entry is not None and entry[0] > prev_cnt:
                    steps.append(c)
                    prev_cnt = entry[0]
            return steps

        bulk_steps = _step_costs(bulk_all)
        off_steps = _step_costs(off_all)
        bulk_keep_steps = _step_costs(bulk_keep)
        off_keep_steps = _step_costs(off_keep)

        def _combine_tables(e: int, b_tbl: list[Any], o_tbl: list[Any],
                            b_steps: list[int], o_steps: list[int], dest: list[dict[str, Any]]) -> None:
            rem = total_cap - e
            if rem < 0:
                return
            smask = speed_masks[e]
            seen_pairs: set[tuple[int, int]] = set()
            for cb in b_steps:
                if cb > rem:
                    break
                co = rem - cb
                b_ent, o_ent = b_tbl[cb], o_tbl[co]
                if b_ent is not None and o_ent is not None:
                    pair = (b_ent[1], o_ent[1])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        hp, df, sd = b_ent[2]
                        atk, spa = o_ent[2]
                        dest.append(_make_pt(hp, atk, df, spa, sd, e, b_ent[3], o_ent[3], smask))
            for co in o_steps:
                if co > rem:
                    break
                cb = rem - co
                b_ent, o_ent = b_tbl[cb], o_tbl[co]
                if b_ent is not None and o_ent is not None:
                    pair = (b_ent[1], o_ent[1])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        hp, df, sd = b_ent[2]
                        atk, spa = o_ent[2]
                        dest.append(_make_pt(hp, atk, df, spa, sd, e, b_ent[3], o_ent[3], smask))
            # Explicitly inject the minimum-SP feasible pair so SP-saving zero-regression points
            # are preserved even when higher-SP points consume the full remaining budget.
            if b_steps and o_steps and (b_steps[0] + o_steps[0]) <= rem:
                b_ent, o_ent = b_tbl[b_steps[0]], o_tbl[o_steps[0]]
                if b_ent is not None and o_ent is not None:
                    pair = (b_ent[1], o_ent[1])
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        hp, df, sd = b_ent[2]
                        atk, spa = o_ent[2]
                        dest.append(_make_pt(hp, atk, df, spa, sd, e, b_ent[3], o_ent[3], smask))

        for e in e_candidates:
            _combine_tables(e, bulk_all, off_all, bulk_steps, off_steps, all_candidates)
            _combine_tables(e, bulk_all, off_keep, bulk_steps, off_keep_steps, preserve_off_candidates)
            _combine_tables(e, bulk_keep, off_all, bulk_keep_steps, off_steps, preserve_def_candidates)
            _combine_tables(e, bulk_keep, off_keep, bulk_keep_steps, off_keep_steps, preserve_both_candidates)
            if e == target_anchor_e:
                _combine_tables(e, bulk_all, off_all, bulk_steps, off_steps, anchored_candidates)
    else:
        # --- Path 2: Exact conditioned decomposition for Body Press and/or speed-coupled defense/offense ---
        bp_masks, _bp_bps = _axis_masks([r[2] for r in offense_reqs], sp_cap)
        bp_groups: dict[int, list[int]] = {}
        for df in range(sp_cap + 1):
            bp_groups.setdefault(bp_masks[df], []).append(df)

        base_bulk_sub = (hp0, def0, spd0)
        for e in e_candidates:
            rem_e = total_cap - e
            if rem_e < 0:
                continue
            smask = speed_masks[e]
            eff_off_e = _eff_off_for_e(e)

            for bp_m, df_values in bp_groups.items():
                off_all, off_keep = _build_off_tables(eff_off_e, bp_m)
                exact_ba: list[Any] = [None] * (rem_e + 1)
                exact_bk: list[Any] = [None] * (rem_e + 1)
                df_set = set(df_values)
                for hp in range(sp_cap + 1):
                    p_reqs_hp = [row[hp] for row in phys_def_reqs]
                    s_reqs_hp = [row[hp] for row in spec_def_reqs]
                    cp_reqs_hp = [(k, axis, grid[e][hp]) for k, (axis, grid) in enumerate(coupled_def)]
                    p_masks, p_bps = _axis_masks(p_reqs_hp, sp_cap)
                    s_masks, s_bps = _axis_masks(s_reqs_hp, sp_cap)
                    # Add coupled breakpoints on def / spd
                    extra_df = {req for _k, ax, req in cp_reqs_hp if ax == "def" and req is not None and 0 <= req <= sp_cap}
                    extra_sd = {req for _k, ax, req in cp_reqs_hp if ax == "spd" and req is not None and 0 <= req <= sp_cap}
                    df_min_in_group = min(df_values)
                    use_dfs = sorted((set(p_bps) | extra_df | {df_min_in_group}) & df_set)
                    use_sds = sorted(set(s_bps) | extra_sd)
                    for df in use_dfs:
                        pm = p_masks[df]
                        for sd in use_sds:
                            cost = hp + df + sd
                            if cost > rem_e:
                                continue
                            dmask = pm | (s_masks[sd] << n_phys)
                            for k, ax, req in cp_reqs_hp:
                                val = df if ax == "def" else sd
                                if req is not None and val >= req:
                                    dmask |= 1 << (n_phys + n_spec + k)
                            cnt = dmask.bit_count()
                            tup = (hp, df, sd)
                            if _is_better_entry(cnt, cost, tup, exact_ba[cost], base_bulk_sub):
                                exact_ba[cost] = (cnt, cost, tup, dmask)
                            if (dmask & base_dmask) == base_dmask:
                                if _is_better_entry(cnt, cost, tup, exact_bk[cost], base_bulk_sub):
                                    exact_bk[cost] = (cnt, cost, tup, dmask)

                ba: list[Any] = [None] * (rem_e + 1)
                bk: list[Any] = [None] * (rem_e + 1)
                ca = ck = None
                for c in range(rem_e + 1):
                    if exact_ba[c] is not None and _is_better_entry(exact_ba[c][0], exact_ba[c][1], exact_ba[c][2], ca, base_bulk_sub):
                        ca = exact_ba[c]
                    ba[c] = ca
                    if exact_bk[c] is not None and _is_better_entry(exact_bk[c][0], exact_bk[c][1], exact_bk[c][2], ck, base_bulk_sub):
                        ck = exact_bk[c]
                    bk[c] = ck

                for cb in range(rem_e + 1):
                    co = rem_e - cb
                    if ba[cb] is not None and off_all[co] is not None:
                        hp, df, sd = ba[cb][2]
                        atk, spa = off_all[co][2]
                        pt = _make_pt(hp, atk, df, spa, sd, e, ba[cb][3], off_all[co][3], smask)
                        all_candidates.append(pt)
                        if e == target_anchor_e:
                            anchored_candidates.append(pt)
                    if ba[cb] is not None and off_keep[co] is not None:
                        hp, df, sd = ba[cb][2]
                        atk, spa = off_keep[co][2]
                        preserve_off_candidates.append(_make_pt(hp, atk, df, spa, sd, e, ba[cb][3], off_keep[co][3], smask))
                    if bk[cb] is not None and off_all[co] is not None:
                        hp, df, sd = bk[cb][2]
                        atk, spa = off_all[co][2]
                        preserve_def_candidates.append(_make_pt(hp, atk, df, spa, sd, e, bk[cb][3], off_all[co][3], smask))
                    if bk[cb] is not None and off_keep[co] is not None:
                        hp, df, sd = bk[cb][2]
                        atk, spa = off_keep[co][2]
                        preserve_both_candidates.append(_make_pt(hp, atk, df, spa, sd, e, bk[cb][3], off_keep[co][3], smask))
                # Mirror Path 1: explicitly inject the minimum-SP feasible pair so SP-saving
                # zero-regression points are not lost when higher-SP points fill `rem_e`.
                min_cb = next((c for c, ent in enumerate(bk) if ent is not None), None)
                min_co = next((c for c, ent in enumerate(off_keep) if ent is not None), None)
                if min_cb is not None and min_co is not None and (min_cb + min_co) <= rem_e:
                    b_ent, o_ent = bk[min_cb], off_keep[min_co]
                    hp, df, sd = b_ent[2]
                    atk, spa = o_ent[2]
                    preserve_both_candidates.append(_make_pt(hp, atk, df, spa, sd, e, b_ent[3], o_ent[3], smask))

    frontier = _pareto_filter_3d(all_candidates, baseline_sps)
    anchored_frontier = _pareto_filter_3d(anchored_candidates, baseline_sps)
    baseline_pt = _make_pt(*baseline_sps, base_dmask, base_omask, base_smask)

    # Extract semantically labelled discrete representative points (no composite score!)
    def _pick_best(cands: list[dict[str, Any]], key_fn: Callable[[dict[str, Any]], tuple]) -> dict[str, Any] | None:
        if not cands:
            return None
        return max(cands, key=key_fn)

    rep_map: dict[tuple[int, int, int, int, int, int], dict[str, Any]] = {}

    def _register(label: str, pt: dict[str, Any] | None) -> None:
        if pt is None:
            return
        k = pt["spread_tuple"]
        if k not in rep_map:
            rep_map[k] = {**pt, "labels": [label]}
        elif label not in rep_map[k]["labels"]:
            rep_map[k]["labels"].append(label)

    # 0. Strictly dominating zero-regression improvements (keep EVERY baseline survive/KO/speed threshold)
    base_total_sp = sum(baseline_sps)
    strict_improve_cands = [
        p for p in preserve_both_candidates
        if p["preserves_survive"] and p["preserves_ko"] and p["preserves_speed"]
        and (
            p["survive_count"] > base_obj[0]
            or p["ko_count"] > base_obj[1]
            or p["outspeed_count"] > base_obj[2]
            or p["total_sp"] < base_total_sp
        )
    ]
    strict_improve_frontier = _pareto_filter_3d(strict_improve_cands, baseline_sps)
    if strict_improve_cands:
        if strict_improve_frontier:
            _register(
                "strict_improve",
                _pick_best(
                    strict_improve_frontier,
                    lambda p: (p["survive_count"], p["ko_count"], p["outspeed_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
                ),
            )
            _register(
                "strict_improve",
                _pick_best(
                    strict_improve_frontier,
                    lambda p: (p["ko_count"], p["survive_count"], p["outspeed_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
                ),
            )
            _register(
                "strict_improve",
                _pick_best(
                    strict_improve_frontier,
                    lambda p: (p["outspeed_count"], p["survive_count"], p["ko_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
                ),
            )
        # Pick the lowest-SP zero-regression candidate BEFORE 3D Pareto pruning drops SP-savers.
        sp_saver = _pick_best(
            [p for p in strict_improve_cands if p["total_sp"] < base_total_sp],
            lambda p: (-p["total_sp"], p["survive_count"], p["ko_count"], p["outspeed_count"], -_l1_dist(p["spread_tuple"], baseline_sps)),
        )
        _register("strict_improve", sp_saver)

    # 1. Max survive without dropping offense (preferring speed preservation first)
    po_keep_spe = [p for p in preserve_off_candidates if p["preserves_speed"]]
    p_surv_strict = _pick_best(
        po_keep_spe,
        lambda p: (p["survive_count"], p["ko_count"], p["outspeed_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
    )
    p_surv_any_spe = _pick_best(
        preserve_off_candidates,
        lambda p: (p["survive_count"], p["ko_count"], p["outspeed_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
    )
    _register("max_survive_preserving_offense", p_surv_strict or p_surv_any_spe)
    if p_surv_any_spe and p_surv_strict and p_surv_any_spe["survive_count"] > p_surv_strict["survive_count"]:
        _register("max_survive_preserving_offense_relaxed_speed", p_surv_any_spe)

    # 2. Max KO without dropping survival (preferring speed preservation first)
    pd_keep_spe = [p for p in preserve_def_candidates if p["preserves_speed"]]
    p_ko_strict = _pick_best(
        pd_keep_spe,
        lambda p: (p["ko_count"], p["survive_count"], p["outspeed_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
    )
    p_ko_any_spe = _pick_best(
        preserve_def_candidates,
        lambda p: (p["ko_count"], p["survive_count"], p["outspeed_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
    )
    _register("max_ko_preserving_survive", p_ko_strict or p_ko_any_spe)
    if p_ko_any_spe and p_ko_strict and p_ko_any_spe["ko_count"] > p_ko_strict["ko_count"]:
        _register("max_ko_preserving_survive_relaxed_speed", p_ko_any_spe)

    # 3. Max speed without dropping existing survive or KO thresholds
    p_spe_strict = _pick_best(
        preserve_both_candidates,
        lambda p: (p["outspeed_count"], p["survive_count"], p["ko_count"], -p["total_sp"], -_l1_dist(p["spread_tuple"], baseline_sps)),
    )
    _register("max_speed_preserving_thresholds", p_spe_strict)

    # 4. Anchored speed frontier (2D bulk/offense frontier at anchor_e)
    if anchored_frontier:
        # Max survive at anchor_e, max KO at anchor_e, and middle Pareto knee if distinct
        a_max_s = _pick_best(anchored_frontier, lambda p: (p["survive_count"], p["ko_count"], -p["total_sp"]))
        a_max_k = _pick_best(anchored_frontier, lambda p: (p["ko_count"], p["survive_count"], -p["total_sp"]))
        _register("anchored_speed_max_survive", a_max_s)
        _register("anchored_speed_max_ko", a_max_k)
        if len(anchored_frontier) >= 3:
            mid = anchored_frontier[len(anchored_frontier) // 2]
            _register("anchored_speed_frontier", mid)

    # 5. Global frontier extremes (bulk ceiling / offense ceiling) if strictly higher than already captured
    if frontier:
        g_bulk = _pick_best(frontier, lambda p: (p["survive_count"], p["ko_count"], p["outspeed_count"], -p["total_sp"]))
        g_off = _pick_best(frontier, lambda p: (p["ko_count"], p["survive_count"], p["outspeed_count"], -p["total_sp"]))
        if g_bulk and g_bulk["survive_count"] > max((r["survive_count"] for r in rep_map.values()), default=-1):
            _register("bulk_frontier_ceiling", g_bulk)
        if g_off and g_off["ko_count"] > max((r["ko_count"] for r in rep_map.values()), default=-1):
            _register("offense_frontier_ceiling", g_off)

    representatives = []
    for rep in rep_map.values():
        is_strict = bool(
            rep["preserves_survive"] and rep["preserves_ko"] and rep["preserves_speed"]
            and (
                rep["survive_count"] > base_obj[0]
                or rep["ko_count"] > base_obj[1]
                or rep["outspeed_count"] > base_obj[2]
                or rep["total_sp"] < base_total_sp
            )
        )
        if is_strict and "strict_improve" not in rep["labels"]:
            rep["labels"] = ["strict_improve", *rep["labels"]]
        representatives.append({**rep, "strict_dominating_baseline": is_strict})
    return {
        "baseline": baseline_pt,
        "anchor_e": target_anchor_e,
        "frontier": frontier,
        "anchored_frontier": anchored_frontier,
        "representatives": representatives,
        "strict_improvement_count": len(strict_improve_frontier),
        "base_objective": base_obj,
    }


def brute_force_frontier(
    *,
    sp_cap: int,
    total_cap: int,
    baseline_sps: tuple[int, int, int, int, int, int],
    phys_def_reqs: list[list[int | None]],
    spec_def_reqs: list[list[int | None]],
    offense_reqs: list[tuple[int | None, int | None, int | None]],
    speed_masks: list[int],
    speed_coupled_def_reqs: list[tuple[str, list[list[int | None]]]] | None = None,
    speed_coupled_off_reqs: list[tuple[int, list[tuple[int | None, int | None]]]] | None = None,
) -> list[dict[str, Any]]:
    """Reference brute-force 6D enumerator for small budgets (used in randomized parity tests)."""
    coupled = speed_coupled_def_reqs or []
    coupled_off_by_idx: dict[int, list[tuple[int | None, int | None]]] = {}
    for off_idx, rows in (speed_coupled_off_reqs or []):
        if off_idx not in coupled_off_by_idx:
            coupled_off_by_idx[off_idx] = list(rows)
        else:
            prev_rows = coupled_off_by_idx[off_idx]
            coupled_off_by_idx[off_idx] = [
                (_min_req(prev_rows[e][0], rows[e][0]), _min_req(prev_rows[e][1], rows[e][1]))
                for e in range(sp_cap + 1)
            ]
    n_phys = len(phys_def_reqs)
    n_spec = len(spec_def_reqs)
    pts: list[dict[str, Any]] = []
    for hp in range(sp_cap + 1):
        for atk in range(min(sp_cap, total_cap - hp) + 1):
            for df in range(min(sp_cap, total_cap - hp - atk) + 1):
                for spa in range(min(sp_cap, total_cap - hp - atk - df) + 1):
                    for sd in range(min(sp_cap, total_cap - hp - atk - df - spa) + 1):
                        for spe in range(min(sp_cap, total_cap - hp - atk - df - spa - sd) + 1):
                            dmask = 0
                            for i, row in enumerate(phys_def_reqs):
                                req = row[hp]
                                if req is not None and df >= req:
                                    dmask |= 1 << i
                            for j, row in enumerate(spec_def_reqs):
                                req = row[hp]
                                if req is not None and sd >= req:
                                    dmask |= 1 << (n_phys + j)
                            for k, (ax, grid) in enumerate(coupled):
                                req = grid[spe][hp]
                                val = df if ax == "def" else sd
                                if req is not None and val >= req:
                                    dmask |= 1 << (n_phys + n_spec + k)
                            omask = 0
                            for idx, (ra, rsa, rdf) in enumerate(offense_reqs):
                                if idx in coupled_off_by_idx:
                                    ca, csa = coupled_off_by_idx[idx][spe]
                                    ra = _min_req(ra, ca)
                                    rsa = _min_req(rsa, csa)
                                if ((ra is not None and atk >= ra)
                                        or (rsa is not None and spa >= rsa)
                                        or (rdf is not None and df >= rdf)):
                                    omask |= 1 << idx
                            smask = speed_masks[spe]
                            tup = (hp, atk, df, spa, sd, spe)
                            pts.append({
                                "spread_tuple": tup,
                                "spread": _tuple_to_spread(tup),
                                "total_sp": sum(tup),
                                "survive_count": dmask.bit_count(),
                                "ko_count": omask.bit_count(),
                                "outspeed_count": smask.bit_count(),
                                "def_mask": dmask,
                                "off_mask": omask,
                                "spe_mask": smask,
                            })
    return _pareto_filter_3d(pts, baseline_sps)


# --------------------------------------------------------------------------- #
# Opponent pool extraction from opponent_cache or explicit roster
# --------------------------------------------------------------------------- #

def _species_variant_span(pool: list[dict[str, Any]]) -> tuple[int, int]:
    if not pool:
        return 0, 0
    counts = Counter(r.get("species") or r["run_form"] for r in pool)
    vals = counts.values()
    return min(vals), max(vals)


def pool_from_cache(cache: dict[str, Any], top_k: int = 15) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract retained observed joint sets for Top-K usage-ranked species from opponent_cache.

    Respects dev/design.md §10 row-order contract: opponent_cache is stored in stable key order,
    so species are sorted explicitly by their numeric `rank` field before taking the Top-K.
    """
    sets = cache.get("sets") or {}
    meta_rows = list(cache.get("species") or cache.get("ranking") or [])
    rank_by_species: dict[str, int] = {}
    rank_by_vid: dict[str, int] = {}
    for i, row in enumerate(meta_rows):
        if not isinstance(row, dict):
            continue
        sp = row.get("species") or row.get("name")
        if not sp:
            continue
        rank = int(row["rank"]) if isinstance(row.get("rank"), int) else (i + 1)
        if sp not in rank_by_species or rank < rank_by_species[sp]:
            rank_by_species[sp] = rank
        vid = row.get("variant_id")
        if isinstance(vid, str) and vid:
            rank_by_vid[vid] = rank

    ranked_species = sorted(rank_by_species.items(), key=lambda kv: (kv[1], kv[0]))
    allowed_species = {sp for sp, _r in ranked_species[:top_k]}

    pool: list[dict[str, Any]] = []
    skipped = 0
    for vid, entry in sets.items():
        if not isinstance(entry, dict):
            continue
        sp = entry.get("species")
        run_form = entry.get("run_form") or sp
        if allowed_species and sp not in allowed_species and run_form not in allowed_species:
            continue
        # Only retained builds with concrete spread (no marginal-stitched attackers)
        sps = entry.get("sps")
        moves = [m for m in (entry.get("moves") or []) if isinstance(m, str) and m]
        if not isinstance(sps, dict) or not sps:
            skipped += 1
            continue
        rank = rank_by_vid.get(vid) or rank_by_species.get(sp) or rank_by_species.get(run_form) or 999
        real_backed = entry.get("real_team_backed", True) is not False and entry.get("source") != "meta_only"
        pool.append({
            "variant_id": vid,
            "species": sp or run_form,
            "run_form": run_form,
            "ability": entry.get("ability"),
            "base_ability": entry.get("base_ability"),
            "item": entry.get("item"),
            "nature": entry.get("nature") or "Hardy",
            "sps": canonical_spread(sps),
            "moves": moves if real_backed else [],
            "coverage": entry.get("coverage"),
            "is_modal": bool(entry.get("is_modal")),
            "usage_rank": rank,
            "source": entry.get("source") or "opponent_cache",
            "has_real_moves": bool(moves) and real_backed,
        })
    pool.sort(key=lambda r: (r["usage_rank"], 0 if r["is_modal"] else 1, -(r.get("coverage") or 0.0), r["variant_id"]))
    v_min, v_max = _species_variant_span(pool)
    return pool, {
        "source": "opponent_cache",
        "top_k": top_k,
        "variants_evaluated": len(pool),
        "skipped_variants": skipped,
        "species_count": len({r["species"] for r in pool}),
        "variants_per_species_min": v_min,
        "variants_per_species_max": v_max,
    }


def _validate_explicit_spread(raw_sp: dict[str, Any], path: str) -> dict[str, int]:
    c = canonical_spread(raw_sp)
    out: dict[str, int] = {}
    for k in STATS_ORDER:
        val = c.get(k, 0)
        if type(val) is not int or not 0 <= val <= SP_CAP:
            raise ValueError(f"{path}.{k} must be an integer in 0..{SP_CAP}")
        out[k] = val
    if sum(out.values()) > SP_TOTAL_CAP:
        raise ValueError(f"{path} total SP {sum(out.values())} exceeds {SP_TOTAL_CAP}")
    return out


def pool_from_explicit_opponents(
    opponents: list[dict[str, Any]],
    *,
    dex_fn: Callable,
    item_fn: Callable | None,
    cache: dict[str, Any] | None = None,
    skip_uncached_species: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build an opponent pool directly from explicit team-json member objects with completeness gating.

    - Complete explicit sets (moves + ability + nature + explicit spread dict; item may be null/omitted)
      are evaluated as stated (`source="explicit"`).
    - Species-only entries (only `species`/`name`, no partial set fields) expand exact battle-form
      retained builds from `cache` with `source="opponent_cache_fallback"`, failing closed if absent.
    - Partial sets (missing any of moves/ability/nature/spread) or `inferred_set` entries fail closed.
    """
    if not isinstance(opponents, list) or not opponents:
        raise ValueError("opponents must be a non-empty list")

    cache_sets = (cache or {}).get("sets") or {}
    pool: list[dict[str, Any]] = []
    explicit_complete = 0
    species_fallback = 0
    skipped = 0
    skipped_uncached_species: list[str] = []

    for idx, opp in enumerate(opponents):
        if not isinstance(opp, dict) or not (isinstance(opp.get("species"), str) and opp["species"].strip()
                                             or isinstance(opp.get("name"), str) and opp["name"].strip()):
            raise ValueError(f"opponents[{idx}] must be an object with a non-empty species name")
        sp = str(opp.get("species") or opp.get("name")).strip()
        comp_tag = opp.get("completeness")
        if comp_tag == "inferred_set":
            raise ValueError(
                f"opponents[{idx}] ({sp}) is marked inferred_set and cannot be evaluated as a concrete opponent build"
            )

        raw_moves = opp.get("moves")
        moves = [m.strip() for m in raw_moves if isinstance(m, str) and m.strip()] if isinstance(raw_moves, list) else []
        has_moves = bool(moves)
        has_ability = isinstance(opp.get("ability"), str) and bool(opp["ability"].strip())
        has_nature = isinstance(opp.get("nature"), str) and bool(opp["nature"].strip())
        raw_spread = opp.get("spread") if isinstance(opp.get("spread"), dict) else (
            opp.get("sps") if isinstance(opp.get("sps"), dict) else None
        )
        has_spread = raw_spread is not None
        has_item = isinstance(opp.get("item"), str) and bool(opp["item"].strip())

        is_species_only = not (has_moves or has_ability or has_nature or has_spread or has_item)
        if is_species_only:
            def _collect_cache_matches(match_by_species: bool) -> list[dict[str, Any]]:
                nonlocal skipped
                found: list[dict[str, Any]] = []
                for vid, entry in cache_sets.items():
                    if not isinstance(entry, dict):
                        continue
                    run_form = entry.get("run_form") or entry.get("species")
                    if match_by_species:
                        if entry.get("species") != sp:
                            continue
                    elif run_form != sp:
                        continue
                    sps = entry.get("sps")
                    emoves = [m for m in (entry.get("moves") or []) if isinstance(m, str) and m]
                    if not isinstance(sps, dict) or not sps:
                        skipped += 1
                        continue
                    real_backed = entry.get("real_team_backed", True) is not False and entry.get("source") != "meta_only"
                    found.append({
                        "variant_id": f"fallback:{idx}:{vid}",
                        "species": entry.get("species") or sp,
                        "run_form": run_form,
                        "ability": entry.get("ability"),
                        "base_ability": entry.get("base_ability"),
                        "item": entry.get("item"),
                        "nature": entry.get("nature") or "Hardy",
                        "sps": canonical_spread(sps),
                        "moves": emoves if real_backed else [],
                        "coverage": entry.get("coverage"),
                        "is_modal": bool(entry.get("is_modal")),
                        "usage_rank": idx + 1,
                        "source": "opponent_cache_fallback",
                        "has_real_moves": bool(emoves) and real_backed,
                    })
                return found

            # Prefer exact battle run_form first; if absent (e.g. Golisopod whose retained cache
            # sets all Mega-evolve into Mega Golisopod), fall back to matching canonical species.
            matched = _collect_cache_matches(match_by_species=False)
            if not matched:
                matched = _collect_cache_matches(match_by_species=True)
            if not matched:
                if skip_uncached_species:
                    skipped += 1
                    if sp not in skipped_uncached_species:
                        skipped_uncached_species.append(sp)
                    continue
                raise ValueError(
                    f"opponents[{idx}] ({sp}) is species-only and has no retained build in opponent_cache; "
                    f"supply complete set (moves, ability, nature, spread)"
                )
            matched.sort(key=lambda r: (0 if r["is_modal"] else 1, -(r.get("coverage") or 0.0), r["variant_id"]))
            pool.extend(matched)
            species_fallback += 1
            continue

        if comp_tag == "observed_species_only" or not (has_moves and has_ability and has_nature and has_spread):
            missing = [
                fname for fname, present in (
                    ("moves", has_moves),
                    ("ability", has_ability),
                    ("nature", has_nature),
                    ("spread", has_spread),
                )
                if not present
            ]
            reason = (
                "marked observed_species_only with partial fields"
                if comp_tag == "observed_species_only"
                else f"missing {', '.join(missing)}"
            )
            raise ValueError(
                f"opponents[{idx}] ({sp}) is an incomplete explicit set ({reason}); "
                f"supply moves, ability, nature, and spread (or species-only for retained cache fallback)"
            )

        assert raw_spread is not None
        sps = _validate_explicit_spread(raw_spread, f"opponents[{idx}].spread")
        nature = str(opp["nature"]).strip()
        if nature not in NATURE_MOD:
            raise ValueError(f"opponents[{idx}].nature unsupported: {nature!r}")
        rec = _form_record(sp, opp.get("item"), opp.get("ability"), dex_fn, item_fn)
        pool.append({
            "variant_id": f"explicit:{idx}:{rec['name']}",
            "species": sp,
            "run_form": rec["name"],
            "ability": rec["ability"],
            "base_ability": rec.get("base_ability"),
            "item": opp.get("item"),
            "nature": nature,
            "sps": sps,
            "moves": moves,
            "coverage": 1.0,
            "is_modal": True,
            "usage_rank": idx + 1,
            "source": "explicit",
            "has_real_moves": True,
        })
        explicit_complete += 1

    if not pool:
        if skipped_uncached_species:
            raise ValueError(
                "no evaluable opponents remained in opponent pool "
                f"(no retained build in opponent_cache for: {', '.join(skipped_uncached_species)})"
            )
        raise ValueError("no evaluable opponents remained in opponent pool")
    if explicit_complete and species_fallback:
        src_label = "explicit+opponent_cache_fallback"
    elif species_fallback:
        src_label = "opponent_cache_fallback"
    else:
        src_label = "explicit"
    v_min, v_max = _species_variant_span(pool)
    evaluated_opponents = explicit_complete + species_fallback
    return pool, {
        "source": src_label,
        "top_k": len(opponents),
        "requested_opponents": len(opponents),
        "evaluated_opponents": evaluated_opponents,
        "variants_evaluated": len(pool),
        "skipped_variants": skipped,
        "species_count": len({r["species"] for r in pool}),
        "explicit_complete_count": explicit_complete,
        "species_only_fallback_count": species_fallback,
        **({"skipped_uncached_species": skipped_uncached_species} if skipped_uncached_species else {}),
        "variants_per_species_min": v_min,
        "variants_per_species_max": v_max,
    }


# --------------------------------------------------------------------------- #
# Single-scenario evaluator with Endpoint Pruning + Flip Ledger generation
# --------------------------------------------------------------------------- #

def _opp_to_ncp(opp: dict[str, Any]) -> dict[str, Any]:
    out = {
        "name": opp.get("run_form") or opp.get("species"),
        "ability": opp.get("ability"),
        "item": opp.get("item"),
        "nature": opp.get("nature") or "Hardy",
        "sps": engine_spread(opp.get("sps") or {}),
    }
    if opp.get("boosts"):
        out["boosts"] = opp["boosts"]
    if opp.get("status"):
        out["status"] = opp["status"]
    return out


def _opp_public_set(opp: dict[str, Any]) -> dict[str, Any]:
    return {
        "species": opp.get("species"),
        "run_form": opp.get("run_form"),
        "ability": opp.get("ability"),
        "item": opp.get("item"),
        "nature": opp.get("nature"),
        "sps": {k: int((opp.get("sps") or {}).get(k) or 0) for k in STATS_ORDER},
    }


def _ko_met(doc: dict[str, Any], eff_hp: int, ko_tier: str, probability: str) -> tuple[bool, float, str]:
    rolls = list(doc.get("damage") or [])
    if not rolls or eff_hp <= 0:
        return False, 0.0, "missing"
    hits = 1 if ko_tier == "ohko" else 2
    if hits == 1:
        prob = sum(1 for r in rolls if r >= eff_hp) / len(rolls)
        return meets_target(prob, probability), round(prob * 100.0, 2), "exact_single_hit"
    kc = doc.get("ko_chance")
    if isinstance(kc, dict) and isinstance(kc.get("n"), int) and isinstance(kc.get("guaranteed"), bool):
        n = kc["n"]
        if n < 2:
            prob = 1.0
        elif n == 2:
            if kc.get("guaranteed"):
                prob = 1.0
            else:
                cp = kc.get("chance_pct")
                prob = (float(cp) / 100.0) if isinstance(cp, (int, float)) else 0.0
        else:
            prob = 0.0
        return meets_target(prob, probability), round(prob * 100.0, 2), "engine_recovery_aware"
    # Exact independent 16x16 two-hit repeat fallback
    total = len(rolls) * len(rolls)
    ko_cnt = sum(1 for a in rolls for b in rolls if a + b >= eff_hp)
    prob = ko_cnt / total
    return meets_target(prob, probability), round(prob * 100.0, 2), "static_repeat_fallback"


def _survive_met(rolls: list[int], max_hp: int, defender_types: list[str],
                 hazard_abilities: tuple[str, ...], item: str | None,
                 use_sr: bool, spikes: int, hits: int, probability: str) -> tuple[bool, float, int]:
    if max_hp <= 0:
        return False, 0.0, 0
    chip = (_sr_chip(defender_types, max_hp, abilities=hazard_abilities) if use_sr else 0) \
        + _spikes_chip(defender_types, max_hp, spikes, abilities=hazard_abilities, item=item)
    eff_hp = max(1, max_hp - chip)
    prob = survival_prob_hits(rolls, eff_hp, hits)
    return meets_target(prob, probability), round(prob * 100.0, 2), eff_hp


def _extract_caveats(doc: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(doc, dict):
        return []
    out: list[dict[str, Any]] = []
    for c in doc.get("ko_caveats") or []:
        if isinstance(c, dict):
            out.append(dict(c))
        elif isinstance(c, str):
            out.append({"kind": c})
    hr = doc.get("hits_range")
    if (isinstance(hr, (list, tuple)) and len(hr) == 2
            and ((isinstance(hr[0], int) and hr[0] > 1)
                 or (isinstance(hr[1], int) and hr[1] > 1))):
        out.append({"kind": "multi_hit", "hits_range": list(hr)})
    return out


def _evaluate_scenario_data(
    member: dict[str, Any],
    eff: dict[str, Any],
    nature: str,
    opponent_pool: list[dict[str, Any]],
    norm_conds: dict[str, Any],
    *,
    ko_tier: str,
    survive_hits: int,
    probability: str,
    dex_fn: Callable,
    move_fn: Callable,
    item_fn: Callable | None,
    damage_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    speed_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None,
    all_opponent_moves: bool = False,
) -> dict[str, Any]:
    """Run Endpoint Pruning + exact axis tables for ONE (member form, nature, conditions) scenario."""
    fmt = norm_conds["format"]
    use_my_sr = bool(norm_conds["my_stealth_rock"]) and fmt == "single"
    my_spikes = int(norm_conds.get("my_spikes") or 0)
    use_opp_sr = bool(norm_conds["opponent_stealth_rock"]) and fmt == "single"
    opp_spikes = int(norm_conds.get("opponent_spikes") or 0)
    trick_room = bool(norm_conds["trick_room"])
    conds_def_dmg = _conds_for_damage_field(norm_conds, "defending")
    conds_off_dmg = _conds_for_damage_field(norm_conds, "attacking")

    calc_member = {**_calc_member(member, eff), "nature": nature}
    base_sps_tuple = _spread_tuple(member.get("spread"))
    base_engine_sps = _tuple_to_engine_sps(base_sps_tuple)
    defender_types = list(eff["base_facts"].get("types") or [])
    hazard_abilities = (
        (eff["base_ability"],) if eff["is_mega"] and eff.get("base_ability")
        else (eff["ability"],) if eff.get("ability") else ()
    )

    # Collect all move metadata in one batch
    my_moves = [m for m in (member.get("moves") or []) if isinstance(m, str) and m]
    opp_moves_all = {m for o in opponent_pool for m in (o.get("moves") or [])}
    move_info = move_fn(sorted(set(my_moves) | opp_moves_all)) or {}

    # 1. Speeds (1 single speed_batch call for our 0..32 SP + all opponents)
    my_speed_actors = [
        {**_member_ncp(calc_member, {**base_engine_sps, "sp": e}), "sps": {**dict(zip(STATS_ORDER, base_sps_tuple)), "spe": e}}
        for e in range(SP_CAP + 1)
    ]
    opp_speed_actors = [
        {"name": o["run_form"], "ability": o.get("ability"), "item": o.get("item"),
         "nature": o.get("nature") or "Hardy", "sps": o.get("sps") or {}}
        for o in opponent_pool
    ]
    all_speeds = _compute_speeds(
        my_speed_actors + opp_speed_actors,
        norm_conds,
        [bool(norm_conds["tailwind"])] * (SP_CAP + 1) + [bool(norm_conds["opponent_tailwind"])] * len(opponent_pool),
        dex_fn=dex_fn,
        speed_batch_fn=speed_batch_fn,
    )
    my_speeds: list[int | None] = all_speeds[:SP_CAP + 1]
    opp_speeds: list[int | None] = all_speeds[SP_CAP + 1:]

    speed_masks = [0] * (SP_CAP + 1)
    for e in range(SP_CAP + 1):
        ms = my_speeds[e]
        mask = 0
        for idx, os_val in enumerate(opp_speeds):
            if _action_order(ms, os_val, trick_room) == "member_first":
                mask |= 1 << idx
        speed_masks[e] = mask

    by_speed: dict[int | None, list[int]] = {}
    for e, ms in enumerate(my_speeds):
        by_speed.setdefault(ms, []).append(e)

    # Probe our base HP at 0 HP SP (Champions: 1 HP SP = +1 Max HP)
    my_base_hp = ((eff["facts"].get("stats") or {}).get("hp"))
    if my_base_hp is not None:
        # Champions L50 formula: floor((2*base + 31)/2) + 60 + hp_sp (Shedinja = 1)
        hp0_formula = 1 if my_base_hp == 1 else ((my_base_hp * 2 + 31) * 50) // 100 + 60
    else:
        hp0_formula = None

    # 2. Defensive checks: opponent attacks US -> apply my_screens / my_stealth_rock / my_spikes ONLY
    raw_def_specs: list[dict[str, Any]] = []
    skipped_hp_moves = 0
    for o_idx, opp in enumerate(opponent_pool):
        if not opp.get("has_real_moves"):
            continue
        opp_ncp = _opp_to_ncp(opp)
        for mv in opp["moves"]:
            mi = move_info.get(mv) or {}
            cat = (mi.get("category") or "").lower()
            if cat not in ("physical", "special") or mi.get("is_ohko"):
                continue
            if mv in HP_DEPENDENT_MOVES:
                skipped_hp_moves += 1
                continue
            dstat = "df" if (cat == "physical" or mv in PHYS_DEF_SPECIAL_MOVES) else "sd"
            dspread = "def" if dstat == "df" else "spd"
            field = _damage_field(conds_def_dmg, cat, fmt, use_sr=use_my_sr, spikes=my_spikes)
            raw_def_specs.append({
                "opp_idx": o_idx, "opp": opp, "opp_ncp": opp_ncp, "move": mv,
                "category": mi.get("category") or cat.capitalize(),
                "dstat": dstat, "dspread": dspread, "field": field,
                "speed_coupled": mv in SPEED_COUPLED_MOVES,
            })

    engine_damage_calls = 0
    naive_full_calls = 0

    def _def_member(dstat: str, d_sp: int, hp_sp: int = 0, spe_sp: int | None = None) -> dict[str, Any]:
        sps = dict(base_engine_sps)
        sps["hp"] = hp_sp
        sps[dstat] = d_sp
        if spe_sp is not None:
            sps["sp"] = spe_sp
        return _member_ncp(calc_member, sps)

    # Probe d=0 for every candidate defensive move (reused directly as endpoint 0!)
    zero_def_reqs = [
        {"attacker": sp["opp_ncp"], "defender": _def_member(sp["dstat"], 0, 0), "move": sp["move"], "field": sp["field"]}
        for sp in raw_def_specs
    ]
    zero_def_docs = _batch_damage(damage_batch_fn, zero_def_reqs)
    engine_damage_calls += len(zero_def_reqs)

    # Determine hp0 from actual calculator output (authoritative over formula)
    hp0 = next((int(d.get("defenderHP")) for d in zero_def_docs if isinstance(d, dict) and d.get("defenderHP")), None)
    if hp0 is None:
        hp0 = hp0_formula or 100

    if not all_opponent_moves:
        # Rank non-coupled moves per (opp_idx, dspread) by probability-aware threat at 0 SP,
        # while always keeping speed-coupled opponent moves separately so speed-dependent threats
        # are never silently dropped at baseline speed.
        hardest_by_key: dict[tuple[int, str], tuple[tuple[int, float, int], dict[str, Any], dict[str, Any]]] = {}
        coupled_selected: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for sp, doc in zip(raw_def_specs, zero_def_docs):
            rolls = list((doc or {}).get("damage") or [])
            peak = max(rolls) if rolls else 0
            if peak <= 0:
                continue  # immune / zero damage move
            if sp["speed_coupled"]:
                coupled_selected.append((sp, doc))
                continue
            ok0, pct0, _ = _survive_met(
                rolls, hp0, defender_types, hazard_abilities, member.get("item"),
                use_my_sr, my_spikes, survive_hits, probability,
            )
            threat = (0 if ok0 else 1, -pct0, peak)
            key = (sp["opp_idx"], sp["dspread"])
            prev = hardest_by_key.get(key)
            if prev is None or threat > prev[0]:
                hardest_by_key[key] = (threat, sp, doc)
        selected_def = [(sp, doc) for _th, sp, doc in hardest_by_key.values()] + coupled_selected
        selected_def.sort(key=lambda x: (x[0]["opp_idx"], x[0]["dspread"], 1 if x[0]["speed_coupled"] else 0, x[0]["move"]))
    else:
        selected_def = [(sp, doc) for sp, doc in zip(raw_def_specs, zero_def_docs)
                        if max(list((doc or {}).get("damage") or [0])) > 0]

    # Endpoint 2 (d = SP_CAP) batch for all selected non-coupled defensive checks
    non_coupled_def_sel = [(sp, doc0) for sp, doc0 in selected_def if not sp["speed_coupled"]]
    coupled_def_sel = [(sp, doc0) for sp, doc0 in selected_def if sp["speed_coupled"]]

    cap_def_reqs = [
        {"attacker": sp["opp_ncp"], "defender": _def_member(sp["dstat"], SP_CAP, 0), "move": sp["move"], "field": sp["field"]}
        for sp, _d0 in non_coupled_def_sel
    ]
    cap_def_docs = _batch_damage(damage_batch_fn, cap_def_reqs)
    engine_damage_calls += len(cap_def_reqs)
    naive_full_calls += len(non_coupled_def_sel) * (SP_CAP + 1) + len(coupled_def_sel) * len(by_speed) * (SP_CAP + 1)

    # Endpoint pruning decision for non-coupled defense
    active_def_indices: list[int] = []
    def_items: list[dict[str, Any]] = []
    def_pruned = 0
    for (sp, doc0), doc_cap in zip(non_coupled_def_sel, cap_def_docs):
        r0 = list((doc0 or {}).get("damage") or [])
        rc = list((doc_cap or {}).get("damage") or [])
        if not r0 or not rc:
            continue
        pass_worst, _, _ = _survive_met(r0, hp0, defender_types, hazard_abilities, member.get("item"),
                                        use_my_sr, my_spikes, survive_hits, probability)
        pass_best, _, _ = _survive_met(rc, hp0 + SP_CAP, defender_types, hazard_abilities, member.get("item"),
                                       use_my_sr, my_spikes, survive_hits, probability)
        invariant_rolls = (r0 == rc)
        pruned = pass_worst or (not pass_best) or invariant_rolls
        item = {
            **sp,
            "rolls_by_d": {0: r0, SP_CAP: rc},
            "docs_by_d": {0: doc0, SP_CAP: doc_cap},
            "caveats": _extract_caveats(doc0) or _extract_caveats(doc_cap),
            "pruned": pruned,
            "pruned_state": "always_pass" if pass_worst else ("always_fail" if not pass_best else ("invariant" if invariant_rolls else None)),
        }
        def_items.append(item)
        if pruned:
            def_pruned += 1
        else:
            active_def_indices.append(len(def_items) - 1)

    for sp, doc0 in coupled_def_sel:
        r0 = list((doc0 or {}).get("damage") or [])
        if not r0:
            continue
        def_items.append({
            **sp,
            "rolls_by_d": {0: r0},
            "docs_by_d": {0: doc0},
            "caveats": _extract_caveats(doc0),
            "pruned": False,
            "pruned_state": None,
        })

    # Batch middle points [1..SP_CAP-1] ONLY for active (non-pruned) non-coupled defense checks
    mid_def_reqs: list[dict[str, Any]] = []
    mid_def_map: list[tuple[int, int]] = []
    for item_idx in active_def_indices:
        it = def_items[item_idx]
        for d in range(1, SP_CAP):
            mid_def_reqs.append({
                "attacker": it["opp_ncp"],
                "defender": _def_member(it["dstat"], d, 0),
                "move": it["move"],
                "field": it["field"],
            })
            mid_def_map.append((item_idx, d))
    mid_def_docs = _batch_damage(damage_batch_fn, mid_def_reqs)
    engine_damage_calls += len(mid_def_reqs)
    for (item_idx, d), doc in zip(mid_def_map, mid_def_docs):
        def_items[item_idx]["rolls_by_d"][d] = list((doc or {}).get("damage") or [])
        def_items[item_idx]["docs_by_d"][d] = doc

    # Fill rolls for pruned items (invariant or constant pass/fail: keep endpoint rolls & compute baseline d if needed)
    extra_base_def_reqs: list[dict[str, Any]] = []
    extra_base_def_map: list[tuple[int, int]] = []
    for item_idx, it in enumerate(def_items):
        if it["pruned"]:
            if it["pruned_state"] == "invariant":
                for d in range(1, SP_CAP):
                    it["rolls_by_d"][d] = it["rolls_by_d"][0]
                    it["docs_by_d"][d] = it["docs_by_d"][0]
            else:
                cur_d = base_sps_tuple[2 if it["dspread"] == "def" else 4]
                if cur_d not in it["rolls_by_d"]:
                    extra_base_def_reqs.append({
                        "attacker": it["opp_ncp"],
                        "defender": _def_member(it["dstat"], cur_d, 0),
                        "move": it["move"],
                        "field": it["field"],
                    })
                    extra_base_def_map.append((item_idx, cur_d))
    if extra_base_def_reqs:
        got = _batch_damage(damage_batch_fn, extra_base_def_reqs)
        engine_damage_calls += len(extra_base_def_reqs)
        for (item_idx, cur_d), doc in zip(extra_base_def_map, got):
            def_items[item_idx]["rolls_by_d"][cur_d] = list((doc or {}).get("damage") or [])
            def_items[item_idx]["docs_by_d"][cur_d] = doc

    # Build min_d_by_hp requirement matrices
    phys_def_items: list[dict[str, Any]] = []
    spec_def_items: list[dict[str, Any]] = []
    coupled_def_items: list[dict[str, Any]] = []
    phys_def_reqs: list[list[int | None]] = []
    spec_def_reqs: list[list[int | None]] = []
    speed_coupled_def_reqs: list[tuple[str, list[list[int | None]]]] = []

    for it in def_items:
        if it["speed_coupled"]:
            creqs: list[dict[str, Any]] = []
            cmap: list[tuple[int | None, int]] = []
            for ms, es in by_speed.items():
                rep_e = es[0]
                for d in range(SP_CAP + 1):
                    creqs.append({
                        "attacker": it["opp_ncp"],
                        "defender": _def_member(it["dstat"], d, 0, spe_sp=rep_e),
                        "move": it["move"],
                        "field": it["field"],
                    })
                    cmap.append((ms, d))
            cdocs = _batch_damage(damage_batch_fn, creqs)
            engine_damage_calls += len(creqs)
            rolls_by_ms_d: dict[tuple[int | None, int], list[int]] = {}
            docs_by_ms_d: dict[tuple[int | None, int], dict[str, Any]] = {}
            for (ms, d), doc in zip(cmap, cdocs):
                rolls_by_ms_d[(ms, d)] = list((doc or {}).get("damage") or [])
                docs_by_ms_d[(ms, d)] = doc
            it["rolls_by_ms_d"] = rolls_by_ms_d
            it["docs_by_ms_d"] = docs_by_ms_d
            grid: list[list[int | None]] = []
            for e, ms in enumerate(my_speeds):
                row_hp: list[int | None] = []
                for hp in range(SP_CAP + 1):
                    need_d = None
                    for d in range(SP_CAP + 1):
                        ok, _, _ = _survive_met(rolls_by_ms_d[(ms, d)], hp0 + hp, defender_types,
                                                hazard_abilities, member.get("item"), use_my_sr, my_spikes,
                                                survive_hits, probability)
                        if ok:
                            need_d = d
                            break
                    row_hp.append(need_d)
                grid.append(row_hp)
            coupled_def_items.append(it)
            speed_coupled_def_reqs.append((it["dspread"], grid))
            continue

        row_hp = []
        for hp in range(SP_CAP + 1):
            if it["pruned"] and it["pruned_state"] == "always_pass":
                row_hp.append(0)
            elif it["pruned"] and it["pruned_state"] == "always_fail":
                row_hp.append(None)
            else:
                need_d = None
                for d in range(SP_CAP + 1):
                    rolls = it["rolls_by_d"].get(d, it["rolls_by_d"][0])
                    ok, _, _ = _survive_met(rolls, hp0 + hp, defender_types, hazard_abilities,
                                            member.get("item"), use_my_sr, my_spikes, survive_hits, probability)
                    if ok:
                        need_d = d
                        break
                row_hp.append(need_d)
        if it["dspread"] == "def":
            phys_def_items.append(it)
            phys_def_reqs.append(row_hp)
        else:
            spec_def_items.append(it)
            spec_def_reqs.append(row_hp)

    ordered_def_items = phys_def_items + spec_def_items + coupled_def_items

    # 3. Offensive checks: WE attack opponent -> apply opponent_screens / opponent_stealth_rock / opponent_spikes ONLY
    my_attack_specs: list[dict[str, Any]] = []
    skipped_offense_hp_moves = 0
    for mv in my_moves:
        mi = move_info.get(mv) or {}
        cat = (mi.get("category") or "").lower()
        if cat not in ("physical", "special") or mi.get("is_ohko"):
            continue
        if mv in OFFENSE_HP_DEPENDENT_MOVES:
            skipped_offense_hp_moves += 1
            continue
        if mv == "Foul Play":
            ostat, ospread = None, None  # independent of our SP
        elif mv == "Body Press":
            ostat, ospread = "df", "def"
        else:
            ostat, ospread = OFF_SPS[cat], OFF_SPREAD[cat]
        my_attack_specs.append({
            "move": mv, "category": mi.get("category") or cat.capitalize(),
            "cat_lower": cat, "ostat": ostat, "ospread": ospread,
            "speed_coupled": mv in SPEED_COUPLED_MOVES,
            "field": _damage_field(conds_off_dmg, cat, fmt, use_sr=use_opp_sr, spikes=opp_spikes),
        })

    def _atk_member(ostat: str | None, o_sp: int, spe_sp: int | None = None) -> dict[str, Any]:
        sps = dict(base_engine_sps)
        if ostat is not None:
            sps[ostat] = o_sp
        if spe_sp is not None:
            sps["sp"] = spe_sp
        return _member_ncp(calc_member, sps)

    # Pre-resolve opponent hazard metadata once
    opp_base_names = list({o.get("species") or o["run_form"] for o in opponent_pool})
    opp_base_facts = dex_fn(opp_base_names) or {}

    non_coupled_off_specs: list[dict[str, Any]] = []
    coupled_off_specs: list[dict[str, Any]] = []
    off_end_reqs: list[dict[str, Any]] = []
    for o_idx, opp in enumerate(opponent_pool):
        opp_ncp = _opp_to_ncp(opp)
        t_base = opp_base_facts.get(opp.get("species") or opp["run_form"]) or {}
        t_types = list(t_base.get("types") or [])
        t_hab = _hazard_abilities_for_modeled_set(opp, None, {"source": opp.get("source")})
        for am in my_attack_specs:
            sp_entry = {
                "opp_idx": o_idx, "opp": opp, "opp_ncp": opp_ncp,
                "t_types": t_types, "t_hab": t_hab, **am,
            }
            if am["speed_coupled"]:
                coupled_off_specs.append(sp_entry)
            else:
                non_coupled_off_specs.append(sp_entry)
                off_end_reqs.append({"attacker": _atk_member(am["ostat"], 0), "defender": opp_ncp,
                                     "move": am["move"], "field": am["field"]})
                off_end_reqs.append({"attacker": _atk_member(am["ostat"], SP_CAP), "defender": opp_ncp,
                                     "move": am["move"], "field": am["field"]})

    off_end_docs = _batch_damage(damage_batch_fn, off_end_reqs)
    engine_damage_calls += len(off_end_reqs)
    naive_full_calls += len(non_coupled_off_specs) * (SP_CAP + 1)

    off_move_items: list[dict[str, Any]] = []
    active_off_indices: list[int] = []
    off_pruned = 0
    for i, sp in enumerate(non_coupled_off_specs):
        doc0 = off_end_docs[2 * i] or {}
        doc_cap = off_end_docs[2 * i + 1] or {}
        thp = int(doc0.get("defenderHP") or doc_cap.get("defenderHP") or 0)
        if thp <= 0:
            continue
        chip = (_sr_chip(sp["t_types"], thp, abilities=sp["t_hab"]) if use_opp_sr else 0) \
            + _spikes_chip(sp["t_types"], thp, opp_spikes, abilities=sp["t_hab"], item=sp["opp"].get("item"))
        eff_hp = max(1, thp - chip)
        met0, pct0, basis0 = _ko_met(doc0, eff_hp, ko_tier, probability)
        met_cap, pct_cap, basis_cap = _ko_met(doc_cap, eff_hp, ko_tier, probability)
        r0 = list(doc0.get("damage") or [])
        rc = list(doc_cap.get("damage") or [])
        pruned = (sp["ostat"] is None) or met0 or (not met_cap) or (r0 == rc)
        item = {
            **sp,
            "target_hp": thp, "eff_hp": eff_hp,
            "docs_by_o": {0: doc0, SP_CAP: doc_cap},
            "met_by_o": {0: (met0, pct0, basis0), SP_CAP: (met_cap, pct_cap, basis_cap)},
            "caveats": _extract_caveats(doc_cap) or _extract_caveats(doc0),
            "pruned": pruned,
            "pruned_state": "always_pass" if met0 else ("always_fail" if not met_cap else ("invariant" if r0 == rc else None)),
        }
        off_move_items.append(item)
        if pruned:
            off_pruned += 1
        else:
            active_off_indices.append(len(off_move_items) - 1)

    # Batch middle offensive points [1..SP_CAP-1] ONLY for active non-coupled moves
    mid_off_reqs: list[dict[str, Any]] = []
    mid_off_map: list[tuple[int, int]] = []
    for item_idx in active_off_indices:
        it = off_move_items[item_idx]
        for o_sp in range(1, SP_CAP):
            mid_off_reqs.append({
                "attacker": _atk_member(it["ostat"], o_sp),
                "defender": it["opp_ncp"],
                "move": it["move"],
                "field": it["field"],
            })
            mid_off_map.append((item_idx, o_sp))
    mid_off_docs = _batch_damage(damage_batch_fn, mid_off_reqs)
    engine_damage_calls += len(mid_off_reqs)
    for (item_idx, o_sp), doc in zip(mid_off_map, mid_off_docs):
        it = off_move_items[item_idx]
        it["docs_by_o"][o_sp] = doc or {}
        it["met_by_o"][o_sp] = _ko_met(doc or {}, it["eff_hp"], ko_tier, probability)

    # Speed-coupled offensive moves (our Gyro Ball / Electro Ball): exact conditioning on distinct my_speed
    if coupled_off_specs:
        speed_keys = list(by_speed.items())  # [(ms, [e, ...]), ...]
        coff_end_reqs: list[dict[str, Any]] = []
        coff_end_map: list[tuple[int, int | None, int]] = []
        for s_idx, sp in enumerate(coupled_off_specs):
            for ms, es in speed_keys:
                rep_e = es[0]
                coff_end_reqs.append({
                    "attacker": _atk_member(sp["ostat"], 0, spe_sp=rep_e),
                    "defender": sp["opp_ncp"],
                    "move": sp["move"],
                    "field": sp["field"],
                })
                coff_end_reqs.append({
                    "attacker": _atk_member(sp["ostat"], SP_CAP, spe_sp=rep_e),
                    "defender": sp["opp_ncp"],
                    "move": sp["move"],
                    "field": sp["field"],
                })
                coff_end_map.append((s_idx, ms, rep_e))
        coff_end_docs = _batch_damage(damage_batch_fn, coff_end_reqs)
        engine_damage_calls += len(coff_end_reqs)
        naive_full_calls += len(coupled_off_specs) * len(speed_keys) * (SP_CAP + 1)

        coupled_items_by_sidx: dict[int, dict[str, Any]] = {}
        coff_mid_reqs: list[dict[str, Any]] = []
        coff_mid_map: list[tuple[int, int | None, int]] = []
        for pair_i, (s_idx, ms, rep_e) in enumerate(coff_end_map):
            sp = coupled_off_specs[s_idx]
            doc0 = coff_end_docs[2 * pair_i] or {}
            doc_cap = coff_end_docs[2 * pair_i + 1] or {}
            thp = int(doc0.get("defenderHP") or doc_cap.get("defenderHP") or 0)
            if thp <= 0:
                continue
            it = coupled_items_by_sidx.get(s_idx)
            if it is None:
                chip = (_sr_chip(sp["t_types"], thp, abilities=sp["t_hab"]) if use_opp_sr else 0) \
                    + _spikes_chip(sp["t_types"], thp, opp_spikes, abilities=sp["t_hab"], item=sp["opp"].get("item"))
                eff_hp = max(1, thp - chip)
                it = {
                    **sp,
                    "target_hp": thp,
                    "eff_hp": eff_hp,
                    "docs_by_ms_o": {},
                    "met_by_ms_o": {},
                    "pruned_state_by_ms": {},
                    "caveats": _extract_caveats(doc_cap) or _extract_caveats(doc0),
                    "pruned": False,
                    "pruned_state": None,
                }
                coupled_items_by_sidx[s_idx] = it
            eff_hp = it["eff_hp"]
            met0, pct0, basis0 = _ko_met(doc0, eff_hp, ko_tier, probability)
            met_cap, pct_cap, basis_cap = _ko_met(doc_cap, eff_hp, ko_tier, probability)
            r0 = list(doc0.get("damage") or [])
            rc = list(doc_cap.get("damage") or [])
            it["docs_by_ms_o"][(ms, 0)] = doc0
            it["docs_by_ms_o"][(ms, SP_CAP)] = doc_cap
            it["met_by_ms_o"][(ms, 0)] = (met0, pct0, basis0)
            it["met_by_ms_o"][(ms, SP_CAP)] = (met_cap, pct_cap, basis_cap)
            if not it["caveats"]:
                it["caveats"] = _extract_caveats(doc_cap) or _extract_caveats(doc0)
            if met0:
                it["pruned_state_by_ms"][ms] = "always_pass"
            elif not met_cap:
                it["pruned_state_by_ms"][ms] = "always_fail"
            elif r0 == rc:
                it["pruned_state_by_ms"][ms] = "invariant"
                for o_sp in range(1, SP_CAP):
                    it["docs_by_ms_o"][(ms, o_sp)] = doc0
                    it["met_by_ms_o"][(ms, o_sp)] = (met0, pct0, basis0)
            else:
                it["pruned_state_by_ms"][ms] = None
                for o_sp in range(1, SP_CAP):
                    coff_mid_reqs.append({
                        "attacker": _atk_member(sp["ostat"], o_sp, spe_sp=rep_e),
                        "defender": sp["opp_ncp"],
                        "move": sp["move"],
                        "field": sp["field"],
                    })
                    coff_mid_map.append((s_idx, ms, o_sp))

        if coff_mid_reqs:
            coff_mid_docs = _batch_damage(damage_batch_fn, coff_mid_reqs)
            engine_damage_calls += len(coff_mid_reqs)
            for (s_idx, ms, o_sp), doc in zip(coff_mid_map, coff_mid_docs):
                it = coupled_items_by_sidx[s_idx]
                doc = doc or {}
                it["docs_by_ms_o"][(ms, o_sp)] = doc
                it["met_by_ms_o"][(ms, o_sp)] = _ko_met(doc, it["eff_hp"], ko_tier, probability)

        for s_idx in sorted(coupled_items_by_sidx):
            it = coupled_items_by_sidx[s_idx]
            min_o_by_e: list[int | None] = []
            for ms in my_speeds:
                st = it["pruned_state_by_ms"].get(ms)
                if st == "always_pass":
                    min_o_by_e.append(0)
                elif st == "always_fail":
                    min_o_by_e.append(None)
                else:
                    need_o = None
                    for o_sp in range(SP_CAP + 1):
                        if it["met_by_ms_o"].get((ms, o_sp), (False, 0.0, ""))[0]:
                            need_o = o_sp
                            break
                    min_o_by_e.append(need_o)
            it["min_o_by_e"] = min_o_by_e
            all_pruned = all(v is not None for v in it["pruned_state_by_ms"].values())
            it["pruned"] = all_pruned
            if all_pruned:
                off_pruned += 1
            off_move_items.append(it)

    # Aggregate per-opponent offense requirement (min_atk, min_spa, min_def) + speed_coupled_off_reqs
    opp_off_items: list[dict[str, Any]] = []
    offense_reqs: list[tuple[int | None, int | None, int | None]] = []
    speed_coupled_off_reqs: list[tuple[int, list[tuple[int | None, int | None]]]] = []
    moves_by_opp: dict[int, list[dict[str, Any]]] = {}
    for it in off_move_items:
        moves_by_opp.setdefault(it["opp_idx"], []).append(it)

    for o_idx, opp in enumerate(opponent_pool):
        cands = moves_by_opp.get(o_idx) or []
        if not cands:
            continue
        min_by_axis: dict[str, tuple[int, dict[str, Any]]] = {}
        always_free_move: dict[str, Any] | None = None
        coupled_atk_by_e: list[int | None] = [None] * (SP_CAP + 1)
        coupled_spa_by_e: list[int | None] = [None] * (SP_CAP + 1)
        has_coupled_for_opp = False
        for it in cands:
            if it.get("speed_coupled"):
                min_o_by_e = it.get("min_o_by_e") or [None] * (SP_CAP + 1)
                ax = it["ospread"]
                for e in range(SP_CAP + 1):
                    val = min_o_by_e[e]
                    if val is None:
                        continue
                    has_coupled_for_opp = True
                    if ax == "atk":
                        coupled_atk_by_e[e] = _min_req(coupled_atk_by_e[e], val)
                    elif ax == "spa":
                        coupled_spa_by_e[e] = _min_req(coupled_spa_by_e[e], val)
                continue
            if it["pruned"] and it["pruned_state"] == "always_fail":
                continue
            if it["ostat"] is None:
                if it["met_by_o"][0][0] and always_free_move is None:
                    always_free_move = it
                continue
            need_o = 0 if (it["pruned"] and it["pruned_state"] == "always_pass") else None
            if need_o is None:
                for o_sp in range(SP_CAP + 1):
                    if it["met_by_o"].get(o_sp, (False, 0.0, ""))[0]:
                        need_o = o_sp
                        break
            if need_o is not None:
                ax = it["ospread"]
                prev = min_by_axis.get(ax)
                if prev is None or need_o < prev[0]:
                    min_by_axis[ax] = (need_o, it)
        if always_free_move is not None:
            req_tuple = (0, None, None)
        else:
            req_tuple = (
                min_by_axis["atk"][0] if "atk" in min_by_axis else None,
                min_by_axis["spa"][0] if "spa" in min_by_axis else None,
                min_by_axis["def"][0] if "def" in min_by_axis else None,
            )
        off_item_idx = len(opp_off_items)
        opp_off_items.append({
            "opp_idx": o_idx, "opp": opp, "moves": cands,
            "min_by_axis": min_by_axis, "always_free": always_free_move,
        })
        offense_reqs.append(req_tuple)
        if has_coupled_for_opp and always_free_move is None:
            speed_coupled_off_reqs.append((
                off_item_idx,
                [(coupled_atk_by_e[e], coupled_spa_by_e[e]) for e in range(SP_CAP + 1)],
            ))

    # Precompute species-level all-variant floor bitmasks (A6: aligns with CHECK's species view)
    def_species_masks: dict[str, int] = {}
    for idx, it in enumerate(ordered_def_items):
        sp_key = it["opp"].get("species") or it["opp"]["run_form"]
        def_species_masks[sp_key] = def_species_masks.get(sp_key, 0) | (1 << idx)
    off_species_masks: dict[str, int] = {}
    for idx, oi in enumerate(opp_off_items):
        sp_key = oi["opp"].get("species") or oi["opp"]["run_form"]
        off_species_masks[sp_key] = off_species_masks.get(sp_key, 0) | (1 << idx)
    spe_species_masks: dict[str, int] = {}
    for idx, opp in enumerate(opponent_pool):
        sp_key = opp.get("species") or opp["run_form"]
        spe_species_masks[sp_key] = spe_species_masks.get(sp_key, 0) | (1 << idx)

    return {
        "hp0": hp0,
        "defender_types": defender_types,
        "hazard_abilities": hazard_abilities,
        "use_my_sr": use_my_sr,
        "my_spikes": my_spikes,
        "use_opp_sr": use_opp_sr,
        "opp_spikes": opp_spikes,
        "all_opponent_moves": all_opponent_moves,
        "my_speeds": my_speeds,
        "opp_speeds": opp_speeds,
        "speed_masks": speed_masks,
        "phys_def_reqs": phys_def_reqs,
        "spec_def_reqs": spec_def_reqs,
        "speed_coupled_def_reqs": speed_coupled_def_reqs,
        "ordered_def_items": ordered_def_items,
        "offense_reqs": offense_reqs,
        "speed_coupled_off_reqs": speed_coupled_off_reqs,
        "opp_off_items": opp_off_items,
        "opponent_pool": opponent_pool,
        "def_species_masks": def_species_masks,
        "off_species_masks": off_species_masks,
        "spe_species_masks": spe_species_masks,
        "pruning_stats": {
            "defense_checks_total": len(def_items),
            "defense_checks_pruned": def_pruned,
            "defense_checks_active": len(def_items) - def_pruned,
            "offense_checks_total": len(off_move_items),
            "offense_checks_pruned": off_pruned,
            "offense_checks_active": len(off_move_items) - off_pruned,
            "skipped_hp_dependent_moves": skipped_hp_moves,
            "skipped_offense_hp_moves": skipped_offense_hp_moves,
            "defense_move_selection": "all_moves" if all_opponent_moves else "hardest_at_0sp_per_axis",
            "engine_damage_calls": engine_damage_calls,
            "naive_full_sweep_calls": naive_full_calls,
        },
        "calc_member": calc_member,
        "norm_conds": norm_conds,
        "ko_tier": ko_tier,
        "survive_hits": survive_hits,
        "probability": probability,
    }


def _eval_point_on_scenario(
    sps: tuple[int, int, int, int, int, int],
    sc: dict[str, Any],
) -> tuple[int, int, int]:
    """Evaluate (def_mask, off_mask, spe_mask) of an arbitrary 6-SP tuple on a prepared scenario."""
    hp, atk, df, spa, sd, spe = sps
    dmask = 0
    n_phys = len(sc["phys_def_reqs"])
    n_spec = len(sc["spec_def_reqs"])
    for i, row in enumerate(sc["phys_def_reqs"]):
        req = row[hp]
        if req is not None and df >= req:
            dmask |= 1 << i
    for j, row in enumerate(sc["spec_def_reqs"]):
        req = row[hp]
        if req is not None and sd >= req:
            dmask |= 1 << (n_phys + j)
    for k, (ax, grid) in enumerate(sc["speed_coupled_def_reqs"]):
        req = grid[spe][hp]
        val = df if ax == "def" else sd
        if req is not None and val >= req:
            dmask |= 1 << (n_phys + n_spec + k)
    coupled_off_map = dict(sc.get("speed_coupled_off_reqs") or [])
    omask = 0
    for idx, (ra, rsa, rdf) in enumerate(sc["offense_reqs"]):
        if idx in coupled_off_map:
            ca, csa = coupled_off_map[idx][spe]
            ra = _min_req(ra, ca)
            rsa = _min_req(rsa, csa)
        if ((ra is not None and atk >= ra)
                or (rsa is not None and spa >= rsa)
                or (rdf is not None and df >= rdf)):
            omask |= 1 << idx
    smask = sc["speed_masks"][spe]
    return dmask, omask, smask


def _action_coupled_summary(dmask: int, omask: int, smask: int, sc: dict[str, Any]) -> dict[str, Any]:
    """Speed-order coupled offense/defense ledger (zero extra NCP, TR-aware via smask).

    - `first_strike_ko_count`: opponent variants we act before AND reach `ko_tier`.
    - `slower_exposure_count`: opponent variants that act before or tie us AND break survival
      on at least one checked move (going faster removes a threat from slower exposure).
    - `slower_survive_count`: opponent variants that act before or tie us AND we survive all
      checked moves.
    """
    opp_off = sc["opp_off_items"]
    first_strike_ko = sum(
        1 for idx, oi in enumerate(opp_off)
        if ((omask >> idx) & 1) and ((smask >> oi["opp_idx"]) & 1)
    )
    def_by_opp: dict[int, list[int]] = {}
    for idx, it in enumerate(sc["ordered_def_items"]):
        def_by_opp.setdefault(it["opp_idx"], []).append(idx)
    slower_total = 0
    slower_survive = 0
    slower_exposure = 0
    for o_idx, d_indices in def_by_opp.items():
        if (smask >> o_idx) & 1:
            continue
        slower_total += 1
        if all((dmask >> d_idx) & 1 for d_idx in d_indices):
            slower_survive += 1
        else:
            slower_exposure += 1
    return {
        "first_strike_ko_count": first_strike_ko,
        "first_strike_ko_total": len(opp_off),
        "slower_survive_count": slower_survive,
        "slower_exposure_count": slower_exposure,
        "slower_total": slower_total,
        "trick_room": bool((sc.get("norm_conds") or {}).get("trick_room", False)),
    }


def _species_summary(dmask: int, omask: int, smask: int, sc: dict[str, Any]) -> dict[str, int]:
    """Species-level observed floor: a species counts only when ALL its retained checks/variants pass."""
    d_masks = sc["def_species_masks"]
    o_masks = sc["off_species_masks"]
    s_masks = sc["spe_species_masks"]
    return {
        "survive_count": sum(1 for m in d_masks.values() if (dmask & m) == m),
        "survive_total": len(d_masks),
        "ko_count": sum(1 for m in o_masks.values() if (omask & m) == m),
        "ko_total": len(o_masks),
        "outspeed_count": sum(1 for m in s_masks.values() if (smask & m) == m),
        "outspeed_total": len(s_masks),
    }


def _reading_for_def(it: dict[str, Any], sps: tuple[int, int, int, int, int, int],
                     sc: dict[str, Any],
                     damage_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> dict[str, Any]:
    hp_sp, _atk, df_sp, _spa, sd_sp, spe_sp = sps
    d_sp = df_sp if it["dspread"] == "def" else sd_sp
    if it["speed_coupled"]:
        ms = sc["my_speeds"][spe_sp]
        rolls = it["rolls_by_ms_d"][(ms, d_sp)]
        doc = it["docs_by_ms_d"][(ms, d_sp)]
    else:
        doc = it["docs_by_d"].get(d_sp)
        if doc is None:
            m_sps = _tuple_to_engine_sps(sps)
            req = {"attacker": it["opp_ncp"], "defender": _member_ncp(sc["calc_member"], m_sps),
                   "move": it["move"], "field": it["field"]}
            doc = (_batch_damage(damage_batch_fn, [req]) or [{}])[0] or {}
            it["docs_by_d"][d_sp] = doc
            it["rolls_by_d"][d_sp] = list(doc.get("damage") or [])
        rolls = it["rolls_by_d"][d_sp]
    max_hp = sc["hp0"] + hp_sp
    ok, pct, eff_hp = _survive_met(
        rolls, max_hp, sc["defender_types"], sc["hazard_abilities"],
        sc["calc_member"].get("item"), sc["use_my_sr"], sc["my_spikes"],
        sc["survive_hits"], sc["probability"],
    )
    min_r = min(rolls) if rolls else 0
    max_r = max(rolls) if rolls else 0
    return {
        "met": ok,
        "survive_pct": pct,
        "min_pct": round(min_r * 100.0 / max_hp, 1) if max_hp else 0.0,
        "max_pct": round(max_r * 100.0 / max_hp, 1) if max_hp else 0.0,
        "defender_hp": max_hp,
        "effective_hp": eff_hp,
        "rolls": rolls,
        "ko_caveats": _extract_caveats(doc) or it["caveats"],
    }


def _reading_for_off(opp_item: dict[str, Any], sps: tuple[int, int, int, int, int, int],
                     sc: dict[str, Any],
                     damage_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
                     preferred_move: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (chosen_move_item, reading_dict) for one opponent under `sps`."""
    _hp, atk_sp, df_sp, spa_sp, _sd, spe_sp = sps
    ms = sc["my_speeds"][spe_sp]
    best_it = None
    best_read = None
    for it in opp_item["moves"]:
        if preferred_move is not None and it["move"] != preferred_move:
            continue
        o_sp = 0 if it["ospread"] is None else (atk_sp if it["ospread"] == "atk" else spa_sp if it["ospread"] == "spa" else df_sp)
        if it.get("speed_coupled"):
            ckey = (ms, o_sp)
            doc = it["docs_by_ms_o"].get(ckey)
            if doc is None:
                m_sps = _tuple_to_engine_sps(sps)
                req = {"attacker": _member_ncp(sc["calc_member"], m_sps), "defender": it["opp_ncp"],
                       "move": it["move"], "field": it["field"]}
                doc = (_batch_damage(damage_batch_fn, [req]) or [{}])[0] or {}
                it["docs_by_ms_o"][ckey] = doc
                it["met_by_ms_o"][ckey] = _ko_met(doc, it["eff_hp"], sc["ko_tier"], sc["probability"])
            met, pct, basis = it["met_by_ms_o"][ckey]
        else:
            doc = it["docs_by_o"].get(o_sp)
            if doc is None:
                m_sps = _tuple_to_engine_sps(sps)
                req = {"attacker": _member_ncp(sc["calc_member"], m_sps), "defender": it["opp_ncp"],
                       "move": it["move"], "field": it["field"]}
                doc = (_batch_damage(damage_batch_fn, [req]) or [{}])[0] or {}
                it["docs_by_o"][o_sp] = doc
                it["met_by_o"][o_sp] = _ko_met(doc, it["eff_hp"], sc["ko_tier"], sc["probability"])
            met, pct, basis = it["met_by_o"][o_sp]
        rolls = list(doc.get("damage") or [])
        thp = it["target_hp"]
        reading = {
            "met": met,
            "ko_pct": pct,
            "ko_basis": basis,
            "min_pct": round(min(rolls) * 100.0 / thp, 1) if (rolls and thp) else 0.0,
            "max_pct": round(max(rolls) * 100.0 / thp, 1) if (rolls and thp) else 0.0,
            "defender_hp": thp,
            "effective_hp": it["eff_hp"],
            "rolls": rolls,
            "ko_caveats": _extract_caveats(doc) or it["caveats"],
            **({"engine_ko_chance": doc["ko_chance"]} if isinstance(doc.get("ko_chance"), dict) else {}),
        }
        if best_read is None or (reading["met"], reading["ko_pct"], reading["max_pct"]) > (
            best_read["met"], best_read["ko_pct"], best_read["max_pct"]
        ):
            best_it, best_read = it, reading
    assert best_it is not None and best_read is not None
    return best_it, best_read


def _canonical_ncp(actor: dict[str, Any]) -> dict[str, Any]:
    """External canonical-key representation of an ncp actor (conventions §2: hp/atk/def/spa/spd/spe)."""
    out = dict(actor)
    if isinstance(out.get("sps"), dict):
        c = canonical_spread(out["sps"])
        out["sps"] = {k: int(c.get(k) or 0) for k in STATS_ORDER}
    return out


def _def_alignment_key(it: dict[str, Any], all_opponent_moves: bool) -> tuple[str, str, str]:
    if it["speed_coupled"]:
        tag = f"coupled:{it['move']}"
    elif all_opponent_moves:
        tag = it["move"]
    else:
        tag = "hardest"
    return (it["opp"]["variant_id"], it["dspread"], tag)


def build_flip_ledger(
    before_sps: tuple[int, int, int, int, int, int],
    before_sc: dict[str, Any],
    after_sps: tuple[int, int, int, int, int, int],
    after_sc: dict[str, Any],
    *,
    damage_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Build the 7-bucket structured Flip Ledger comparing (before_sps, before_sc) vs (after_sps, after_sc).

    Buckets: `gained_survive`, `lost_survive`, `gained_ko`, `lost_ko`,
    `gained_first_action`, `lost_first_action`, `speed_ties`.
    Every entry carries full opponent build identity, move, directional field conditions, raw-damage
    caveats, before/after rolls or speeds, and a single-cell `recompute` payload verifiable against ncp.
    """
    b_dmask, b_omask, _b_smask = _eval_point_on_scenario(before_sps, before_sc)
    a_dmask, a_omask, _a_smask = _eval_point_on_scenario(after_sps, after_sc)

    gained_survive: list[dict[str, Any]] = []
    lost_survive: list[dict[str, Any]] = []
    norm_conds = after_sc["norm_conds"]
    trick_room = bool(norm_conds["trick_room"])

    before_def_by_key: dict[tuple[str, str, str], tuple[int, dict[str, Any]]] = {
        _def_alignment_key(it, bool(before_sc.get("all_opponent_moves"))): (idx, it)
        for idx, it in enumerate(before_sc["ordered_def_items"])
    }
    after_def_by_key: dict[tuple[str, str, str], tuple[int, dict[str, Any]]] = {
        _def_alignment_key(it, bool(after_sc.get("all_opponent_moves"))): (idx, it)
        for idx, it in enumerate(after_sc["ordered_def_items"])
    }
    all_def_keys = list(dict.fromkeys(list(after_def_by_key.keys()) + list(before_def_by_key.keys())))

    # Pre-warm any missing docs for flipped defense & offense entries in ONE batch call
    prefetch_reqs: list[dict[str, Any]] = []
    prefetch_targets: list[tuple[str, dict[str, Any], Any, dict[str, Any]]] = []
    seen_prefetch: set[tuple[str, int, Any]] = set()

    def _queue_def(it: dict[str, Any], sps: tuple[int, int, int, int, int, int], sc: dict[str, Any]) -> None:
        if it["speed_coupled"]:
            return
        d_sp = sps[2] if it["dspread"] == "def" else sps[4]
        if d_sp in it["docs_by_d"]:
            return
        pk = ("d", id(it), d_sp)
        if pk in seen_prefetch:
            return
        seen_prefetch.add(pk)
        prefetch_reqs.append({
            "attacker": it["opp_ncp"],
            "defender": _member_ncp(sc["calc_member"], _tuple_to_engine_sps(sps)),
            "move": it["move"], "field": it["field"],
        })
        prefetch_targets.append(("d", it, d_sp, sc))

    def _queue_off(oi: dict[str, Any], sps: tuple[int, int, int, int, int, int], sc: dict[str, Any]) -> None:
        _hp, atk_sp, df_sp, spa_sp, _sd, spe_sp = sps
        ms = sc["my_speeds"][spe_sp]
        for it in oi["moves"]:
            o_sp = 0 if it["ospread"] is None else (atk_sp if it["ospread"] == "atk" else spa_sp if it["ospread"] == "spa" else df_sp)
            if it.get("speed_coupled"):
                ckey = (ms, o_sp)
                if ckey in it["docs_by_ms_o"]:
                    continue
                pk = ("co", id(it), ckey)
                if pk in seen_prefetch:
                    continue
                seen_prefetch.add(pk)
                prefetch_reqs.append({
                    "attacker": _member_ncp(sc["calc_member"], _tuple_to_engine_sps(sps)),
                    "defender": it["opp_ncp"],
                    "move": it["move"], "field": it["field"],
                })
                prefetch_targets.append(("co", it, ckey, sc))
            else:
                if o_sp in it["docs_by_o"]:
                    continue
                pk = ("o", id(it), o_sp)
                if pk in seen_prefetch:
                    continue
                seen_prefetch.add(pk)
                prefetch_reqs.append({
                    "attacker": _member_ncp(sc["calc_member"], _tuple_to_engine_sps(sps)),
                    "defender": it["opp_ncp"],
                    "move": it["move"], "field": it["field"],
                })
                prefetch_targets.append(("o", it, o_sp, sc))

    for key in all_def_keys:
        b_pair = before_def_by_key.get(key)
        a_pair = after_def_by_key.get(key)
        b_ok = bool((b_dmask >> b_pair[0]) & 1) if b_pair is not None else True
        a_ok = bool((a_dmask >> a_pair[0]) & 1) if a_pair is not None else True
        if b_ok != a_ok:
            it_a = a_pair[1] if a_pair is not None else b_pair[1]  # type: ignore[index]
            it_b = b_pair[1] if b_pair is not None else it_a
            _queue_def(it_b, before_sps, before_sc)
            _queue_def(it_a, after_sps, after_sc)

    before_off_by_vid: dict[str, tuple[int, dict[str, Any]]] = {
        oi["opp"]["variant_id"]: (idx, oi) for idx, oi in enumerate(before_sc["opp_off_items"])
    }
    after_off_by_vid: dict[str, tuple[int, dict[str, Any]]] = {
        oi["opp"]["variant_id"]: (idx, oi) for idx, oi in enumerate(after_sc["opp_off_items"])
    }
    all_off_vids = list(dict.fromkeys(list(after_off_by_vid.keys()) + list(before_off_by_vid.keys())))
    for vid in all_off_vids:
        b_pair = before_off_by_vid.get(vid)
        a_pair = after_off_by_vid.get(vid)
        b_ok = bool((b_omask >> b_pair[0]) & 1) if b_pair is not None else False
        a_ok = bool((a_omask >> a_pair[0]) & 1) if a_pair is not None else False
        if b_ok != a_ok and a_pair is not None and b_pair is not None:
            _queue_off(b_pair[1], before_sps, before_sc)
            _queue_off(a_pair[1], after_sps, after_sc)

    if prefetch_reqs:
        got_docs = _batch_damage(damage_batch_fn, prefetch_reqs)
        for (kind, it, sp_key, sc), doc in zip(prefetch_targets, got_docs):
            doc = doc or {}
            if kind == "d":
                it["docs_by_d"][sp_key] = doc
                it["rolls_by_d"][sp_key] = list(doc.get("damage") or [])
            elif kind == "co":
                it["docs_by_ms_o"][sp_key] = doc
                it["met_by_ms_o"][sp_key] = _ko_met(doc, it["eff_hp"], sc["ko_tier"], sc["probability"])
            else:
                it["docs_by_o"][sp_key] = doc
                it["met_by_o"][sp_key] = _ko_met(doc, it["eff_hp"], sc["ko_tier"], sc["probability"])

    for key in all_def_keys:
        b_pair = before_def_by_key.get(key)
        a_pair = after_def_by_key.get(key)
        b_ok = bool((b_dmask >> b_pair[0]) & 1) if b_pair is not None else True
        a_ok = bool((a_dmask >> a_pair[0]) & 1) if a_pair is not None else True
        if b_ok == a_ok:
            continue
        it_a = a_pair[1] if a_pair is not None else b_pair[1]  # type: ignore[index]
        it_b = b_pair[1] if b_pair is not None else it_a
        rb = _reading_for_def(it_b, before_sps, before_sc, damage_batch_fn)
        ra = _reading_for_def(it_a, after_sps, after_sc, damage_batch_fn)
        caveats = ra["ko_caveats"] or rb["ko_caveats"]
        entry = {
            "opponent": it_a["opp"]["run_form"],
            "variant_id": it_a["opp"]["variant_id"],
            "usage_rank": it_a["opp"]["usage_rank"],
            "coverage": it_a["opp"].get("coverage"),
            "source": it_a["opp"].get("source"),
            "opponent_set": _opp_public_set(it_a["opp"]),
            "move": it_a["move"],
            "category": it_a["category"],
            "hits": after_sc["survive_hits"],
            "probability": after_sc["probability"],
            "conditions": norm_conds,
            "before": {k: rb[k] for k in ("survive_pct", "min_pct", "max_pct", "defender_hp", "rolls")},
            "after": {k: ra[k] for k in ("survive_pct", "min_pct", "max_pct", "defender_hp", "rolls")},
            "ko_caveats": caveats,
            "raw_threshold_only": True,
            "recompute": {
                "direction": "defending",
                "format": norm_conds["format"],
                "attacker": _canonical_ncp(it_a["opp_ncp"]),
                "defender": _canonical_ncp(_member_ncp(after_sc["calc_member"], _tuple_to_engine_sps(after_sps))),
                "move": it_a["move"],
                "field": it_a["field"],
            },
        }
        (gained_survive if a_ok else lost_survive).append(entry)

    # Offense flips aligned by opponent variant_id
    gained_ko: list[dict[str, Any]] = []
    lost_ko: list[dict[str, Any]] = []
    for vid in all_off_vids:
        b_pair = before_off_by_vid.get(vid)
        a_pair = after_off_by_vid.get(vid)
        b_ok = bool((b_omask >> b_pair[0]) & 1) if b_pair is not None else False
        a_ok = bool((a_omask >> a_pair[0]) & 1) if a_pair is not None else False
        if b_ok == a_ok or a_pair is None or b_pair is None:
            continue
        oi_a, oi_b = a_pair[1], b_pair[1]
        if a_ok:
            mv_a, ra = _reading_for_off(oi_a, after_sps, after_sc, damage_batch_fn)
            _mv_b, rb = _reading_for_off(oi_b, before_sps, before_sc, damage_batch_fn, preferred_move=mv_a["move"])
            chosen_mv = mv_a
        else:
            mv_b, rb = _reading_for_off(oi_b, before_sps, before_sc, damage_batch_fn)
            mv_a, ra = _reading_for_off(oi_a, after_sps, after_sc, damage_batch_fn, preferred_move=mv_b["move"])
            chosen_mv = mv_a
        caveats = ra["ko_caveats"] or rb["ko_caveats"]
        entry = {
            "opponent": oi_a["opp"]["run_form"],
            "variant_id": oi_a["opp"]["variant_id"],
            "usage_rank": oi_a["opp"]["usage_rank"],
            "coverage": oi_a["opp"].get("coverage"),
            "source": oi_a["opp"].get("source"),
            "opponent_set": _opp_public_set(oi_a["opp"]),
            "move": chosen_mv["move"],
            "category": chosen_mv["category"],
            "tier": after_sc["ko_tier"],
            "probability": after_sc["probability"],
            "conditions": norm_conds,
            "before": {k: rb[k] for k in ("ko_pct", "ko_basis", "min_pct", "max_pct", "defender_hp", "rolls") if k in rb},
            "after": {k: ra[k] for k in ("ko_pct", "ko_basis", "min_pct", "max_pct", "defender_hp", "rolls") if k in ra},
            "ko_caveats": caveats,
            "raw_threshold_only": True,
            "recompute": {
                "direction": "attacking",
                "format": norm_conds["format"],
                "attacker": _canonical_ncp(_member_ncp(after_sc["calc_member"], _tuple_to_engine_sps(after_sps))),
                "defender": _canonical_ncp(chosen_mv["opp_ncp"]),
                "move": chosen_mv["move"],
                "field": chosen_mv["field"],
            },
        }
        (gained_ko if a_ok else lost_ko).append(entry)

    # Speed flips: strictly separate gaining/losing first action from speed ties (normal & Trick Room)
    gained_first_action: list[dict[str, Any]] = []
    lost_first_action: list[dict[str, Any]] = []
    speed_ties: list[dict[str, Any]] = []
    b_spd = before_sc["my_speeds"][before_sps[5]]
    a_spd = after_sc["my_speeds"][after_sps[5]]
    for idx, opp in enumerate(after_sc["opponent_pool"]):
        o_spd = after_sc["opp_speeds"][idx]
        b_ord = _action_order(b_spd, o_spd, trick_room)
        a_ord = _action_order(a_spd, o_spd, trick_room)
        if b_ord == a_ord:
            continue
        item = {
            "opponent": opp["run_form"],
            "variant_id": opp["variant_id"],
            "usage_rank": opp["usage_rank"],
            "coverage": opp.get("coverage"),
            "source": opp.get("source"),
            "opponent_set": _opp_public_set(opp),
            "opponent_speed": o_spd,
            "before_speed": b_spd,
            "after_speed": a_spd,
            "before_order": b_ord,
            "after_order": a_ord,
            "trick_room": trick_room,
            "speed_inverted": trick_room,
            "conditions": norm_conds,
        }
        if a_ord == "member_first" and b_ord != "member_first":
            gained_first_action.append(item)
        elif b_ord == "member_first" and a_ord != "member_first":
            lost_first_action.append(item)
        else:
            speed_ties.append(item)

    return {
        "gained_survive": gained_survive,
        "lost_survive": lost_survive,
        "gained_ko": gained_ko,
        "lost_ko": lost_ko,
        "gained_first_action": gained_first_action,
        "lost_first_action": lost_first_action,
        "speed_ties": speed_ties,
    }


def _resolve_speed_anchor(
    speed_anchor: Any,
    sc: dict[str, Any],
    base_spe: int,
) -> tuple[int | None, dict[str, Any] | None]:
    """Resolve an optional speed anchor (raw speed int, speed SP dict, or opponent species name)."""
    if speed_anchor is None:
        return None, None
    trick_room = bool(sc["norm_conds"]["trick_room"])
    my_speeds = sc["my_speeds"]

    if isinstance(speed_anchor, dict) and isinstance(speed_anchor.get("spe_sp"), int):
        sp = max(0, min(SP_CAP, int(speed_anchor["spe_sp"])))
        return sp, {"kind": "spe_sp", "spe_sp": sp, "achieved_speed": my_speeds[sp]}

    target_speed: int | None = None
    label: str = ""
    if isinstance(speed_anchor, int) and not isinstance(speed_anchor, bool):
        target_speed = speed_anchor
        label = f"{speed_anchor} Speed"
    elif isinstance(speed_anchor, str) and speed_anchor.strip():
        raw = speed_anchor.strip()
        if raw.isdigit():
            target_speed = int(raw)
            label = f"{target_speed} Speed"
        else:
            # Match in opponent pool
            low = raw.casefold()
            matched = [
                (idx, opp) for idx, opp in enumerate(sc["opponent_pool"])
                if (opp.get("run_form") or "").casefold() == low
                or (opp.get("species") or "").casefold() == low
                or opp.get("variant_id") == raw
            ]
            if matched:
                # Pick modal/fastest (or slowest under Trick Room)
                speeds = [(sc["opp_speeds"][idx], opp) for idx, opp in matched if sc["opp_speeds"][idx] is not None]
                if speeds:
                    picked = min(speeds, key=lambda x: x[0]) if trick_room else max(speeds, key=lambda x: x[0])
                    target_speed = picked[0]
                    label = f"{picked[1]['run_form']} ({target_speed} Speed)"
    if target_speed is None:
        return None, None

    if trick_room:
        # Highest SP still strictly slower than target_speed
        best_e = None
        for e in range(SP_CAP, -1, -1):
            if my_speeds[e] is not None and my_speeds[e] < target_speed:
                best_e = e
                break
        return best_e, {
            "kind": "trick_room_underspeed", "target": label, "target_speed": target_speed,
            "spe_sp": best_e, "achieved_speed": my_speeds[best_e] if best_e is not None else None,
            "reachable": best_e is not None,
        }
    best_e = None
    for e in range(SP_CAP + 1):
        if my_speeds[e] is not None and my_speeds[e] > target_speed:
            best_e = e
            break
    return best_e, {
        "kind": "outspeed", "target": label, "target_speed": target_speed,
        "spe_sp": best_e, "achieved_speed": my_speeds[best_e] if best_e is not None else None,
        "reachable": best_e is not None,
    }


def _auto_extra_scenarios(
    team: dict[str, Any],
    member: dict[str, Any],
    eff: dict[str, Any],
    norm_conds: dict[str, Any],
    *,
    dex_fn: Callable,
    item_fn: Callable | None,
) -> list[dict[str, Any]]:
    """Detect explicit parallel scenarios relevant to this team:
    1. Dual-Mega competition: another teammate also carries its own Mega Stone -> evaluate this
       member staying un-Mega'd (base form + base ability).
    2. Self-set weather / terrain: team carries an auto-weather or auto-terrain ability not already
       active in the primary conditions.
    """
    extras: list[dict[str, Any]] = []
    mega_holders = 0
    weathers: list[tuple[str, str]] = []
    terrains: list[tuple[str, str]] = []
    for m in team.get("pokemon") or []:
        me = _effective_form(m, dex_fn, item_fn)
        if me.get("is_mega") and m.get("item"):
            mega_holders += 1
        for ab in (me.get("base_ability"), me.get("ability")):
            if ab in AUTO_WEATHER_ABILITIES and AUTO_WEATHER_ABILITIES[ab] != norm_conds.get("weather"):
                weathers.append((AUTO_WEATHER_ABILITIES[ab], me["name"]))
            if ab in AUTO_TERRAIN_ABILITIES and AUTO_TERRAIN_ABILITIES[ab] != norm_conds.get("terrain"):
                terrains.append((AUTO_TERRAIN_ABILITIES[ab], me["name"]))

    if eff.get("is_mega") and mega_holders >= 2 and eff.get("base_name") and eff["base_name"] != eff["name"]:
        extras.append({
            "id": "unmega_fallback",
            "label": f"Un-Mega ({eff['base_name']}, teammate uses Mega slot)",
            "kind": "dual_mega_unmega",
            "params": {"base_form": eff["base_name"]},
            "member_mega_active": False,
            "conditions": dict(norm_conds),
        })
    seen_w: set[str] = set()
    for w, setter in weathers:
        if w in seen_w:
            continue
        seen_w.add(w)
        extras.append({
            "id": f"weather_{w}",
            "label": f"{w.capitalize()} active ({setter})",
            "kind": "team_weather",
            "params": {"weather": w, "setter": setter},
            "member_mega_active": True,
            "conditions": {**norm_conds, "weather": w},
        })
    seen_t: set[str] = set()
    for tr, setter in terrains:
        if tr in seen_t:
            continue
        seen_t.add(tr)
        extras.append({
            "id": f"terrain_{tr}",
            "label": f"{tr.capitalize()} Terrain active ({setter})",
            "kind": "team_terrain",
            "params": {"terrain": tr, "setter": setter},
            "member_mega_active": True,
            "conditions": {**norm_conds, "terrain": tr},
        })
    return extras


def _unmega_eff(member: dict[str, Any], eff: dict[str, Any], dex_fn: Callable) -> dict[str, Any]:
    base_name = eff.get("base_name") or member.get("species")
    base_facts = eff.get("base_facts") or _dex_facts(base_name, dex_fn)
    base_ab = eff.get("base_ability") or member.get("ability")
    if base_ab not in (base_facts.get("abilities") or []):
        base_ab = (base_facts.get("abilities") or [base_ab])[0]
    return {
        "name": base_name,
        "ability": base_ab,
        "base_ability": base_ab,
        "mega_ability": None,
        "is_mega": False,
        "facts": base_facts,
        "base_facts": base_facts,
        "base_name": base_name,
    }


def _select_nature_candidates(
    member: dict[str, Any],
    eff: dict[str, Any],
    cur_nature: str,
    meta_natures: dict[str, float] | set[str],
    trick_room: bool,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Select up to `limit` meta-observed alternative natures with explicit opportunity cost."""
    if not meta_natures:
        return []
    dist = meta_natures if isinstance(meta_natures, dict) else {n: None for n in meta_natures}
    # Sort by observed usage descending (or alphabetical when pct unknown)
    ordered = sorted(
        [(n, dist.get(n)) for n in dist if n != cur_nature and n in NATURE_MOD],
        key=lambda x: (-(float(x[1]) if x[1] is not None else -1.0), x[0]),
    )
    if trick_room:
        # Prioritize -Speed natures under Trick Room so slow builds surface first
        ordered.sort(key=lambda x: (0 if NATURE_MOD[x[0]][1] == "spe" else 1,
                                    -(float(x[1]) if x[1] is not None else -1.0), x[0]))
    out: list[dict[str, Any]] = []
    for nat, pct in ordered[:limit]:
        plus, minus = NATURE_MOD[nat]
        out.append({
            "nature": nat,
            "plus_stat": plus,
            "penalty_stat": minus,
            "meta_pct": pct,
            "opportunity_cost": (
                f"+10% {plus} / -10% {minus} (whole-spread commitment; inspect lost_* entries in flip_ledger)"
                if plus and minus else "neutral nature (no +10%/-10% stat shift)"
            ),
        })
    return out


# --------------------------------------------------------------------------- #
# Main public entry point
# --------------------------------------------------------------------------- #

def scan_frontier(
    team: dict[str, Any],
    member_selector: str | int | None = None,
    *,
    fmt: str | None = None,
    opponent_pool: list[dict[str, Any]],
    pool_summary: dict[str, Any] | None = None,
    conditions: dict[str, Any] | None = None,
    ko_tier: str = "ohko",
    survive_hits: int = 1,
    probability: str = "guaranteed",
    speed_anchor: Any = None,
    scenarios: list[dict[str, Any]] | None = None,
    include_multi_scenarios: bool = False,
    include_nature_branches: bool = False,
    nature_dist_fn: Callable[[str, str], dict[str, float]] | None = None,
    locked: list[str] | None = None,
    dex_fn: Callable,
    move_fn: Callable,
    item_fn: Callable | None = None,
    damage_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    speed_batch_fn: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    all_opponent_moves: bool = False,
    preset: str | None = None,
) -> dict[str, Any]:
    """Run the 66-SP speed-conditioned decomposable Pareto frontier scan for one team member."""
    if preset is not None and preset not in ("all", "improve"):
        raise ValueError("preset must be 'all' or 'improve'")
    raw_fmt = fmt if fmt is not None else team.get("format") or "double"
    fmt_battle = str(raw_fmt).strip().lower()
    if fmt_battle not in ("single", "double"):
        raise ValueError("format must be 'single' or 'double'")
    if ko_tier not in ("ohko", "2hko"):
        raise ValueError("ko_tier must be 'ohko' or '2hko'")
    if type(survive_hits) is not int or survive_hits not in (1, 2):
        raise ValueError("survive_hits must be 1 or 2")
    if probability not in PROB_TARGETS:
        raise ValueError(f"unsupported probability: {probability}")

    pokemon_list = list(team.get("pokemon") or [])
    if not pokemon_list:
        raise ValueError("team.pokemon is empty")

    # Resolve target member by zero-based index or actual/registration name
    member = None
    member_slot = 0
    member_eff = None
    if member_selector is None:
        member = pokemon_list[0]
        member_slot = 0
        member_eff = _effective_form(member, dex_fn, item_fn)
    elif isinstance(member_selector, int) and not isinstance(member_selector, bool):
        if not 0 <= member_selector < len(pokemon_list):
            raise ValueError(f"member slot {member_selector} out of range")
        member = pokemon_list[member_selector]
        member_slot = member_selector
        member_eff = _effective_form(member, dex_fn, item_fn)
    else:
        sel = str(member_selector).strip().casefold()
        for idx, m in enumerate(pokemon_list):
            eff = _effective_form(m, dex_fn, item_fn)
            if (eff["name"] or "").casefold() == sel or (m.get("species") or "").casefold() == sel:
                member, member_slot, member_eff = m, idx, eff
                break
        if member is None:
            raise ValueError(f"member {member_selector!r} not found on team")
    assert member is not None and member_eff is not None

    norm_conds = validate_frontier_conditions(conditions, fmt_battle, path="conditions")

    # Validate explicit scenarios up front before running any damage evaluations
    validated_explicit_scenarios: list[dict[str, Any]] = []
    if scenarios is not None:
        if not isinstance(scenarios, list):
            raise ValueError("scenarios must be a list")
        for i, raw_sc in enumerate(scenarios):
            if not isinstance(raw_sc, dict):
                raise ValueError(f"scenarios[{i}] must be a JSON object")
            mega_flag = raw_sc.get("member_mega_active", True)
            if mega_flag is not None and type(mega_flag) is not bool:
                raise ValueError(f"scenarios[{i}].member_mega_active must be a boolean")
            sc_id = str(raw_sc.get("id") or f"scenario_{i + 1}")
            sc_conds = _merge_scenario_conditions(
                norm_conds, raw_sc.get("conditions"), fmt_battle, path=f"scenarios[{i}].conditions",
            )
            validated_explicit_scenarios.append({
                "id": sc_id,
                "label": str(raw_sc.get("label") or sc_id),
                "kind": str(raw_sc.get("kind") or "explicit"),
                "params": dict(raw_sc["params"]) if isinstance(raw_sc.get("params"), dict) else {},
                "member_mega_active": True if mega_flag is None else mega_flag,
                "conditions": sc_conds,
            })

    cur_nature = member.get("nature") or "Hardy"
    base_sps = _spread_tuple(member.get("spread"))
    mc_conf, mc_note = _member_completeness(member)

    # Primary scenario evaluation + exact decomposable Pareto scan
    primary_sc = _evaluate_scenario_data(
        member, member_eff, cur_nature, opponent_pool, norm_conds,
        ko_tier=ko_tier, survive_hits=survive_hits, probability=probability,
        dex_fn=dex_fn, move_fn=move_fn, item_fn=item_fn,
        damage_batch_fn=damage_batch_fn, speed_batch_fn=speed_batch_fn,
        all_opponent_moves=all_opponent_moves,
    )
    anchor_e, anchor_info = _resolve_speed_anchor(speed_anchor, primary_sc, base_sps[5])
    solved = solve_decomposable_frontier(
        sp_cap=SP_CAP,
        total_cap=SP_TOTAL_CAP,
        baseline_sps=base_sps,
        phys_def_reqs=primary_sc["phys_def_reqs"],
        spec_def_reqs=primary_sc["spec_def_reqs"],
        offense_reqs=primary_sc["offense_reqs"],
        speed_masks=primary_sc["speed_masks"],
        speed_coupled_def_reqs=primary_sc["speed_coupled_def_reqs"],
        speed_coupled_off_reqs=primary_sc["speed_coupled_off_reqs"],
        anchor_e=anchor_e,
    )
    base_species = _species_summary(
        solved["baseline"]["def_mask"],
        solved["baseline"]["off_mask"],
        solved["baseline"]["spe_mask"],
        primary_sc,
    )
    base_coupled = _action_coupled_summary(
        solved["baseline"]["def_mask"],
        solved["baseline"]["off_mask"],
        solved["baseline"]["spe_mask"],
        primary_sc,
    )

    # Parallel scenarios (explicit + auto-detected dual-Mega / self-weather / self-terrain)
    extra_defs: list[dict[str, Any]] = []
    if include_multi_scenarios:
        extra_defs.extend(_auto_extra_scenarios(team, member, member_eff, norm_conds,
                                                dex_fn=dex_fn, item_fn=item_fn))
    extra_defs.extend(validated_explicit_scenarios)

    # Deduplicate extra scenarios by (id)
    dedup_extras: list[dict[str, Any]] = []
    seen_ids: set[str] = {"primary"}
    for ed in extra_defs:
        if ed["id"] not in seen_ids:
            seen_ids.add(ed["id"])
            dedup_extras.append(ed)

    extra_evaluated: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for ed in dedup_extras:
        sc_eff = member_eff if ed.get("member_mega_active", True) else _unmega_eff(member, member_eff, dex_fn)
        sc_data = _evaluate_scenario_data(
            member, sc_eff, cur_nature, opponent_pool, ed["conditions"],
            ko_tier=ko_tier, survive_hits=survive_hits, probability=probability,
            dex_fn=dex_fn, move_fn=move_fn, item_fn=item_fn,
            damage_batch_fn=damage_batch_fn, speed_batch_fn=speed_batch_fn,
            all_opponent_moves=all_opponent_moves,
        )
        extra_evaluated.append((ed, sc_data))

    def _format_candidate(pt: dict[str, Any], sc_data: dict[str, Any], cand_nature: str,
                          *, include_scenarios: bool) -> dict[str, Any]:
        sps_t = pt["spread_tuple"]
        ledger = build_flip_ledger(
            base_sps, primary_sc, sps_t, sc_data,
            damage_batch_fn=damage_batch_fn,
        )
        cand_species = _species_summary(pt["def_mask"], pt["off_mask"], pt["spe_mask"], sc_data)
        cand_coupled = _action_coupled_summary(pt["def_mask"], pt["off_mask"], pt["spe_mask"], sc_data)
        # Always judge strict zero-regression dominance against the PRIMARY (original nature) baseline,
        # never against an alternate nature's own base_sps mask.
        base_pt = solved["baseline"]
        preserves_primary = (
            (pt["def_mask"] & base_pt["def_mask"]) == base_pt["def_mask"]
            and (pt["off_mask"] & base_pt["off_mask"]) == base_pt["off_mask"]
            and (pt["spe_mask"] & base_pt["spe_mask"]) == base_pt["spe_mask"]
        )
        strict_dom = bool(
            preserves_primary
            and (
                pt["survive_count"] > base_pt["survive_count"]
                or pt["ko_count"] > base_pt["ko_count"]
                or pt["outspeed_count"] > base_pt["outspeed_count"]
                or pt["total_sp"] < base_pt["total_sp"]
            )
        )
        labels = list(pt.get("labels") or [])
        if strict_dom and "strict_improve" not in labels:
            labels = ["strict_improve", *labels]
        elif not strict_dom and "strict_improve" in labels:
            labels = [lb for lb in labels if lb != "strict_improve"]
        out: dict[str, Any] = {
            "labels": labels,
            "strict_dominating_baseline": strict_dom,
            "spread": pt["spread"],
            "total_sp": pt["total_sp"],
            "nature": cand_nature,
            "speed": sc_data["my_speeds"][sps_t[5]],
            "survive_count": pt["survive_count"],
            "survive_total": len(sc_data["ordered_def_items"]),
            "ko_count": pt["ko_count"],
            "ko_total": len(sc_data["opp_off_items"]),
            "outspeed_count": pt["outspeed_count"],
            "outspeed_total": len(sc_data["opponent_pool"]),
            "deltas": {
                "survive": pt["survive_count"] - solved["baseline"]["survive_count"],
                "ko": pt["ko_count"] - solved["baseline"]["ko_count"],
                "outspeed": pt["outspeed_count"] - solved["baseline"]["outspeed_count"],
                "total_sp": pt["total_sp"] - solved["baseline"]["total_sp"],
            },
            "species_summary": cand_species,
            "species_deltas": {
                "survive": cand_species["survive_count"] - base_species["survive_count"],
                "ko": cand_species["ko_count"] - base_species["ko_count"],
                "outspeed": cand_species["outspeed_count"] - base_species["outspeed_count"],
            },
            "action_coupled": cand_coupled,
            "action_coupled_deltas": {
                "first_strike_ko": cand_coupled["first_strike_ko_count"] - base_coupled["first_strike_ko_count"],
                "slower_exposure": cand_coupled["slower_exposure_count"] - base_coupled["slower_exposure_count"],
                "slower_survive": cand_coupled["slower_survive_count"] - base_coupled["slower_survive_count"],
            },
            "flip_ledger": ledger,
        }
        if include_scenarios and extra_evaluated:
            sc_results = []
            for ed, e_sc in extra_evaluated:
                bd, bo, bs = _eval_point_on_scenario(base_sps, e_sc)
                ad, ao, as_ = _eval_point_on_scenario(sps_t, e_sc)
                eb_sp = _species_summary(bd, bo, bs, e_sc)
                ea_sp = _species_summary(ad, ao, as_, e_sc)
                sc_results.append({
                    "scenario_id": ed["id"],
                    "label": ed["label"],
                    "kind": ed["kind"],
                    "params": ed.get("params") or {},
                    "member_form": e_sc["calc_member"]["species"],
                    "speed": e_sc["my_speeds"][sps_t[5]],
                    "survive_count": ad.bit_count(),
                    "survive_total": len(e_sc["ordered_def_items"]),
                    "ko_count": ao.bit_count(),
                    "ko_total": len(e_sc["opp_off_items"]),
                    "outspeed_count": as_.bit_count(),
                    "outspeed_total": len(e_sc["opponent_pool"]),
                    "deltas": {
                        "survive": ad.bit_count() - bd.bit_count(),
                        "ko": ao.bit_count() - bo.bit_count(),
                        "outspeed": as_.bit_count() - bs.bit_count(),
                    },
                    "species_summary": ea_sp,
                    "species_deltas": {
                        "survive": ea_sp["survive_count"] - eb_sp["survive_count"],
                        "ko": ea_sp["ko_count"] - eb_sp["ko_count"],
                        "outspeed": ea_sp["outspeed_count"] - eb_sp["outspeed_count"],
                    },
                })
            out["scenario_results"] = sc_results
        return out

    raw_reps = solved["representatives"]
    if preset == "improve":
        raw_reps = [pt for pt in raw_reps if pt.get("strict_dominating_baseline")]
    representatives = [
        _format_candidate(pt, primary_sc, cur_nature, include_scenarios=True)
        for pt in raw_reps
    ]
    frontier_points = [
        {
            "spread": pt["spread"],
            "total_sp": pt["total_sp"],
            "speed": primary_sc["my_speeds"][pt["spread_tuple"][5]],
            "survive_count": pt["survive_count"],
            "ko_count": pt["ko_count"],
            "outspeed_count": pt["outspeed_count"],
        }
        for pt in solved["frontier"]
    ]

    # Optional nature branches (strictly subsidiary, explicit opportunity cost, flips vs original baseline)
    nature_branches: list[dict[str, Any]] = []
    locked_set = set(locked or [])
    is_locked = member_eff["name"] in locked_set or (member.get("species") or "") in locked_set
    if include_nature_branches and not is_locked and nature_dist_fn is not None:
        meta_nats = nature_dist_fn(member_eff["name"], fmt_battle) or {}
        if not meta_nats and member_eff.get("base_name") and member_eff["base_name"] != member_eff["name"]:
            meta_nats = nature_dist_fn(member_eff["base_name"], fmt_battle) or {}
        cand_nats = _select_nature_candidates(member, member_eff, cur_nature, meta_nats, norm_conds["trick_room"])
        for cn in cand_nats:
            n_sc = _evaluate_scenario_data(
                member, member_eff, cn["nature"], opponent_pool, norm_conds,
                ko_tier=ko_tier, survive_hits=survive_hits, probability=probability,
                dex_fn=dex_fn, move_fn=move_fn, item_fn=item_fn,
                damage_batch_fn=damage_batch_fn, speed_batch_fn=speed_batch_fn,
                all_opponent_moves=all_opponent_moves,
            )
            n_anchor_e, _ = _resolve_speed_anchor(speed_anchor, n_sc, base_sps[5])
            n_solved = solve_decomposable_frontier(
                sp_cap=SP_CAP, total_cap=SP_TOTAL_CAP, baseline_sps=base_sps,
                phys_def_reqs=n_sc["phys_def_reqs"], spec_def_reqs=n_sc["spec_def_reqs"],
                offense_reqs=n_sc["offense_reqs"], speed_masks=n_sc["speed_masks"],
                speed_coupled_def_reqs=n_sc["speed_coupled_def_reqs"],
                speed_coupled_off_reqs=n_sc["speed_coupled_off_reqs"],
                anchor_e=n_anchor_e,
            )
            formatted_branch = [
                _format_candidate(pt, n_sc, cn["nature"], include_scenarios=False)
                for pt in n_solved["representatives"]
            ]
            if preset == "improve":
                formatted_branch = [r for r in formatted_branch if r.get("strict_dominating_baseline")]
            branch_reps = formatted_branch[:3]
            if preset == "improve" and not branch_reps:
                continue
            nature_branches.append({
                **cn,
                "frontier_count": len(n_solved["frontier"]),
                "representatives": branch_reps,
            })

    scenario_meta = [{
        "id": "primary",
        "label": f"Primary ({member_eff['name']})",
        "kind": "primary",
        "params": {"member_form": member_eff["name"]},
        "member_form": member_eff["name"],
        "conditions": norm_conds,
        "baseline": {
            "survive_count": solved["baseline"]["survive_count"],
            "survive_total": len(primary_sc["ordered_def_items"]),
            "ko_count": solved["baseline"]["ko_count"],
            "ko_total": len(primary_sc["opp_off_items"]),
            "outspeed_count": solved["baseline"]["outspeed_count"],
            "outspeed_total": len(primary_sc["opponent_pool"]),
            "speed": primary_sc["my_speeds"][base_sps[5]],
            "species_summary": base_species,
        },
    }]
    for ed, e_sc in extra_evaluated:
        bd, bo, bs = _eval_point_on_scenario(base_sps, e_sc)
        scenario_meta.append({
            "id": ed["id"],
            "label": ed["label"],
            "kind": ed["kind"],
            "params": ed.get("params") or {},
            "member_form": e_sc["calc_member"]["species"],
            "conditions": ed["conditions"],
            "baseline": {
                "survive_count": bd.bit_count(),
                "survive_total": len(e_sc["ordered_def_items"]),
                "ko_count": bo.bit_count(),
                "ko_total": len(e_sc["opp_off_items"]),
                "outspeed_count": bs.bit_count(),
                "outspeed_total": len(e_sc["opponent_pool"]),
                "speed": e_sc["my_speeds"][base_sps[5]],
                "species_summary": _species_summary(bd, bo, bs, e_sc),
            },
        })

    v_min, v_max = _species_variant_span(opponent_pool)
    resolved_pool_summary = pool_summary or {
        "source": "custom",
        "variants_evaluated": len(opponent_pool),
        "skipped_variants": 0,
        "species_count": len({o.get("species") or o["run_form"] for o in opponent_pool}),
        "variants_per_species_min": v_min,
        "variants_per_species_max": v_max,
    }

    note_codes = ["exact_66sp_pareto", "flip_ledger_raw_caveats"]
    notes = [
        "Exact 66-SP Pareto frontier via endpoint pruning and speed-conditioned axis decomposition (handling Body Press and speed-coupled moves in both defending and attacking directions); no composite score or single optimal spread is emitted.",
        "Primary counts are per retained opponent variant (survive checks per variant x defensive axis); species_summary gives the species-level all-retained-variant floor.",
        "Every flip_ledger entry binds concrete opponent builds, moves, directional conditions, and raw-damage caveats (Focus Sash, Sturdy, Multiscale, Disguise remain unsimulated battle qualifications).",
    ]
    if not all_opponent_moves:
        note_codes.append("defense_hardest_at_0sp")
        notes.append("Default defense mode selects the most threatening physical and special move per opponent variant at 0 Def/SpD SP (keeping speed-coupled opponent moves separately); pass all_opponent_moves=true to evaluate every opponent move.")
    if norm_conds["trick_room"]:
        note_codes.append("trick_room_order_inverted")
        notes.append("Trick Room active: equal-priority action order reverses (slower acts first) without modifying numeric Speed stats.")
    if nature_branches:
        note_codes.append("nature_branches_subsidiary")
        notes.append("Nature branches are subsidiary opportunity-cost options; review lost_* entries in each branch's flip_ledger before adopting.")
    if resolved_pool_summary.get("species_only_fallback_count"):
        note_codes.append("species_only_cache_fallback")
        notes.append("Species-only opponent entries were expanded from retained builds in opponent_cache (exact battle-form first, canonical species fallback when absent; source=opponent_cache_fallback).")
    skipped_uncached = resolved_pool_summary.get("skipped_uncached_species")
    if isinstance(skipped_uncached, list) and skipped_uncached:
        note_codes.append("field_pool_uncached_species_skipped")
        eval_n = resolved_pool_summary.get("evaluated_opponents")
        if eval_n is None:
            eval_n = int(resolved_pool_summary.get("explicit_complete_count", 0)) + int(
                resolved_pool_summary.get("species_only_fallback_count", 0)
            )
        req_n = resolved_pool_summary.get("requested_opponents") or resolved_pool_summary.get("top_k") or (
            eval_n + len(skipped_uncached)
        )
        notes.append(
            f"Omitted {len(skipped_uncached)} uncached species-only field-pool opponent(s) with no retained build "
            f"in opponent_cache ({', '.join(skipped_uncached)}); actual coverage: {eval_n}/{req_n} bucket entries "
            f"({resolved_pool_summary.get('species_count', 0)} species / {resolved_pool_summary.get('variants_evaluated', 0)} variants)."
        )
    if primary_sc["pruning_stats"].get("skipped_offense_hp_moves"):
        note_codes.append("offense_hp_moves_skipped")
        notes.append("HP-dependent offensive moves (e.g. Final Gambit / Super Fang / Ruination) are excluded from the decoupled offense axis.")
    if mc_note:
        notes.append(mc_note)

    return {
        "kind": "tune_frontier",
        "format": fmt_battle,
        "member": {
            "slot": member_slot,
            "species": member.get("species"),
            "run_form": member_eff["name"],
            "ability": member_eff["ability"],
            "item": member.get("item"),
            "nature": cur_nature,
            "moves": list(member.get("moves") or []),
            "spread": _tuple_to_spread(base_sps),
            "total_sp": sum(base_sps),
        },
        "objective": {
            "ko_tier": ko_tier,
            "survive_hits": survive_hits,
            "probability": probability,
            "speed_anchor": anchor_info,
            "counting_basis": {
                "primary_unit": "retained_variant_checks",
                "survive_unit": "retained_variant_x_move" if all_opponent_moves else "retained_variant_x_axis_move",
                "ko_unit": "retained_variant",
                "speed_unit": "retained_variant",
                "defense_move_selection": "all_moves" if all_opponent_moves else "hardest_at_0sp_per_axis",
                "species_floor_unit": "species_all_retained_variants",
            },
        },
        "conditions": norm_conds,
        "pool_summary": resolved_pool_summary,
        "pruning_stats": primary_sc["pruning_stats"],
        "confidence": mc_conf,
        "baseline": {
            "spread": solved["baseline"]["spread"],
            "total_sp": solved["baseline"]["total_sp"],
            "nature": cur_nature,
            "speed": primary_sc["my_speeds"][base_sps[5]],
            "survive_count": solved["baseline"]["survive_count"],
            "survive_total": len(primary_sc["ordered_def_items"]),
            "ko_count": solved["baseline"]["ko_count"],
            "ko_total": len(primary_sc["opp_off_items"]),
            "outspeed_count": solved["baseline"]["outspeed_count"],
            "outspeed_total": len(primary_sc["opponent_pool"]),
            "species_summary": base_species,
            "action_coupled": base_coupled,
            "strict_improvement_count": int(solved.get("strict_improvement_count", 0)),
        },
        "representatives": representatives,
        "frontier_points": frontier_points,
        "scenarios": scenario_meta,
        "nature_branches": nature_branches,
        "note_codes": note_codes,
        "notes": notes,
    }


def _fmt_spread(sp: dict[str, int]) -> str:
    parts = [f"{k.upper()} {sp.get(k, 0)}" for k in STATS_ORDER if sp.get(k, 0)]
    return " / ".join(parts) if parts else "0 SP"


def format_frontier_md(doc: dict[str, Any]) -> str:
    m = doc["member"]
    b = doc["baseline"]
    ps = doc["pruning_stats"]
    ko_label = doc["objective"]["ko_tier"].upper()
    sp_lbl = i18n.t("tn_frontier_speed")
    sv_lbl = i18n.t("tn_frontier_survive")
    af_lbl = i18n.t("tn_frontier_act_first")
    bs = b.get("species_summary")
    bs_tail = (
        f" | {i18n.t('tn_frontier_species', s=bs['survive_count'], st=bs['survive_total'], k=bs['ko_count'], kt=bs['ko_total'], f=bs['outspeed_count'], ft=bs['outspeed_total'])}"
        if isinstance(bs, dict) else ""
    )
    lines = [
        f"# {i18n.t('tn_frontier_title', member=m['run_form'], fmt=doc['format'])}",
        "",
        f"- **{i18n.t('tn_frontier_baseline')}**: {m['nature']} ({_fmt_spread(b['spread'])}, {b['total_sp']}/66 SP, {sp_lbl} {b['speed']}) "
        f"— {sv_lbl} {b['survive_count']}/{b['survive_total']} · {ko_label} {b['ko_count']}/{b['ko_total']} · "
        f"{af_lbl} {b['outspeed_count']}/{b['outspeed_total']}{bs_tail}",
        f"- **{i18n.t('tn_frontier_pruning')}**: "
        + i18n.t(
            "tn_frontier_pruning_detail",
            dp=ps["defense_checks_pruned"], dt=ps["defense_checks_total"],
            op=ps["offense_checks_pruned"], ot=ps["offense_checks_total"],
            calls=ps["engine_damage_calls"], naive=ps["naive_full_sweep_calls"],
        ),
        f"- {i18n.t('tn_frontier_unit', variants=doc['pool_summary'].get('variants_evaluated', 0), species=doc['pool_summary'].get('species_count', 0))}",
    ]
    skipped_uncached = doc["pool_summary"].get("skipped_uncached_species")
    if isinstance(skipped_uncached, list) and skipped_uncached:
        eval_n = doc["pool_summary"].get("evaluated_opponents")
        if eval_n is None:
            eval_n = int(doc["pool_summary"].get("explicit_complete_count", 0)) + int(
                doc["pool_summary"].get("species_only_fallback_count", 0)
            )
        req_n = doc["pool_summary"].get("requested_opponents") or doc["pool_summary"].get("top_k") or (
            eval_n + len(skipped_uncached)
        )
        lines.append(
            f"- {i18n.t('tn_frontier_skipped_uncached', count=len(skipped_uncached), names=', '.join(skipped_uncached), covered=eval_n, requested=req_n, species=doc['pool_summary'].get('species_count', 0), variants=doc['pool_summary'].get('variants_evaluated', 0))}"
        )
    if doc["conditions"].get("trick_room"):
        lines.append(f"- **{i18n.t('tn_frontier_trick_room')}**")

    lines.append(f"\n## {i18n.t('tn_frontier_reps')} ({len(doc['representatives'])})")
    for rep in doc["representatives"]:
        labels = ", ".join(rep.get("labels") or ["frontier"])
        d = rep["deltas"]
        rs = rep.get("species_summary")
        rs_tail = (
            f" | {i18n.t('tn_frontier_species', s=rs['survive_count'], st=rs['survive_total'], k=rs['ko_count'], kt=rs['ko_total'], f=rs['outspeed_count'], ft=rs['outspeed_total'])}"
            if isinstance(rs, dict) else ""
        )
        lines.append(
            f"- **[{labels}]** {_fmt_spread(rep['spread'])} ({rep['total_sp']}/66 SP, {sp_lbl} {rep['speed']}) — "
            f"{sv_lbl} {rep['survive_count']}/{rep['survive_total']} ({d['survive']:+d}), "
            f"{ko_label} {rep['ko_count']}/{rep['ko_total']} ({d['ko']:+d}), "
            f"{af_lbl} {rep['outspeed_count']}/{rep['outspeed_total']} ({d['outspeed']:+d}){rs_tail}"
        )
        fl = rep["flip_ledger"]
        for key, tag_key in (
            ("gained_survive", "tn_frontier_tag_gained_survive"),
            ("lost_survive", "tn_frontier_tag_lost_survive"),
            ("gained_ko", "tn_frontier_tag_gained_ko"),
            ("lost_ko", "tn_frontier_tag_lost_ko"),
            ("gained_first_action", "tn_frontier_tag_gained_first"),
            ("lost_first_action", "tn_frontier_tag_lost_first"),
            ("speed_ties", "tn_frontier_tag_speed_ties"),
        ):
            items = fl.get(key) or []
            if items:
                brief = ", ".join(
                    f"{x['opponent']} ({x['move']})" if "move" in x else f"{x['opponent']} ({x['opponent_speed']})"
                    for x in items[:5]
                )
                more = f" (+{len(items) - 5})" if len(items) > 5 else ""
                lines.append(f"  · {i18n.t(tag_key)} [{len(items)}]: {brief}{more}")

    if doc.get("nature_branches"):
        lines.append(f"\n## {i18n.t('tn_frontier_natures')}")
        for nb in doc["nature_branches"]:
            lines.append(
                f"- **{nb['nature']}** ({nb['opportunity_cost']}) — "
                f"{i18n.t('tn_frontier_points', n=nb['frontier_count'])}"
            )
    if doc.get("notes"):
        lines.append("\n## " + i18n.t("notes"))
        lines += [f"- {n}" for n in doc["notes"]]
    return "\n".join(lines)
