"""GlobalStateAuditor — deterministic pure-function invariant auditor for Replay turns (§6.2).

Checks four invariant families over `(pre_state, turn, events, end_of_turn_hud, dex_mechanics)`:
  1. Lifecycle: condition end without start, end mismatch, timer mismatch / auto-expire.
  2. Causality: status damage without status, sandstorm damage without active unsuppressed sand
     (or against immune target), grassy heal without grounded grassy terrain, item triggered after
     consumed/knocked off, invalid status source against `dex_mechanics.json`, unknown damage/heal.
  3. Continuity: HP reading continuity gaps across events, endOfTurnHud HP/species/status/field
     mismatches.
  4. Legality: action on empty slot, action by fainted mon, duplicate active species on same side,
     duplicate direct move damage for non-multihit move on same target.

In Phase 1a, `GlobalStateAuditor` runs in read-only mode: it produces `TurnIntegrity` attached to
turn responses and session summaries without filtering inference channels yet. Client-submitted
`integrity` is merged strictly downgrade-only (`clean < healed < tainted`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .dex_runtime import DexRuntime
from .hp_reading import HpReading, parse_hp_reading
from .mechanics import DexMechanics

IntegrityStatus = Literal["clean", "healed", "tainted"]
_STATUS_RANK: dict[str, int] = {"clean": 0, "healed": 1, "tainted": 2}
_SAND_IMMUNE_TYPES = frozenset(("Rock", "Ground", "Steel"))


@dataclass(frozen=True)
class AuditFinding:
    code: str
    slots: tuple[str, ...] = ()
    event_index: int | None = None
    sticky: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "slots": list(self.slots),
            "sticky": bool(self.sticky),
        }
        if self.event_index is not None:
            out["eventIndex"] = int(self.event_index)
        if self.note:
            out["note"] = self.note[:300]
        return out


@dataclass(frozen=True)
class TurnIntegrity:
    status: IntegrityStatus
    findings: tuple[AuditFinding, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "findings": [f.to_dict() for f in self.findings],
        }


def _slot_side(slot: str) -> str:
    return "mine" if slot.startswith("mine_") else "foe"


def capture_pre_turn_audit_state(state: Any) -> dict[str, Any]:
    """Capture a lightweight immutable-equivalent dict of `ChampionsBattleState` before `apply_turn`."""
    def _snap_member(m: Any) -> dict[str, Any]:
        return {
            "index": m.index,
            "side": m.side,
            "registered_species": m.registered_species,
            "base_species": m.base_species,
            "battle_form": m.battle_form,
            "hp_reading": m.hp_reading.to_dict(),
            "current_hp": m.current_hp,
            "max_hp": m.max_hp,
            "status": m.status,
            "fainted": m.fainted,
            "active_slot": m.active_slot,
            "item": m.item if m.side == "mine" else m.confirmed_item,
            "ability": m.ability if m.side == "mine" else m.confirmed_ability,
            "item_gone": bool(m.item_consumed or m.item_knocked_off),
            "item_consumed_this_turn": None,
            "volatiles": dict(m.volatiles),
        }

    return {
        "format": state.format,
        "turn": state.turn,
        "weather": state.weather,
        "terrain": state.terrain,
        "trick_room": bool(state.trick_room),
        "gravity": bool(state.gravity),
        "magic_room": bool(state.magic_room),
        "wonder_room": bool(state.wonder_room),
        "side_conditions": {
            "mine": dict(state.side_conditions.get("mine") or {}),
            "foe": dict(state.side_conditions.get("foe") or {}),
        },
        "active": dict(state.active),
        "mine_team": [_snap_member(m) for m in state.mine_team],
        "foe_team": [_snap_member(m) for m in state.foe_team],
    }


def _find_shadow_member(team: list[dict[str, Any]], raw_species: str, dex: DexRuntime) -> dict[str, Any] | None:
    canon = dex.resolve_canonical("pokemon", raw_species, fuzzy=True) or raw_species
    base = dex.base_species_of(canon)
    for m in team:
        if m["battle_form"] == canon or m["registered_species"] == canon:
            return m
    for m in team:
        if m["base_species"] == base:
            return m
    return None


def _is_weather_suppressed(
    active: dict[str, int | None],
    teams: dict[str, list[dict[str, Any]]],
    mechanics: DexMechanics,
) -> bool:
    for slot, idx in active.items():
        if idx is None:
            continue
        m = teams[_slot_side(slot)][idx]
        if not m["fainted"] and (m.get("ability") or "") in mechanics.weather_suppress_abilities:
            return True
    return False


def _is_grounded(
    member: dict[str, Any],
    *,
    gravity: bool,
    dex: DexRuntime,
    mechanics: DexMechanics,
) -> bool:
    if gravity:
        return True
    vols = member.get("volatiles") or {}
    if vols.get("smackdown") or vols.get("ingrain"):
        return True
    if vols.get("magnetrise") or vols.get("telekinesis"):
        return False
    fact = dex.pokemon(member["battle_form"])
    types = set(fact.types) if fact else set()
    if "Flying" in types and not vols.get("roost"):
        return False
    ab = member.get("ability") or ""
    if ab in mechanics.ground_immune_abilities:
        return False
    it = "" if member.get("item_gone") else (member.get("item") or "")
    if it in mechanics.ground_immune_items:
        return False
    return True


def _hp_readings_gap(expected: HpReading, observed: HpReading) -> bool:
    if expected.kind == "exact" and observed.kind == "exact":
        return expected.current != observed.current
    if expected.kind == "percent" and observed.kind == "percent":
        if expected.percent is not None and observed.percent is not None:
            tol = max(expected.tolerance, observed.tolerance)
            return abs(expected.percent - observed.percent) > tol
    return False


def _parse_client_integrity(raw: dict[str, Any] | None) -> tuple[IntegrityStatus, list[AuditFinding]]:
    if not isinstance(raw, dict):
        return "clean", []
    raw_status = raw.get("status", "clean")
    status: IntegrityStatus = raw_status if raw_status in _STATUS_RANK else "clean"
    findings: list[AuditFinding] = []
    for item in raw.get("findings") or []:
        if not isinstance(item, dict) or not item.get("code"):
            continue
        slots = tuple(str(s) for s in (item.get("slots") or []) if isinstance(s, str))[:4]
        ev_idx = item.get("eventIndex")
        findings.append(AuditFinding(
            code=str(item["code"])[:80],
            slots=slots,
            event_index=int(ev_idx) if isinstance(ev_idx, int) and not isinstance(ev_idx, bool) and ev_idx >= 0 else None,
            sticky=bool(item.get("sticky", False)),
            note=str(item.get("note") or "")[:300],
        ))
    return status, findings


def audit_turn(
    *,
    pre_state: dict[str, Any],
    turn: int,
    events: list[dict[str, Any]],
    end_of_turn_hud: dict[str, Any] | None,
    mechanics: DexMechanics,
    dex: DexRuntime,
    client_integrity: dict[str, Any] | None = None,
    extra_findings: list[AuditFinding] | None = None,
    post_field: dict[str, Any] | None = None,
) -> TurnIntegrity:
    """Pure-function audit over one turn's transitions against all four invariant families."""
    findings: list[AuditFinding] = []

    teams: dict[str, list[dict[str, Any]]] = {
        "mine": [dict(m, volatiles=dict(m.get("volatiles") or {})) for m in pre_state["mine_team"]],
        "foe": [dict(m, volatiles=dict(m.get("volatiles") or {})) for m in pre_state["foe_team"]],
    }
    active: dict[str, int | None] = dict(pre_state["active"])
    weather: str = str(pre_state.get("weather") or "")
    terrain: str = str(pre_state.get("terrain") or "")
    trick_room: bool = bool(pre_state.get("trick_room", False))
    gravity: bool = bool(pre_state.get("gravity", False))
    magic_room: bool = bool(pre_state.get("magic_room", False))
    wonder_room: bool = bool(pre_state.get("wonder_room", False))
    side_conds: dict[str, dict[str, Any]] = {
        "mine": dict(pre_state["side_conditions"].get("mine") or {}),
        "foe": dict(pre_state["side_conditions"].get("foe") or {}),
    }

    # Turn-start transient clear (matches ChampionsBattleState.apply_turn)
    for side in ("mine", "foe"):
        for transient in ("helping_hand", "wide_guard", "quick_guard"):
            side_conds[side].pop(transient, None)
    for side in ("mine", "foe"):
        for m in teams[side]:
            for tv in ("helping_hand", "helpingHand", "protect", "roost"):
                m["volatiles"].pop(tv, None)
            m["item_consumed_this_turn"] = None

    def _active_mon(slot: str) -> dict[str, Any] | None:
        idx = active.get(slot)
        if idx is None:
            return None
        return teams[_slot_side(slot)][idx]

    def _check_duplicate_active(side: str, ev_idx: int) -> None:
        seen_idx: set[int] = set()
        seen_base: dict[str, str] = {}
        side_slots = [s for s in active if _slot_side(s) == side]
        for s in side_slots:
            idx = active.get(s)
            if idx is None:
                continue
            m = teams[side][idx]
            if idx in seen_idx or (m["base_species"] in seen_base and seen_base[m["base_species"]] != s):
                other_s = seen_base.get(m["base_species"], s)
                findings.append(AuditFinding(
                    code="duplicate_active_species",
                    slots=tuple(dict.fromkeys((other_s, s))),
                    event_index=ev_idx,
                    sticky=True,
                    note=f"duplicate active species {m['base_species']} on {side}",
                ))
            seen_idx.add(idx)
            seen_base[m["base_species"]] = s

    # Per-move damage counter for duplicate_move_damage check
    cur_move_actor_slot: str | None = None
    cur_move_name: str | None = None
    cur_move_hits_by_target: dict[str, int] = {}
    grassy_natural_end_turn: bool = False
    sand_natural_end_turn: bool = False

    # Pre-index endOfTurnHud slot statuses so same-turn HUD-reconciled status ordering
    # (damage before appended HUD status badge) is not misflagged as status_damage_without_status.
    eot_status_by_slot: dict[str, str] = {}
    if isinstance(end_of_turn_hud, dict):
        for hs in end_of_turn_hud.get("slots") or []:
            if isinstance(hs, dict) and hs.get("slot") and hs.get("status"):
                eot_status_by_slot[str(hs["slot"])] = str(hs["status"])

    for idx, ev in enumerate(events):
        etype = ev.get("type")

        if etype == "switch":
            cur_move_name = None
            cur_move_hits_by_target.clear()
            side = ev.get("side")
            slot = ev.get("slot")
            if side in ("mine", "foe") and isinstance(slot, str) and slot in active:
                prev_idx = active.get(slot)
                member = _find_shadow_member(teams[side], str(ev.get("species") or ""), dex)
                if prev_idx is not None and (member is None or prev_idx != member["index"]):
                    teams[side][prev_idx]["active_slot"] = None
                    teams[side][prev_idx]["volatiles"].clear()
                if member is not None:
                    if member["active_slot"] and member["active_slot"] != slot:
                        active[member["active_slot"]] = None
                    active[slot] = member["index"]
                    member["active_slot"] = slot
                    if ev.get("hp") is not None:
                        reading = parse_hp_reading(ev["hp"])
                        member["hp_reading"] = reading.to_dict()
                        if reading.kind == "exact":
                            member["current_hp"] = reading.current
                            member["max_hp"] = reading.max_hp
                    _check_duplicate_active(side, idx)

        elif etype == "slot_swap":
            side = ev.get("side")
            sa, sb = ev.get("slotA"), ev.get("slotB")
            if sa in active and sb in active:
                ia, ib = active[sa], active[sb]
                active[sa], active[sb] = ib, ia
                if ia is not None:
                    teams[_slot_side(sa)][ia]["active_slot"] = sb
                if ib is not None:
                    teams[_slot_side(sb)][ib]["active_slot"] = sa

        elif etype == "reconciled_gap":
            slot = ev.get("slot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is not None:
                if ev.get("hpAfter") is not None:
                    r = parse_hp_reading(ev["hpAfter"])
                    m["hp_reading"] = r.to_dict()
                    if r.kind == "exact":
                        m["current_hp"] = r.current
                        m["max_hp"] = r.max_hp
                if ev.get("statusAfter") is not None:
                    m["status"] = ev["statusAfter"]

        elif etype == "mega":
            slot = ev.get("slot")
            side = ev.get("side")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None and side in ("mine", "foe") and ev.get("species"):
                m = _find_shadow_member(teams[side], str(ev["species"]), dex)
                if m is not None and isinstance(slot, str) and slot in active:
                    active[slot] = m["index"]
                    m["active_slot"] = slot
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"mega on empty slot {slot}",
                ))
            else:
                mf = dex.resolve_canonical("pokemon", str(ev.get("megaForm") or ""), fuzzy=True) or str(ev.get("megaForm") or "")
                m["battle_form"] = mf
                fact = dex.pokemon(mf)
                if fact and len(fact.abilities) == 1:
                    m["ability"] = fact.abilities[0]

        elif etype == "forme_change":
            slot = ev.get("slot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"forme_change on empty slot {slot}",
                ))
            else:
                nf = dex.resolve_canonical("pokemon", str(ev.get("toForm") or ""), fuzzy=True) or str(ev.get("toForm") or "")
                m["battle_form"] = nf

        elif etype == "ability_trigger":
            slot = ev.get("slot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=False,
                    note=f"ability_trigger on empty slot {slot}",
                ))
            else:
                ab = dex.resolve_canonical("ability", str(ev.get("ability") or ""), fuzzy=True) or str(ev.get("ability") or "")
                m["ability"] = ab
                if ab in mechanics.weather_abilities:
                    weather = mechanics.weather_abilities[ab]
                    sand_natural_end_turn = False
                if ab in mechanics.terrain_abilities:
                    terrain = mechanics.terrain_abilities[ab]
                    grassy_natural_end_turn = False

        elif etype == "item_trigger":
            slot = ev.get("slot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=False,
                    note=f"item_trigger on empty slot {slot}",
                ))
                continue
            item = dex.resolve_canonical("item", str(ev.get("item") or ""), fuzzy=True) or str(ev.get("item") or "")
            action = ev.get("action", "reveal")
            if action in ("recycle", "swap", "steal"):
                if action == "swap" and ev.get("otherSlot"):
                    other = _active_mon(str(ev["otherSlot"]))
                    other_item = ev.get("otherItem")
                    if other is not None:
                        m["item"] = other_item
                        other["item"] = item
                        m["item_gone"] = other_item is None
                        other["item_gone"] = False
                else:
                    m["item"] = item
                    m["item_gone"] = False
            else:
                if m["item_gone"]:
                    findings.append(AuditFinding(
                        code="item_triggered_after_consumed",
                        slots=(str(slot),),
                        event_index=idx,
                        sticky=False,
                        note=f"item {item} triggered ({action}) after item was already gone",
                    ))
                m["item"] = item
                if action in ("consume", "knock_off", "fling"):
                    m["item_gone"] = True
                    m["item_consumed_this_turn"] = item

        elif etype == "volatile":
            slot = ev.get("targetSlot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is not None:
                vn = str(ev.get("volatile") or "").strip().lower()
                if ev.get("action") == "end":
                    m["volatiles"].pop(vn, None)
                else:
                    m["volatiles"][vn] = ev.get("value", True)

        elif etype == "move":
            slot = ev.get("actorSlot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            cur_move_actor_slot = str(slot) if slot else None
            cur_move_name = dex.resolve_canonical("move", str(ev.get("move") or ""), fuzzy=True) or str(ev.get("move") or "")
            cur_move_hits_by_target.clear()
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"move {cur_move_name} by empty slot {slot}",
                ))
            elif m["fainted"]:
                findings.append(AuditFinding(
                    code="action_by_fainted_mon",
                    slots=(str(slot),),
                    event_index=idx,
                    sticky=True,
                    note=f"move {cur_move_name} by fainted {m['battle_form']}",
                ))
            elif cur_move_name == "Roost" and not ev.get("failed"):
                m["volatiles"]["roost"] = True

        elif etype == "damage":
            slot = ev.get("targetSlot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"damage on empty slot {slot}",
                ))
                continue
            cur_reading = parse_hp_reading(m["hp_reading"])
            if ev.get("hpBefore") is not None:
                ev_before = parse_hp_reading(ev["hpBefore"])
                if _hp_readings_gap(cur_reading, ev_before):
                    findings.append(AuditFinding(
                        code="hp_continuity_gap",
                        slots=(str(slot),),
                        event_index=idx,
                        sticky=True,
                        note=f"damage hpBefore {ev_before.to_dict()} != tracked {cur_reading.to_dict()}",
                    ))
            sk = ev.get("sourceKind", "unknown")
            sn = str(ev.get("sourceName") or "").strip()
            phase = ev.get("phase", "action")

            if sk == "unknown":
                findings.append(AuditFinding(
                    code="unknown_damage_source",
                    slots=(str(slot),),
                    event_index=idx,
                    sticky=False,
                    note=f"unknown damage source on {m['battle_form']}",
                ))
            elif sk == "status":
                is_burn = sn in ("Burned", "Burn", "brn")
                is_psn = sn in ("Poisoned", "Poison", "psn", "Badly Poisoned", "tox")
                expected_sts = ("Burned",) if is_burn else (("Poisoned", "Badly Poisoned") if is_psn else ())
                if expected_sts and m["status"] not in expected_sts:
                    later_confirmed = (
                        eot_status_by_slot.get(str(slot)) in expected_sts
                        or any(
                            ek.get("type") == "status"
                            and ek.get("targetSlot") == slot
                            and ek.get("action", "inflict") == "inflict"
                            and ek.get("status") in expected_sts
                            for ek in events[idx + 1:]
                        )
                    )
                    if later_confirmed:
                        m["status"] = (
                            eot_status_by_slot[str(slot)]
                            if eot_status_by_slot.get(str(slot)) in expected_sts
                            else expected_sts[0]
                        )
                    else:
                        kind_lbl = "burn" if is_burn else "poison"
                        findings.append(AuditFinding(
                            code="status_damage_without_status",
                            slots=(str(slot),),
                            event_index=idx,
                            sticky=False,
                            note=f"{kind_lbl} damage on {m['battle_form']} with status {m['status']!r}",
                        ))
            elif sk == "weather":
                fact = dex.pokemon(m["battle_form"])
                types = set(fact.types) if fact else set()
                ab = m.get("ability") or ""
                sand_ok = (weather == "Sand") or (phase == "end_of_turn" and sand_natural_end_turn)
                if (
                    not sand_ok
                    or _is_weather_suppressed(active, teams, mechanics)
                    or bool(types & _SAND_IMMUNE_TYPES)
                    or ab in mechanics.sand_immune_abilities
                ):
                    findings.append(AuditFinding(
                        code="weather_damage_without_weather",
                        slots=(str(slot),),
                        event_index=idx,
                        sticky=False,
                        note=f"weather damage on {m['battle_form']} under weather={weather!r}",
                    ))
            elif sk == "item":
                if m["item_gone"] and sn != m.get("item_consumed_this_turn"):
                    # Note: Rocky Helmet / Jaboca / Rowap damage hits the ATTACKER, so only flag self-held items like Life Orb/Sticky Barb.
                    if sn not in mechanics.contact_damage_items:
                        findings.append(AuditFinding(
                            code="item_triggered_after_consumed",
                            slots=(str(slot),),
                            event_index=idx,
                            sticky=False,
                            note=f"item damage ({sn}) after item already gone",
                        ))
            elif sk == "move" and phase == "action":
                mv_raw = ev.get("move") or cur_move_name
                mv_canon = dex.resolve_canonical("move", str(mv_raw), fuzzy=True) if mv_raw else None
                src_slot = ev.get("sourceSlot") or cur_move_actor_slot
                if mv_canon and cur_move_name and mv_canon == cur_move_name and src_slot == cur_move_actor_slot:
                    cnt = cur_move_hits_by_target.get(str(slot), 0) + 1
                    cur_move_hits_by_target[str(slot)] = cnt
                    actor = _active_mon(src_slot) if src_slot else None
                    actor_ab = (actor.get("ability") or "") if actor else ""
                    if cnt > 1 and not mechanics.is_multihit_move(mv_canon) and actor_ab != "Parental Bond":
                        findings.append(AuditFinding(
                            code="duplicate_move_damage",
                            slots=(str(slot),),
                            event_index=idx,
                            sticky=False,
                            note=f"non-multihit move {mv_canon} emitted >1 damage events on {slot}",
                        ))

            ev_after = parse_hp_reading(ev["hpAfter"])
            m["hp_reading"] = ev_after.to_dict()
            if ev_after.kind == "exact":
                m["current_hp"] = ev_after.current
                m["max_hp"] = ev_after.max_hp
            if ev_after.is_fainted:
                m["fainted"] = True

        elif etype == "heal":
            slot = ev.get("targetSlot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"heal on empty slot {slot}",
                ))
                continue
            cur_reading = parse_hp_reading(m["hp_reading"])
            if ev.get("hpBefore") is not None:
                ev_before = parse_hp_reading(ev["hpBefore"])
                if _hp_readings_gap(cur_reading, ev_before):
                    findings.append(AuditFinding(
                        code="hp_continuity_gap",
                        slots=(str(slot),),
                        event_index=idx,
                        sticky=True,
                        note=f"heal hpBefore {ev_before.to_dict()} != tracked {cur_reading.to_dict()}",
                    ))
            sk = ev.get("sourceKind", "unknown")
            sn = str(ev.get("sourceName") or "").strip()
            if sk == "unknown":
                findings.append(AuditFinding(
                    code="unknown_heal_source",
                    slots=(str(slot),),
                    event_index=idx,
                    sticky=False,
                    note=f"unknown heal source on {m['battle_form']}",
                ))
            elif sk == "terrain" or sn == "Grassy Terrain":
                heal_phase = ev.get("phase", "end_of_turn")
                grassy_ok = (terrain == "Grassy") or (heal_phase == "end_of_turn" and grassy_natural_end_turn)
                if not grassy_ok or not _is_grounded(m, gravity=gravity, dex=dex, mechanics=mechanics):
                    findings.append(AuditFinding(
                        code="grassy_heal_without_terrain",
                        slots=(str(slot),),
                        event_index=idx,
                        sticky=False,
                        note=f"grassy heal on {m['battle_form']} with terrain={terrain!r}",
                    ))
            elif sk == "item":
                if m["item_gone"] and sn != m.get("item_consumed_this_turn"):
                    findings.append(AuditFinding(
                        code="item_triggered_after_consumed",
                        slots=(str(slot),),
                        event_index=idx,
                        sticky=False,
                        note=f"item heal ({sn}) after item already gone",
                    ))
            ev_after = parse_hp_reading(ev["hpAfter"])
            m["hp_reading"] = ev_after.to_dict()
            if ev_after.kind == "exact":
                m["current_hp"] = ev_after.current
                m["max_hp"] = ev_after.max_hp

        elif etype == "status":
            slot = ev.get("targetSlot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"status on empty slot {slot}",
                ))
                continue
            action = ev.get("action", "inflict")
            st = ev.get("status", "Healthy")
            if action == "inflict" and st != "Healthy":
                sk = ev.get("sourceKind")
                sn = str(ev.get("sourceName") or "").strip()
                if sk == "move" and sn:
                    mv_canon = dex.resolve_canonical("move", sn, fuzzy=True) or sn
                    if not mechanics.move_can_inflict_status(mv_canon, st):
                        findings.append(AuditFinding(
                            code="invalid_status_source",
                            slots=(str(slot),),
                            event_index=idx,
                            sticky=False,
                            note=f"move {mv_canon} cannot inflict {st}",
                        ))
                elif sk == "ability" and sn:
                    ab_canon = dex.resolve_canonical("ability", sn, fuzzy=True) or sn
                    allowed = (
                        set(mechanics.contact_status_abilities.get(ab_canon, ()))
                        | set(mechanics.attacker_status_abilities.get(ab_canon, ()))
                    )
                    if allowed and st not in allowed:
                        findings.append(AuditFinding(
                            code="invalid_status_source",
                            slots=(str(slot),),
                            event_index=idx,
                            sticky=False,
                            note=f"ability {ab_canon} cannot inflict {st}",
                        ))
            m["status"] = "Healthy" if action == "cure" else st

        elif etype == "weather":
            act = ev.get("action", "set")
            w = str(ev.get("weather") or "")
            if act == "end" or not w:
                if weather == "Sand":
                    sand_natural_end_turn = True
                if not weather:
                    findings.append(AuditFinding(
                        code="condition_end_without_start",
                        event_index=idx,
                        sticky=False,
                        note=f"weather end ({w}) without active weather",
                    ))
                elif w and w != weather:
                    findings.append(AuditFinding(
                        code="condition_end_mismatch",
                        event_index=idx,
                        sticky=False,
                        note=f"weather end {w!r} != active {weather!r}",
                    ))
                weather = ""
            else:
                weather = w
                sand_natural_end_turn = False

        elif etype == "terrain":
            act = ev.get("action", "set")
            t = str(ev.get("terrain") or "")
            if act == "end" or not t:
                if terrain == "Grassy" and cur_move_name not in ("Ice Spinner", "Steel Roller", "Defog"):
                    grassy_natural_end_turn = True
                if not terrain:
                    findings.append(AuditFinding(
                        code="condition_end_without_start",
                        event_index=idx,
                        sticky=False,
                        note=f"terrain end ({t}) without active terrain",
                    ))
                elif t and t != terrain:
                    findings.append(AuditFinding(
                        code="condition_end_mismatch",
                        event_index=idx,
                        sticky=False,
                        note=f"terrain end {t!r} != active {terrain!r}",
                    ))
                terrain = ""
            else:
                terrain = t
                grassy_natural_end_turn = False

        elif etype == "side_condition":
            side = ev.get("side")
            cond = str(ev.get("condition") or "")
            act = ev.get("action", "start")
            if side in ("mine", "foe"):
                if act == "end":
                    if cond not in side_conds[side]:
                        findings.append(AuditFinding(
                            code="condition_end_without_start",
                            event_index=idx,
                            sticky=False,
                            note=f"{side} side_condition end ({cond}) without active start",
                        ))
                    side_conds[side].pop(cond, None)
                else:
                    side_conds[side][cond] = ev.get("layers", True)

        elif etype == "field_condition":
            cond = str(ev.get("condition") or "")
            act = ev.get("action", "start")
            cur_map = {
                "trick_room": trick_room,
                "gravity": gravity,
                "magic_room": magic_room,
                "wonder_room": wonder_room,
            }
            if act == "end":
                if not cur_map.get(cond, False):
                    findings.append(AuditFinding(
                        code="condition_end_without_start",
                        event_index=idx,
                        sticky=False,
                        note=f"field_condition end ({cond}) without active start",
                    ))
                if cond == "trick_room":
                    trick_room = False
                elif cond == "gravity":
                    gravity = False
                elif cond == "magic_room":
                    magic_room = False
                elif cond == "wonder_room":
                    wonder_room = False
            else:
                if cond == "trick_room":
                    trick_room = True
                elif cond == "gravity":
                    gravity = True
                elif cond == "magic_room":
                    magic_room = True
                elif cond == "wonder_room":
                    wonder_room = True

        elif etype == "faint":
            slot = ev.get("slot")
            m = _active_mon(slot) if isinstance(slot, str) else None
            if m is None:
                findings.append(AuditFinding(
                    code="action_on_empty_slot",
                    slots=(str(slot),) if slot else (),
                    event_index=idx,
                    sticky=True,
                    note=f"faint on empty slot {slot}",
                ))
            else:
                m["fainted"] = True
                m["active_slot"] = None
                m["volatiles"].clear()
                active[str(slot)] = None

    # End-of-turn HUD reconciliation checks (Family 3)
    eff_weather = str(post_field.get("weather") or "") if isinstance(post_field, dict) else weather
    eff_terrain = str(post_field.get("terrain") or "") if isinstance(post_field, dict) else terrain
    eff_trick_room = bool(post_field.get("trick_room", False)) if isinstance(post_field, dict) else trick_room
    if isinstance(end_of_turn_hud, dict):
        if end_of_turn_hud.get("weather") is not None and end_of_turn_hud["weather"] != eff_weather:
            findings.append(AuditFinding(
                code="hud_field_mismatch",
                sticky=False,
                note=f"weather expected {eff_weather!r}, HUD shows {end_of_turn_hud['weather']!r}",
            ))
        if end_of_turn_hud.get("terrain") is not None and end_of_turn_hud["terrain"] != eff_terrain:
            findings.append(AuditFinding(
                code="hud_field_mismatch",
                sticky=False,
                note=f"terrain expected {eff_terrain!r}, HUD shows {end_of_turn_hud['terrain']!r}",
            ))
        if end_of_turn_hud.get("trickRoom") is not None and bool(end_of_turn_hud["trickRoom"]) != eff_trick_room:
            findings.append(AuditFinding(
                code="hud_field_mismatch",
                sticky=False,
                note=f"trickRoom expected {eff_trick_room}, HUD shows {end_of_turn_hud['trickRoom']}",
            ))
        for sh in end_of_turn_hud.get("slots") or []:
            slot = sh.get("slot")
            if not isinstance(slot, str):
                continue
            m = _active_mon(slot)
            if m is None:
                if not sh.get("fainted"):
                    findings.append(AuditFinding(
                        code="hud_species_mismatch",
                        slots=(slot,),
                        sticky=True,
                        note=f"slot {slot} empty in state but occupied in HUD",
                    ))
                continue
            if sh.get("species"):
                hud_sp = dex.resolve_canonical("pokemon", str(sh["species"]), fuzzy=True) or str(sh["species"])
                hud_base = dex.base_species_of(hud_sp)
                if hud_sp != m["battle_form"] and hud_base != m["base_species"]:
                    findings.append(AuditFinding(
                        code="hud_species_mismatch",
                        slots=(slot,),
                        sticky=True,
                        note=f"slot {slot} expected {m['battle_form']}, HUD shows {hud_sp}",
                    ))
            if sh.get("hp") is not None:
                hud_hp = parse_hp_reading(sh["hp"])
                cur_hp = parse_hp_reading(m["hp_reading"])
                if _hp_readings_gap(cur_hp, hud_hp):
                    findings.append(AuditFinding(
                        code="hud_hp_mismatch",
                        slots=(slot,),
                        sticky=True,
                        note=f"slot {slot} expected HP {cur_hp.to_dict()}, HUD shows {hud_hp.to_dict()}",
                    ))
            if sh.get("status") is not None and sh["status"] != m["status"]:
                findings.append(AuditFinding(
                    code="hud_status_mismatch",
                    slots=(slot,),
                    sticky=False,
                    note=f"slot {slot} expected status {m['status']!r}, HUD shows {sh['status']!r}",
                ))

    if extra_findings:
        findings.extend(extra_findings)

    # Server status + downgrade-only client merge
    server_status: IntegrityStatus = "tainted" if findings else "clean"
    client_status, client_findings = _parse_client_integrity(client_integrity)

    final_status: IntegrityStatus = (
        server_status if _STATUS_RANK[server_status] >= _STATUS_RANK[client_status] else client_status
    )

    seen_keys: set[tuple[Any, ...]] = {
        (f.code, f.slots, f.event_index) for f in findings
    }
    for cf in client_findings:
        key = (cf.code, cf.slots, cf.event_index)
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(cf)

    return TurnIntegrity(status=final_status, findings=tuple(findings))


def summarize_session_integrity(per_turn_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Build `ReplayIntegritySummarySchema`-compatible summary across all session turns."""
    clean = 0
    healed = 0
    tainted = 0
    warnings_count = 0
    findings_count = 0
    worst: IntegrityStatus = "clean"
    per_turn_out: list[dict[str, Any]] = []

    for rec in per_turn_records:
        st: IntegrityStatus = rec.get("status") if rec.get("status") in _STATUS_RANK else "clean"
        if _STATUS_RANK[st] > _STATUS_RANK[worst]:
            worst = st
        if st == "clean":
            clean += 1
        elif st == "healed":
            healed += 1
        else:
            tainted += 1
        wc = int(rec.get("warningsCount") or 0)
        fl = list(rec.get("findings") or [])
        warnings_count += wc
        findings_count += len(fl)
        per_turn_out.append({
            "turn": int(rec.get("turn", 0)),
            "status": st,
            "warningsCount": wc,
            "findingsCount": len(fl),
            "findings": fl,
        })

    return {
        "status": worst,
        "totalTurns": len(per_turn_records),
        "cleanTurns": clean,
        "healedTurns": healed,
        "taintedTurns": tainted,
        "warningsCount": warnings_count,
        "findingsCount": findings_count,
        "perTurn": per_turn_out,
    }
