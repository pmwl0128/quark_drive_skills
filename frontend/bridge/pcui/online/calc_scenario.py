"""Deterministic battle scenarios for the QA calc tools (frontend/design.md §7.2).

A question such as "how many Attack SP does a Shell-Smash-passed Garchomp need for Poison Jab to OHKO a max
physically bulky Primarina" needs three things a small model does badly by itself: an exact battle state
(natures, SP, items, stat stages, field) layered on the most-used sets, Champions legality of the named
items/abilities/moves (the calc engine also knows items this game does not have), and a sweep over SP that
finds the cliff exactly instead of sampling it. The model only translates the wording into a scenario; this
module validates it, builds the calc payloads and solves the threshold in one tool call.

Goals are judged from the 16 damage rolls: one hit (OHKO / survive) and the 16x16 roll pairs of two hits
(2HKO / survive two). Residual damage, recovery, entry hazards and multi-turn changes are not modelled.
"""
from __future__ import annotations

import copy
from functools import lru_cache
from typing import Any, Callable, Mapping

from ..paths import load_quark_core

_battle_specs = load_quark_core("battle_specs")

SPREAD_KEYS = ("hp", "atk", "def", "spa", "spd", "spe")
BOOST_KEYS = ("atk", "def", "spa", "spd", "spe")
ACCURACY_BOOST_KEYS = ("accuracy", "evasion")
ALL_BOOST_KEYS = (*BOOST_KEYS, *ACCURACY_BOOST_KEYS)
SP_MAX, SP_TOTAL = 32, 66
STATUSES = _battle_specs.CANONICAL_STATUSES
PRESET_IDS = _battle_specs.PRESET_IDS
WEATHERS = {"rain": "Rain", "sun": "Sun", "sand": "Sand", "snow": "Snow"}
TERRAINS = {"electric": "Electric", "grassy": "Grassy", "psychic": "Psychic", "misty": "Misty"}
SCREENS = ("reflect", "light_screen", "aurora_veil")
DEFENDER_SIDE_BOOLS = (*SCREENS, "friend_guard", "stealth_rock")
ATTACKER_SIDE_BOOLS = ("helping_hand", "battery", "power_spot", "steely_spirit", "charge", "flower_gift")
FIELD_GLOBAL_BOOLS = (
    "gravity", "magic_room", "wonder_room",
    "beads_of_ruin", "sword_of_ruin", "tablets_of_ruin", "vessel_of_ruin",
)

# Authoritative Gen 9 / Champions move mechanic tables (verified against Showdown mod:champions).
MINIMIZE_DOUBLE_MOVES: frozenset[str] = frozenset({
    "Body Slam", "Dragon Rush", "Flying Press", "Heat Crash", "Heavy Slam",
    "Malicious Moonsault", "Steamroller", "Stomp", "Supercell Slam",
})
IGNORE_EVASION_MOVES: frozenset[str] = frozenset({
    "Chip Away", "Darkest Lariat", "Nihil Light", "Sacred Sword",
})
OHKO_MOVES: frozenset[str] = frozenset({
    "Fissure", "Guillotine", "Horn Drill", "Sheer Cold",
})
SCREEN_IGNORING_MOVES: frozenset[str] = frozenset({
    "Brick Break", "Psychic Fangs", "Raging Bull",
})
BYPASS_SUBSTITUTE_ATTACK_MOVES: frozenset[str] = frozenset({
    "Alluring Voice", "Boomburst", "Bug Buzz", "Clanging Scales", "Eerie Spell",
    "Hyper Voice", "Hyperspace Fury", "Hyperspace Hole", "Overdrive", "Psychic Noise",
    "Round", "Snarl", "Snore", "Sparkling Aria", "Spectral Thief", "Torch Song", "Uproar",
})
SOUND_MOVES: frozenset[str] = frozenset({
    "Alluring Voice", "Boomburst", "Bug Buzz", "Clanging Scales", "Clangorous Soul",
    "Dragon Cheer", "Eerie Spell", "Heal Bell", "Howl", "Hyper Voice", "Metal Sound",
    "Noble Roar", "Overdrive", "Parting Shot", "Perish Song", "Psychic Noise", "Roar",
    "Round", "Screech", "Sing", "Snarl", "Snore", "Sparkling Aria", "Torch Song", "Uproar",
})
BYPASS_SUBSTITUTE_MOVES: frozenset[str] = frozenset({
    *BYPASS_SUBSTITUTE_ATTACK_MOVES, *SOUND_MOVES,
    "After You", "Aromatic Mist", "Attract", "Coaching", "Conversion 2", "Curse",
    "Defog", "Destiny Bond", "Disable", "Encore", "Fairy Lock", "Guard Swap", "Haze",
    "Helping Hand", "Imprison", "Instruct", "Life Dew", "Magnetic Flux", "Power Swap",
    "Psych Up", "Reflect Type", "Role Play", "Skill Swap", "Speed Swap", "Spite",
    "Taunt", "Teatime", "Torment", "Whirlwind",
})
POWDER_MOVES: frozenset[str] = frozenset({
    "Cotton Spore", "Magic Powder", "Poison Powder", "Powder", "Rage Powder",
    "Sleep Powder", "Spore", "Stun Spore",
})
BULLET_MOVES: frozenset[str] = frozenset({
    "Acid Spray", "Aura Sphere", "Beak Blast", "Bullet Seed", "Electro Ball",
    "Energy Ball", "Focus Blast", "Gyro Ball", "Mist Ball", "Pollen Puff",
    "Pyro Ball", "Rock Blast", "Rock Wrecker", "Seed Bomb", "Shadow Ball",
    "Sludge Bomb", "Syrup Bomb", "Weather Ball", "Zap Cannon",
})
WIND_MOVES: frozenset[str] = frozenset({
    "Air Cutter", "Bleakwind Storm", "Blizzard", "Heat Wave", "Hurricane",
    "Icy Wind", "Petal Blizzard", "Sandsear Storm", "Sandstorm", "Springtide Storm",
    "Tailwind", "Whirlwind", "Wildbolt Storm",
})
MOLD_BREAKER_ABILITIES: frozenset[str] = frozenset({"Mold Breaker", "Turboblaze", "Teravolt"})
MOLD_BREAKER_MOVES: frozenset[str] = frozenset({"Moongeist Beam", "Sunsteel Strike", "Photon Geyser"})
PRIORITY_BLOCK_ABILITIES: frozenset[str] = frozenset({"Armor Tail", "Queenly Majesty", "Dazzling"})
REFLECTABLE_STATUS_MOVES: frozenset[str] = frozenset({
    "Attract", "Charm", "Confuse Ray", "Cotton Spore", "Defog", "Disable", "Encore",
    "Entrainment", "Fake Tears", "Feather Dance", "Gastro Acid", "Glare", "Heal Block",
    "Hypnosis", "Leech Seed", "Metal Sound", "Noble Roar", "Parting Shot", "Poison Gas",
    "Poison Powder", "Roar", "Sand Attack", "Scary Face", "Screech", "Simple Beam",
    "Sing", "Sleep Powder", "Smokescreen", "Soak", "Spikes", "Spore", "Stealth Rock",
    "Sticky Web", "Strength Sap", "String Shot", "Stun Spore", "Sweet Scent", "Taunt",
    "Thunder Wave", "Tickle", "Torment", "Toxic", "Toxic Spikes", "Whirlwind",
    "Will-O-Wisp", "Worry Seed", "Yawn",
})
SLEEP_STATUS_MOVES: frozenset[str] = frozenset({"Dark Void", "Hypnosis", "Sing", "Sleep Powder", "Spore", "Yawn"})
PARALYZE_STATUS_MOVES: frozenset[str] = frozenset({"Glare", "Stun Spore", "Thunder Wave"})
POISON_STATUS_MOVES: frozenset[str] = frozenset({"Poison Gas", "Poison Powder", "Toxic"})
BURN_STATUS_MOVES: frozenset[str] = frozenset({"Will-O-Wisp"})
MENTAL_STATUS_MOVES: frozenset[str] = frozenset({"Attract", "Disable", "Encore", "Heal Block", "Taunt", "Torment"})
SELF_OR_FIELD_STATUS_MOVES: frozenset[str] = frozenset({
    "Acid Armor", "Agility", "Amnesia", "Aurora Veil", "Belly Drum", "Bulk Up",
    "Calm Mind", "Coil", "Cosmic Power", "Curse", "Detect", "Dragon Cheer",
    "Dragon Dance", "Electric Terrain", "Endure", "Grassy Terrain", "Gravity",
    "Haze", "Heal Bell", "Helping Hand", "Howl", "Iron Defense", "Life Dew",
    "Light Screen", "Minimize", "Misty Terrain", "Nasty Plot", "Protect",
    "Psychic Terrain", "Quiver Dance", "Rain Dance", "Recover", "Reflect",
    "Rest", "Roost", "Safeguard", "Sandstorm", "Shell Smash", "Shelter",
    "Slack Off", "Sleep Talk", "Snowscape", "Soft-Boiled", "Spikes",
    "Stealth Rock", "Sticky Web", "Stockpile", "Substitute", "Sunny Day",
    "Swords Dance", "Synthesis", "Tailwind", "Toxic Spikes", "Trick Room",
    "Wide Guard", "Quick Guard", "Wish",
})
VOLATILE_BOOL_KEYS: tuple[str, ...] = ("minimized", "substitute", "digging", "diving", "flying", "glaive_rush")
INTIMIDATE_IMMUNE_ABILITIES: frozenset[str] = frozenset({
    "Clear Body", "White Smoke", "Hyper Cutter", "Full Metal Body",
    "Inner Focus", "Oblivious", "Own Tempo", "Scrappy",
    "Contrary", "Guard Dog", "Defiant", "Mirror Armor",
})
IGNORE_POSITIVE_EVASION_ABILITIES: frozenset[str] = frozenset({
    "Keen Eye", "Illuminate", "Mind's Eye",
})
PLUS_NATURE = {"atk": "Adamant", "spa": "Modest", "def": "Bold", "spd": "Calm", "spe": "Jolly"}
NEUTRAL_NATURE = "Serious"
SOLVE_FOR = ("attacker.atk", "attacker.spa", "attacker.spe", "defender.hp", "defender.def",
             "defender.spd", "defender.spe", "defender.bulk")
GOALS = ("ohko", "2hko", "survive", "survive_2", "outspeed")
COMPARE_ITEMS_MAX = 3
NO_ITEM = {"", "none", "no item", "无", "無", "无道具", "無道具", "なし", "持ち物なし"}
# Held items that change only Speed (kept for back-compat; isolate_unstated_build drops any unstated
# non-Mega item when a build's spread or nature is explicitly specified without an item).
SPEED_ITEMS = frozenset({"Choice Scarf"})
# Abilities that set weather or terrain on entry (or on Mega Evolution). The calc applies only stated field.
WEATHER_ABILITIES = dict(_battle_specs.WEATHER_ABILITIES)
TERRAIN_ABILITIES = dict(_battle_specs.TERRAIN_ABILITIES)


class ScenarioError(ValueError):
    """A scenario the model can fix (unknown or illegal name, bad SP, contradictory goal); the message is
    returned to it as the tool result."""


class NotInGame(ScenarioError):
    """The dex refused a stated entity for this game (an item, move or ability Champions does not have,
    or a Mega without its own stone). That refusal is itself the grounded answer."""


@lru_cache(maxsize=1)
def nature_table() -> dict[str, tuple[str, str | None, str | None]]:
    """Every dex nature name and alias, lower-cased -> (canonical, raised stat, lowered stat); a neutral
    nature raises and lowers nothing."""
    from .. import mappers
    conn = mappers._conn()
    rows = {}
    for canonical, up, down in conn.execute("select canonical, up_stat, down_stat from natures"):
        up, down = (up or None), (down or None)
        rows[str(canonical)] = (str(canonical), None if up == down else up, None if up == down else down)
    out = {name.lower(): row for name, row in rows.items()}
    for alias, canonical in conn.execute("select alias, canonical from aliases where kind = 'nature'"):
        if alias and canonical in rows:
            out.setdefault(str(alias).strip().lower(), rows[canonical])
    return out


def nature_effect(nature: str | None, stat: str) -> int:
    row = nature_table().get(str(nature or "").lower())
    if not row:
        return 0
    return 1 if row[1] == stat else -1 if row[2] == stat else 0


def resolve_strict(pool: Any, name: str, kind: str, timeout: float) -> str | None:
    """Exact dex canonical for a Champions-legal entity, or None: the calc engine accepts names this game
    does not have (Choice Band), so a fuzzy pass-through would compute an impossible set."""
    doc = pool.request_json("dex", ["resolve", name, "--format", "json", "--kind", kind, "--strict"],
                            timeout=timeout)
    for entry in doc if isinstance(doc, list) else []:
        if isinstance(entry, dict) and entry.get("ok") and entry.get("canonical"):
            return str(entry["canonical"])
    return None


def apply_set(pool: Any, combatant: dict, spec: Any, side: str, timeout: float) -> dict:
    """`combatant` (the most-used set) with the explicit parts of `spec` replacing it. `preset` expands
    spread+nature idioms; `sps` (or `evs`) replaces the whole spread (omitted stat = 0, or layers onto
    `preset` when both are supplied); `item` "none" removes the item."""
    if spec in (None, {}):
        return copy.deepcopy(combatant)
    if not isinstance(spec, dict):
        raise ScenarioError(f"{side}_set must be an object")
    if "sps" in spec and "evs" in spec:
        raise ScenarioError(f"{side}_set: provide either sps or evs, not both")
    out = copy.deepcopy(combatant)
    preset_sps: dict[str, int] | None = None
    preset_nature: str | None = None
    if spec.get("preset") not in (None, "", []):
        try:
            preset_sps, preset_nature, _ = _battle_specs.expand_presets(spec["preset"])
        except ValueError as exc:
            raise ScenarioError(f"{side}_set.preset: {exc}") from exc
    if "item" in spec:
        raw = str(spec.get("item") or "").strip()
        if raw.lower() in NO_ITEM:
            out.pop("item", None)
        else:
            item = resolve_strict(pool, raw, "item", timeout)
            if item is None:
                raise NotInGame(f"item {raw!r} is not in Pokemon Champions; use another item or none")
            out["item"] = item
    if spec.get("ability"):
        raw = str(spec["ability"]).strip()
        ability = resolve_strict(pool, raw, "ability", timeout)
        if ability is None:
            raise NotInGame(f"ability {raw!r} is not in Pokemon Champions")
        out["ability"] = ability
    if spec.get("nature"):
        row = nature_table().get(str(spec["nature"]).strip().lower())
        if row is None:
            raise ScenarioError(f"unknown nature {spec['nature']!r}")
        out["nature"] = row[0]
    elif preset_nature:
        out["nature"] = preset_nature
    elif any(k in spec for k in ("preset", "sps", "evs")):
        out["nature"] = NEUTRAL_NATURE
    if preset_sps is not None:
        out["sps"] = dict(preset_sps)
    if "evs" in spec:
        try:
            converted = _battle_specs.evs_to_sps(spec["evs"])
            norm_evs = _battle_specs.canonical_spread(dict(spec["evs"]))
        except ValueError as exc:
            raise ScenarioError(f"{side}_set.evs: {exc}") from exc
        if preset_sps is not None:
            merged = {**out["sps"], **{k: converted[k] for k in norm_evs}}
            if sum(merged.values()) > SP_TOTAL:
                raise ScenarioError(f"{side}_set.evs: combined SP totals {sum(merged.values())}; at most {SP_TOTAL}")
            out["sps"] = merged
        else:
            out["sps"] = converted
        nonzero_evs = {k: v for k, v in norm_evs.items() if v}
        if nonzero_evs:
            nonzero_sps = {k: converted[k] for k in nonzero_evs}
            out.setdefault("_notes", []).append(
                f"{side}: 252-system EVs {nonzero_evs} converted to exact Lv50 Champions SP {nonzero_sps}"
            )
    if "sps" in spec:
        checked, from_evs = check_sps_with_fallback(spec["sps"], side)
        if preset_sps is not None:
            norm_in = _battle_specs.canonical_spread(dict(spec["sps"]))
            merged = {**out["sps"], **{k: checked[k] for k in norm_in}}
            if sum(merged.values()) > SP_TOTAL:
                raise ScenarioError(f"{side}_set.sps totals {sum(merged.values())}; at most {SP_TOTAL} SP in total")
            out["sps"] = merged
        else:
            out["sps"] = checked
        if from_evs:
            norm_in = _battle_specs.canonical_spread(dict(spec["sps"]))
            nonzero_in = {k: v for k, v in norm_in.items() if v}
            nonzero_sps = {k: checked[k] for k in nonzero_in}
            out.setdefault("_notes", []).append(
                f"{side}: stated spread {nonzero_in} exceeds Champions' 32/66 SP cap; evaluated as 252-system EVs -> Lv50 Champions SP {nonzero_sps}"
            )
    if "boosts" in spec:
        boosts = spec["boosts"] or {}
        if not isinstance(boosts, dict):
            raise ScenarioError(f"{side}_set.boosts must be an object")
        clean = {}
        for key, value in boosts.items():
            norm_k = str(key).strip().lower()
            norm_k = {"acc": "accuracy", "eva": "evasion"}.get(norm_k, norm_k)
            if norm_k not in ALL_BOOST_KEYS or type(value) is not int or not -6 <= value <= 6:
                raise ScenarioError(
                    f"{side}_set.boosts: stages are atk/def/spa/spd/spe/accuracy/evasion integers -6..6"
                )
            if value:
                clean[norm_k] = value
        out["boosts"] = clean
    if spec.get("status"):
        match = _battle_specs.normalize_status(spec["status"])
        if match is None:
            raise ScenarioError(f"{side}_set.status must be one of {', '.join(STATUSES)}")
        out["status"] = match
    if "ability_on" in spec and spec["ability_on"] is not None:
        if not isinstance(spec["ability_on"], bool):
            raise ScenarioError(f"{side}_set.ability_on must be a boolean")
        out["ability_on"] = spec["ability_on"]
    if "cur_hp" in spec and "cur_hp_pct" in spec and spec["cur_hp"] is not None and spec["cur_hp_pct"] is not None:
        raise ScenarioError(f"{side}_set: provide either cur_hp or cur_hp_pct, not both")
    if "cur_hp" in spec and spec["cur_hp"] is not None:
        val = spec["cur_hp"]
        if type(val) is not int or not 1 <= val <= 999:
            raise ScenarioError(f"{side}_set.cur_hp must be an integer >= 1")
        out["cur_hp"] = val
        out.pop("cur_hp_pct", None)
    if "cur_hp_pct" in spec and spec["cur_hp_pct"] is not None:
        val = spec["cur_hp_pct"]
        if type(val) is not int or not 1 <= val <= 100:
            raise ScenarioError(f"{side}_set.cur_hp_pct must be an integer 1..100")
        out["cur_hp_pct"] = val
        out.pop("cur_hp", None)
    if "supreme_overlord" in spec and spec["supreme_overlord"] is not None:
        val = spec["supreme_overlord"]
        if type(val) is not int or not 0 <= val <= 5:
            raise ScenarioError(f"{side}_set.supreme_overlord must be an integer 0..5")
        if val:
            out["supreme_overlord"] = val
        else:
            out.pop("supreme_overlord", None)
    for bool_key in VOLATILE_BOOL_KEYS:
        if bool_key in spec and spec[bool_key] is not None:
            if not isinstance(spec[bool_key], bool):
                raise ScenarioError(f"{side}_set.{bool_key} must be a boolean")
            if spec[bool_key]:
                out[bool_key] = True
            else:
                out.pop(bool_key, None)
    return out


def check_sps_with_fallback(sps: Any, side: str) -> tuple[dict[str, int], bool]:
    if not isinstance(sps, dict):
        raise ScenarioError(f"{side}_set.sps must be an object")
    try:
        return _battle_specs.normalize_spread_or_evs(sps)
    except ValueError as exc:
        raise ScenarioError(f"{side}_set.sps: {exc}") from exc


def check_sps(sps: Any, side: str) -> dict[str, int]:
    checked, _ = check_sps_with_fallback(sps, side)
    return checked


def field_payload(fmt: str, field: Any) -> dict:
    """The calc engine's field object from the tool's flat field options."""
    if field in (None, {}):
        return {"format": fmt}
    if not isinstance(field, dict):
        raise ScenarioError("field must be an object")
    out: dict[str, Any] = {"format": fmt}
    weather = str(field.get("weather") or "").strip().lower()
    if weather:
        if weather not in WEATHERS:
            raise ScenarioError(f"field.weather must be one of {', '.join(WEATHERS)}")
        out["weather"] = WEATHERS[weather]
    terrain = str(field.get("terrain") or "").strip().lower()
    if terrain:
        if terrain not in TERRAINS:
            raise ScenarioError(f"field.terrain must be one of {', '.join(TERRAINS)}")
        out["terrain"] = TERRAINS[terrain]
    defender_side: dict[str, Any] = {k: True for k in DEFENDER_SIDE_BOOLS if field.get(k)}
    if field.get("defender_tailwind"):
        defender_side["tailwind"] = True
    if "spikes" in field and field["spikes"] is not None:
        sp_layers = field["spikes"]
        if type(sp_layers) is not int or not 0 <= sp_layers <= 3:
            raise ScenarioError("field.spikes must be an integer 0..3")
        if sp_layers > 0:
            defender_side["spikes"] = sp_layers
    if defender_side:
        out["defenderSide"] = defender_side
    attacker_side: dict[str, Any] = {}
    for k in ATTACKER_SIDE_BOOLS:
        if field.get(k):
            if k == "flower_gift":
                attacker_side["flower_gift_atk"] = True
            else:
                attacker_side[k] = True
    if field.get("attacker_tailwind"):
        attacker_side["tailwind"] = True
    if attacker_side:
        out["attackerSide"] = attacker_side
    for gk in FIELD_GLOBAL_BOOLS:
        if field.get(gk):
            out[gk] = True
    return out


def validate_move_overrides(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if not raw:
        return {}
    out: dict[str, Any] = {}
    if "hits" in raw and raw["hits"] is not None:
        h = raw["hits"]
        if type(h) is not int or not 1 <= h <= 10:
            raise ScenarioError("hits must be an integer 1..10")
        out["hits"] = h
    if raw.get("single_target") is True:
        out["isSpread"] = False
    if "power" in raw and raw["power"] is not None:
        pw = raw["power"]
        if type(pw) is not int or not 1 <= pw <= 500:
            raise ScenarioError("power override must be an integer 1..500")
        out["power"] = pw
    return out


def _strip_calc_combatant(combatant: dict) -> dict:
    out = {k: v for k, v in combatant.items() if not k.startswith("_") and k != "substitute"}
    if isinstance(out.get("boosts"), dict):
        engine_boosts = {k: v for k, v in out["boosts"].items() if k in BOOST_KEYS and v}
        if engine_boosts:
            out["boosts"] = engine_boosts
        else:
            out.pop("boosts", None)
    return out


def calc_payload(attacker: dict, defender: dict, move: str, field: dict, crit: bool | None = None,
                 *, switch_in_drops: bool | None = None,
                 move_overrides: dict[str, Any] | None = None) -> dict:
    attacker = _strip_calc_combatant(attacker)
    defender = _strip_calc_combatant(defender)
    mv_entry: dict[str, Any] = {"name": move}
    if crit is not None:
        mv_entry["isCrit"] = crit
    if move_overrides:
        mv_entry.update(move_overrides)
    if len(mv_entry) > 1:
        attacker["moves"] = [mv_entry]
    payload: dict[str, Any] = {"attacker": attacker, "defender": defender, "move": move, "field": field}
    if switch_in_drops is False:
        payload["switch_in_drops"] = False
    return payload


def one_hit(doc: dict) -> tuple[list[int], int]:
    rolls = [int(d) for d in doc.get("damage") or [0]]
    return rolls, int(doc.get("defenderHP") or 0)


def _convolve_roll_arrays(roll_arrays: list[list[int]], target_hp: int) -> float:
    """Exact probability (0..1) that independent draws across `roll_arrays` sum to >= `target_hp`."""
    if target_hp <= 0 or not roll_arrays:
        return 0.0
    dist: dict[int, float] = {0: 1.0}
    for arr in roll_arrays:
        if not arr:
            return 0.0
        step = 1.0 / len(arr)
        nxt: dict[int, float] = {}
        for acc, p in dist.items():
            if acc >= target_hp:
                nxt[target_hp] = nxt.get(target_hp, 0.0) + p
            else:
                for r in arr:
                    ns = target_hp if acc + int(r) >= target_hp else acc + int(r)
                    nxt[ns] = nxt.get(ns, 0.0) + p * step
        dist = nxt
    return dist.get(target_hp, 0.0)


def goal_chance(doc: dict, goal: str) -> float:
    """Chance (0..1) that the goal holds for this calc, convolving independent multi-hit rolls when present."""
    rolls, hp = one_hit(doc)
    if hp <= 0:
        return 0.0
    raw_per_hit = doc.get("per_hit_rolls")
    if isinstance(raw_per_hit, list) and raw_per_hit and all(isinstance(a, list) and a for a in raw_per_hit):
        turn1 = [[int(x) for x in a] for a in raw_per_hit]
        if goal in ("ohko", "survive"):
            ko = _convolve_roll_arrays(turn1, hp)
        else:
            # Turn 2 repeats the stabilized post-hit-1 roll array (e.g. after Multiscale broke on Turn 1).
            turn2 = [turn1[-1]] * len(turn1)
            ko = _convolve_roll_arrays([*turn1, *turn2], hp)
    elif goal in ("ohko", "survive"):
        ko = sum(r >= hp for r in rolls) / len(rolls)
    else:
        ko = sum(a + b >= hp for a in rolls for b in rolls) / (len(rolls) ** 2)
    return ko if goal in ("ohko", "2hko") else 1.0 - ko


def met(chance: float, probability: str) -> bool:
    return chance >= 1.0 if probability == "guaranteed" else chance > 0.0


def summarize(doc: dict, goal: str) -> dict:
    """One SP point's result; the chance is named for what it measures, so a KO chance is never read as a
    survival chance."""
    key = "survive_chance_pct" if goal.startswith("survive") else "ko_chance_pct"
    return {"damage": f"{doc.get('min')}-{doc.get('max')}", "hp": doc.get("defenderHP"),
            "pct": f"{doc.get('minPercent')}-{doc.get('maxPercent')}%",
            key: round(100 * goal_chance(doc, goal), 2)}


GOAL_WORDS = {"ohko": "OHKO", "2hko": "2HKO", "survive": "survive one hit", "survive_2": "survive two hits"}


def _lane_name(lane: dict) -> str:
    return f"{lane.get('nature') or 'its nature'}, {lane.get('item') or 'no item'}"


def conclusions(solution: dict) -> list[str]:
    """One plain English line per lane, built from the numbers, for the model to restate rather than reread
    the arrays (the 10-25 eval: a small model swapped KO and survival chances and mixed up SP points)."""
    goal, sure = solution["goal"], solution.get("probability") == "guaranteed"
    lines = []
    for lane in solution["lanes"]:
        name = _lane_name(lane)
        if goal == "outspeed":
            target = solution["target"]
            if lane["min_sp"] is None:
                lines.append(f"{name}: no Spe SP outspeeds {target['name']} ({target['speed']}); 32 SP reaches "
                             f"{lane['speed_at_32']}.")
            else:
                tie = f"; {lane['tie_sp']} SP only ties" if lane.get("tie_sp") is not None else ""
                lines.append(f"{name}: {lane['min_sp']} Spe SP ({lane['speed_at_min']}) outspeeds {target['name']} "
                             f"({target['speed']}){tie}.")
            continue
        words = GOAL_WORDS[goal]
        if solution["solve_for"] == "defender.bulk":
            best = lane["at_max"]
            if lane.get("min_total_sp") is None:
                lines.append(f"{name}: no HP/{solution['stat']} SP split {'guarantees to ' if sure else 'can '}{words}; "
                             f"at 32/32 the survival chance is {best['survive_chance_pct']}% ({best['damage']} vs "
                             f"{best['hp']} HP).")
            else:
                lines.append(f"{name}: the fewest SP is {lane['min_total_sp']} ({lane['hp']} HP + "
                             f"{lane[solution['stat']]} {solution['stat']}) to {'surely ' if sure else ''}{words}.")
            continue
        stat = solution["solve_for"].split(".")[1]
        top, chance_key = lane["at_32"], next(k for k in lane["at_32"] if k.endswith("_chance_pct"))
        if top["damage"] == "0-0":
            lines.append(f"{name}: {solution['move']} deals no damage to the target at any SP (it is immune), so "
                         f"no {stat} SP can {words}." if goal in ("ohko", "2hko") else
                         f"{name}: {solution['move']} deals no damage (the target is immune), so it always survives.")
            continue
        if lane["min_sp"] is None:
            first = lane.get("first_sp_with_any_ko_chance")
            extra = f"; the first chance appears at {first} SP" if first is not None else ""
            lines.append(f"{name}: no {stat} SP {'guarantees the' if sure else 'gives any'} {words}; at 32 SP the "
                         f"{chance_key.replace('_pct', '').replace('_', ' ')} is {top[chance_key]}% ({top['damage']} vs "
                         f"{top['hp']} HP){extra}.")
        else:
            at = lane.get("at_min") or (lane["at_0"] if lane["min_sp"] == 0 else top)
            lines.append(f"{name}: {lane['min_sp']} {stat} SP {'guarantees the' if sure else 'gives a chance to'} "
                         f"{words} ({at['damage']} vs {at['hp']} HP).")
    return lines


def lanes_for(side_set: dict, stat: str, compare_items: list[str | None]) -> list[tuple[str | None, str | None]]:
    """(nature, item) lanes: the set's own nature, the nature raising the solved stat and a neutral one
    (deduplicated by their effect on that stat), each with the set's item and every compared item."""
    natures, effects = [], set()
    own = side_set.get("nature")
    candidates = [own] + ([PLUS_NATURE[stat], NEUTRAL_NATURE] if stat in PLUS_NATURE else [])
    for nature in candidates:
        effect = nature_effect(nature, stat) if stat in PLUS_NATURE else 0
        if nature is None and stat in PLUS_NATURE:
            continue
        if effect not in effects:
            effects.add(effect)
            natures.append(nature)
    items = [side_set.get("item")] + [i for i in compare_items if i != side_set.get("item")]
    return [(n, i) for n in (natures or [own]) for i in items]


def solve(run_calcs: Callable[[list[dict]], list[dict]], run_speeds: Callable[[list[dict]], list[dict]],
          attacker: dict, defender: dict, move: str, field: dict, *, solve_for: str, goal: str,
          probability: str = "guaranteed", compare_items: list[str | None] = (), crit: bool | None = None,
          switch_in_drops: bool | None = None, move_overrides: dict[str, Any] | None = None) -> dict:
    """The fewest SP on `solve_for` that reaches `goal`, per nature/item lane, with the result at 0 and 32 SP
    so a cliff that cannot be reached still says how close the best spread gets."""
    if solve_for not in SOLVE_FOR or goal not in GOALS or probability not in ("guaranteed", "any"):
        raise ScenarioError(f"solve_for must be one of {', '.join(SOLVE_FOR)}; goal one of {', '.join(GOALS)}; "
                            "probability guaranteed or any")
    side, stat = solve_for.split(".")
    if (goal == "outspeed") != (stat == "spe"):
        raise ScenarioError("outspeed is solved on a spe stat, and a spe stat only for outspeed")
    if goal in ("ohko", "2hko") and side != "attacker" or goal.startswith("survive") and side != "defender":
        raise ScenarioError("KO goals are solved on the attacker, survive goals on the defender")
    sets = {"attacker": attacker, "defender": defender}
    if goal == "outspeed":
        return _solve_speed(run_speeds, sets, side, compare_items)
    probe = run_calcs([calc_payload(attacker, defender, move, field, crit,
                                    switch_in_drops=switch_in_drops, move_overrides=move_overrides)])[0]
    if probe.get("error"):
        raise ScenarioError(str(probe["error"]))
    if stat == "bulk":
        stat = "def" if probe.get("category") == "Physical" else "spd"
        return _solve_bulk(run_calcs, sets, move, field, crit, goal, probability, stat, compare_items, probe,
                           switch_in_drops=switch_in_drops, move_overrides=move_overrides)
    lanes = []
    for nature, item in lanes_for(sets[side], stat, list(compare_items)):
        trial = copy.deepcopy(sets[side])
        if nature:
            trial["nature"] = nature
        if item:
            trial["item"] = item
        else:
            trial.pop("item", None)
        payloads = []
        for sp in range(SP_MAX + 1):
            point = copy.deepcopy(trial)
            point["sps"] = {**(trial.get("sps") or {}), stat: sp}
            pair = {**sets, side: point}
            payloads.append(calc_payload(pair["attacker"], pair["defender"], move, field, crit,
                                         switch_in_drops=switch_in_drops, move_overrides=move_overrides))
        docs = run_calcs(payloads)
        chances = [goal_chance(d, goal) for d in docs]
        reached = next((sp for sp, c in enumerate(chances) if met(c, probability)), None)
        lane = {"nature": trial.get("nature"), "item": trial.get("item"), "min_sp": reached,
                "at_0": summarize(docs[0], goal), "at_32": summarize(docs[-1], goal)}
        if reached is not None and reached not in (0, SP_MAX):
            lane["at_min"] = summarize(docs[reached], goal)
        if probability == "guaranteed" and goal in ("ohko", "2hko"):
            lane["first_sp_with_any_ko_chance"] = next((sp for sp, c in enumerate(chances) if c > 0), None)
        lanes.append(lane)
    return _finish({"solve_for": solve_for, "goal": goal, "probability": probability, "move": move,
                    "category": probe.get("category"), "lanes": lanes,
                    "note": f"min_sp = fewest SP on {stat} (0-32) for the goal; null = not reachable even at 32. "
                            "Other stats keep the stated set. Residual damage and hazards not modelled."})


def _finish(solution: dict) -> dict:
    return {"conclusion": conclusions(solution), **solution}


def _solve_bulk(run_calcs, sets, move, field, crit, goal, probability, stat, compare_items, probe,
                *, switch_in_drops: bool | None = None, move_overrides: dict[str, Any] | None = None) -> dict:
    """Fewest HP + defence SP for a survive goal: for every HP value a binary search on the defence stat,
    all HP values in one batch per step (survival only grows with either stat)."""
    if not goal.startswith("survive"):
        raise ScenarioError("defender.bulk is solved for survive goals")
    lanes = []
    for nature, item in lanes_for(sets["defender"], stat, list(compare_items)):
        trial = copy.deepcopy(sets["defender"])
        if nature:
            trial["nature"] = nature
        if item:
            trial["item"] = item
        else:
            trial.pop("item", None)

        def payload(hp: int, d: int) -> dict:
            point = copy.deepcopy(trial)
            point["sps"] = {**(trial.get("sps") or {}), "hp": hp, stat: d}
            return calc_payload(sets["attacker"], point, move, field, crit,
                                switch_in_drops=switch_in_drops, move_overrides=move_overrides)
        low, high = [0] * (SP_MAX + 1), [SP_MAX + 1] * (SP_MAX + 1)   # high: first known success (33 = none)
        top = run_calcs([payload(hp, SP_MAX) for hp in range(SP_MAX + 1)])
        for hp, doc in enumerate(top):
            if not met(goal_chance(doc, goal), probability):
                low[hp] = SP_MAX + 1
            else:
                high[hp] = SP_MAX
        while True:
            open_hp = [hp for hp in range(SP_MAX + 1) if low[hp] < high[hp]]
            if not open_hp:
                break
            mids = {hp: (low[hp] + high[hp]) // 2 for hp in open_hp}
            docs = run_calcs([payload(hp, mids[hp]) for hp in open_hp])
            for hp, doc in zip(open_hp, docs):
                if met(goal_chance(doc, goal), probability):
                    high[hp] = mids[hp]
                else:
                    low[hp] = mids[hp] + 1
        options = [(hp + high[hp], hp, high[hp]) for hp in range(SP_MAX + 1) if high[hp] <= SP_MAX]
        best = min(options, default=None, key=lambda o: (o[0], -o[1]))
        lane = {"nature": trial.get("nature"), "item": trial.get("item"),
                "at_max": summarize(top[-1], goal)}
        if best:
            lane.update(min_total_sp=best[0], hp=best[1], **{stat: best[2]},
                        min_def_at_hp32=high[SP_MAX] if high[SP_MAX] <= SP_MAX else None)
        else:
            lane["min_total_sp"] = None
        lanes.append(lane)
    return _finish({"solve_for": "defender.bulk", "stat": stat, "goal": goal, "probability": probability,
                    "move": move, "category": probe.get("category"), "lanes": lanes,
                    "note": f"min_total_sp = fewest HP+{stat} SP for the goal (null = unreachable even at 32/32; "
                            "at_max is the 32/32 result). Residual damage and hazards not modelled."})


def _solve_speed(run_speeds, sets, side, compare_items) -> dict:
    other = "defender" if side == "attacker" else "attacker"
    target_doc = run_speeds([speed_item(sets[other])])[0]
    target = target_doc.get("finalSpeed")
    if not isinstance(target, int):
        raise ScenarioError("the other side's speed could not be computed")
    lanes = []
    for nature, item in lanes_for(sets[side], "spe", list(compare_items)):
        trial = copy.deepcopy(sets[side])
        if nature:
            trial["nature"] = nature
        if item:
            trial["item"] = item
        else:
            trial.pop("item", None)
        docs = run_speeds([speed_item({**trial, "sps": {**(trial.get("sps") or {}), "spe": sp}})
                           for sp in range(SP_MAX + 1)])
        speeds = [d.get("finalSpeed") for d in docs]
        reached = next((sp for sp, s in enumerate(speeds) if isinstance(s, int) and s > target), None)
        tie = next((sp for sp, s in enumerate(speeds) if s == target), None)
        lanes.append({"nature": trial.get("nature"), "item": trial.get("item"), "min_sp": reached,
                      "speed_at_min": speeds[reached] if reached is not None else None,
                      "tie_sp": tie, "speed_at_0": speeds[0], "speed_at_32": speeds[-1]})
    return _finish({"solve_for": f"{side}.spe", "goal": "outspeed",
                    "target": {"name": sets[other].get("name"), "speed": target}, "lanes": lanes,
                    "note": "min_sp = fewest Spe SP to move strictly first (null = not reachable at 32); tie_sp = SP "
                            "that only ties. Tailwind, Trick Room, priority and speed abilities not modelled."})


def speed_item(combatant: dict, field: dict | None = None) -> dict:
    out = {"name": combatant["name"]}
    for key in ("nature", "item", "ability"):
        if combatant.get(key):
            out[key] = combatant[key]
    spe = (combatant.get("sps") or {}).get("spe")
    out["sps"] = {"spe": int(spe or 0)}
    if (combatant.get("boosts") or {}).get("spe"):
        out["boosts"] = {"spe": combatant["boosts"]["spe"]}
    if combatant.get("status") and combatant["status"] != "Healthy":
        out["status"] = combatant["status"]
    if field:
        out["field"] = dict(field)
    return out


def isolate_unstated_build(combatant: dict, spec: Any, side: str, *, is_mega: bool = False) -> list[str]:
    """Isolate an explicitly stated spread/nature build from unstated ladder items and natures."""
    if not isinstance(spec, dict) or not spec:
        return []
    preset_nature = None
    if spec.get("preset") not in (None, "", []):
        try:
            _, preset_nature, _ = _battle_specs.expand_presets(spec["preset"])
        except ValueError:
            preset_nature = None
    return _battle_specs.isolate_stated_build(
        combatant, spec, is_mega=is_mega, side=side, preset_nature=preset_nature
    )


def drop_unstated_speed_item(combatant: dict, spec: Any, side: str) -> str | None:
    """Back-compat wrapper around `isolate_unstated_build`."""
    notes = isolate_unstated_build(combatant, spec, side, is_mega=False)
    return notes[0] if notes else None


def _chain_mod_4096(current: int, num: int, den: int = 4096) -> int:
    mod = (num * 4096 + den // 2) // den if den != 4096 else num
    return (current * mod + 2048) >> 12


def _poke_round_4096(val: int, mod_4096: int) -> int:
    # Showdown Battle.modify fixed-point: floor((val * mod + 2048 - 1) / 4096) == 0.5 rounds down.
    prod = val * mod_4096
    rem = prod & 0xFFF
    return (prod >> 12) + (1 if rem > 0x800 else 0)


def compute_move_accuracy(
    move_info: dict[str, Any],
    attacker: dict[str, Any],
    defender: dict[str, Any],
    field: dict[str, Any],
    *,
    attacker_types: list[str] | tuple[str, ...] = (),
    defender_types: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Compute exact Gen 9 / Champions move accuracy (matching Showdown `hitStepAccuracy`)."""
    move_name = str(move_info.get("name") or "")
    category = str(move_info.get("category") or "")
    base_acc = move_info.get("accuracy")
    atk_ab = "" if defender.get("ability") == "Neutralizing Gas" else str(attacker.get("ability") or "")
    dfd_ab = "" if attacker.get("ability") == "Neutralizing Gas" else str(defender.get("ability") or "")
    atk_item = "" if atk_ab == "Klutz" else str(attacker.get("item") or "")
    dfd_item = "" if dfd_ab == "Klutz" else str(defender.get("item") or "")
    weather = "" if atk_ab in ("Air Lock", "Cloud Nine") or dfd_ab in ("Air Lock", "Cloud Nine") else str(field.get("weather") or "")

    # 1. Unconditional / state-triggered sure-hit checks
    if atk_ab == "No Guard" or dfd_ab == "No Guard":
        if move_name == "Sheer Cold" and "Ice" in defender_types:
            return {"baseAccuracy": base_acc, "effectiveAccuracyPct": 0, "alwaysHits": False,
                    "immune": True, "reason": "Ice-type Pokemon are immune to Sheer Cold"}
        return {"baseAccuracy": base_acc, "effectiveAccuracyPct": 100, "alwaysHits": True,
                "reason": "No Guard makes moves used by or against its bearer always hit"}

    if defender.get("glaive_rush") and category != "Status":
        return {
            "baseAccuracy": base_acc,
            "effectiveAccuracyPct": 100,
            "alwaysHits": True,
            "reason": "Attacks targeting a Pokemon that used Glaive Rush last turn always hit and deal 2x damage",
        }

    if defender.get("digging"):
        if move_name not in ("Earthquake", "Magnitude", "Fissure"):
            return {
                "baseAccuracy": base_acc,
                "effectiveAccuracyPct": 0,
                "alwaysHits": False,
                "semiInvulnerableMiss": True,
                "reason": f"Target is underground (Dig): {move_name} misses unless No Guard is active (Earthquake/Magnitude hit for 2x damage; Fissure can hit)",
            }
    elif defender.get("diving"):
        if move_name not in ("Surf", "Whirlpool"):
            return {
                "baseAccuracy": base_acc,
                "effectiveAccuracyPct": 0,
                "alwaysHits": False,
                "semiInvulnerableMiss": True,
                "reason": f"Target is underwater (Dive): {move_name} misses unless No Guard is active (Surf/Whirlpool hit for 2x damage)",
            }
    elif defender.get("flying"):
        if move_name not in ("Gust", "Twister", "Thunder", "Hurricane", "Sky Uppercut", "Smack Down"):
            return {
                "baseAccuracy": base_acc,
                "effectiveAccuracyPct": 0,
                "alwaysHits": False,
                "semiInvulnerableMiss": True,
                "reason": f"Target is airborne (Fly/Bounce): {move_name} misses unless No Guard is active (Thunder/Hurricane/Sky Uppercut/Smack Down hit; Gust/Twister hit for 2x damage)",
            }

    if defender.get("minimized") and move_name in MINIMIZE_DOUBLE_MOVES:
        return {
            "baseAccuracy": base_acc,
            "effectiveAccuracyPct": 100,
            "alwaysHits": True,
            "minimizedBonus": "sure hit (bypasses evasion) and 2x final damage against a Minimized target",
            "reason": f"{move_name} always hits a target under Minimize regardless of evasion stages, and deals 2x damage",
        }

    if base_acc is None or base_acc is True:
        return {"baseAccuracy": None, "effectiveAccuracyPct": 100, "alwaysHits": True,
                "reason": f"{move_name} checks no accuracy (always hits unless target is semi-invulnerable)"}

    if move_name == "Toxic" and "Poison" in attacker_types:
        return {"baseAccuracy": base_acc, "effectiveAccuracyPct": 100, "alwaysHits": True,
                "reason": "Poison-type Pokemon using Toxic always hit"}

    if move_name == "Blizzard" and weather == "Snow":
        return {"baseAccuracy": base_acc, "effectiveAccuracyPct": 100, "alwaysHits": True,
                "reason": "Blizzard bypasses accuracy checks and always hits in Snow"}

    if move_name in ("Thunder", "Hurricane", "Bleakwind Storm", "Wildbolt Storm", "Sandsear Storm") and weather == "Rain" and dfd_item != "Utility Umbrella":
        return {"baseAccuracy": base_acc, "effectiveAccuracyPct": 100, "alwaysHits": True,
                "reason": f"{move_name} bypasses accuracy checks and always hits in Rain"}

    # 2. OHKO moves (Lv50 vs Lv50 in Champions: ignores accuracy/evasion stages and accuracy items)
    if move_name in OHKO_MOVES or move_info.get("is_ohko"):
        if move_name == "Sheer Cold" and "Ice" in defender_types:
            return {"baseAccuracy": int(base_acc), "effectiveAccuracyPct": 0, "alwaysHits": False,
                    "immune": True, "reason": "Ice-type Pokemon are immune to Sheer Cold"}
        ohko_acc = 20 if (move_name == "Sheer Cold" and "Ice" not in attacker_types) else 30
        return {
            "baseAccuracy": int(base_acc),
            "effectiveAccuracyPct": ohko_acc,
            "alwaysHits": False,
            "reason": f"OHKO move at equal Lv50 ignores accuracy/evasion stages ({ohko_acc}% accuracy)",
        }

    # 3. Weather / Wonder Skin base overrides
    acc = int(base_acc)
    modifiers: list[str] = []
    if move_name in ("Thunder", "Hurricane") and weather == "Sun" and dfd_item != "Utility Umbrella":
        acc = 50
        modifiers.append(f"{move_name} drops to 50% base accuracy in Sun")
    if dfd_ab == "Wonder Skin" and category == "Status" and acc > 50:
        acc = 50
        modifiers.append("defender's Wonder Skin sets Status move base accuracy to 50%")

    # 4. 4096 fixed-point ModifyAccuracy chain
    chain = 4096
    if atk_ab == "Compound Eyes":
        chain = _chain_mod_4096(chain, 5325)
        modifiers.append("Compound Eyes (1.3x)")
    if atk_ab == "Victory Star":
        chain = _chain_mod_4096(chain, 4506)
        modifiers.append("Victory Star (1.1x)")
    if atk_ab == "Hustle" and category == "Physical":
        chain = _chain_mod_4096(chain, 3277)
        modifiers.append("Hustle (0.8x on Physical moves)")
    if dfd_ab == "Sand Veil" and weather == "Sand":
        chain = _chain_mod_4096(chain, 3277)
        modifiers.append("Sand Veil in Sand (0.8x)")
    if dfd_ab == "Snow Cloak" and weather == "Snow":
        chain = _chain_mod_4096(chain, 3277)
        modifiers.append("Snow Cloak in Snow (0.8x)")
    if atk_item == "Wide Lens":
        chain = _chain_mod_4096(chain, 4505)
        modifiers.append("Wide Lens (1.1x)")
    if dfd_item in ("Bright Powder", "Lax Incense"):
        chain = _chain_mod_4096(chain, 3686)
        modifiers.append(f"{dfd_item} (0.9x)")
    if field.get("gravity"):
        chain = _chain_mod_4096(chain, 6840)
        modifiers.append("Gravity (5/3x)")
    if chain != 4096:
        acc = _poke_round_4096(acc, chain)

    # 5. Accuracy and Evasion stages
    atk_boosts = attacker.get("boosts") or {}
    dfd_boosts = defender.get("boosts") or {}
    acc_stage = 0 if dfd_ab == "Unaware" else int(atk_boosts.get("accuracy") or 0)
    raw_eva = int(dfd_boosts.get("evasion") or 0)
    eva_ignored_by: str | None = None
    if raw_eva != 0:
        if move_name in IGNORE_EVASION_MOVES:
            eva_stage = 0
            eva_ignored_by = move_name
        elif atk_ab == "Unaware":
            eva_stage = 0
            eva_ignored_by = "attacker's Unaware"
        elif raw_eva > 0 and atk_ab in IGNORE_POSITIVE_EVASION_ABILITIES:
            eva_stage = 0
            eva_ignored_by = f"attacker's {atk_ab}"
        else:
            eva_stage = raw_eva
    else:
        eva_stage = 0
    if eva_ignored_by:
        modifiers.append(f"target evasion ({raw_eva:+d}) ignored by {eva_ignored_by}")

    net_stage = max(-6, min(6, acc_stage - eva_stage))
    theoretical: float = float(acc)
    stage_ratio: str | None = None
    if net_stage > 0:
        num, den = 3 + net_stage, 3
        theoretical = round(acc * num / den, 2)
        acc = (acc * num) // den
        stage_ratio = f"{num}/{den}"
    elif net_stage < 0:
        num, den = 3, 3 - net_stage
        theoretical = round(acc * num / den, 2)
        acc = (acc * num) // den
        stage_ratio = f"{num}/{den}"

    final_pct = max(0, min(100, acc))
    out: dict[str, Any] = {
        "baseAccuracy": int(base_acc),
        "effectiveAccuracyPct": final_pct,
        "alwaysHits": False,
    }
    if net_stage != 0 and stage_ratio:
        out["netStage"] = net_stage
        out["stageMultiplier"] = stage_ratio
        if abs(theoretical - final_pct) >= 0.01 and theoretical <= 100:
            out["exactStageRatioPct"] = theoretical
            out["note"] = (
                f"Base {int(base_acc)}% with stage multiplier {stage_ratio} (net stage {net_stage:+d}) "
                f"truncates to {final_pct}% in the in-game accuracy roll (exact ratio {theoretical}%)."
            )
    if modifiers:
        out["modifiers"] = modifiers
    return out


def screen_resolution(
    field: dict[str, Any],
    attacker: dict[str, Any],
    defender: dict[str, Any],
    move_name: str,
    category: str | None,
    is_crit: bool,
) -> tuple[list[str], dict[str, Any] | None]:
    """Classify stated defender screens into actually-reducing vs ignored/non-applicable screens."""
    raw_screens = sorted((field.get("defenderSide") or {}).keys())
    screens = [s for s in raw_screens if s in SCREENS]
    if not screens:
        return [], None
    atk_ab = "" if defender.get("ability") == "Neutralizing Gas" else str(attacker.get("ability") or "")
    if category == "Status":
        return [], {"screens": screens, "reason": "Status moves do not take screen damage reduction"}
    if atk_ab == "Infiltrator":
        return [], {
            "screens": screens,
            "reason": "ignored by attacker's Infiltrator (0% screen reduction applied)",
        }
    if move_name in SCREEN_IGNORING_MOVES:
        return [], {
            "screens": screens,
            "reason": f"{move_name} shatters/ignores screens before dealing damage",
        }
    if is_crit:
        return [], {
            "screens": screens,
            "reason": "critical hits ignore Reflect, Light Screen, and Aurora Veil",
        }
    applied: list[str] = []
    inactive: list[str] = []
    for s in screens:
        if s == "aurora_veil":
            applied.append(s)
        elif s == "reflect" and category == "Physical":
            applied.append(s)
        elif s == "light_screen" and category == "Special":
            applied.append(s)
        else:
            inactive.append(s)
    ignored = (
        {"screens": inactive, "reason": f"does not reduce {category} damage"}
        if inactive else None
    )
    return applied, ignored


def _convolve_hit_break_chance(single_rolls: list[int], hits: int, sub_hp: int) -> float:
    """Exact probability (0..1) that `hits` independent rolls from `single_rolls` total >= `sub_hp`."""
    if hits <= 0 or not single_rolls:
        return 0.0
    n = len(single_rolls)
    dist: dict[int, float] = {0: 1.0}
    step_p = 1.0 / n
    for _ in range(hits):
        nxt: dict[int, float] = {}
        for acc_dmg, p in dist.items():
            if acc_dmg >= sub_hp:
                nxt[sub_hp] = nxt.get(sub_hp, 0.0) + p
            else:
                for r in single_rolls:
                    ns = min(sub_hp, acc_dmg + int(r))
                    nxt[ns] = nxt.get(ns, 0.0) + p * step_p
        dist = nxt
    return dist.get(sub_hp, 0.0)


def evaluate_substitute(
    raw_doc: dict[str, Any],
    attacker: dict[str, Any],
    defender: dict[str, Any],
    move_name: str,
    *,
    single_hit_rolls: list[int] | None = None,
) -> dict[str, Any]:
    """Evaluate Substitute interaction: HP, bypass (Infiltrator / sound moves), and exact break chance."""
    defender_hp = int(raw_doc.get("defenderHP") or 0)
    sub_hp = defender_hp // 4
    dfd_name = str(defender.get("name") or "defender")
    if sub_hp <= 0:
        return {
            "substituteHP": 0,
            "bypassed": False,
            "canBreakSubstitute": False,
            "verdict": f"{dfd_name} ({defender_hp} max HP) cannot create a Substitute.",
        }

    atk_ab = "" if defender.get("ability") == "Neutralizing Gas" else str(attacker.get("ability") or "")
    min_dmg = int(raw_doc.get("min") or 0)
    max_dmg = int(raw_doc.get("max") or 0)
    hits = int(raw_doc.get("hits") or 1)
    post_sub_body_hp = defender_hp - sub_hp

    bypass_reason: str | None = None
    if atk_ab == "Infiltrator":
        bypass_reason = f"attacker's Infiltrator bypasses {dfd_name}'s Substitute and hits {dfd_name} directly"
    elif move_name in BYPASS_SUBSTITUTE_ATTACK_MOVES:
        cause = "is a sound-based move" if move_name in SOUND_MOVES else "bypasses Substitute"
        bypass_reason = f"{move_name} {cause}, hitting {dfd_name} directly through Substitute"

    if bypass_reason is not None:
        ko_note = ""
        if min_dmg >= defender_hp:
            ko_note = f" That damage OHKOs {dfd_name} even from full {defender_hp} HP (removing it and its Substitute)."
        elif max_dmg >= defender_hp:
            ko_note = f" Even at full {defender_hp} HP, {dfd_name} can be KOed on a high roll."
        elif max_dmg >= post_sub_body_hp:
            ko_note = (
                f" Note: if {dfd_name} is at {post_sub_body_hp} HP right after spending {sub_hp} HP to make "
                f"the Substitute (or lower), {min_dmg}-{max_dmg} can KO {dfd_name}'s body directly; against full "
                f"{defender_hp} HP {dfd_name} survives and keeps its {sub_hp} HP Substitute intact."
            )
        else:
            ko_note = (
                f" Even if {dfd_name} just spent {sub_hp} HP to create the Substitute ({post_sub_body_hp}/{defender_hp} "
                f"HP left), {min_dmg}-{max_dmg} does not KO {dfd_name}, so the {sub_hp} HP Substitute takes 0 damage "
                f"and stays intact."
            )
        return {
            "substituteHP": sub_hp,
            "substitutePercent": round(100.0 * sub_hp / defender_hp, 1),
            "bypassed": True,
            "bypassReason": bypass_reason,
            "canBreakSubstitute": False,
            "breakChancePct": 0.0,
            "verdict": (
                f"Substitute ({sub_hp} HP) is NOT broken: {bypass_reason} ({min_dmg}-{max_dmg} damage to "
                f"{dfd_name}'s body).{ko_note}"
            ),
        }

    # Not bypassed: the move strikes the Substitute!
    rolls = [int(r) for r in (raw_doc.get("damage") or [0])]
    if min_dmg >= sub_hp:
        chance = 1.0
    elif max_dmg < sub_hp:
        chance = 0.0
    elif hits > 1 and single_hit_rolls:
        chance = _convolve_hit_break_chance(single_hit_rolls, hits, sub_hp)
    else:
        chance = sum(1 for r in rolls if r >= sub_hp) / max(1, len(rolls))

    chance_pct = round(100.0 * chance, 2)
    status = "guaranteed" if chance >= 1.0 else "no" if chance <= 0.0 else "possible"
    multi_note = ""
    if hits > 1 and chance > 0.0:
        if single_hit_rolls and min(single_hit_rolls) >= sub_hp:
            multi_note = f" Hit 1 alone breaks the {sub_hp} HP Substitute, so the remaining {hits - 1} hit(s) strike {dfd_name}'s body."
        elif single_hit_rolls and max(single_hit_rolls) >= sub_hp:
            p1 = round(100.0 * sum(1 for r in single_hit_rolls if r >= sub_hp) / len(single_hit_rolls), 2)
            multi_note = (
                f" Hit 1 breaks the Substitute {p1}% of the time (when it does, hit 2 strikes {dfd_name}'s body; "
                f"excess damage on the breaking hit itself does not overflow)."
            )
        else:
            multi_note = " Excess damage on the breaking hit does not overflow onto the body."

    if status == "guaranteed":
        verdict = f"Guaranteed to break {dfd_name}'s Substitute ({min_dmg}-{max_dmg} damage vs {sub_hp} HP Substitute, 100%).{multi_note}"
    elif status == "no":
        verdict = f"Cannot break {dfd_name}'s Substitute ({min_dmg}-{max_dmg} damage vs {sub_hp} HP Substitute, 0%)."
    else:
        verdict = f"{chance_pct}% chance to break {dfd_name}'s Substitute ({min_dmg}-{max_dmg} damage vs {sub_hp} HP Substitute).{multi_note}"

    return {
        "substituteHP": sub_hp,
        "substitutePercent": round(100.0 * sub_hp / defender_hp, 1),
        "bypassed": False,
        "canBreakSubstitute": status,
        "breakChancePct": chance_pct,
        "verdict": verdict,
    }


def is_grounded(
    pokemon: dict[str, Any],
    types: list[str] | tuple[str, ...],
    field: dict[str, Any],
    *,
    ignores_ability: bool = False,
) -> bool:
    """True when `pokemon` is grounded on the field (affected by Terrain & Ground moves)."""
    if field.get("gravity"):
        return True
    ab = str(pokemon.get("ability") or "")
    item = "" if ab == "Klutz" else str(pokemon.get("item") or "")
    if item == "Iron Ball":
        return True
    if "Flying" in types:
        return False
    if item == "Air Balloon":
        return False
    if ab == "Levitate" and not ignores_ability:
        return False
    return True


def effective_move_priority(move_info: dict[str, Any], attacker: dict[str, Any], field: dict[str, Any], *, attacker_types: list[str] | tuple[str, ...] = ()) -> int:
    prio = int(move_info.get("priority") or 0)
    move_name = str(move_info.get("name") or "")
    category = str(move_info.get("category") or "")
    move_type = str(move_info.get("type") or "")
    ab = str(attacker.get("ability") or "")
    if ab == "Prankster" and category == "Status":
        prio += 1
    elif ab == "Gale Wings" and move_type == "Flying":
        cur_hp = attacker.get("curHP")
        max_hp = attacker.get("maxHP")
        if cur_hp is None or max_hp is None or cur_hp == max_hp:
            prio += 1
    elif ab == "Triage" and move_name in ("Drain Punch", "Draining Kiss", "Giga Drain", "Horn Leech", "Leech Life", "Life Dew", "Heal Pulse", "Recover", "Roost", "Slack Off", "Soft-Boiled", "Synthesis", "Strength Sap", "Wish"):
        prio += 3
    if move_name == "Grassy Glide" and field.get("terrain") == "Grassy" and is_grounded(attacker, attacker_types, field):
        prio += 1
    return prio


def explain_zero_damage(
    move_info: dict[str, Any],
    attacker: dict[str, Any],
    defender: dict[str, Any],
    field: dict[str, Any],
    *,
    attacker_types: list[str] | tuple[str, ...] = (),
    defender_types: list[str] | tuple[str, ...] = (),
    attacker_own_stones: set[str] | frozenset[str] = frozenset(),
) -> str | None:
    """Explain deterministically WHY a non-Status move dealt 0-0 damage."""
    move_name = str(move_info.get("name") or "")
    category = str(move_info.get("category") or "")
    move_type = str(move_info.get("type") or "")
    if category == "Status":
        return None
    atk_ab = "" if defender.get("ability") == "Neutralizing Gas" else str(attacker.get("ability") or "")
    dfd_ab = "" if attacker.get("ability") == "Neutralizing Gas" else str(defender.get("ability") or "")
    ignores_ab = atk_ab in MOLD_BREAKER_ABILITIES or move_name in MOLD_BREAKER_MOVES
    eff_dfd_ab = "" if (ignores_ab and dfd_ab not in ("Shadow Shield", "Prism Armor")) else dfd_ab
    dfd_item = "" if dfd_ab == "Klutz" else str(defender.get("item") or "")
    atk_item = "" if atk_ab == "Klutz" else str(attacker.get("item") or "")

    if defender.get("digging") and move_name not in ("Earthquake", "Magnitude", "Fissure") and atk_ab != "No Guard" and dfd_ab != "No Guard":
        return f"Target is underground (Dig), so {move_name} misses and deals 0 damage."
    if defender.get("diving") and move_name not in ("Surf", "Whirlpool") and atk_ab != "No Guard" and dfd_ab != "No Guard":
        return f"Target is underwater (Dive), so {move_name} misses and deals 0 damage."
    if defender.get("flying") and move_name not in ("Gust", "Twister", "Thunder", "Hurricane", "Sky Uppercut", "Smack Down") and atk_ab != "No Guard" and dfd_ab != "No Guard":
        return f"Target is airborne (Fly/Bounce), so {move_name} misses and deals 0 damage."

    prio = effective_move_priority(move_info, attacker, field, attacker_types=attacker_types)
    if prio > 0:
        if eff_dfd_ab in PRIORITY_BLOCK_ABILITIES:
            return f"Blocked by {defender.get('name')}'s {eff_dfd_ab}, which prevents opponents from hitting with priority > 0 moves."
        if field.get("terrain") == "Psychic" and is_grounded(defender, defender_types, field, ignores_ability=ignores_ab):
            return (
                f"Blocked by Psychic Terrain: grounded targets ({defender.get('name')}) are immune to priority > 0 "
                f"moves ({move_name}, priority +{prio})."
            )

    if move_name == "Fling":
        if not atk_item:
            return "Fling fails (0 damage) because the attacker holds no item."
        if atk_item in attacker_own_stones or str(attacker.get("name") or "").startswith("Mega "):
            return f"Fling fails (0 damage) because {attacker.get('name')} cannot fling its own Mega Stone ({atk_item})."

    if move_name == "Spit Up":
        return "Spit Up fails (0 damage) at 0 Stockpile stacks."

    if move_type == "Ground" and not field.get("gravity") and dfd_item != "Iron Ball":
        if dfd_item == "Air Balloon":
            mb_note = " (Mold Breaker ignores abilities, NOT held items like Air Balloon)" if ignores_ab else ""
            return f"Immune (0 damage): {defender.get('name')} holds Air Balloon and is ungrounded against Ground moves until hit by a non-Ground attack{mb_note}."
        if eff_dfd_ab == "Levitate":
            return f"Immune (0 damage): {defender.get('name')}'s Levitate makes it immune to Ground moves."
        if "Flying" in defender_types:
            return f"Immune (0 damage): Flying-type {defender.get('name')} is immune to Ground moves."

    if eff_dfd_ab == "Bulletproof" and move_name in BULLET_MOVES:
        return f"Immune (0 damage): {defender.get('name')}'s Bulletproof blocks ball and bomb moves ({move_name})."
    if eff_dfd_ab == "Soundproof" and move_name in SOUND_MOVES:
        return f"Immune (0 damage): {defender.get('name')}'s Soundproof blocks sound-based moves ({move_name})."
    if eff_dfd_ab == "Wind Rider" and move_name in WIND_MOVES:
        return f"Immune (0 damage): {defender.get('name')}'s Wind Rider blocks wind moves ({move_name}) and raises its Attack by +1."
    if eff_dfd_ab == "Earth Eater" and move_type == "Ground":
        return f"Immune (0 damage): {defender.get('name')}'s Earth Eater absorbs Ground moves and heals 25% max HP."
    if eff_dfd_ab in ("Flash Fire", "Well-Baked Body") and move_type == "Fire":
        return f"Immune (0 damage): {defender.get('name')}'s {eff_dfd_ab} absorbs Fire moves."
    if eff_dfd_ab in ("Water Absorb", "Storm Drain", "Dry Skin") and move_type == "Water":
        return f"Immune (0 damage): {defender.get('name')}'s {eff_dfd_ab} absorbs Water moves."
    if eff_dfd_ab in ("Volt Absorb", "Lightning Rod", "Motor Drive") and move_type == "Electric":
        return f"Immune (0 damage): {defender.get('name')}'s {eff_dfd_ab} absorbs Electric moves."
    if eff_dfd_ab == "Sap Sipper" and move_type == "Grass":
        return f"Immune (0 damage): {defender.get('name')}'s Sap Sipper absorbs Grass moves and raises Attack by +1."
    if eff_dfd_ab == "Wonder Guard":
        return f"Immune (0 damage): {defender.get('name')}'s Wonder Guard blocks non-super-effective direct attacks."

    return f"Immune (0 damage): {defender.get('name')} ({'/'.join(defender_types)}) is type-immune to {move_type}-type {move_name}."


def evaluate_status_move(
    move_info: dict[str, Any],
    attacker: dict[str, Any],
    defender: dict[str, Any],
    field: dict[str, Any],
    *,
    attacker_types: list[str] | tuple[str, ...] = (),
    defender_types: list[str] | tuple[str, ...] = (),
    attacker_own_stones: set[str] | frozenset[str] = frozenset(),
    defender_own_stones: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Deterministically adjudicate whether a Status move affects `defender` and at what accuracy."""
    move_name = str(move_info.get("name") or "")
    move_type = str(move_info.get("type") or "")
    dfd_name = str(defender.get("name") or "defender")
    atk_name = str(attacker.get("name") or "attacker")
    atk_ab = "" if defender.get("ability") == "Neutralizing Gas" else str(attacker.get("ability") or "")
    dfd_ab = "" if attacker.get("ability") == "Neutralizing Gas" else str(defender.get("ability") or "")
    ignores_ab = atk_ab in MOLD_BREAKER_ABILITIES or atk_ab == "Mycelium Might"
    eff_dfd_ab = "" if ignores_ab else dfd_ab
    atk_item = "" if atk_ab == "Klutz" else str(attacker.get("item") or "")
    dfd_item = "" if dfd_ab == "Klutz" else str(defender.get("item") or "")
    weather = "" if atk_ab in ("Air Lock", "Cloud Nine") or dfd_ab in ("Air Lock", "Cloud Nine") else str(field.get("weather") or "")

    if move_name in SELF_OR_FIELD_STATUS_MOVES and not (move_name == "Curse" and "Ghost" in attacker_types):
        return {
            "isStatusMove": True,
            "targetsOpponent": False,
            "works": True,
            "verdict": f"{move_name} is a self/field Status move (deals 0 direct damage and does not target {dfd_name} for an offensive accuracy check).",
        }

    def blocked(reason: str, **extra: Any) -> dict[str, Any]:
        return {
            "isStatusMove": True,
            "targetsOpponent": True,
            "works": False,
            "effectiveAccuracyPct": 0,
            "verdict": f"Fails / Immune (0% effective): {reason}",
            **extra,
        }

    prio = effective_move_priority(move_info, attacker, field, attacker_types=attacker_types)
    grounded = is_grounded(defender, defender_types, field, ignores_ability=ignores_ab)

    # 1. Prankster + Dark-type immunity, and priority > 0 blocking (Psychic Terrain / Armor Tail)
    if atk_ab == "Prankster":
        if "Dark" in defender_types:
            return blocked(f"Dark-type {dfd_name} is immune to Status moves given +1 priority by {atk_name}'s Prankster.")
    if prio > 0:
        if eff_dfd_ab in PRIORITY_BLOCK_ABILITIES:
            return blocked(f"{dfd_name}'s {eff_dfd_ab} blocks priority > 0 moves (including Prankster-boosted {move_name}).")
        if field.get("terrain") == "Psychic" and grounded:
            return blocked(f"Psychic Terrain protects grounded {dfd_name} from priority > 0 moves (including Prankster-boosted {move_name}).")

    # 2. Semi-invulnerable states (unless No Guard)
    if atk_ab != "No Guard" and dfd_ab != "No Guard":
        if defender.get("digging"):
            return blocked(f"{dfd_name} is underground (Dig), so {move_name} misses.")
        if defender.get("diving"):
            return blocked(f"{dfd_name} is underwater (Dive), so {move_name} misses.")
        if defender.get("flying"):
            return blocked(f"{dfd_name} is airborne (Fly/Bounce), so {move_name} misses.")

    # 3. Good as Gold & Magic Bounce
    if eff_dfd_ab == "Good as Gold":
        return blocked(f"{dfd_name}'s Good as Gold grants full immunity to Status moves targeting it.")
    if eff_dfd_ab == "Magic Bounce" and move_name in REFLECTABLE_STATUS_MOVES:
        return blocked(f"{dfd_name}'s Magic Bounce reflects {move_name} back onto {atk_name}!", reflected=True)

    # 4. Substitute vs Infiltrator / bypasssub moves (e.g. Taunt, Encore, Parting Shot, Sing, Roar)
    sub_note = ""
    if defender.get("substitute"):
        if atk_ab == "Infiltrator":
            sub_note = f" {atk_name}'s Infiltrator bypasses {dfd_name}'s Substitute!"
        elif move_name in BYPASS_SUBSTITUTE_MOVES:
            sub_note = f" {move_name} naturally bypasses {dfd_name}'s Substitute!"
        else:
            return blocked(f"{dfd_name}'s Substitute blocks {move_name} (requires Infiltrator or a Substitute-bypassing move such as Taunt/Encore/sound moves).")

    # 5. Powder & Soundproof immunities
    if move_name in POWDER_MOVES:
        if "Grass" in defender_types:
            return blocked(f"Grass-type {dfd_name} is immune to powder and spore moves ({move_name}).")
        if eff_dfd_ab == "Overcoat":
            return blocked(f"{dfd_name}'s Overcoat grants immunity to powder and spore moves ({move_name}).")
    if eff_dfd_ab == "Soundproof" and move_name in SOUND_MOVES:
        return blocked(f"{dfd_name}'s Soundproof blocks sound-based moves ({move_name}).")

    # 6. Major status immunities (Misty/Electric Terrain, Purifying Salt, Comatose, type & ability immunities)
    inflicts_major = move_name in (SLEEP_STATUS_MOVES | PARALYZE_STATUS_MOVES | POISON_STATUS_MOVES | BURN_STATUS_MOVES)
    if inflicts_major:
        if field.get("terrain") == "Misty" and grounded:
            return blocked(f"Misty Terrain protects grounded {dfd_name} from all status conditions.")
        if eff_dfd_ab in ("Purifying Salt", "Comatose"):
            return blocked(f"{dfd_name}'s {eff_dfd_ab} prevents status conditions.")
        if eff_dfd_ab == "Leaf Guard" and weather == "Sun":
            return blocked(f"{dfd_name}'s Leaf Guard prevents status conditions in Sun.")

    if move_name in SLEEP_STATUS_MOVES:
        if field.get("terrain") == "Electric" and grounded:
            return blocked(f"Electric Terrain prevents grounded {dfd_name} from falling asleep ({move_name}).")
        if eff_dfd_ab in ("Insomnia", "Vital Spirit", "Sweet Veil"):
            return blocked(f"{dfd_name}'s {eff_dfd_ab} prevents sleep.")

    if move_name in PARALYZE_STATUS_MOVES:
        if "Electric" in defender_types:
            return blocked(f"Electric-type {dfd_name} is immune to paralysis.")
        if eff_dfd_ab == "Limber":
            return blocked(f"{dfd_name}'s Limber prevents paralysis.")
        if move_name == "Thunder Wave":
            if "Ground" in defender_types:
                return blocked(f"Ground-type {dfd_name} is immune to Electric-type Thunder Wave.")
            if eff_dfd_ab in ("Volt Absorb", "Lightning Rod", "Motor Drive"):
                return blocked(f"{dfd_name}'s {eff_dfd_ab} absorbs Electric-type Thunder Wave.")
        if move_name == "Glare" and "Ghost" in defender_types and atk_ab not in ("Scrappy", "Mind's Eye"):
            return blocked(f"Ghost-type {dfd_name} is immune to Normal-type Glare (without Scrappy/Mind's Eye).")

    if move_name in BURN_STATUS_MOVES:
        if "Fire" in defender_types:
            return blocked(f"Fire-type {dfd_name} is immune to burns.")
        if eff_dfd_ab in ("Flash Fire", "Water Veil", "Water Bubble", "Thermal Exchange"):
            return blocked(f"{dfd_name}'s {eff_dfd_ab} prevents or absorbs {move_name}.")

    if move_name in POISON_STATUS_MOVES:
        if atk_ab != "Corrosion":
            if "Poison" in defender_types or "Steel" in defender_types:
                return blocked(f"{'/'.join(defender_types)} {dfd_name} is immune to poison/toxic (unless the attacker has Corrosion).")
        if eff_dfd_ab in ("Immunity", "Pastel Veil"):
            return blocked(f"{dfd_name}'s {eff_dfd_ab} prevents poisoning (even against Corrosion).")

    if move_name == "Leech Seed":
        if "Grass" in defender_types:
            return blocked(f"Grass-type {dfd_name} is immune to Leech Seed.")
        if eff_dfd_ab == "Sap Sipper":
            return blocked(f"{dfd_name}'s Sap Sipper absorbs Grass-type Leech Seed and raises Attack by +1.")

    if move_name in MENTAL_STATUS_MOVES:
        if eff_dfd_ab == "Aroma Veil":
            return blocked(f"{dfd_name}'s Aroma Veil blocks mental effects ({move_name}).")
        if eff_dfd_ab == "Oblivious" and move_name in ("Taunt", "Attract"):
            return blocked(f"{dfd_name}'s Oblivious grants immunity to {move_name}.")

    if move_name in ("Trick", "Switcheroo"):
        if eff_dfd_ab == "Sticky Hold":
            return blocked(f"{dfd_name}'s Sticky Hold prevents its item from being swapped by {move_name}.")
        if (atk_item and atk_item in attacker_own_stones) or atk_name.startswith("Mega "):
            return blocked(f"{move_name} fails because {atk_name} holds its own non-removable Mega Stone.")
        if (dfd_item and dfd_item in defender_own_stones) or dfd_name.startswith("Mega "):
            return blocked(f"{move_name} fails because {dfd_name} holds its own non-removable Mega Stone.")

    acc = compute_move_accuracy(
        move_info, attacker, defender, field, attacker_types=attacker_types, defender_types=defender_types
    )
    extra_notes: list[str] = []
    if sub_note.strip():
        extra_notes.append(sub_note.strip())
    if atk_ab == "Corrosion" and move_name in POISON_STATUS_MOVES and ("Steel" in defender_types or "Poison" in defender_types):
        extra_notes.append(f"{atk_name}'s Corrosion bypasses {dfd_name}'s Steel/Poison type immunity to poison!")
    if move_name in MENTAL_STATUS_MOVES and dfd_item == "Mental Herb":
        extra_notes.append(f"{dfd_name} holds Mental Herb, which cures {move_name} once immediately upon infliction.")
    acc_str = "always hits (100%)" if acc.get("alwaysHits") else f"{acc.get('effectiveAccuracyPct')}% accuracy"
    tail = (" " + " ".join(extra_notes)) if extra_notes else ""
    return {
        "isStatusMove": True,
        "targetsOpponent": True,
        "works": True,
        "effectiveAccuracyPct": acc.get("effectiveAccuracyPct", 100),
        "verdict": f"{move_name} affects {dfd_name} at {acc_str}.{tail}",
    }


def mechanic_interaction_notes(
    move_info: dict[str, Any],
    raw_doc: dict[str, Any],
    attacker: dict[str, Any],
    defender: dict[str, Any],
    *,
    is_crit: bool = False,
    defender_own_stones: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Emit concise causal explanations whenever a non-obvious battle formula shaped the damage."""
    move_name = str(move_info.get("name") or "")
    category = str(move_info.get("category") or "")
    if category == "Status" or int(raw_doc.get("max") or 0) <= 0:
        return []
    notes: list[str] = []
    atk_ab = "" if defender.get("ability") == "Neutralizing Gas" else str(attacker.get("ability") or "")
    dfd_ab = "" if attacker.get("ability") == "Neutralizing Gas" else str(defender.get("ability") or "")
    ignores_ab = atk_ab in MOLD_BREAKER_ABILITIES or move_name in MOLD_BREAKER_MOVES
    atk_boosts = attacker.get("boosts") or {}
    dfd_boosts = defender.get("boosts") or {}
    hits = int(raw_doc.get("hits") or 1)
    dfd_item = "" if dfd_ab == "Klutz" else str(defender.get("item") or "")

    if move_name == "Body Press":
        msg = "Body Press calculates attack using the user's Defense stat and Defense stages (not Attack)."
        if dfd_ab == "Unaware" and not ignores_ab and int(atk_boosts.get("def") or 0) != 0:
            msg += f" Defender's Unaware ignores the user's {int(atk_boosts['def']):+d} Defense stage!"
        if attacker.get("status") == "Burned" and atk_ab != "Guts":
            msg += " Burn still halves physical Body Press damage."
        notes.append(msg)
    elif move_name == "Foul Play":
        notes.append(
            "Foul Play calculates attack using the target's Attack stat and Attack stages "
            "(user's own Attack SP/stages do not increase it, though user's STAB, item, ability, and Burn still apply)."
        )

    if dfd_ab == "Unaware" and not ignores_ab and move_name != "Body Press":
        off_key = "atk" if category == "Physical" else "spa"
        if int(atk_boosts.get(off_key) or 0) != 0:
            notes.append(f"Defender's Unaware ignores the attacker's {int(atk_boosts[off_key]):+d} {off_key} stage.")
    if atk_ab == "Unaware" or move_name in IGNORE_EVASION_MOVES:
        def_key = "def" if category == "Physical" else "spd"
        if int(dfd_boosts.get(def_key) or 0) != 0:
            cause = move_name if move_name in IGNORE_EVASION_MOVES else "attacker's Unaware"
            notes.append(f"{cause} ignores the defender's {int(dfd_boosts[def_key]):+d} {def_key} stage.")

    if is_crit:
        off_key = "atk" if category == "Physical" else "spa"
        def_key = "def" if category == "Physical" else "spd"
        has_intimidate_drop = dfd_ab == "Intimidate" and category == "Physical" and atk_ab not in INTIMIDATE_IMMUNE_ABILITIES
        if int(atk_boosts.get(off_key) or 0) < 0 or has_intimidate_drop or int(dfd_boosts.get(def_key) or 0) > 0:
            notes.append(
                "Critical hit ignores the attacker's negative offensive stat stages (including Intimidate) "
                "and the defender's positive defensive stat stages."
            )

    if hits > 1:
        if dfd_item == "Focus Sash":
            notes.append(f"Multi-hit move ({hits} hits) breaks through Focus Sash on the same turn if total damage >= max HP.")
        if dfd_ab == "Sturdy" and not ignores_ab:
            notes.append(f"Multi-hit move ({hits} hits) breaks through Sturdy on the same turn if total damage >= max HP.")
        base_acc = move_info.get("accuracy")
        acc_int = int(base_acc) if isinstance(base_acc, (int, str)) and str(base_acc).isdigit() else None
        if acc_int is not None and 0 < acc_int < 100 and atk_ab != "No Guard" and dfd_ab != "No Guard":
            if move_name in ("Triple Axel", "Triple Kick", "Population Bomb"):
                notes.append(
                    f"{move_name} rolls accuracy independently before each hit (landing all {hits} hits requires {hits} consecutive hits)."
                )
            else:
                notes.append(
                    f"{move_name} checks accuracy ({acc_int}%) ONCE for the whole move — when it hits, all {hits} hits land."
                )

    if ignores_ab and dfd_ab in ("Sturdy", "Disguise", "Multiscale", "Levitate", "Filter", "Solid Rock", "Thick Fat", "Fluffy", "Fur Coat", "Ice Scales", "Unaware", "Wonder Guard", "Battle Armor", "Shell Armor"):
        cause = atk_ab if atk_ab in MOLD_BREAKER_ABILITIES else move_name
        notes.append(f"{cause} ignores defender's {dfd_ab} during this attack.")
    elif ignores_ab and dfd_ab in ("Shadow Shield", "Prism Armor"):
        cause = atk_ab if atk_ab in MOLD_BREAKER_ABILITIES else move_name
        notes.append(f"{dfd_ab} cannot be ignored by {cause}!")

    if move_name == "Knock Off" and dfd_item and (dfd_item in defender_own_stones or str(defender.get("name") or "").startswith("Mega ")):
        notes.append(f"Knock Off stays at 65 base power (no 1.5x boost) and does not remove {defender.get('name')}'s own Mega Stone ({dfd_item}).")

    if move_name == "Fake Out" and dfd_ab in ("Inner Focus", "Shield Dust") and not ignores_ab:
        notes.append(f"Fake Out deals damage normally, but {defender.get('name')}'s {dfd_ab} prevents the flinch!")

    return notes
