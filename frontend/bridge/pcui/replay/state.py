"""Official-game main-perspective Champions battle state machine & ordered evidence extractor.

Pure-Python implementation anchored solely to `dex_runtime` (zero `model_train/` or Showdown
simulator dependencies). Consumes ordered official-game observable events (`TurnEvent[]`) and
extracts structured deduction evidence with provenance (`turn`, `event_index`, `rule_id`):
  1. Direct revelations & logical exclusions (Choice lock broken, Assault Vest broken, ground
     hit vs Levitate/Balloon, powder hit vs Safety Goggles, sand chip, blocked effects, Item
     Clause, single-Mega-per-battle).
  2. Multi-source speed order observations:
       - Mega evolution animation order (pre-Mega speeds)
       - Entry ability trigger order (Turn 0 leads / simultaneous switch-ins)
       - Voluntary switch order
       - Same-priority move execution order (Prankster / Grassy Glide / Gale Wings / Triage aware)
       - Same-residual-group end-of-turn trigger order (weather / grassy / leftovers / status / etc.)
  3. Frozen-frame direct damage observations (exact mine HP + foe percent/bar-color).
  4. Non-direct HP chip / heal / berry threshold clues.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal

from .dex_runtime import DexRuntime, get_dex_runtime
from .hp_reading import HpReading, bar_color, parse_hp_reading, shown_percent
from .ncp_pool import NcpEnginePool, get_ncp_pool

STAT_KEYS = ("hp", "atk", "def", "spa", "spd", "spe")
BOOST_KEYS = ("atk", "def", "spa", "spd", "spe", "accuracy", "evasion")
CHOICE_ITEMS = frozenset(("Choice Band", "Choice Specs", "Choice Scarf"))
ENTRY_ABILITIES = frozenset((
    "Intimidate", "Drizzle", "Drought", "Sand Stream", "Snow Warning",
    "Electric Surge", "Grassy Surge", "Psychic Surge", "Misty Surge",
    "Air Lock", "Cloud Nine", "Pressure", "Unnerve", "Frisk", "Download",
    "Intrepid Sword", "Dauntless Shield", "Protosynthesis", "Quark Drive",
    "Trace", "Imposter", "Anticipation", "Forewarn", "Mold Breaker",
    "Teravolt", "Turboblaze", "Neutralizing Gas", "Supersweet Syrup",
    "Beads of Ruin", "Sword of Ruin", "Tablets of Ruin", "Vessel of Ruin",
    "Orichalcum Pulse", "Hadron Engine", "Embody Aspect", "Tera Shift",
))
WEATHER_ABILITIES = {
    "Drizzle": "Rain", "Drought": "Sun", "Sand Stream": "Sand", "Snow Warning": "Snow",
}
TERRAIN_ABILITIES = {
    "Electric Surge": "Electric", "Grassy Surge": "Grassy",
    "Psychic Surge": "Psychic", "Misty Surge": "Misty",
}
PRIORITY_BLOCK_ABILITIES = ("Queenly Majesty", "Dazzling", "Armor Tail")
HEALING_MOVES_TRIAGE = frozenset((
    "Drain Punch", "Draining Kiss", "Giga Drain", "Horn Leech", "Leech Life",
    "Mega Drain", "Absorb", "Parabolic Charge", "Oblivion Wing", "Bitter Blade",
    "Matcha Gotcha", "Recover", "Roost", "Slack Off", "Soft-Boiled", "Moonlight",
    "Morning Sun", "Synthesis", "Shore Up", "Milk Drink", "Heal Order", "Rest",
    "Heal Pulse", "Floral Healing", "Life Dew", "Lunar Blessing", "Jungle Healing",
    "Strength Sap", "Wish", "Swallow", "Purify",
))
SAND_IMMUNE_TYPES = frozenset(("Rock", "Ground", "Steel"))
SINGLE_SLOTS = {"mine": ("mine_a",), "foe": ("foe_a",)}
DOUBLE_SLOTS = {"mine": ("mine_a", "mine_b"), "foe": ("foe_a", "foe_b")}


class ReplayInputError(ValueError):
    def __init__(self, message: str, *, code: str = "bad_input", field_path: str = "input") -> None:
        super().__init__(message)
        self.code = code
        self.field_path = field_path


def slot_side(slot: str) -> Literal["mine", "foe"]:
    if slot in ("mine_a", "mine_b"):
        return "mine"
    if slot in ("foe_a", "foe_b"):
        return "foe"
    raise ReplayInputError(f"invalid slot: {slot!r}", field_path="slot")


def valid_slots_for(fmt: str) -> set[str]:
    table = DOUBLE_SLOTS if fmt == "double" else SINGLE_SLOTS
    return set(table["mine"]) | set(table["foe"])


@dataclass
class DeductionNote:
    turn: int
    event_index: int | None
    rule_id: str
    target: str | None
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "turn": self.turn,
            "eventIndex": self.event_index,
            "ruleId": self.rule_id,
            "target": self.target,
            "summary": self.summary,
        }
        if self.details:
            out["details"] = self.details
        return out


@dataclass
class SpeedOrderObservation:
    obs_id: str
    turn: int
    event_index: int
    rule_id: str  # mega_animation_order | entry_ability_order | voluntary_switch_order | move_action_order | residual_order
    faster_side: Literal["mine", "foe"]
    faster_index: int
    faster_form: str
    slower_side: Literal["mine", "foe"]
    slower_index: int
    slower_form: str
    faster_state: dict[str, Any]
    slower_state: dict[str, Any]
    field_state: dict[str, Any]
    trick_room: bool
    pre_mega: bool = False
    residual_group: str | None = None
    summary: str = ""


@dataclass
class DamageObservation:
    obs_id: str
    turn: int
    event_index: int
    kind: Literal["bulk", "offense"]  # bulk = mine hits foe; offense = foe hits mine
    mine_index: int
    foe_index: int
    move: str
    before: HpReading
    after: HpReading
    mine_snapshot: dict[str, Any]
    foe_snapshot: dict[str, Any]
    field: dict[str, Any]
    crit: bool = False
    single_target: bool = False
    hit_count: int | None = None
    mine_partner_snapshot: dict[str, Any] | None = None
    foe_partner_snapshot: dict[str, Any] | None = None


@dataclass
class TurnActionSummary:
    """Captured pre-turn Showdown template + observed turn actions & outcomes for Showdown replay verification."""
    turn: int
    pre_turn_state: dict[str, Any]
    mine_actions: list[dict[str, Any] | None]
    foe_actions: list[dict[str, Any] | None]
    observed_move_order: list[str]
    observed_triggers: list[str]
    mine_hp_checks: list[dict[str, Any]]
    foe_hp_checks: list[dict[str, Any]]
    any_crit: bool = False
    any_miss_or_fail: bool = False
    has_active_moves: bool = False
    mine_replacements: list[str] = field(default_factory=list)
    foe_replacements: list[str] = field(default_factory=list)
    observed_triggers_by_foe: dict[int, list[str]] = field(default_factory=dict)
    crit_targets: list[str] = field(default_factory=list)
    mine_targets_by_foe: dict[int, list[int]] = field(default_factory=dict)


@dataclass
class HpClueObservation:
    obs_id: str
    turn: int
    event_index: int
    foe_index: int
    foe_form: str
    clue_kind: str  # leftovers_1_16 | grassy_1_16 | burn_1_16 | poison_1_16 | sand_1_16 | life_orb_1_10 | eighth_1_8 | substitute_1_4 | sitrus_berry | pinch_berry | recover_1_2
    before: HpReading
    after: HpReading
    implied_item: str | None = None
    consumed_item: bool = False


@dataclass
class MemberState:
    side: Literal["mine", "foe"]
    index: int
    registered_species: str
    base_species: str
    battle_form: str
    # Known full configuration (always populated for mine; optional for foe OTS / confirmed facts)
    item: str | None = None
    original_item: str | None = None
    ability: str | None = None
    base_ability: str | None = None
    nature: str | None = None
    moves: list[str] = field(default_factory=list)
    spread: dict[str, int] | None = None
    # Dynamic battle state
    max_hp: int | None = None
    current_hp: int | None = None
    hp_reading: HpReading = field(default_factory=lambda: HpReading(kind="percent", percent=100, color="green"))
    status: str = "Healthy"
    fainted: bool = False
    active_slot: str | None = None
    brought: bool = False
    mega_evolved: bool = False
    item_consumed: bool = False
    item_knocked_off: bool = False
    item_swapped: bool = False
    ability_on: bool = False
    boosts: dict[str, int] = field(default_factory=lambda: {k: 0 for k in BOOST_KEYS})
    entered_turn: int | None = None
    moves_this_stay: list[str] = field(default_factory=list)
    item_changed_this_stay: bool = False
    protect_streak: int = 0
    has_substitute: bool = False
    disguise_broken: bool = False
    volatiles: dict[str, Any] = field(default_factory=dict)
    times_attacked: int = 0
    active_turns: int = 0
    # Revelation & logical exclusion ledger
    confirmed_item: str | None = None
    item_revealed_turn: int | None = None
    confirmed_ability: str | None = None
    ability_revealed_turn: int | None = None
    revealed_moves: list[str] = field(default_factory=list)
    move_first_seen: dict[str, int] = field(default_factory=dict)
    excluded_items: set[str] = field(default_factory=set)
    excluded_abilities: set[str] = field(default_factory=set)
    possible_items_hint: set[str] = field(default_factory=set)
    possible_abilities_hint: set[str] = field(default_factory=set)

    def reset_on_switch_out(self) -> None:
        self.active_slot = None
        self.boosts = {k: 0 for k in BOOST_KEYS}
        self.moves_this_stay.clear()
        self.item_changed_this_stay = False
        self.protect_streak = 0
        self.has_substitute = False
        self.ability_on = False
        self.volatiles.clear()
        self.active_turns = 0

    def combat_state_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "boosts": {k: v for k, v in self.boosts.items() if k in ("atk", "def", "spa", "spd", "spe") and v != 0},
            "status": self.status,
            "abilityOn": self.ability_on,
        }
        if self.volatiles:
            out["volatiles"] = dict(self.volatiles)
        if self.times_attacked:
            out["timesAttacked"] = self.times_attacked
        if self.disguise_broken:
            out["disguiseBroken"] = True
        if self.current_hp is not None and self.current_hp > 0:
            out["curHP"] = self.current_hp
        return out

    def to_calc_actor(self) -> dict[str, Any]:
        actor: dict[str, Any] = {
            "name": self.battle_form,
            "item": "" if (self.item_consumed or self.item_knocked_off) else (self.item or ""),
            "ability": self.ability or "",
            "nature": self.nature or "Serious",
            "sps": dict(self.spread or {k: 0 for k in STAT_KEYS}),
            "moves": list(self.moves),
            "status": self.status,
            "boosts": {k: v for k, v in self.boosts.items() if k in ("atk", "def", "spa", "spd", "spe") and v != 0},
            "abilityOn": self.ability_on,
            "activeTurns": self.active_turns,
        }
        if self.volatiles:
            actor["volatiles"] = dict(self.volatiles)
        if self.times_attacked:
            actor["timesAttacked"] = self.times_attacked
        if self.disguise_broken:
            actor["disguiseBroken"] = True
        if self.current_hp is not None and self.current_hp > 0:
            actor["curHP"] = self.current_hp
        return actor

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "species": self.registered_species,
            "baseSpecies": self.base_species,
            "battleForm": self.battle_form,
            "activeSlot": self.active_slot,
            "brought": self.brought,
            "fainted": self.fainted,
            "megaEvolved": self.mega_evolved,
            "hp": self.hp_reading.to_dict(),
            "status": self.status,
            "boosts": {k: v for k, v in self.boosts.items() if v != 0},
            "confirmedItem": self.confirmed_item if self.side == "foe" else self.item,
            "itemConsumed": self.item_consumed,
            "itemKnockedOff": self.item_knocked_off,
            "confirmedAbility": self.confirmed_ability if self.side == "foe" else self.ability,
            "revealedMoves": list(self.revealed_moves) if self.side == "foe" else list(self.moves),
            "excludedItems": sorted(self.excluded_items) if self.side == "foe" else [],
            "excludedAbilities": sorted(self.excluded_abilities) if self.side == "foe" else [],
        }


@dataclass
class TurnEvidenceBundle:
    turn: int
    deductions: list[DeductionNote] = field(default_factory=list)
    speed_observations: list[SpeedOrderObservation] = field(default_factory=list)
    damage_observations: list[DamageObservation] = field(default_factory=list)
    hp_clues: list[HpClueObservation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    revealed_foe_items: list[dict[str, Any]] = field(default_factory=list)
    revealed_foe_abilities: list[dict[str, Any]] = field(default_factory=list)
    revealed_foe_moves: list[dict[str, Any]] = field(default_factory=list)
    revealed_foe_megas: list[dict[str, Any]] = field(default_factory=list)
    turn_action_summary: TurnActionSummary | None = None


class ChampionsBattleState:
    """Authoritative main-perspective battle state machine."""

    def __init__(
        self,
        *,
        fmt: str,
        mine_team_raw: list[dict[str, Any]],
        foe_preview_raw: list[str],
        foe_known_sets_raw: list[dict[str, Any]] | None = None,
        initial_leads_raw: dict[str, Any] | None = None,
        dex: DexRuntime | None = None,
        ncp: NcpEnginePool | None = None,
    ) -> None:
        if fmt not in ("single", "double"):
            raise ReplayInputError("format must be 'single' or 'double'", code="unknown_format", field_path="format")
        self.format: Literal["single", "double"] = fmt
        self.dex = dex or get_dex_runtime()
        self.ncp = ncp or get_ncp_pool()
        self.turn: int = 0
        self.ended: bool = False
        self.winner: str = "unknown"

        self.weather: str = ""
        self.weather_turns: int = 0
        self.terrain: str = ""
        self.terrain_turns: int = 0
        self.trick_room: bool = False
        self.trick_room_turns: int = 0
        self.gravity: bool = False
        self.magic_room: bool = False
        self.wonder_room: bool = False

        self.side_conditions: dict[str, dict[str, Any]] = {
            "mine": {},
            "foe": {},
        }
        self.mega_used: dict[str, bool] = {"mine": False, "foe": False}
        self.active: dict[str, int | None] = {
            slot: None for slot in valid_slots_for(fmt)
        }
        self.mine_team: list[MemberState] = self._init_mine_team(mine_team_raw)
        self.foe_team: list[MemberState] = self._init_foe_team(foe_preview_raw, foe_known_sets_raw or [])
        self.name_resolutions: list[dict[str, Any]] = []
        self._obs_seq: int = 0

        if initial_leads_raw:
            self._apply_initial_leads(initial_leads_raw)

    def _resolve_required(self, kind: str, raw: Any, path: str) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ReplayInputError(f"missing {kind} name", field_path=path)
        res = self.dex.resolve(kind, raw, fuzzy=True)
        if not res.get("ok") or not res.get("canonical"):
            code = f"unknown_{kind}" if kind in ("pokemon", "move", "ability", "item") else "not_found"
            raise ReplayInputError(f"cannot resolve {kind}: {raw!r}", code=code, field_path=path)
        return str(res["canonical"])

    def _normalize_spread_required(self, raw: Any, path: str) -> dict[str, int]:
        if not isinstance(raw, dict):
            raise ReplayInputError("mineTeam member must provide explicit SP spread", field_path=path)
        alias = {"hp": "hp", "atk": "atk", "at": "atk", "def": "def", "df": "def",
                 "spa": "spa", "sa": "spa", "spd": "spd", "sd": "spd", "spe": "spe", "sp": "spe"}
        out: dict[str, int] = {}
        for k, v in raw.items():
            canon = alias.get(str(k))
            if not canon:
                raise ReplayInputError(f"unknown SP key: {k!r}", field_path=path)
            if isinstance(v, bool) or type(v) is not int or not 0 <= v <= 32:
                raise ReplayInputError(f"SP {canon} must be integer 0..32", field_path=f"{path}.{canon}")
            if canon in out and out[canon] != v:
                raise ReplayInputError(f"conflicting SP alias for {canon}", field_path=path)
            out[canon] = v
        full = {s: out.get(s, 0) for s in STAT_KEYS}
        if sum(full.values()) > 66:
            raise ReplayInputError(f"SP total {sum(full.values())} exceeds 66", field_path=path)
        return full

    def _init_mine_team(self, raw_members: list[dict[str, Any]]) -> list[MemberState]:
        if not isinstance(raw_members, list) or not 1 <= len(raw_members) <= 6:
            raise ReplayInputError("mineTeam must contain 1 to 6 complete members", field_path="mineTeam")
        out: list[MemberState] = []
        for idx, raw in enumerate(raw_members):
            if not isinstance(raw, dict):
                raise ReplayInputError("team member must be an object", field_path=f"mineTeam[{idx}]")
            p = f"mineTeam[{idx}]"
            species = self._resolve_required("pokemon", raw.get("species"), f"{p}.species")
            item_raw = raw.get("item")
            item = self._resolve_required("item", item_raw, f"{p}.item") if item_raw else None
            ability = self._resolve_required("ability", raw.get("ability"), f"{p}.ability")
            nature = self._resolve_required("nature", raw.get("nature"), f"{p}.nature")
            moves_raw = raw.get("moves")
            if not isinstance(moves_raw, list) or not 1 <= len(moves_raw) <= 4:
                raise ReplayInputError("mineTeam member must specify 1 to 4 moves", field_path=f"{p}.moves")
            moves = [self._resolve_required("move", mv, f"{p}.moves[{j}]") for j, mv in enumerate(moves_raw)]
            spread = self._normalize_spread_required(raw.get("spread"), f"{p}.spread")

            # Respect registered base species + Mega Stone (enters battle as base form until Mega animation)
            sp_fact = self.dex.pokemon(species)
            if sp_fact is None:
                raise ReplayInputError(f"species missing from dex: {species}", code="unknown_pokemon", field_path=f"{p}.species")
            if sp_fact.is_mega:
                if item and item != sp_fact.required_item:
                    raise ReplayInputError(f"{species} requires {sp_fact.required_item}", field_path=f"{p}.item")
                item = item or sp_fact.required_item
                battle_form = species
                base_species = sp_fact.base_species
            else:
                battle_form = species
                base_species = sp_fact.base_species

            # Exact max HP from Champions base HP + HP SP (Mega forms share base HP in Champions; recompute on Mega just in case).
            max_hp = self.ncp.stat_hp_table(sp_fact.stats["hp"])[spread["hp"]]
            out.append(MemberState(
                side="mine",
                index=idx,
                registered_species=species,
                base_species=base_species,
                battle_form=battle_form,
                item=item,
                original_item=item,
                ability=ability,
                base_ability=ability,
                nature=nature,
                moves=moves,
                spread=spread,
                max_hp=max_hp,
                current_hp=max_hp,
                hp_reading=HpReading(kind="exact", current=max_hp, max_hp=max_hp),
                confirmed_item=item,
                confirmed_ability=ability,
                revealed_moves=list(moves),
                mega_evolved=sp_fact.is_mega,
            ))
        return out

    def _init_foe_team(
        self,
        preview_raw: list[str],
        known_sets_raw: list[dict[str, Any]],
    ) -> list[MemberState]:
        if not isinstance(preview_raw, list) or not 1 <= len(preview_raw) <= 6:
            raise ReplayInputError("foePreview must contain 1 to 6 species", field_path="foePreview")
        known_by_base: dict[str, dict[str, Any]] = {}
        for idx, ks in enumerate(known_sets_raw):
            sp = self._resolve_required("pokemon", ks.get("species"), f"foeKnownSets[{idx}].species")
            known_by_base[self.dex.base_species_of(sp)] = {**ks, "_resolved_species": sp}

        out: list[MemberState] = []
        for idx, raw_sp in enumerate(preview_raw):
            sp = self._resolve_required("pokemon", raw_sp, f"foePreview[{idx}]")
            fact = self.dex.pokemon(sp)
            if fact is None:
                raise ReplayInputError(f"unknown foe species: {sp}", code="unknown_pokemon", field_path=f"foePreview[{idx}]")
            base = fact.base_species
            member = MemberState(
                side="foe",
                index=idx,
                registered_species=sp,
                base_species=base,
                battle_form=sp,
                hp_reading=HpReading(kind="percent", percent=100, color="green"),
                mega_evolved=fact.is_mega,
            )
            if fact.is_mega and fact.required_item:
                member.confirmed_item = fact.required_item
                member.original_item = fact.required_item
                member.item = fact.required_item
                member.item_revealed_turn = 0
                if len(fact.abilities) == 1:
                    member.confirmed_ability = fact.abilities[0]
                    member.ability = fact.abilities[0]
                    member.ability_revealed_turn = 0
            ks = known_by_base.get(base)
            if ks:
                if ks.get("item"):
                    it = self._resolve_required("item", ks["item"], f"foeKnownSets.{sp}.item")
                    member.item = it
                    member.original_item = it
                    member.confirmed_item = it
                    member.item_revealed_turn = 0
                if ks.get("ability"):
                    ab = self._resolve_required("ability", ks["ability"], f"foeKnownSets.{sp}.ability")
                    member.ability = ab
                    member.base_ability = ab
                    member.confirmed_ability = ab
                    member.ability_revealed_turn = 0
                if ks.get("nature"):
                    member.nature = self._resolve_required("nature", ks["nature"], f"foeKnownSets.{sp}.nature")
                if ks.get("moves"):
                    mvs = [self._resolve_required("move", m, f"foeKnownSets.{sp}.moves") for m in ks["moves"][:4]]
                    member.moves = mvs
                    member.revealed_moves = list(mvs)
                    member.move_first_seen = {m: 0 for m in mvs}
                if ks.get("spread"):
                    member.spread = self._normalize_spread_required(ks["spread"], f"foeKnownSets.{sp}.spread")
            out.append(member)
        # Propagate any OTS pre-confirmed foe items via Item Clause.
        for m in out:
            if m.confirmed_item:
                for other in out:
                    if other.index != m.index:
                        other.excluded_items.add(m.confirmed_item)
        return out

    def _apply_initial_leads(self, leads: dict[str, Any]) -> None:
        slot_table = DOUBLE_SLOTS if self.format == "double" else SINGLE_SLOTS
        for side in ("mine", "foe"):
            names = leads.get(side) or []
            for s_idx, raw_sp in enumerate(names[: len(slot_table[side])]):
                slot = slot_table[side][s_idx]
                member = self._find_member(side, raw_sp)
                if member is not None:
                    self._enter_slot(member, slot, turn=0)

    def _team(self, side: Literal["mine", "foe"]) -> list[MemberState]:
        return self.mine_team if side == "mine" else self.foe_team

    def _find_member(self, side: Literal["mine", "foe"], raw_species: str) -> MemberState | None:
        canon = self.dex.resolve_canonical("pokemon", raw_species, fuzzy=True) or raw_species
        base = self.dex.base_species_of(canon)
        team = self._team(side)
        for m in team:
            if m.battle_form == canon or m.registered_species == canon:
                return m
        for m in team:
            if m.base_species == base:
                return m
        return None

    def _active_member(self, slot: str) -> MemberState | None:
        idx = self.active.get(slot)
        if idx is None:
            return None
        return self._team(slot_side(slot))[idx]

    def _enter_slot(self, member: MemberState, slot: str, *, turn: int) -> None:
        prev_idx = self.active.get(slot)
        if prev_idx is not None and prev_idx != member.index:
            self._team(member.side)[prev_idx].reset_on_switch_out()
        if member.active_slot and member.active_slot != slot:
            self.active[member.active_slot] = None
        self.active[slot] = member.index
        member.active_slot = slot
        member.brought = True
        member.entered_turn = turn
        member.moves_this_stay.clear()
        member.item_changed_this_stay = False
        member.protect_streak = 0

    def _next_obs_id(self, prefix: str, turn: int) -> str:
        self._obs_seq += 1
        return f"{prefix}-t{turn}-{self._obs_seq}"

    def _partner_of(self, member: MemberState) -> MemberState | None:
        if self.format != "double" or not member.active_slot:
            return None
        other_slot = (
            ("mine_b" if member.active_slot == "mine_a" else "mine_a")
            if member.side == "mine"
            else ("foe_b" if member.active_slot == "foe_a" else "foe_a")
        )
        p = self._active_member(other_slot)
        if p is None or p.fainted:
            return None
        return p

    def _partner_calc_snapshot(self, member: MemberState) -> dict[str, Any] | None:
        partner = self._partner_of(member)
        if partner is None:
            return None
        if partner.side == "mine":
            return partner.to_calc_actor()
        # For opponent partner, include battle form + confirmed ability/item (and single-ability species default!).
        ab = partner.confirmed_ability
        if not ab:
            pf = self.dex.pokemon(partner.battle_form)
            if pf and len(pf.abilities) == 1:
                ab = pf.abilities[0]
        return {
            "name": partner.battle_form,
            "ability": ab or "",
            "item": "" if (partner.item_consumed or partner.item_knocked_off) else (partner.confirmed_item or ""),
            "status": partner.status,
            "boosts": {k: v for k, v in partner.boosts.items() if k in ("atk", "def", "spa", "spd", "spe") and v != 0},
            "abilityOn": partner.ability_on,
            **({"volatiles": dict(partner.volatiles)} if partner.volatiles else {}),
        }

    def export_showdown_state(
        self,
        *,
        foe_set_by_index: dict[int, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Serialize current live mid-battle state into ShowdownChampionsSim `hydrateBattle` payload.

        Places active slot `a` at index 0, active slot `b` (doubles) at index 1, followed by bench
        members, and records index maps (`mineIndexMap`, `foeIndexMap`) so outcomes map back cleanly.
        """
        from .hp_reading import hp_interval

        foe_sets = foe_set_by_index or {}
        slot_names = DOUBLE_SLOTS if self.format == "double" else SINGLE_SLOTS

        def build_side(side: Literal["mine", "foe"]) -> tuple[list[dict[str, Any]], list[int]]:
            team = self._team(side)
            slots = slot_names[side]
            # Preserve exact [slot_a, slot_b] positional alignment in doubles even if one slot just fainted.
            active_slot_indices: list[int | None] = [self.active.get(s) for s in slots]
            used: set[int] = {idx for idx in active_slot_indices if idx is not None}
            fainted_pool = [m.index for m in team if m.fainted and m.index not in used]
            bench_alive_pool = [m.index for m in team if not m.fainted and m.index not in used]
            ordered_indices: list[int] = []
            for m_idx in active_slot_indices:
                if m_idx is not None:
                    ordered_indices.append(m_idx)
                elif fainted_pool:
                    fill_idx = fainted_pool.pop(0)
                    used.add(fill_idx)
                    ordered_indices.append(fill_idx)
                elif bench_alive_pool:
                    fill_idx = bench_alive_pool.pop(0)
                    used.add(fill_idx)
                    ordered_indices.append(fill_idx)
            # Remaining bench members
            for m in team:
                if m.index not in used:
                    used.add(m.index)
                    ordered_indices.append(m.index)

            specs: list[dict[str, Any]] = []
            for m_idx in ordered_indices:
                m = team[m_idx]
                if side == "mine":
                    actor = m.to_calc_actor()
                    actor["origIndex"] = m_idx
                    actor["fainted"] = m.fainted
                    actor["curHP"] = 0 if m.fainted else (m.current_hp if m.current_hp is not None else m.max_hp)
                    actor["newlySwitched"] = m.active_turns == 0
                    specs.append(actor)
                else:
                    rep = foe_sets.get(m_idx) or {}
                    form = m.battle_form if m.mega_evolved else (rep.get("battleForm") or m.battle_form)
                    # If foe has NOT mega-evolved yet, hydrate base species holding its Mega Stone so `move ... mega` works!
                    bf_fact = self.dex.pokemon(form)
                    item = "" if (m.item_consumed or m.item_knocked_off) else (m.confirmed_item or rep.get("item") or "")
                    if not m.mega_evolved and bf_fact and bf_fact.is_mega:
                        form = m.base_species
                        item = item or (bf_fact.required_item or "")
                    ab = m.confirmed_ability or rep.get("ability") or ""
                    if not m.mega_evolved and ab and bf_fact and bf_fact.is_mega:
                        base_f = self.dex.pokemon(m.base_species)
                        if base_f and ab not in base_f.abilities:
                            ab = base_f.abilities[0] if base_f.abilities else ""
                    spread = dict(m.spread or rep.get("spread") or {k: 0 for k in STAT_KEYS})
                    moves = list(dict.fromkeys([*m.revealed_moves, *(rep.get("moves") or [])]))[:4] or ["Protect"]
                    spec: dict[str, Any] = {
                        "origIndex": m_idx,
                        "name": form,
                        "item": item,
                        "ability": ab,
                        "nature": m.nature or rep.get("nature") or "Serious",
                        "sps": spread,
                        "moves": moves,
                        "status": m.status,
                        "boosts": {k: v for k, v in m.boosts.items() if k in ("atk", "def", "spa", "spd", "spe") and v != 0},
                        "abilityOn": m.ability_on,
                        "fainted": m.fainted,
                        "activeTurns": m.active_turns,
                        "newlySwitched": m.active_turns == 0,
                        "hpReading": m.hp_reading.to_dict(),
                    }
                    if m.volatiles:
                        spec["volatiles"] = dict(m.volatiles)
                    if m.times_attacked:
                        spec["timesAttacked"] = m.times_attacked
                    if m.disguise_broken:
                        spec["disguiseBroken"] = True
                    # Estimate exact integer curHP from official percent+color midpoint when not fainted
                    form_fact = self.dex.pokemon(form)
                    if not m.fainted and form_fact is not None:
                        mhp = self.ncp.stat_hp_table(form_fact.stats["hp"])[int(spread.get("hp", 0))]
                        iv = hp_interval(m.hp_reading, mhp)
                        if iv is not None:
                            spec["curHP"] = (iv[0] + iv[1]) // 2
                            spec["curHPLo"] = iv[0]
                            spec["curHPHi"] = iv[1]
                        else:
                            spec["curHP"] = mhp
                            spec["curHPLo"] = mhp
                            spec["curHPHi"] = mhp
                    specs.append(spec)
            return specs, ordered_indices

        p1_team, p1_idx_map = build_side("mine")
        p2_team, p2_idx_map = build_side("foe")
        return {
            "format": self.format,
            "turn": max(1, self.turn),
            "p1Team": p1_team,
            "p2Team": p2_team,
            "p1IndexMap": p1_idx_map,
            "p2IndexMap": p2_idx_map,
            "p1MegaUsed": self.mega_used["mine"],
            "p2MegaUsed": self.mega_used["foe"],
            "field": {
                "weather": self.weather,
                "weatherTurns": max(1, self.weather_turns) if self.weather else 0,
                "terrain": self.terrain,
                "terrainTurns": max(1, self.terrain_turns) if self.terrain else 0,
                "trickRoom": self.trick_room,
                "trickRoomTurns": max(1, self.trick_room_turns) if self.trick_room else 0,
                "gravity": self.gravity,
                "magicRoom": self.magic_room,
                "wonderRoom": self.wonder_room,
                "p1Side": self._calc_side_flags("mine"),
                "p2Side": self._calc_side_flags("foe"),
            },
        }

    def _field_snapshot(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "weather": self.weather,
            "terrain": self.terrain,
            "trickRoom": self.trick_room,
            "gravity": self.gravity,
            "magicRoom": self.magic_room,
            "wonderRoom": self.wonder_room,
            "foresight": False,
            "mineSide": self._calc_side_flags("mine"),
            "foeSide": self._calc_side_flags("foe"),
        }

    def _calc_side_flags(self, side: str) -> dict[str, bool]:
        conds = self.side_conditions[side]
        flags: dict[str, bool] = {}
        for key in ("reflect", "light_screen", "aurora_veil", "helping_hand", "tailwind", "stealth_rock"):
            if conds.get(key):
                flags[key] = True
        return flags

    def _reveal_foe_item(
        self,
        member: MemberState,
        item: str,
        *,
        turn: int,
        event_index: int,
        bundle: TurnEvidenceBundle,
        action: str = "reveal",
        reason: str = "",
    ) -> None:
        if member.side != "foe":
            if action in ("consume", "knock_off"):
                member.item_consumed = action == "consume"
                member.item_knocked_off = action == "knock_off"
                member.item_changed_this_stay = True
            return
        if action in ("consume", "knock_off"):
            member.item_consumed = action == "consume"
            member.item_knocked_off = action == "knock_off"
            member.item_changed_this_stay = True
        if not member.item_swapped and member.confirmed_item is None:
            member.confirmed_item = item
            member.original_item = item
            member.item = item
            member.item_revealed_turn = turn
            bundle.revealed_foe_items.append({
                "foeIndex": member.index,
                "species": member.battle_form,
                "item": item,
                "action": action,
                "turn": turn,
            })
            bundle.deductions.append(DeductionNote(
                turn=turn,
                event_index=event_index,
                rule_id="item_revealed",
                target=member.battle_form,
                summary=reason or f"Confirmed {member.battle_form} holds {item} ({action}).",
                details={"foeIndex": member.index, "item": item, "action": action},
            ))
            # Item Clause propagation: exclude original item from all other 5 foe members.
            for other in self.foe_team:
                if other.index != member.index and item not in other.excluded_items:
                    other.excluded_items.add(item)
                    bundle.deductions.append(DeductionNote(
                        turn=turn,
                        event_index=event_index,
                        rule_id="item_clause_exclude",
                        target=other.battle_form,
                        summary=f"Excluded {item} from {other.battle_form} via Item Clause ({member.battle_form} holds it).",
                        details={"foeIndex": other.index, "excludedItem": item, "holder": member.battle_form},
                    ))
        elif member.item_swapped:
            member.item = item

    def _reveal_foe_ability(
        self,
        member: MemberState,
        ability: str,
        *,
        turn: int,
        event_index: int,
        bundle: TurnEvidenceBundle,
        reason: str = "",
    ) -> None:
        if member.side != "foe":
            return
        if member.confirmed_ability != ability:
            member.confirmed_ability = ability
            member.ability = ability
            if member.ability_revealed_turn is None:
                member.ability_revealed_turn = turn
            bundle.revealed_foe_abilities.append({
                "foeIndex": member.index,
                "species": member.battle_form,
                "ability": ability,
                "turn": turn,
            })
            bundle.deductions.append(DeductionNote(
                turn=turn,
                event_index=event_index,
                rule_id="ability_revealed",
                target=member.battle_form,
                summary=reason or f"Confirmed {member.battle_form} has ability {ability}.",
                details={"foeIndex": member.index, "ability": ability},
            ))

    def _record_foe_move(
        self,
        member: MemberState,
        move: str,
        *,
        turn: int,
        event_index: int,
        bundle: TurnEvidenceBundle,
    ) -> None:
        if member.side != "foe":
            return
        if move != "Struggle" and move not in member.revealed_moves:
            member.revealed_moves.append(move)
            if move not in member.moves:
                member.moves.append(move)
            member.move_first_seen[move] = turn
            bundle.revealed_foe_moves.append({
                "foeIndex": member.index,
                "species": member.battle_form,
                "move": move,
                "turn": turn,
            })
            bundle.deductions.append(DeductionNote(
                turn=turn,
                event_index=event_index,
                rule_id="move_revealed",
                target=member.battle_form,
                summary=f"Observed {member.battle_form} using {move}.",
                details={"foeIndex": member.index, "move": move},
            ))

        mv_fact = self.dex.move(move)
        # Logical exclusion 1: using a Status move rules out Assault Vest (only if legal in active dex).
        if (
            mv_fact is not None
            and mv_fact.category == "Status"
            and self.dex.item("Assault Vest") is not None
            and not member.item_consumed
            and not member.item_knocked_off
            and not member.item_swapped
            and "Assault Vest" not in member.excluded_items
        ):
            member.excluded_items.add("Assault Vest")
            bundle.deductions.append(DeductionNote(
                turn=turn,
                event_index=event_index,
                rule_id="assault_vest_excluded",
                target=member.battle_form,
                summary=f"Excluded Assault Vest from {member.battle_form} after using status move {move}.",
                details={"foeIndex": member.index, "move": move},
            ))

        # Logical exclusion 2: using 2 distinct moves during one stay with unchanged item rules out Choice items.
        if move != "Struggle":
            if (
                member.moves_this_stay
                and move not in member.moves_this_stay
                and not member.item_consumed
                and not member.item_knocked_off
                and not member.item_changed_this_stay
                and not member.item_swapped
            ):
                newly = [c for c in sorted(CHOICE_ITEMS) if c not in member.excluded_items]
                if newly:
                    member.excluded_items.update(newly)
                    bundle.deductions.append(DeductionNote(
                        turn=turn,
                        event_index=event_index,
                        rule_id="choice_lock_excluded",
                        target=member.battle_form,
                        summary=f"Excluded Choice items from {member.battle_form} after switching moves ({member.moves_this_stay[-1]} -> {move}) without switching out.",
                        details={"foeIndex": member.index, "excludedItems": newly, "moves": [member.moves_this_stay[-1], move]},
                    ))
            member.moves_this_stay.append(move)

    def _effective_priority(self, member: MemberState, move_name: str, override: int | None) -> tuple[int, bool]:
        """Return (effective_priority, is_certain). Uncertain if unrevealed ability could shift priority."""
        if override is not None:
            return override, True
        mv = self.dex.move(move_name)
        if mv is None:
            return 0, False
        prio = mv.priority
        form_fact = self.dex.pokemon(member.battle_form)
        legal_abilities = set(form_fact.abilities) if form_fact else set()
        known_ab = member.ability if member.side == "mine" else member.confirmed_ability

        # Prankster (+1 to Status moves)
        if mv.category == "Status":
            if known_ab == "Prankster":
                prio += 1
            elif known_ab is None and "Prankster" in legal_abilities and "Prankster" not in member.excluded_abilities:
                return prio, False
        # Grassy Glide (+1 in Grassy Terrain)
        if move_name == "Grassy Glide" and self.terrain == "Grassy":
            prio += 1
        # Gale Wings (+1 to Flying moves at full HP)
        if mv.type == "Flying" and member.hp_reading.is_full:
            if known_ab == "Gale Wings":
                prio += 1
            elif known_ab is None and "Gale Wings" in legal_abilities and "Gale Wings" not in member.excluded_abilities:
                return prio, False
        # Triage (+3 to healing moves)
        if move_name in HEALING_MOVES_TRIAGE:
            if known_ab == "Triage":
                prio += 3
            elif known_ab is None and "Triage" in legal_abilities and "Triage" not in member.excluded_abilities:
                return prio, False
        return prio, True

    def _emit_speed_pair(
        self,
        *,
        turn: int,
        event_index: int,
        rule_id: str,
        first_rec: dict[str, Any],
        second_rec: dict[str, Any],
        bundle: TurnEvidenceBundle,
        pre_mega: bool = False,
        residual_group: str | None = None,
    ) -> None:
        # Only emit mine-vs-foe comparisons directly into speed_observations (same-side pairs are noted if useful).
        if first_rec["side"] == second_rec["side"]:
            return
        tr = bool(first_rec["trick_room"])
        # Under Trick Room, moving FIRST means SLOWER speed (effective speed <= opponent).
        faster, slower = (second_rec, first_rec) if tr else (first_rec, second_rec)
        obs = SpeedOrderObservation(
            obs_id=self._next_obs_id("spd", turn),
            turn=turn,
            event_index=event_index,
            rule_id=rule_id,
            faster_side=faster["side"],
            faster_index=faster["index"],
            faster_form=faster["form"],
            slower_side=slower["side"],
            slower_index=slower["index"],
            slower_form=slower["form"],
            faster_state=deepcopy(faster["state"]),
            slower_state=deepcopy(slower["state"]),
            field_state=deepcopy(first_rec["field"]),
            trick_room=tr,
            pre_mega=pre_mega,
            residual_group=residual_group,
            summary=(
                f"[{rule_id}] {first_rec['form']} acted before {second_rec['form']}"
                + (" (under Trick Room -> slower speed)" if tr else " (faster or speed-tie)")
            ),
        )
        bundle.speed_observations.append(obs)
        foe_form = obs.faster_form if obs.faster_side == "foe" else obs.slower_form
        bundle.deductions.append(DeductionNote(
            turn=turn,
            event_index=event_index,
            rule_id=rule_id,
            target=foe_form,
            summary=obs.summary,
            details={
                "obsId": obs.obs_id,
                "fasterSide": obs.faster_side,
                "fasterForm": obs.faster_form,
                "slowerSide": obs.slower_side,
                "slowerForm": obs.slower_form,
                "trickRoom": tr,
                "preMega": pre_mega,
                "residualGroup": residual_group,
            },
        ))

    def _classify_hp_clue(
        self,
        *,
        event_type: str,
        source_kind: str,
        source_name: str | None,
    ) -> tuple[str | None, str | None, bool]:
        """Map a non-direct damage/heal event to (clue_kind, implied_item, consumed_item)."""
        name = (source_name or "").strip()
        if event_type == "heal":
            if source_kind == "item":
                if name in ("Leftovers", "Black Sludge"):
                    return ("leftovers_1_16", name, False)
                if name == "Sitrus Berry":
                    return ("sitrus_berry", "Sitrus Berry", True)
                if name in ("Figy Berry", "Wiki Berry", "Mago Berry", "Aguav Berry", "Iapapa Berry"):
                    return ("pinch_berry", name, True)
            if source_kind == "terrain" or name == "Grassy Terrain":
                return ("grassy_1_16", None, False)
            if source_kind == "move" and name in ("Recover", "Roost", "Slack Off", "Soft-Boiled", "Milk Drink", "Heal Order"):
                return ("recover_1_2", None, False)
        elif event_type == "damage":
            if source_kind == "item" and name == "Life Orb":
                return ("life_orb_1_10", "Life Orb", False)
            if source_kind == "item" and name == "Rocky Helmet":
                return ("eighth_1_8", None, False)
            if source_kind == "ability" and name in ("Rough Skin", "Iron Barbs"):
                return ("eighth_1_8", None, False)
            if source_kind == "status" and name in ("Burned", "Burn", "brn"):
                return ("burn_1_16", None, False)
            if source_kind == "status" and name in ("Poisoned", "Poison", "psn"):
                return ("eighth_1_8", None, False)
            if source_kind == "weather" and name in ("Sand", "Sandstorm"):
                return ("sand_1_16", None, False)
            if source_kind == "substitute" or name == "Substitute":
                return ("substitute_1_4", None, False)
            if name == "Leech Seed":
                return ("eighth_1_8", None, False)
        return (None, None, False)

    def _infer_residual_group(self, ev: dict[str, Any]) -> str | None:
        if ev.get("residualGroup"):
            return str(ev["residualGroup"])
        etype = ev.get("type")
        if etype == "residual_trigger":
            return str(ev.get("group") or "other")
        if ev.get("phase") != "end_of_turn":
            return None
        sk = ev.get("sourceKind") or ""
        sn = str(ev.get("sourceName") or ev.get("item") or ev.get("ability") or "")
        if sk == "weather" or sn in ("Sand", "Sandstorm"):
            return "weather_damage"
        if sk == "terrain" or sn == "Grassy Terrain":
            return "grassy_terrain"
        if sn in ("Leftovers", "Black Sludge"):
            return "leftovers"
        if sk == "status" or sn in ("Burned", "Burn", "Poisoned", "Poison", "Badly Poisoned"):
            return "status_damage"
        if sn == "Leech Seed":
            return "leech_seed"
        if sn == "Speed Boost":
            return "speed_boost"
        if sn == "Moody":
            return "moody"
        return "other"

    def apply_turn(
        self,
        *,
        turn: int,
        events: list[dict[str, Any]],
        end_of_turn_hud: dict[str, Any] | None = None,
    ) -> TurnEvidenceBundle:
        self.turn = turn
        # Single-turn side flags and turn-scoped volatiles reset at start of new turn.
        for side in ("mine", "foe"):
            for transient in ("helping_hand", "wide_guard", "quick_guard"):
                self.side_conditions[side].pop(transient, None)
        for m in (*self.mine_team, *self.foe_team):
            for transient_v in ("helping_hand", "helpingHand", "protect"):
                m.volatiles.pop(transient_v, None)

        # Capture pre-turn Showdown state template BEFORE mutating this turn (for full-turn Showdown verification).
        pre_turn_state = self.export_showdown_state() if turn >= 1 and any(v is not None for v in self.active.values()) else None
        slot_count = 2 if self.format == "double" else 1
        recorded_mine_actions: list[dict[str, Any] | None] = [None] * slot_count
        recorded_foe_actions: list[dict[str, Any] | None] = [None] * slot_count
        recorded_mine_replacements: list[str] = []
        recorded_foe_replacements: list[str] = []
        recorded_megas: set[str] = set()
        observed_move_order: list[str] = []
        observed_triggers: set[str] = set()
        observed_triggers_by_foe: dict[int, set[str]] = {}
        mine_targets_by_foe: dict[int, set[int]] = {}
        crit_targets: list[str] = []
        any_crit_this_turn = False
        any_miss_or_fail = False

        bundle = TurnEvidenceBundle(turn=turn)
        # Ordered trackers within THIS turn for speed-order extraction:
        mega_order: list[dict[str, Any]] = []
        entry_ability_order: list[dict[str, Any]] = []
        voluntary_switch_order: list[dict[str, Any]] = []
        move_order: list[dict[str, Any]] = []
        residual_orders: dict[str, list[dict[str, Any]]] = {}

        # Track most recent move event per actor for pairing subsequent direct damage events.
        last_move_ev: dict[str, Any] | None = None
        last_move_idx: int | None = None
        last_move_field: dict[str, Any] | None = None
        last_move_actor_snapshot: dict[str, Any] | None = None

        valid_slots = valid_slots_for(self.format)

        for idx, ev in enumerate(events):
            etype = ev.get("type")

            if etype == "switch":
                side = ev["side"]
                slot = ev["slot"]
                if slot not in valid_slots or slot_side(slot) != side:
                    raise ReplayInputError(f"invalid switch slot {slot!r} for {side}/{self.format}", field_path=f"events[{idx}].slot")
                reason = ev.get("reason", "voluntary")
                # Record outgoing speed before switching out for voluntary-switch order deduction.
                outgoing = self._active_member(slot)
                if reason == "voluntary" and outgoing is not None and not outgoing.fainted:
                    s_pos = 0 if slot.endswith("_a") else 1
                    act_list = recorded_mine_actions if side == "mine" else recorded_foe_actions
                    if s_pos < len(act_list) and act_list[s_pos] is None:
                        act_list[s_pos] = {"kind": "switch", "species": ev["species"]}
                    voluntary_switch_order.append({
                        "side": outgoing.side,
                        "index": outgoing.index,
                        "form": outgoing.battle_form,
                        "state": outgoing.combat_state_dict(),
                        "field": self._field_snapshot(),
                        "trick_room": self.trick_room,
                        "event_index": idx,
                    })
                member = self._find_member(side, ev["species"])
                if member is None:
                    raise ReplayInputError(
                        f"species {ev['species']!r} not in {side} roster",
                        code="unknown_pokemon",
                        field_path=f"events[{idx}].species",
                    )
                if reason == "faint_replacement":
                    if side == "mine":
                        recorded_mine_replacements.append(member.base_species)
                    else:
                        recorded_foe_replacements.append(member.base_species)
                self._enter_slot(member, slot, turn=turn)
                if ev.get("hp") is not None:
                    reading = parse_hp_reading(ev["hp"])
                    member.hp_reading = reading
                    if reading.kind == "exact":
                        member.current_hp = reading.current
                        member.max_hp = reading.max_hp
                # A switch breaks an active entry-ability window only if it's mid-turn; keep entry list scoped to same contiguous window.
                if reason == "voluntary":
                    entry_ability_order.clear()

            elif etype == "mega":
                side = ev["side"]
                slot = ev["slot"]
                member = self._active_member(slot)
                if member is None and ev.get("species"):
                    member = self._find_member(side, ev["species"])
                    if member is not None:
                        self._enter_slot(member, slot, turn=turn)
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: mega on empty slot {slot}")
                    continue
                # Snapshot PRE-MEGA state BEFORE transforming for Mega animation speed-order deduction!
                mega_order.append({
                    "side": member.side,
                    "index": member.index,
                    "form": member.battle_form,
                    "state": member.combat_state_dict(),
                    "field": self._field_snapshot(),
                    "trick_room": self.trick_room,
                    "event_index": idx,
                })
                mega_form = self._resolve_required("pokemon", ev["megaForm"], f"events[{idx}].megaForm")
                mega_fact = self.dex.pokemon(mega_form)
                stone = ev.get("stone")
                if stone:
                    stone = self._resolve_required("item", stone, f"events[{idx}].stone")
                elif mega_fact and mega_fact.required_item:
                    stone = mega_fact.required_item

                member.battle_form = mega_form
                member.mega_evolved = True
                self.mega_used[side] = True
                recorded_megas.add(slot)
                if mega_fact and len(mega_fact.abilities) == 1:
                    member.ability = mega_fact.abilities[0]
                    if side == "foe":
                        self._reveal_foe_ability(
                            member, mega_fact.abilities[0], turn=turn, event_index=idx, bundle=bundle,
                            reason=f"Mega evolution into {mega_form} locks ability to {mega_fact.abilities[0]}.",
                        )
                if side == "foe":
                    if stone:
                        self._reveal_foe_item(
                            member, stone, turn=turn, event_index=idx, bundle=bundle, action="reveal",
                            reason=f"Mega evolution into {mega_form} confirms held stone {stone}.",
                        )
                    bundle.revealed_foe_megas.append({
                        "foeIndex": member.index,
                        "baseSpecies": member.base_species,
                        "megaForm": mega_form,
                        "stone": stone,
                        "turn": turn,
                    })
                    bundle.deductions.append(DeductionNote(
                        turn=turn,
                        event_index=idx,
                        rule_id="unique_mega_used",
                        target=mega_form,
                        summary=f"Opponent used their single Mega Evolution on {mega_form}; remaining foe members cannot Mega Evolve this battle.",
                        details={"foeIndex": member.index, "megaForm": mega_form, "stone": stone},
                    ))

            elif etype == "forme_change":
                member = self._active_member(ev["slot"])
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: forme_change on empty slot {ev['slot']}")
                    continue
                new_form = self._resolve_required("pokemon", ev["toForm"], f"events[{idx}].toForm")
                member.battle_form = new_form
                if ev.get("reason") == "Disguise" or "Busted" in new_form:
                    member.disguise_broken = True

            elif etype == "ability_trigger":
                side = ev["side"]
                slot = ev["slot"]
                member = self._active_member(slot)
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: ability_trigger on empty slot {slot}")
                    continue
                ability = self._resolve_required("ability", ev["ability"], f"events[{idx}].ability")
                phase = ev.get("phase", "reactive")
                if side == "foe":
                    self._reveal_foe_ability(member, ability, turn=turn, event_index=idx, bundle=bundle)
                if ability in ("Flash Fire", "Unburden", "Electromorphosis", "Wind Power", "Protosynthesis", "Quark Drive"):
                    member.ability_on = True

                # Capture speed-order record BEFORE applying weather/terrain side effects that might alter speed!
                snap_rec = {
                    "side": member.side,
                    "index": member.index,
                    "form": member.battle_form,
                    "state": member.combat_state_dict(),
                    "field": self._field_snapshot(),
                    "trick_room": self.trick_room,
                    "event_index": idx,
                    "ability": ability,
                }
                if phase == "entry" or (turn == 0 and ability in ENTRY_ABILITIES):
                    entry_ability_order.append(snap_rec)
                elif phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append(snap_rec)

                # Apply deterministic field side-effects if the event itself announces weather/terrain ability.
                if ability in WEATHER_ABILITIES:
                    self.weather = WEATHER_ABILITIES[ability]
                    self.weather_turns = 5
                if ability in TERRAIN_ABILITIES:
                    self.terrain = TERRAIN_ABILITIES[ability]
                    self.terrain_turns = 5

            elif etype == "item_trigger":
                side = ev["side"]
                slot = ev["slot"]
                member = self._active_member(slot)
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: item_trigger on empty slot {slot}")
                    continue
                item = self._resolve_required("item", ev["item"], f"events[{idx}].item")
                action = ev.get("action", "reveal")
                phase = ev.get("phase", "reactive")
                if phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append({
                            "side": member.side,
                            "index": member.index,
                            "form": member.battle_form,
                            "state": member.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                        })
                if action == "swap" and ev.get("otherSlot"):
                    other = self._active_member(ev["otherSlot"])
                    other_item_raw = ev.get("otherItem")
                    other_item = self._resolve_required("item", other_item_raw, f"events[{idx}].otherItem") if other_item_raw else None
                    # Reveal pre-swap original items before mutating ownership.
                    if member.side == "foe" and not member.item_swapped:
                        self._reveal_foe_item(member, item, turn=turn, event_index=idx, bundle=bundle, action="reveal")
                    if other is not None:
                        if other.side == "foe" and other_item and not other.item_swapped:
                            self._reveal_foe_item(other, other_item, turn=turn, event_index=idx, bundle=bundle, action="reveal")
                        member.item = other_item
                        other.item = item
                        member.item_swapped = True
                        other.item_swapped = True
                        member.item_changed_this_stay = True
                        other.item_changed_this_stay = True
                else:
                    self._reveal_foe_item(member, item, turn=turn, event_index=idx, bundle=bundle, action=action)
                    observed_triggers.add(f"item:{item}")
                    if member.side == "foe":
                        observed_triggers_by_foe.setdefault(member.index, set()).add(f"item:{item}")
                    if action == "consume" and member.confirmed_ability == "Unburden":
                        member.ability_on = True
                        member.volatiles["unburden"] = True

            elif etype == "volatile":
                target = self._active_member(ev["targetSlot"])
                if target is None:
                    continue
                v_name = str(ev.get("volatile") or "").strip().lower()
                v_act = ev.get("action", "start")
                if v_act == "end":
                    target.volatiles.pop(v_name, None)
                    if v_name == "substitute":
                        target.has_substitute = False
                else:
                    v_val = ev.get("value", True)
                    target.volatiles[v_name] = v_val
                    if v_name == "substitute":
                        target.has_substitute = True
                    elif v_name in ("unburden", "flash_fire", "protosynthesis", "quark_drive"):
                        target.ability_on = True

            elif etype == "move":
                actor = self._active_member(ev["actorSlot"])
                if actor is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: move by empty slot {ev['actorSlot']}")
                    continue
                move_name = self._resolve_required("move", ev["move"], f"events[{idx}].move")
                self._record_foe_move(actor, move_name, turn=turn, event_index=idx, bundle=bundle)
                # Record move action for Showdown full-turn replay verification.
                s_pos = 0 if ev["actorSlot"].endswith("_a") else 1
                act_list = recorded_mine_actions if actor.side == "mine" else recorded_foe_actions
                if s_pos < len(act_list) and act_list[s_pos] is None:
                    t_slots = ev.get("targetSlots") or []
                    act_list[s_pos] = {
                        "kind": "move",
                        "move": move_name,
                        **({"target": t_slots[0]} if len(t_slots) == 1 else {}),
                        **({"mega": True} if ev["actorSlot"] in recorded_megas else {}),
                    }
                observed_move_order.append(f"{ev['actorSlot']}:{''.join(c for c in move_name.lower() if c.isalnum())}")
                if ev.get("crit"):
                    any_crit_this_turn = True
                    t_slots_c = ev.get("targetSlots") or []
                    if len(t_slots_c) == 1:
                        src_sl = ev["actorSlot"]
                        tgt_sl = t_slots_c[0]
                        s_id = ("p1" if src_sl.startswith("mine_") else "p2") + src_sl[-1]
                        t_id = ("p1" if tgt_sl.startswith("mine_") else "p2") + tgt_sl[-1]
                        pair_key = f"{s_id}->{t_id}"
                        if pair_key not in crit_targets:
                            crit_targets.append(pair_key)
                if ev.get("failed") or ev.get("missed"):
                    any_miss_or_fail = True

                prio, prio_certain = self._effective_priority(actor, move_name, ev.get("priorityOverride"))
                if not ev.get("firstItemTriggered") and prio_certain:
                    move_order.append({
                        "side": actor.side,
                        "index": actor.index,
                        "form": actor.battle_form,
                        "state": actor.combat_state_dict(),
                        "field": self._field_snapshot(),
                        "trick_room": self.trick_room,
                        "priority": prio,
                        "move": move_name,
                        "event_index": idx,
                    })
                elif not prio_certain:
                    bundle.warnings.append(
                        f"turn {turn} event {idx}: skipped speed-order check for {actor.battle_form} {move_name} (unconfirmed priority-modifying ability)."
                    )

                # Snapshot for direct damage pairing.
                last_move_ev = {**ev, "_canonical_move": move_name, "_actor_side": actor.side, "_actor_index": actor.index}
                last_move_idx = idx
                last_move_field = self._field_snapshot()
                last_move_actor_snapshot = actor.to_calc_actor() if actor.side == "mine" else {
                    "name": actor.battle_form, **actor.combat_state_dict(),
                }
                if move_name == "Helping Hand":
                    self.side_conditions[actor.side]["helping_hand"] = True
                    for t_slot in (ev.get("targetSlots") or []):
                        t_mon = self._active_member(t_slot)
                        if t_mon is not None:
                            t_mon.volatiles["helping_hand"] = True
                if move_name == "Substitute" and not ev.get("failed"):
                    actor.has_substitute = True
                    actor.volatiles["substitute"] = True

            elif etype == "damage":
                target = self._active_member(ev["targetSlot"])
                if target is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: damage on empty slot {ev['targetSlot']}")
                    continue
                before = parse_hp_reading(ev["hpBefore"]) if ev.get("hpBefore") is not None else target.hp_reading
                after = parse_hp_reading(ev["hpAfter"])
                source_kind = ev.get("sourceKind", "unknown")
                source_name = ev.get("sourceName")
                phase = ev.get("phase", "action")

                if phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append({
                            "side": target.side,
                            "index": target.index,
                            "form": target.battle_form,
                            "state": target.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                        })

                # Update HP state AFTER capturing before-reading.
                foe_snapshot_before = {"name": target.battle_form, **target.combat_state_dict()} if target.side == "foe" else None
                mine_snapshot_before = target.to_calc_actor() if target.side == "mine" else None

                if source_kind == "move":
                    move_raw = ev.get("move") or (last_move_ev["_canonical_move"] if last_move_ev else None)
                    source_slot = ev.get("sourceSlot") or (last_move_ev["actorSlot"] if last_move_ev else None)
                    if move_raw and source_slot:
                        move_canon = self._resolve_required("move", move_raw, f"events[{idx}].move")
                        attacker = self._active_member(source_slot)
                        if attacker is not None and attacker.side != target.side:
                            # Logical exclusion: direct Ground hit on foe without Gravity rules out Levitate & Air Balloon.
                            mv_fact = self.dex.move(move_canon)
                            if (
                                target.side == "foe"
                                and mv_fact is not None
                                and mv_fact.type == "Ground"
                                and not self.gravity
                                and attacker.ability not in ("Mold Breaker", "Teravolt", "Turboblaze")
                            ):
                                if "Air Balloon" not in target.excluded_items:
                                    target.excluded_items.add("Air Balloon")
                                if "Levitate" not in target.excluded_abilities:
                                    target.excluded_abilities.add("Levitate")
                                    bundle.deductions.append(DeductionNote(
                                        turn=turn,
                                        event_index=idx,
                                        rule_id="ground_hit_not_levitate",
                                        target=target.battle_form,
                                        summary=f"{target.battle_form} took direct Ground damage ({move_canon}); excluded Levitate & Air Balloon.",
                                        details={"foeIndex": target.index, "move": move_canon},
                                    ))

                            if target.has_substitute:
                                bundle.warnings.append(f"turn {turn} event {idx}: skipped damage inference on {target.battle_form} behind Substitute.")
                            else:
                                # Determine spread vs single-target accurately for doubles.
                                single_target = ev.get("singleTarget")
                                if single_target is None and last_move_ev is not None and last_move_ev.get("isSpread") is not None:
                                    single_target = not bool(last_move_ev["isSpread"])
                                if single_target is None and mv_fact and mv_fact.is_spread and self.format == "double":
                                    tlist = (last_move_ev or {}).get("targetSlots") or []
                                    single_target = len(tlist) == 1
                                crit = bool(ev.get("crit") or (last_move_ev.get("crit") if last_move_ev else False))
                                if crit:
                                    any_crit_this_turn = True
                                    src_sl = ev.get("sourceSlot") or (last_move_ev.get("actorSlot") if last_move_ev else None)
                                    tgt_sl = ev.get("targetSlot")
                                    if src_sl and tgt_sl:
                                        s_id = ("p1" if src_sl.startswith("mine_") else "p2") + src_sl[-1]
                                        t_id = ("p1" if tgt_sl.startswith("mine_") else "p2") + tgt_sl[-1]
                                        pair_key = f"{s_id}->{t_id}"
                                        if pair_key not in crit_targets:
                                            crit_targets.append(pair_key)
                                hit_cnt = ev.get("hitCount") or (last_move_ev.get("hitCount") if last_move_ev else None)
                                field_snap = deepcopy(last_move_field or self._field_snapshot())
                                if attacker.side == "mine" and target.side == "foe":
                                    mine_snap = deepcopy(last_move_actor_snapshot or attacker.to_calc_actor())
                                    bundle.damage_observations.append(DamageObservation(
                                        obs_id=self._next_obs_id("dmg", turn),
                                        turn=turn,
                                        event_index=idx,
                                        kind="bulk",
                                        mine_index=attacker.index,
                                        foe_index=target.index,
                                        move=move_canon,
                                        before=before,
                                        after=after,
                                        mine_snapshot=mine_snap,
                                        foe_snapshot=deepcopy(foe_snapshot_before or {"name": target.battle_form}),
                                        field=field_snap,
                                        crit=crit,
                                        single_target=bool(single_target),
                                        hit_count=int(hit_cnt) if hit_cnt is not None else None,
                                        mine_partner_snapshot=self._partner_calc_snapshot(attacker),
                                        foe_partner_snapshot=self._partner_calc_snapshot(target),
                                    ))
                                elif attacker.side == "foe" and target.side == "mine":
                                    mine_targets_by_foe.setdefault(attacker.index, set()).add(target.index)
                                    foe_snap = deepcopy(last_move_actor_snapshot or {"name": attacker.battle_form, **attacker.combat_state_dict()})
                                    bundle.damage_observations.append(DamageObservation(
                                        obs_id=self._next_obs_id("dmg", turn),
                                        turn=turn,
                                        event_index=idx,
                                        kind="offense",
                                        mine_index=target.index,
                                        foe_index=attacker.index,
                                        move=move_canon,
                                        before=before,
                                        after=after,
                                        mine_snapshot=deepcopy(mine_snapshot_before or target.to_calc_actor()),
                                        foe_snapshot=foe_snap,
                                        field=field_snap,
                                        crit=crit,
                                        single_target=bool(single_target),
                                        hit_count=int(hit_cnt) if hit_cnt is not None else None,
                                        mine_partner_snapshot=self._partner_calc_snapshot(target),
                                        foe_partner_snapshot=self._partner_calc_snapshot(attacker),
                                    ))
                            target.times_attacked += int(hit_cnt) if hit_cnt is not None else 1
                    else:
                        bundle.warnings.append(f"turn {turn} event {idx}: move damage missing move/source attribution; updated HP only.")
                elif source_kind == "unknown":
                    bundle.warnings.append(f"turn {turn} event {idx}: damage with unknown source on {target.battle_form}; updated HP baseline only.")
                else:
                    # Non-direct HP clue extraction for foe (Life Orb, burn, sand, poison, helmet/rough skin, substitute, etc.)
                    if target.side == "foe":
                        clue_kind, implied_item, consumed = self._classify_hp_clue(
                            event_type="damage", source_kind=source_kind, source_name=source_name,
                        )
                        if implied_item:
                            observed_triggers.add(f"item:{implied_item}")
                            self._reveal_foe_item(
                                target, implied_item, turn=turn, event_index=idx, bundle=bundle,
                                action="consume" if consumed else "reveal",
                                reason=f"Non-direct damage source ({implied_item}) confirmed item on {target.battle_form}.",
                            )
                        if clue_kind == "sand_1_16":
                            # Taking Sandstorm chip excludes Safety Goggles / Overcoat / Magic Guard.
                            if "Safety Goggles" not in target.excluded_items:
                                target.excluded_items.add("Safety Goggles")
                            for ab in ("Overcoat", "Magic Guard"):
                                target.excluded_abilities.add(ab)
                        if clue_kind:
                            bundle.hp_clues.append(HpClueObservation(
                                obs_id=self._next_obs_id("hpc", turn),
                                turn=turn,
                                event_index=idx,
                                foe_index=target.index,
                                foe_form=target.battle_form,
                                clue_kind=clue_kind,
                                before=before,
                                after=after,
                                implied_item=implied_item,
                                consumed_item=consumed,
                            ))

                # Commit updated HP reading.
                target.hp_reading = after
                if after.kind == "exact":
                    target.current_hp = after.current
                    target.max_hp = after.max_hp
                if after.is_fainted:
                    target.fainted = True

            elif etype == "heal":
                target = self._active_member(ev["targetSlot"])
                if target is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: heal on empty slot {ev['targetSlot']}")
                    continue
                before = parse_hp_reading(ev["hpBefore"]) if ev.get("hpBefore") is not None else target.hp_reading
                after = parse_hp_reading(ev["hpAfter"])
                source_kind = ev.get("sourceKind", "unknown")
                source_name = ev.get("sourceName")
                phase = ev.get("phase", "action")

                if phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append({
                            "side": target.side,
                            "index": target.index,
                            "form": target.battle_form,
                            "state": target.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                        })

                if target.side == "foe" and source_kind != "unknown":
                    clue_kind, implied_item, consumed = self._classify_hp_clue(
                        event_type="heal", source_kind=source_kind, source_name=source_name,
                    )
                    if implied_item:
                        observed_triggers.add(f"item:{implied_item}")
                        self._reveal_foe_item(
                            target, implied_item, turn=turn, event_index=idx, bundle=bundle,
                            action="consume" if consumed else "reveal",
                            reason=f"Healing event ({implied_item}) confirmed item on {target.battle_form}.",
                        )
                    if clue_kind:
                        bundle.hp_clues.append(HpClueObservation(
                            obs_id=self._next_obs_id("hpc", turn),
                            turn=turn,
                            event_index=idx,
                            foe_index=target.index,
                            foe_form=target.battle_form,
                            clue_kind=clue_kind,
                            before=before,
                            after=after,
                            implied_item=implied_item,
                            consumed_item=consumed,
                        ))
                target.hp_reading = after
                if after.kind == "exact":
                    target.current_hp = after.current
                    target.max_hp = after.max_hp

            elif etype == "status":
                target = self._active_member(ev["targetSlot"])
                if target is None:
                    continue
                action = ev.get("action", "inflict")
                target.status = "Healthy" if action == "cure" else ev["status"]
                if (
                    target.side == "foe"
                    and action == "inflict"
                    and ev.get("sourceKind") == "move"
                    and ev.get("sourceName")
                ):
                    mv = self.dex.move(self.dex.resolve_canonical("move", ev["sourceName"]) or ev["sourceName"])
                    if mv and mv.is_powder:
                        target.excluded_items.add("Safety Goggles")
                        target.excluded_abilities.add("Overcoat")

            elif etype == "boost":
                target = self._active_member(ev["targetSlot"])
                if target is None:
                    continue
                action = ev.get("action", "change")
                if action == "clear":
                    target.boosts = {k: 0 for k in BOOST_KEYS}
                elif action == "invert":
                    target.boosts = {k: -v for k, v in target.boosts.items()}
                else:
                    updates: dict[str, int] = {}
                    if ev.get("stat") and ev.get("delta") is not None:
                        updates[ev["stat"]] = int(ev["delta"])
                    for k, v in (ev.get("stages") or {}).items():
                        if k in BOOST_KEYS:
                            updates[k] = int(v)
                    for k, v in updates.items():
                        if action == "set":
                            target.boosts[k] = max(-6, min(6, v))
                        else:
                            target.boosts[k] = max(-6, min(6, target.boosts.get(k, 0) + v))

            elif etype == "weather":
                if ev.get("action") == "end" or not ev.get("weather"):
                    self.weather = ""
                    self.weather_turns = 0
                else:
                    self.weather = ev["weather"]
                    self.weather_turns = 5

            elif etype == "terrain":
                if ev.get("action") == "end" or not ev.get("terrain"):
                    self.terrain = ""
                    self.terrain_turns = 0
                else:
                    self.terrain = ev["terrain"]
                    self.terrain_turns = 5

            elif etype == "side_condition":
                side = ev["side"]
                cond = ev["condition"]
                if ev.get("action") == "end":
                    self.side_conditions[side].pop(cond, None)
                else:
                    self.side_conditions[side][cond] = ev.get("layers", True)

            elif etype == "field_condition":
                cond = ev["condition"]
                active_flag = ev.get("action", "start") != "end"
                if cond == "trick_room":
                    self.trick_room = active_flag
                    self.trick_room_turns = 5 if active_flag else 0
                elif cond == "gravity":
                    self.gravity = active_flag
                elif cond == "magic_room":
                    self.magic_room = active_flag
                elif cond == "wonder_room":
                    self.wonder_room = active_flag

            elif etype == "faint":
                slot = ev["slot"]
                member = self._active_member(slot)
                if member is not None:
                    member.fainted = True
                    member.current_hp = 0 if member.side == "mine" else None
                    member.hp_reading = (
                        HpReading(kind="exact", current=0, max_hp=member.max_hp or 1)
                        if member.side == "mine"
                        else HpReading(kind="percent", percent=0)
                    )
                    member.reset_on_switch_out()
                    self.active[slot] = None

            elif etype == "residual_trigger":
                slot = ev["slot"]
                member = self._active_member(slot)
                grp = ev.get("group")
                if member is not None and grp and grp != "other":
                    residual_orders.setdefault(grp, []).append({
                        "side": member.side,
                        "index": member.index,
                        "form": member.battle_form,
                        "state": member.combat_state_dict(),
                        "field": self._field_snapshot(),
                        "trick_room": self.trick_room,
                        "event_index": idx,
                    })

            elif etype == "blocked_effect":
                target = self._active_member(ev["targetSlot"])
                if target is None or target.side != "foe":
                    continue
                eff = ev["effect"]
                if ev.get("byItem"):
                    it = self._resolve_required("item", ev["byItem"], f"events[{idx}].byItem")
                    self._reveal_foe_item(target, it, turn=turn, event_index=idx, bundle=bundle,
                                          reason=f"{target.battle_form} blocked {eff} via {it}.")
                elif ev.get("byAbility"):
                    ab = self._resolve_required("ability", ev["byAbility"], f"events[{idx}].byAbility")
                    self._reveal_foe_ability(target, ab, turn=turn, event_index=idx, bundle=bundle,
                                             reason=f"{target.battle_form} blocked {eff} via {ab}.")
                else:
                    # Implicit hint when no banner was explicitly attributed.
                    form_fact = self.dex.pokemon(target.battle_form)
                    legal_abs = set(form_fact.abilities) if form_fact else set()
                    if eff in ("intimidate_blocked", "stat_drop_blocked"):
                        anti_drop = legal_abs & {"Clear Body", "White Smoke", "Full Metal Body", "Hyper Cutter", "Inner Focus", "Oblivious", "Own Tempo", "Scrappy"}
                        if not anti_drop:
                            self._reveal_foe_item(
                                target, "Clear Amulet", turn=turn, event_index=idx, bundle=bundle,
                                reason=f"{target.battle_form} blocked {eff} with no legal stat-drop-immune ability -> Clear Amulet.",
                            )
                    elif eff == "powder_blocked":
                        if form_fact and "Grass" not in form_fact.types and "Overcoat" not in legal_abs:
                            self._reveal_foe_item(
                                target, "Safety Goggles", turn=turn, event_index=idx, bundle=bundle,
                                reason=f"Non-Grass {target.battle_form} blocked powder move without Overcoat -> Safety Goggles.",
                            )
                    elif eff == "priority_blocked":
                        p_abs = [a for a in PRIORITY_BLOCK_ABILITIES if a in legal_abs]
                        if len(p_abs) == 1:
                            self._reveal_foe_ability(
                                target, p_abs[0], turn=turn, event_index=idx, bundle=bundle,
                                reason=f"{target.battle_form} blocked priority move -> {p_abs[0]}.",
                            )

        # ---- Emit multi-source ordered speed observations for this turn ----
        # 1. Mega animation order (pre-Mega speed)
        for i in range(len(mega_order) - 1):
            self._emit_speed_pair(
                turn=turn, event_index=mega_order[i + 1]["event_index"],
                rule_id="mega_animation_order",
                first_rec=mega_order[i], second_rec=mega_order[i + 1],
                bundle=bundle, pre_mega=True,
            )

        # 2. Entry ability trigger order (weather/terrain/intimidate/etc.)
        for i in range(len(entry_ability_order) - 1):
            self._emit_speed_pair(
                turn=turn, event_index=entry_ability_order[i + 1]["event_index"],
                rule_id="entry_ability_order",
                first_rec=entry_ability_order[i], second_rec=entry_ability_order[i + 1],
                bundle=bundle,
            )

        # 3. Voluntary switch order
        for i in range(len(voluntary_switch_order) - 1):
            self._emit_speed_pair(
                turn=turn, event_index=voluntary_switch_order[i + 1]["event_index"],
                rule_id="voluntary_switch_order",
                first_rec=voluntary_switch_order[i], second_rec=voluntary_switch_order[i + 1],
                bundle=bundle,
            )

        # 4. Same-priority move action order (compare every earlier-vs-later pair sharing equal priority)
        for i in range(len(move_order)):
            for j in range(i + 1, len(move_order)):
                a, b = move_order[i], move_order[j]
                if a["priority"] == b["priority"] and a["side"] != b["side"]:
                    self._emit_speed_pair(
                        turn=turn, event_index=b["event_index"],
                        rule_id="move_action_order",
                        first_rec=a, second_rec=b,
                        bundle=bundle,
                    )

        # 5. Same-residual-group end-of-turn trigger order
        for grp, recs in residual_orders.items():
            for i in range(len(recs) - 1):
                self._emit_speed_pair(
                    turn=turn, event_index=recs[i + 1]["event_index"],
                    rule_id="residual_order",
                    first_rec=recs[i], second_rec=recs[i + 1],
                    bundle=bundle, residual_group=grp,
                )

        # ---- Optional end-of-turn HUD consistency verification ----
        if end_of_turn_hud:
            self._verify_end_of_turn_hud(end_of_turn_hud, bundle)

        # Increment active turn counters and record turn action summary for Showdown full-turn replay verification.
        for slot, m_idx in self.active.items():
            if m_idx is not None:
                self._team(slot_side(slot))[m_idx].active_turns += 1

        if pre_turn_state is not None:
            p1_map = pre_turn_state.get("p1IndexMap") or []
            p2_map = pre_turn_state.get("p2IndexMap") or []
            mine_hp_checks = []
            for sd_idx, orig_idx in enumerate(p1_map):
                m = self.mine_team[orig_idx]
                if m.current_hp is not None and m.brought:
                    mine_hp_checks.append({
                        "index": sd_idx,
                        "origIndex": orig_idx,
                        "species": m.base_species,
                        "current": m.current_hp,
                    })
            foe_hp_checks = []
            for sd_idx, orig_idx in enumerate(p2_map):
                f = self.foe_team[orig_idx]
                if f.brought:
                    foe_hp_checks.append({
                        "index": sd_idx,
                        "origIndex": orig_idx,
                        "species": f.base_species,
                        "percent": f.hp_reading.percent,
                        "color": f.hp_reading.color,
                        "tolerance": f.hp_reading.tolerance,
                    })
            bundle.turn_action_summary = TurnActionSummary(
                turn=turn,
                pre_turn_state=pre_turn_state,
                mine_actions=recorded_mine_actions,
                foe_actions=recorded_foe_actions,
                observed_move_order=observed_move_order,
                observed_triggers=sorted(observed_triggers),
                mine_hp_checks=mine_hp_checks,
                foe_hp_checks=foe_hp_checks,
                any_crit=any_crit_this_turn,
                any_miss_or_fail=any_miss_or_fail,
                has_active_moves=bool(observed_move_order),
                mine_replacements=recorded_mine_replacements,
                foe_replacements=recorded_foe_replacements,
                observed_triggers_by_foe={k: sorted(v) for k, v in observed_triggers_by_foe.items()},
                crit_targets=crit_targets,
                mine_targets_by_foe={k: sorted(v) for k, v in mine_targets_by_foe.items()},
            )

        return bundle

    def _verify_end_of_turn_hud(self, hud: dict[str, Any], bundle: TurnEvidenceBundle) -> None:
        if hud.get("weather") is not None and hud["weather"] != self.weather:
            bundle.warnings.append(f"HUD mismatch: weather expected {self.weather!r}, HUD shows {hud['weather']!r}.")
        if hud.get("terrain") is not None and hud["terrain"] != self.terrain:
            bundle.warnings.append(f"HUD mismatch: terrain expected {self.terrain!r}, HUD shows {hud['terrain']!r}.")
        if hud.get("trickRoom") is not None and bool(hud["trickRoom"]) != self.trick_room:
            bundle.warnings.append(f"HUD mismatch: trickRoom expected {self.trick_room}, HUD shows {hud['trickRoom']}.")
        for sh in hud.get("slots") or []:
            slot = sh["slot"]
            member = self._active_member(slot)
            if member is None:
                if not sh.get("fainted"):
                    bundle.warnings.append(f"HUD mismatch: slot {slot} is empty in state but occupied in HUD.")
                continue
            if sh.get("hp") is not None:
                hud_hp = parse_hp_reading(sh["hp"])
                if member.side == "mine" and hud_hp.kind == "exact" and member.current_hp is not None:
                    if hud_hp.current != member.current_hp:
                        bundle.warnings.append(
                            f"HUD mismatch on {slot} ({member.battle_form}): expected HP {member.current_hp}/{member.max_hp}, HUD shows {hud_hp.current}/{hud_hp.max_hp}."
                        )
                elif member.side == "foe" and hud_hp.kind == "percent":
                    cur_r = member.hp_reading
                    if (
                        hud_hp.percent is not None
                        and cur_r.percent is not None
                        and abs(hud_hp.percent - cur_r.percent) > max(hud_hp.tolerance, cur_r.tolerance)
                    ):
                        bundle.warnings.append(
                            f"HUD mismatch on {slot} ({member.battle_form}): expected ~{cur_r.percent}%, HUD shows {hud_hp.percent}%."
                        )
                    # Enrich color if HUD provides color and current reading lacked it.
                    if hud_hp.color and cur_r.color is None and (hud_hp.percent is None or hud_hp.percent == cur_r.percent):
                        member.hp_reading = HpReading(
                            kind="percent",
                            percent=cur_r.percent,
                            color=hud_hp.color,
                            tolerance=cur_r.tolerance,
                        )
            if sh.get("status") is not None and sh["status"] != member.status:
                bundle.warnings.append(
                    f"HUD mismatch on {slot} ({member.battle_form}): expected status {member.status!r}, HUD shows {sh['status']!r}."
                )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "turn": self.turn,
            "ended": self.ended,
            "field": {
                "weather": self.weather,
                "terrain": self.terrain,
                "trickRoom": self.trick_room,
                "gravity": self.gravity,
                "magicRoom": self.magic_room,
                "wonderRoom": self.wonder_room,
            },
            "sides": {
                "mine": {
                    "active": {s: self.active[s] for s in sorted(self.active) if s.startswith("mine_")},
                    "conditions": dict(self.side_conditions["mine"]),
                    "megaUsed": self.mega_used["mine"],
                    "team": [m.to_public_dict() for m in self.mine_team],
                },
                "foe": {
                    "active": {s: self.active[s] for s in sorted(self.active) if s.startswith("foe_")},
                    "conditions": dict(self.side_conditions["foe"]),
                    "megaUsed": self.mega_used["foe"],
                    "team": [m.to_public_dict() for m in self.foe_team],
                },
            },
        }
