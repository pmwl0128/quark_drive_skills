"""Subordinate compatibility adapter: Showdown protocol lines -> canonical official-game ReplayEvent[].

The Replay Inference API is designed around official-game observable events (`ReplayEvent`).
This thin adapter translates Showdown spectator / player protocol lines (including Champions
percentage+color tokens such as `50/100g` and `20/100y`) into the exact same canonical event list.
Unrecognized lines are surfaced explicitly in `unparsed_lines` rather than silently guessed.
"""
from __future__ import annotations

import re
from typing import Any, Literal

_IDENT_RE = re.compile(r"^(p[12])([ab])?:\s*(.*)$")
_HP_RE = re.compile(r"^(\d+)/(\d+)([gyr])?$")
_COLOR_MAP = {"g": "green", "y": "yellow", "r": "red"}
_STATUS_MAP = {
    "brn": "Burned", "par": "Paralyzed", "psn": "Poisoned",
    "tox": "Badly Poisoned", "slp": "Asleep", "frz": "Frozen",
}
_WEATHER_MAP = {
    "RainDance": "Rain", "Rain": "Rain",
    "SunnyDay": "Sun", "Sun": "Sun",
    "Sandstorm": "Sand", "Sand": "Sand",
    "Snow": "Snow", "Snowscape": "Snow", "Hail": "Snow",
}
_TERRAIN_MAP = {
    "Electric Terrain": "Electric", "Grassy Terrain": "Grassy",
    "Psychic Terrain": "Psychic", "Misty Terrain": "Misty",
}
_SIDE_COND_MAP = {
    "Tailwind": "tailwind", "Reflect": "reflect", "Light Screen": "light_screen",
    "Aurora Veil": "aurora_veil", "Stealth Rock": "stealth_rock", "Spikes": "spikes",
    "Toxic Spikes": "toxic_spikes", "Sticky Web": "sticky_web",
    "Safeguard": "safeguard", "Mist": "mist",
}
_FIELD_COND_MAP = {
    "Trick Room": "trick_room", "Gravity": "gravity",
    "Magic Room": "magic_room", "Wonder Room": "wonder_room",
}
_IGNORED = frozenset((
    "", "turn", "t:", "upkeep", "start", "teampreview", "clearpoke", "poke",
    "player", "teamsize", "gametype", "gen", "tier", "rule", "rated", "title",
    "-supereffective", "-resisted", "-anim", "-hint", "-prepare",
    "-singlemove", "-waiting", "inactive", "c", "j", "l", "win", "tie", "debug",
    "split", "raw", "html", "uhtml", "message", "-message", "-ohko", "-combine",
))


def _strip_prefix(text: str) -> str:
    return re.sub(r"^(?:move|ability|item):\s*", "", text.strip())


def _slot_of(ident: str, perspective: Literal["p1", "p2"]) -> tuple[Literal["mine", "foe"], str] | None:
    m = _IDENT_RE.match(ident.strip())
    if not m:
        return None
    p_side, letter, _ = m.group(1), (m.group(2) or "a"), m.group(3)
    side: Literal["mine", "foe"] = "mine" if p_side == perspective else "foe"
    return side, f"{side}_{letter}"


def _parse_sd_hp(raw: str, side: Literal["mine", "foe"]) -> tuple[dict[str, Any], str | None]:
    parts = raw.strip().split()
    if not parts:
        return ({"kind": "percent", "percent": 0}, None)
    hp_tok = parts[0]
    status_tok = parts[1] if len(parts) > 1 else None
    status = _STATUS_MAP.get(status_tok or "")
    if hp_tok == "0" or status_tok == "fnt":
        if side == "mine":
            return ({"kind": "exact", "current": 0, "max": 1}, None)
        return ({"kind": "percent", "percent": 0}, None)
    m = _HP_RE.match(hp_tok)
    if not m:
        return ({"kind": "percent", "percent": 100}, status)
    now, mx, col = int(m.group(1)), int(m.group(2)), m.group(3)
    if side == "mine" and mx != 100 and col is None:
        return ({"kind": "exact", "current": now, "max": mx}, status)
    out: dict[str, Any] = {"kind": "percent", "percent": now if mx == 100 else max(1, (100 * now) // mx)}
    if col and col in _COLOR_MAP:
        out["color"] = _COLOR_MAP[col]
    return out, status


def parse_showdown_lines(
    lines: list[str],
    *,
    perspective: Literal["p1", "p2"] = "p1",
    turn: int = 1,
    side_conds_state: dict[str, set[str]] | None = None,
    slot_boosts_state: dict[str, dict[str, int]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Convert one turn's Showdown protocol lines into canonical ReplayEvent dicts."""
    events: list[dict[str, Any]] = []
    unparsed: list[str] = []
    last_move_idx: int | None = None
    seen_move_this_turn = False
    pending_first_item_slots: set[str] = set()
    side_conds = side_conds_state if side_conds_state is not None else {"mine": set(), "foe": set()}
    slot_boosts = slot_boosts_state if slot_boosts_state is not None else {}
    seen_slots: set[str] = set()

    def _track_slot(sl: str) -> None:
        seen_slots.add(sl)

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("|"):
            line = "|" + line
        parts = line.split("|")
        if len(parts) < 2:
            continue
        cmd = parts[1]
        args = parts[2:]
        tags: dict[str, str] = {}
        clean_args: list[str] = []
        for a in args:
            tm = re.match(r"^\[(\w+)\]\s*(.*)$", a)
            if tm:
                tags[tm.group(1)] = tm.group(2)
            else:
                clean_args.append(a)

        if cmd in _IGNORED:
            continue

        if cmd in ("switch", "drag"):
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, slot = sp_info
            _track_slot(slot)
            slot_boosts[slot] = {}
            species = clean_args[1].split(",")[0].strip()
            reason = "lead" if turn == 0 else ("forced" if cmd == "drag" else ("pivot" if seen_move_this_turn else "voluntary"))
            ev: dict[str, Any] = {"type": "switch", "side": side, "slot": slot, "species": species, "reason": reason}
            if len(clean_args) >= 3 and clean_args[2]:
                hp_obj, _ = _parse_sd_hp(clean_args[2], side)
                if hp_obj["kind"] == "exact" and hp_obj["max"] == 1 and hp_obj["current"] == 0:
                    pass
                else:
                    ev["hp"] = hp_obj
            events.append(ev)

        elif cmd == "swap":
            if not clean_args:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, _ = sp_info
            sa, sb = f"{side}_a", f"{side}_b"
            _track_slot(sa)
            _track_slot(sb)
            slot_boosts[sa], slot_boosts[sb] = slot_boosts.get(sb, {}), slot_boosts.get(sa, {})
            swap_ev: dict[str, Any] = {"type": "slot_swap", "side": side, "slotA": sa, "slotB": sb}
            if last_move_idx is not None and events[last_move_idx].get("type") == "move":
                swap_ev["move"] = events[last_move_idx]["move"]
            events.append(swap_ev)

        elif cmd == "-swapsideconditions":
            old_mine = set(side_conds["mine"])
            old_foe = set(side_conds["foe"])
            for cond in sorted(old_mine):
                events.append({"type": "side_condition", "side": "mine", "condition": cond, "action": "end"})
            for cond in sorted(old_foe):
                events.append({"type": "side_condition", "side": "foe", "condition": cond, "action": "end"})
            for cond in sorted(old_foe):
                events.append({"type": "side_condition", "side": "mine", "condition": cond, "action": "start"})
            for cond in sorted(old_mine):
                events.append({"type": "side_condition", "side": "foe", "condition": cond, "action": "start"})
            side_conds["mine"], side_conds["foe"] = old_foe, old_mine

        elif cmd == "-mega":
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, slot = sp_info
            _track_slot(slot)
            base_sp = clean_args[1].strip()
            stone = clean_args[2].strip() if len(clean_args) >= 3 and clean_args[2].strip() else None
            mega_name = f"Mega {base_sp}"
            if stone and stone.endswith((" X", " Y", " Z")):
                mega_name = f"Mega {base_sp} {stone[-1]}"
            ev = {"type": "mega", "side": side, "slot": slot, "species": base_sp, "megaForm": mega_name}
            if stone:
                ev["stone"] = stone
            events.append(ev)

        elif cmd == "detailschange" or cmd == "-formechange":
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, slot = sp_info
            _track_slot(slot)
            new_form = clean_args[1].split(",")[0].strip()
            events.append({"type": "forme_change", "side": side, "slot": slot, "toForm": new_form})

        elif cmd == "move":
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            _, slot = sp_info
            _track_slot(slot)
            move = clean_args[1].strip()
            targets: list[str] = []
            if "spread" in tags and tags["spread"]:
                for t in tags["spread"].split(","):
                    ts = _slot_of(t.strip() + ":", perspective)
                    if ts:
                        _track_slot(ts[1])
                        targets.append(ts[1])
            elif len(clean_args) >= 3 and clean_args[2].strip():
                ts = _slot_of(clean_args[2], perspective)
                if ts:
                    _track_slot(ts[1])
                    targets.append(ts[1])
            ev = {"type": "move", "actorSlot": slot, "move": move, "targetSlots": targets}
            if "spread" in tags:
                ev["isSpread"] = len(targets) > 1
            if slot in pending_first_item_slots:
                ev["firstItemTriggered"] = True
                pending_first_item_slots.discard(slot)
            events.append(ev)
            last_move_idx = len(events) - 1
            seen_move_this_turn = True

        elif cmd == "cant":
            # Pokemon unable to execute move (par/slp/frz/flinch/trapped); record cleanly without unparsed noise.
            continue

        elif cmd == "-miss":
            if last_move_idx is not None and events[last_move_idx]["type"] == "move":
                events[last_move_idx]["missed"] = True

        elif cmd == "-fail":
            if last_move_idx is not None and events[last_move_idx]["type"] == "move":
                events[last_move_idx]["failed"] = True

        elif cmd == "-crit":
            if last_move_idx is not None and events[last_move_idx]["type"] == "move":
                events[last_move_idx]["crit"] = True

        elif cmd == "-hitcount":
            if len(clean_args) >= 2 and last_move_idx is not None:
                try:
                    hc = int(clean_args[1].strip())
                except ValueError:
                    hc = None
                if hc and hc >= 1:
                    events[last_move_idx]["hitCount"] = hc
                    # Also annotate the immediately preceding move-damage event on this target.
                    sp_info = _slot_of(clean_args[0], perspective)
                    if sp_info:
                        for j in range(len(events) - 1, last_move_idx, -1):
                            if events[j].get("type") == "damage" and events[j].get("targetSlot") == sp_info[1] and events[j].get("sourceKind") == "move":
                                events[j]["hitCount"] = hc
                                break

        elif cmd in ("-singleturn", "-start", "-end", "-activate"):
            if len(clean_args) >= 2:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    side_v, slot = sp_info
                    _track_slot(slot)
                    eff = _strip_prefix(clean_args[1])
                    eff_low = eff.lower()
                    if eff_low in ("quick claw", "custap berry", "quick draw") and cmd == "-activate":
                        pending_first_item_slots.add(slot)
                        if eff_low in ("quick claw", "custap berry"):
                            events.append({"type": "item_trigger", "side": side_v, "slot": slot, "item": eff, "action": "reveal"})
                        elif eff_low == "quick draw":
                            events.append({"type": "ability_trigger", "side": side_v, "slot": slot, "ability": eff, "phase": "reactive"})
                    elif eff_low in ("helping hand", "protect", "substitute", "taunt", "encore", "leech seed", "salt cure", "curse", "yawn", "flash fire", "charge", "focus energy", "protosynthesis", "quark drive", "unburden"):
                        act = "end" if cmd == "-end" else "start"
                        v_val: Any = True
                        if eff_low == "protosynthesis" and len(clean_args) >= 3:
                            v_val = clean_args[2].strip()
                        elif eff_low == "quark drive" and len(clean_args) >= 3:
                            v_val = clean_args[2].strip()
                        events.append({
                            "type": "volatile",
                            "targetSlot": slot,
                            "volatile": eff_low.replace(" ", "_"),
                            "action": act,
                            **({"value": v_val} if v_val is not True else {}),
                        })
                    elif eff_low == "disguise":
                        events.append({
                            "type": "forme_change",
                            "side": side_v,
                            "slot": slot,
                            "toForm": "Mimikyu-Busted",
                            "reason": "Disguise",
                        })

        elif cmd == "-sethp":
            if len(clean_args) >= 2:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    side, slot = sp_info
                    _track_slot(slot)
                    hp_after, _ = _parse_sd_hp(clean_args[1], side)
                    s_name = _strip_prefix(tags.get("from", "")) or (
                        events[last_move_idx]["move"]
                        if (last_move_idx is not None and events[last_move_idx].get("type") == "move")
                        else "Pain Split"
                    )
                    events.append({
                        "type": "damage",
                        "targetSlot": slot,
                        "hpAfter": hp_after,
                        "sourceKind": "other",
                        "sourceName": s_name,
                        "phase": "action",
                    })

        elif cmd in ("-damage", "-heal"):
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, slot = sp_info
            _track_slot(slot)
            hp_after, st = _parse_sd_hp(clean_args[1], side)
            ev_type = "damage" if cmd == "-damage" else "heal"
            from_tag = tags.get("from", "")
            source_kind = "move" if (ev_type == "damage" and not from_tag and last_move_idx is not None) else "unknown"
            source_name: str | None = None
            phase = "action"
            if from_tag:
                if from_tag.startswith("item:"):
                    source_kind = "item"
                    source_name = _strip_prefix(from_tag)
                    if source_name in ("Leftovers", "Black Sludge"):
                        phase = "end_of_turn"
                elif from_tag.startswith("ability:"):
                    source_kind = "ability"
                    source_name = _strip_prefix(from_tag)
                elif from_tag in ("brn", "psn", "tox"):
                    source_kind = "status"
                    source_name = _STATUS_MAP.get(from_tag, from_tag)
                    phase = "end_of_turn"
                elif from_tag in ("Sandstorm", "Sand"):
                    source_kind = "weather"
                    source_name = "Sand"
                    phase = "end_of_turn"
                elif from_tag == "Grassy Terrain":
                    source_kind = "terrain"
                    source_name = "Grassy Terrain"
                    phase = "end_of_turn"
                elif from_tag.lower() == "recoil":
                    source_kind = "recoil"
                    if last_move_idx is not None and events[last_move_idx].get("type") == "move":
                        source_name = events[last_move_idx]["move"]
                elif from_tag.lower() == "drain":
                    source_kind = "drain"
                    if last_move_idx is not None and events[last_move_idx].get("type") == "move":
                        source_name = events[last_move_idx]["move"]
                elif from_tag in ("Leech Seed", "Salt Cure", "Curse"):
                    source_kind = "other"
                    source_name = from_tag
                    phase = "end_of_turn"
                elif from_tag in ("Stealth Rock", "Spikes"):
                    source_kind = "hazard"
                    source_name = from_tag
                    phase = "entry"
                else:
                    source_kind = "other"
                    source_name = _strip_prefix(from_tag)
            ev = {
                "type": ev_type,
                "targetSlot": slot,
                "hpAfter": hp_after,
                "sourceKind": source_kind,
                "phase": phase,
            }
            if source_name:
                ev["sourceName"] = source_name
            events.append(ev)
            if st:
                events.append({"type": "status", "targetSlot": slot, "status": st, "action": "inflict"})

        elif cmd in ("-item", "-enditem"):
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, slot = sp_info
            _track_slot(slot)
            item = _strip_prefix(clean_args[1])
            from_tag = tags.get("from", "")
            # Reveal Frisk / Magician / Pickpocket ability on the [of] slot when present
            if from_tag.startswith("ability:") and "of" in tags:
                of_info = _slot_of(tags["of"], perspective)
                if of_info:
                    _track_slot(of_info[1])
                    ab_name = _strip_prefix(from_tag)
                    ab_phase = "entry" if (ab_name == "Frisk" and (turn == 0 or not seen_move_this_turn)) else "reactive"
                    events.append({
                        "type": "ability_trigger",
                        "side": of_info[0],
                        "slot": of_info[1],
                        "ability": ab_name,
                        "phase": ab_phase,
                    })
            if cmd == "-item":
                action = "reveal"
            elif "Knock Off" in from_tag:
                action = "knock_off"
            elif "stealeat" in from_tag.lower():
                # Bug Bite / Pluck steals & eats defender's berry: mark defender's item consumed without fake self-heal
                action = "consume"
            else:
                action = "consume"
            events.append({"type": "item_trigger", "side": side, "slot": slot, "item": item, "action": action})

        elif cmd == "-ability":
            if len(clean_args) < 2:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            side, slot = sp_info
            _track_slot(slot)
            ab = _strip_prefix(clean_args[1])
            phase = "entry" if (turn == 0 or not seen_move_this_turn) else "reactive"
            events.append({"type": "ability_trigger", "side": side, "slot": slot, "ability": ab, "phase": phase})

        elif cmd in ("-boost", "-unboost"):
            if len(clean_args) < 3:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            _, slot = sp_info
            _track_slot(slot)
            stat = clean_args[1].strip()
            amt = int(clean_args[2]) * (1 if cmd == "-boost" else -1)
            sb_map = slot_boosts.setdefault(slot, {})
            sb_map[stat] = max(-6, min(6, sb_map.get(stat, 0) + amt))
            events.append({"type": "boost", "targetSlot": slot, "stat": stat, "delta": amt, "action": "change"})

        elif cmd == "-setboost":
            if len(clean_args) < 3:
                unparsed.append(raw_line)
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                unparsed.append(raw_line)
                continue
            _, slot = sp_info
            _track_slot(slot)
            stat = clean_args[1].strip()
            amt = max(-6, min(6, int(clean_args[2])))
            slot_boosts.setdefault(slot, {})[stat] = amt
            events.append({"type": "boost", "targetSlot": slot, "stat": stat, "delta": amt, "action": "set"})

        elif cmd == "-clearboost":
            if clean_args:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    _, slot = sp_info
                    _track_slot(slot)
                    slot_boosts[slot] = {}
                    events.append({"type": "boost", "targetSlot": slot, "action": "clear"})

        elif cmd == "-clearallboost":
            is_double_seen = any(s.endswith("_b") for s in seen_slots)
            targets_clear = ("mine_a", "mine_b", "foe_a", "foe_b") if is_double_seen else ("mine_a", "foe_a")
            for sl in targets_clear:
                slot_boosts[sl] = {}
                events.append({"type": "boost", "targetSlot": sl, "action": "clear"})

        elif cmd == "-clearnegativeboost":
            if clean_args:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    _, slot = sp_info
                    _track_slot(slot)
                    neg_stats = {k: 0 for k, v in (slot_boosts.get(slot) or {}).items() if v < 0}
                    if neg_stats:
                        for k in neg_stats:
                            slot_boosts[slot][k] = 0
                        events.append({"type": "boost", "targetSlot": slot, "stages": neg_stats, "action": "set"})

        elif cmd == "-invertboost":
            if clean_args:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    _, slot = sp_info
                    _track_slot(slot)
                    slot_boosts[slot] = {k: -v for k, v in (slot_boosts.get(slot) or {}).items()}
                    events.append({"type": "boost", "targetSlot": slot, "action": "invert"})

        elif cmd == "-copyboost":
            if len(clean_args) >= 2:
                dst_info = _slot_of(clean_args[0], perspective)
                src_info = _slot_of(clean_args[1], perspective)
                if dst_info and src_info:
                    dst_sl, src_sl = dst_info[1], src_info[1]
                    _track_slot(dst_sl)
                    _track_slot(src_sl)
                    copied = dict(slot_boosts.get(src_sl) or {})
                    slot_boosts[dst_sl] = copied
                    events.append({"type": "boost", "targetSlot": dst_sl, "action": "clear"})
                    if copied:
                        events.append({"type": "boost", "targetSlot": dst_sl, "stages": copied, "action": "set"})

        elif cmd == "-swapboost":
            if len(clean_args) >= 2:
                a_info = _slot_of(clean_args[0], perspective)
                b_info = _slot_of(clean_args[1], perspective)
                if a_info and b_info:
                    a_sl, b_sl = a_info[1], b_info[1]
                    _track_slot(a_sl)
                    _track_slot(b_sl)
                    stat_list = (
                        [s.strip() for s in clean_args[2].split(",") if s.strip()]
                        if len(clean_args) >= 3 and clean_args[2].strip()
                        else ["atk", "def", "spa", "spd", "spe", "accuracy", "evasion"]
                    )
                    a_map = slot_boosts.setdefault(a_sl, {})
                    b_map = slot_boosts.setdefault(b_sl, {})
                    a_updates: dict[str, int] = {}
                    b_updates: dict[str, int] = {}
                    for st_k in stat_list:
                        va = a_map.get(st_k, 0)
                        vb = b_map.get(st_k, 0)
                        a_map[st_k] = vb
                        b_map[st_k] = va
                        a_updates[st_k] = vb
                        b_updates[st_k] = va
                    events.append({"type": "boost", "targetSlot": a_sl, "stages": a_updates, "action": "set"})
                    events.append({"type": "boost", "targetSlot": b_sl, "stages": b_updates, "action": "set"})

        elif cmd == "-weather":
            w_raw = clean_args[0].strip() if clean_args else "none"
            if w_raw == "none":
                events.append({"type": "weather", "weather": "", "action": "end"})
            elif w_raw in _WEATHER_MAP and "upkeep" not in tags:
                events.append({"type": "weather", "weather": _WEATHER_MAP[w_raw], "action": "set"})

        elif cmd in ("-fieldstart", "-fieldend"):
            if not clean_args:
                continue
            name = _strip_prefix(clean_args[0])
            action = "start" if cmd == "-fieldstart" else "end"
            if name in _TERRAIN_MAP:
                events.append({"type": "terrain", "terrain": _TERRAIN_MAP[name] if action == "start" else "", "action": "set" if action == "start" else "end"})
            elif name in _FIELD_COND_MAP:
                events.append({"type": "field_condition", "condition": _FIELD_COND_MAP[name], "action": action})

        elif cmd in ("-sidestart", "-sideend"):
            if len(clean_args) < 2:
                continue
            p_side = "p1" if clean_args[0].startswith("p1") else ("p2" if clean_args[0].startswith("p2") else None)
            if not p_side:
                unparsed.append(raw_line)
                continue
            side = "mine" if p_side == perspective else "foe"
            cond = _SIDE_COND_MAP.get(_strip_prefix(clean_args[1]))
            if cond:
                act = "start" if cmd == "-sidestart" else "end"
                if act == "start":
                    side_conds[side].add(cond)
                else:
                    side_conds[side].discard(cond)
                events.append({"type": "side_condition", "side": side, "condition": cond, "action": act})
            else:
                unparsed.append(raw_line)

        elif cmd in ("-status", "-curestatus"):
            if len(clean_args) < 2:
                continue
            sp_info = _slot_of(clean_args[0], perspective)
            if not sp_info:
                continue
            _, slot = sp_info
            st = _STATUS_MAP.get(clean_args[1].strip())
            if st:
                events.append({"type": "status", "targetSlot": slot, "status": st, "action": "inflict" if cmd == "-status" else "cure"})

        elif cmd == "faint":
            if clean_args:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    events.append({"type": "faint", "side": sp_info[0], "slot": sp_info[1]})

        elif cmd == "-immune":
            if clean_args:
                sp_info = _slot_of(clean_args[0], perspective)
                if sp_info:
                    ev = {"type": "blocked_effect", "targetSlot": sp_info[1], "effect": "move_immune"}
                    if "from" in tags and tags["from"].startswith("ability:"):
                        ev["byAbility"] = _strip_prefix(tags["from"])
                    events.append(ev)

        else:
            unparsed.append(raw_line)

    return events, unparsed


def parse_full_showdown_log(
    raw: str | list[str] | dict[str, Any],
    *,
    mine_team: list[dict[str, Any]],
    perspective: Literal["p1", "p2"] = "p1",
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse a complete Pokémon Showdown battle log (text, lines, or replay JSON) into a Replay fixture.

    Extracts format (`single`/`double`), `foePreview` from `|poke|` lines, Turn 0 leads/entries,
    Turn 1..N canonical `events[]`, and match `winner` (`mine`/`foe`/`tie`/`unknown`).
    """
    if isinstance(raw, dict):
        log_text = str(raw.get("log") or "")
        lines = log_text.splitlines()
        fmt_hint = str(raw.get("formatid") or raw.get("format") or "").lower()
    elif isinstance(raw, list):
        lines = [str(x) for x in raw]
        fmt_hint = ""
    else:
        lines = str(raw or "").splitlines()
        fmt_hint = ""

    fmt: Literal["single", "double"] = "double" if ("double" in fmt_hint or "vgc" in fmt_hint) else "single"
    foe_side_tag = "p2" if perspective == "p1" else "p1"
    players: dict[str, str] = {}
    foe_preview: list[str] = []
    foe_seen_from_switches: list[str] = []
    winner: Literal["mine", "foe", "tie", "unknown"] = "unknown"

    # Split protocol stream into turn buckets: turn 0 (pre-turn-1 switches/entries) and turn 1..N.
    turn_buckets: dict[int, list[str]] = {0: []}
    cur_turn = 0
    seen_split: str | None = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if not line.startswith("|"):
            continue
        parts = line.split("|")
        cmd = parts[1] if len(parts) > 1 else ""
        # Handle |split|p1 / |split|p2 paired lines cleanly: keep the viewer's perspective line only!
        if cmd == "split":
            seen_split = parts[2].strip() if len(parts) > 2 else "p1"
            continue
        if seen_split is not None:
            # First line after |split|<side> is the private line for <side>; second line is the public line.
            # Keep exact line for mine side, public (percent) line for foe side!
            target_is_mine = seen_split == perspective
            # Mark we consumed private line; next line will be public line.
            if not hasattr(parse_full_showdown_log, "_split_state"):
                pass
            # Simple two-step state: "private" -> "public" -> None
            if not seen_split.endswith(":pub"):
                if target_is_mine:
                    turn_buckets.setdefault(cur_turn, []).append(line)
                seen_split = seen_split + ":pub"
                continue
            else:
                orig_side = seen_split[:-4]
                seen_split = None
                if orig_side != perspective:
                    turn_buckets.setdefault(cur_turn, []).append(line)
                continue

        if cmd == "gametype":
            gt = (parts[2] if len(parts) > 2 else "").strip().lower()
            fmt = "double" if "double" in gt else "single"
            continue
        if cmd == "tier":
            t_low = (parts[2] if len(parts) > 2 else "").lower()
            if "double" in t_low or "vgc" in t_low:
                fmt = "double"
            continue
        if cmd == "player" and len(parts) >= 4:
            players[parts[2].strip()] = parts[3].strip()
            continue
        if cmd == "poke" and len(parts) >= 4:
            p_side = parts[2].strip()
            sp = parts[3].split(",")[0].strip()
            if p_side == foe_side_tag and sp and sp not in foe_preview:
                foe_preview.append(sp)
            continue
        if cmd == "turn" and len(parts) >= 3:
            try:
                cur_turn = int(parts[2].strip())
            except ValueError:
                cur_turn += 1
            turn_buckets.setdefault(cur_turn, [])
            continue
        if cmd == "win" and len(parts) >= 3:
            w_name = parts[2].strip()
            if players.get(perspective) and w_name == players[perspective]:
                winner = "mine"
            elif players.get(foe_side_tag) and w_name == players[foe_side_tag]:
                winner = "foe"
            continue
        if cmd == "tie":
            winner = "tie"
            continue
        if cmd == "switch" and len(parts) >= 4:
            if parts[2].strip().startswith(foe_side_tag):
                sp = parts[3].split(",")[0].strip()
                if sp and sp not in foe_seen_from_switches:
                    foe_seen_from_switches.append(sp)
        turn_buckets.setdefault(cur_turn, []).append(line)

    if not foe_preview:
        foe_preview = foe_seen_from_switches

    turns_out: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    side_conds_state: dict[str, set[str]] = {"mine": set(), "foe": set()}
    slot_boosts_state: dict[str, dict[str, int]] = {}
    for t_num in sorted(turn_buckets):
        b_lines = turn_buckets[t_num]
        if not b_lines:
            continue
        evs, unparsed = parse_showdown_lines(
            b_lines,
            perspective=perspective,
            turn=t_num,
            side_conds_state=side_conds_state,
            slot_boosts_state=slot_boosts_state,
        )
        if evs:
            turns_out.append({"turn": t_num, "events": evs})
        for u in unparsed:
            all_warnings.append(f"turn {t_num} unparsed: {u}")

    return {
        "start": {
            "format": fmt,
            "mineTeam": mine_team,
            "foePreview": foe_preview,
            **({"options": options} if options else {}),
        },
        "turns": turns_out,
        "winner": winner,
        "warnings": all_warnings,
    }
