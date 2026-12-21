"""Pure single-frame calculation request/result contracts and caliber rules.

Zero I/O, zero runtime/engine imports, zero credential or replay dependencies.
Shared across skills, Bridge, and replay adapters to guarantee:
  - explicit per-profile assumption alignment (e.g. switch_in_drops, Slow Start);
  - single-source translation from live/replay single-frame requests to NCP payloads;
  - strict separation of single-frame damage rolls, current-HP KO, and multi-turn recovery KO
    so a single card never silently mixes disagreeing engines or silently falls back on error.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from . import ENGINE_STATS, LEGACY_STATS, STAT_KEYS, canonical_spread

ENGINE_NCP = "ncp-vgc-calc"
ENGINE_SHOWDOWN = "pokemon-showdown-champions"
ENGINE_SMOGON = "smogon/damage-calc"

CALC_PROFILES: tuple[str, ...] = ("standalone", "static_check", "scenario", "replay_live")

_PROFILE_DEFAULTS: dict[str, dict[str, Any]] = {
    "standalone": {
        "switch_in_drops": True,
        "slow_start_active_default": True,
        "single_target_override": False,
        "recovery_aware_ko": True,
    },
    "static_check": {
        "switch_in_drops": False,
        "slow_start_active_default": True,
        "single_target_override": False,
        "recovery_aware_ko": True,
    },
    "scenario": {
        "switch_in_drops": False,
        "slow_start_active_default": True,
        "single_target_override": False,
        "recovery_aware_ko": True,
    },
    "replay_live": {
        "switch_in_drops": False,
        "slow_start_active_default": False,
        "single_target_override": "when_single_target_alive",
        "recovery_aware_ko": True,
    },
}

# Partner abilities that NCP's side/field flags represent natively.
ATTACKER_PARTNER_SIDE_FLAGS: dict[str, str] = {
    "Steely Spirit": "steely_spirit",
    "Battery": "battery",
    "Power Spot": "power_spot",
}
DEFENDER_PARTNER_SIDE_FLAGS: dict[str, str] = {
    "Friend Guard": "friend_guard",
}
RUIN_PARTNER_FIELD_FLAGS: dict[str, str] = {
    "Beads of Ruin": "beadsOfRuin",
    "Sword of Ruin": "swordOfRuin",
    "Tablets of Ruin": "tabletsOfRuin",
    "Vessel of Ruin": "vesselOfRuin",
}
NCP_MAPPED_PARTNER_ABILITIES: frozenset[str] = frozenset(
    (*ATTACKER_PARTNER_SIDE_FLAGS, *DEFENDER_PARTNER_SIDE_FLAGS, *RUIN_PARTNER_FIELD_FLAGS)
)
SHOWDOWN_ONLY_PARTNER_ABILITIES: frozenset[str] = frozenset({
    "Fairy Aura",
    "Dark Aura",
    "Aura Break",
    "Neutralizing Gas",
    "Flower Gift",
})

# Volatiles that affect single-frame damage rolls and are NOT representable in NCP's stateless payload.
SHOWDOWN_ONLY_DAMAGE_VOLATILES: frozenset[str] = frozenset({
    "type_changed",
    "transformed",
    "smack_down",
    "roost",
    "magnet_rise",
    "ingrain",
    "commanded",
    "commanding",
    "tar_shot",
    "glaive_rush",
    "electrify",
    "foresight",
    "miracle_eye",
    "focus_energy",
    "laser_focus",
    "defense_curl",
    "minimized",
    "stockpile",
    "aqua_ring",
    "salt_cure",
    "leech_seed",
    "endure",
})


def default_profile_assumptions(profile: str) -> dict[str, Any]:
    """Return explicit default assumptions for a calculation profile."""
    if profile not in _PROFILE_DEFAULTS:
        raise ValueError(f"unknown calc profile {profile!r}; expected one of {CALC_PROFILES}")
    return dict(_PROFILE_DEFAULTS[profile])


def stat_hp_table(base_hp: int) -> list[int]:
    """Exact Champions Level-50 HP for SP 0..32 (Shedinja base_hp==1 -> 1)."""
    if base_hp == 1:
        return [1] * 33
    base_val = ((2 * base_hp + 31) // 2) + 60
    return [base_val + sp for sp in range(33)]


def stat_other_table(base_stat: int, nature_mult: float = 1.0) -> list[int]:
    """Exact Champions Level-50 non-HP stat for SP 0..32 under nature_mult (0.9 / 1.0 / 1.1)."""
    base_val = ((2 * base_stat + 31) // 2) + 5
    if nature_mult > 1.0:
        return [((base_val + sp) * 110) // 100 for sp in range(33)]
    if nature_mult < 1.0:
        return [((base_val + sp) * 90) // 100 for sp in range(33)]
    return [base_val + sp for sp in range(33)]


def normalize_single_frame_request(
    req: Mapping[str, Any],
    *,
    profile: str = "static_check",
) -> dict[str, Any]:
    """Normalize a single-frame calc request with explicit profile defaults and canonical SP keys."""
    assumptions = default_profile_assumptions(profile)
    out = deepcopy(dict(req))
    out.setdefault("switch_in_drops", bool(assumptions["switch_in_drops"]))
    for role in ("attacker", "defender"):
        mon = out.get(role)
        if not isinstance(mon, dict):
            continue
        if isinstance(mon.get("sps"), dict):
            mon["sps"] = canonical_spread(mon["sps"])
        if isinstance(mon.get("spread"), dict):
            mon["spread"] = canonical_spread(mon["spread"])
        if mon.get("ability") == "Slow Start" and "abilityOn" not in mon:
            vols = mon.get("volatiles") if isinstance(mon.get("volatiles"), dict) else {}
            if "slow_start" in vols:
                ss = vols["slow_start"]
                mon["abilityOn"] = bool(ss > 0) if isinstance(ss, (int, float)) else bool(ss)
            else:
                mon["abilityOn"] = bool(assumptions["slow_start_active_default"])
    return out


def classify_single_frame_scope(
    req: Mapping[str, Any],
    *,
    partner_damage_abilities: frozenset[str] = frozenset(),
) -> tuple[str, tuple[str, ...]]:
    """Classify whether a single-frame request stays within NCP's authoritative scope or requires Showdown live state.

    Returns ``("ncp_single_frame", ())`` when NCP's stateless payload represents all active combat
    factors cleanly, or ``("showdown_live_state", reasons)`` when live battle state exceeds NCP's
    single-frame contract (e.g., partner Fairy Aura, Rage Fist timesAttacked, typeChanged, broken Disguise).
    """
    reasons: list[str] = []
    for role in ("attacker", "defender"):
        mon = req.get(role)
        if not isinstance(mon, Mapping):
            continue
        if int(mon.get("timesAttacked") or 0) > 0:
            reasons.append(f"{role}.timesAttacked")
        if bool(mon.get("disguiseBroken")):
            reasons.append(f"{role}.disguiseBroken")
        if mon.get("typeChanged"):
            reasons.append(f"{role}.typeChanged")
        if bool(mon.get("abilitySuppressed")) and str(mon.get("ability") or ""):
            reasons.append(f"{role}.abilitySuppressed")
        vols = mon.get("volatiles")
        if isinstance(vols, Mapping):
            for v_key, v_val in vols.items():
                if not v_val:
                    continue
                vk = str(v_key)
                if vk in SHOWDOWN_ONLY_DAMAGE_VOLATILES:
                    reasons.append(f"{role}.volatile:{vk}")

    unmapped_partner_abilities = SHOWDOWN_ONLY_PARTNER_ABILITIES | (
        set(partner_damage_abilities) - NCP_MAPPED_PARTNER_ABILITIES
    )
    for partner_key in ("attackerPartner", "defenderPartner"):
        partner = req.get(partner_key)
        if not isinstance(partner, Mapping):
            continue
        p_ab = str(partner.get("ability") or "")
        if not p_ab:
            continue
        if p_ab in unmapped_partner_abilities:
            reasons.append(f"{partner_key}.ability:{p_ab}")
        elif partner_key == "attackerPartner" and p_ab in DEFENDER_PARTNER_SIDE_FLAGS:
            # Friend Guard on attacker's partner doesn't affect attacker's outgoing damage.
            continue
        elif partner_key == "defenderPartner" and p_ab in ATTACKER_PARTNER_SIDE_FLAGS:
            # Offensive ally boosts on defender's partner don't affect incoming damage.
            continue

    if reasons:
        return "showdown_live_state", tuple(reasons)
    return "ncp_single_frame", ()


def to_ncp_calc_payload(
    req: Mapping[str, Any],
    *,
    entry_self_boost_abilities: frozenset[str] | Mapping[str, Any] = frozenset({"Special Order"}),
    partner_damage_abilities: frozenset[str] | None = None,
    switch_in_drops: bool | None = None,
) -> dict[str, Any]:
    """Translate a replay/unified single-frame calc request into an authoritative NCP payload.

    Preserves all NCP-representable live modifiers cleanly:
      - clears entry-only self-boost abilities (e.g. Special Order) when ``abilityOn is False``
        so live ``boosts`` are never double-counted;
      - folds ``isCrit`` and ``singleTarget`` into NCP's per-move override spec;
      - promotes ``attacker.volatiles`` ``helping_hand`` / ``charge`` to ``attackerSide`` flags;
      - promotes ``volatiles.slow_start`` when explicitly present on a Slow Start actor;
      - translates supported partner abilities (Friend Guard, Steely Spirit, Battery, Power Spot,
        and Ruin auras) into NCP side/field flags.
    """
    atk = deepcopy(dict(req["attacker"]))
    dfn = deepcopy(dict(req["defender"]))
    entry_ab_set = set(entry_self_boost_abilities)
    for mon in (atk, dfn):
        if isinstance(mon.get("sps"), dict):
            mon["sps"] = canonical_spread(mon["sps"])
        if mon.get("ability") in entry_ab_set and mon.get("abilityOn") is False:
            mon["ability"] = ""
        if mon.get("ability") == "Slow Start" and "abilityOn" not in mon:
            vols = mon.get("volatiles") if isinstance(mon.get("volatiles"), dict) else {}
            if "slow_start" in vols:
                ss = vols["slow_start"]
                mon["abilityOn"] = bool(ss > 0) if isinstance(ss, (int, float)) else bool(ss)

    mv = str(req["move"])
    move_spec: dict[str, Any] = {"name": mv}
    if req.get("singleTarget"):
        move_spec["isSpread"] = False
    if req.get("isCrit"):
        move_spec["isCrit"] = True
    if len(move_spec) > 1:
        other_moves = [
            m for m in (atk.get("moves") or [])
            if (m.get("name") if isinstance(m, dict) else m) != mv
        ]
        atk["moves"] = [move_spec, *other_moves[:3]]

    field = deepcopy(dict(req.get("field") or {}))
    atk_side = dict(field.get("attackerSide") or {})
    def_side = dict(field.get("defenderSide") or {})

    atk_vols = atk.get("volatiles") if isinstance(atk.get("volatiles"), dict) else {}
    if atk_vols.get("helping_hand") or atk_vols.get("helpingHand"):
        atk_side["helping_hand"] = True
    if atk_vols.get("charge"):
        atk_side["charge"] = True

    allowed_partner_abs = set(partner_damage_abilities) if partner_damage_abilities is not None else None
    atk_partner = req.get("attackerPartner")
    if isinstance(atk_partner, Mapping):
        p_ab = str(atk_partner.get("ability") or "")
        if p_ab in ATTACKER_PARTNER_SIDE_FLAGS and (allowed_partner_abs is None or p_ab in allowed_partner_abs):
            atk_side[ATTACKER_PARTNER_SIDE_FLAGS[p_ab]] = True
        if p_ab in RUIN_PARTNER_FIELD_FLAGS and (allowed_partner_abs is None or p_ab in allowed_partner_abs):
            field[RUIN_PARTNER_FIELD_FLAGS[p_ab]] = True

    def_partner = req.get("defenderPartner")
    if isinstance(def_partner, Mapping):
        p_ab = str(def_partner.get("ability") or "")
        if p_ab in DEFENDER_PARTNER_SIDE_FLAGS and (allowed_partner_abs is None or p_ab in allowed_partner_abs):
            def_side[DEFENDER_PARTNER_SIDE_FLAGS[p_ab]] = True
        if p_ab in RUIN_PARTNER_FIELD_FLAGS and (allowed_partner_abs is None or p_ab in allowed_partner_abs):
            field[RUIN_PARTNER_FIELD_FLAGS[p_ab]] = True

    field["attackerSide"] = atk_side
    field["defenderSide"] = def_side
    effective_drops = bool(req.get("switch_in_drops", False)) if switch_in_drops is None else bool(switch_in_drops)
    return {
        "attacker": atk,
        "defender": dfn,
        "move": mv,
        "switch_in_drops": effective_drops,
        "field": field,
    }


def normalize_ko_chance(raw_kc: Any) -> dict[str, Any] | None:
    """Normalize NCP or Showdown ``ko_chance`` dicts into the canonical Replay ``KoChanceDoc`` shape."""
    if not isinstance(raw_kc, Mapping):
        return None
    n_val = raw_kc.get("n")
    text = raw_kc.get("text")
    if n_val is None and not text:
        return None
    guaranteed = bool(raw_kc.get("guaranteed", False))
    chance_pct = raw_kc.get("chance_pct")
    if isinstance(chance_pct, (int, float)) and not isinstance(chance_pct, bool):
        chance: float | None = round(max(0.0, min(100.0, float(chance_pct))) / 100.0, 4)
    elif guaranteed:
        chance = 1.0
    elif isinstance(raw_kc.get("chance"), (int, float)) and not isinstance(raw_kc.get("chance"), bool):
        chance = round(float(raw_kc["chance"]), 4)
    else:
        chance = None
    return {
        "n": int(n_val) if isinstance(n_val, (int, float)) and not isinstance(n_val, bool) else None,
        "chance": chance,
        "guaranteed": guaranteed,
        "text": str(text) if text else None,
    }


def build_row_caliber(
    *,
    damage_engine: str,
    current_hp_ko_engine: str,
    ko_chance_engine: str | None,
    ko_chance_status: str,
    live_combat_scope: str,
    live_combat_reasons: tuple[str, ...] = (),
    ko_unavailable_reason: str | None = None,
) -> dict[str, Any]:
    """Construct explicit per-row engine/caliber disclosure with zero silent cross-engine mixing."""
    consistent = (
        damage_engine == current_hp_ko_engine
        and (ko_chance_engine is None or ko_chance_engine == damage_engine)
    )
    out: dict[str, Any] = {
        "damageEngine": damage_engine,
        "currentHpKoEngine": current_hp_ko_engine,
        "koChanceEngine": ko_chance_engine,
        "koChanceStatus": ko_chance_status,
        "caliberConsistent": consistent,
        "liveCombatScope": live_combat_scope,
    }
    if live_combat_reasons:
        out["liveCombatReasons"] = list(live_combat_reasons)
    if ko_unavailable_reason:
        out["koUnavailableReason"] = ko_unavailable_reason
    return out


__all__ = (
    "ATTACKER_PARTNER_SIDE_FLAGS",
    "CALC_PROFILES",
    "DEFENDER_PARTNER_SIDE_FLAGS",
    "ENGINE_NCP",
    "ENGINE_SHOWDOWN",
    "ENGINE_SMOGON",
    "ENGINE_STATS",
    "LEGACY_STATS",
    "NCP_MAPPED_PARTNER_ABILITIES",
    "RUIN_PARTNER_FIELD_FLAGS",
    "SHOWDOWN_ONLY_DAMAGE_VOLATILES",
    "SHOWDOWN_ONLY_PARTNER_ABILITIES",
    "STAT_KEYS",
    "build_row_caliber",
    "classify_single_frame_scope",
    "default_profile_assumptions",
    "normalize_ko_chance",
    "normalize_single_frame_request",
    "stat_hp_table",
    "stat_other_table",
    "to_ncp_calc_payload",
)
