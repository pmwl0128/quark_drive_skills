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

from .auditor import AuditFinding
from .dex_runtime import DexRuntime, get_dex_runtime
from .hp_reading import HpReading, bar_color, parse_hp_reading, shown_percent
from .mechanics import DexMechanics, get_dex_mechanics
from .ncp_pool import NcpEnginePool, get_ncp_pool

STAT_KEYS = ("hp", "atk", "def", "spa", "spd", "spe")
BOOST_KEYS = ("atk", "def", "spa", "spd", "spe", "accuracy", "evasion")
SAND_IMMUNE_TYPES = frozenset(("Rock", "Ground", "Steel"))
_ROCK_WEAK_TYPES = frozenset(("Fire", "Ice", "Flying", "Bug"))
_ROCK_RESIST_TYPES = frozenset(("Fighting", "Ground", "Steel"))
_STALL_MOVES = frozenset((
    "Protect", "Detect", "Endure", "Spiky Shield", "King's Shield",
    "Baneful Bunker", "Obstruct", "Silk Trap", "Burning Bulwark", "Max Guard",
))
_ORDER_FORCE_MOVES = frozenset(("After You", "Quash"))
_UNCONDITIONAL_ENTRY_ABILITIES = frozenset((
    "Intimidate", "Drizzle", "Drought", "Sand Stream", "Snow Warning",
    "Electric Surge", "Grassy Surge", "Psychic Surge",
    "Mold Breaker", "Pressure", "Unnerve", "Cloud Nine", "Fairy Aura",
))
_STAT_DROP_REACTIVE_ABILITIES = frozenset(("Defiant", "Competitive", "Contrary"))
SINGLE_SLOTS = {"mine": ("mine_a",), "foe": ("foe_a",)}
DOUBLE_SLOTS = {"mine": ("mine_a", "mine_b"), "foe": ("foe_a", "foe_b")}

_VALID_SIDES = frozenset(("mine", "foe"))
_ALL_SLOTS = frozenset(("mine_a", "mine_b", "foe_a", "foe_b"))
_VALID_EVENT_TYPES = frozenset((
    "switch", "mega", "forme_change", "ability_trigger", "item_trigger",
    "move", "damage", "heal", "status", "boost", "weather", "terrain",
    "side_condition", "field_condition", "faint", "residual_trigger",
    "blocked_effect", "volatile", "slot_swap", "reconciled_gap",
))
_VALID_SWITCH_REASONS = frozenset(("lead", "voluntary", "faint_replacement", "pivot", "forced"))
_VALID_DMG_SOURCES = frozenset((
    "move", "item", "ability", "status", "weather", "terrain",
    "recoil", "hazard", "substitute", "other", "unknown",
))
_VALID_HEAL_SOURCES = frozenset(("move", "item", "ability", "terrain", "drain", "other", "unknown"))
_VALID_PHASES = frozenset(("entry", "action", "end_of_turn", "reactive"))
_VALID_RESIDUAL_GROUPS = frozenset((
    "weather_damage", "grassy_terrain", "leftovers", "status_damage",
    "leech_seed", "speed_boost", "perish_song", "moody", "other",
))
_VALID_ITEM_ACTIONS = frozenset(("reveal", "consume", "knock_off", "swap", "steal", "fling", "recycle"))
_VALID_STATUSES = frozenset((
    "Healthy", "Burned", "Paralyzed", "Poisoned", "Badly Poisoned", "Asleep", "Frozen",
))
_VALID_STATUS_ACTIONS = frozenset(("inflict", "cure"))
_VALID_BOOST_ACTIONS = frozenset(("change", "set", "clear", "invert"))
_VALID_WEATHERS = frozenset(("", "Sun", "Rain", "Sand", "Snow"))
_VALID_TERRAINS = frozenset(("", "Electric", "Grassy", "Psychic", "Misty"))
_VALID_SIDE_CONDITIONS = frozenset((
    "tailwind", "reflect", "light_screen", "aurora_veil",
    "stealth_rock", "spikes", "toxic_spikes", "sticky_web",
    "safeguard", "mist", "wide_guard", "quick_guard", "helping_hand",
))
_TIMED_SIDE_CONDITIONS = frozenset(("tailwind", "reflect", "light_screen", "aurora_veil", "safeguard", "mist"))
_VALID_FIELD_CONDITIONS = frozenset(("trick_room", "gravity", "magic_room", "wonder_room"))
_VALID_BLOCKED_EFFECTS = frozenset((
    "intimidate_blocked", "stat_drop_blocked", "powder_blocked",
    "priority_blocked", "move_immune", "status_blocked",
))
_VALID_START_END = frozenset(("start", "end"))
_VALID_SET_END = frozenset(("set", "end"))
_VALID_EOT_COND_KINDS = frozenset(("weather", "terrain", "side_condition", "field_condition"))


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
    foe_ability_modes: dict[str, str] = field(default_factory=dict)  # ability -> "constraint" | "free" | "impossible"
    slots: tuple[str, ...] = ()
    was_sticky_tainted: bool = False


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
    slots: tuple[str, ...] = ()
    was_sticky_tainted: bool = False


@dataclass
class SilentEvidenceObservation:
    """Calibrated soft likelihood factor (epsilon >= 0.02) from non-triggering observable channels.

    Strictly soft evidence (§7.1 P1): NEVER written to `excluded_items` or `excluded_abilities`.
    """
    obs_id: str
    turn: int
    event_index: int | None
    foe_index: int
    channel: str  # entry_ability | contact_no_helmet | eot_no_leftovers | direct_hit_no_life_orb | stat_drop_no_defiant
    kind: Literal["item", "ability"]
    candidates: tuple[str, ...]
    factor: float
    slots: tuple[str, ...] = ()
    was_sticky_tainted: bool = False
    reason: str = ""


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
    has_unknown_hp_event: bool = False
    has_hud_mismatch: bool = False
    has_empty_slot_action: bool = False
    has_end_of_turn_hud: bool = False
    has_contact_move: bool = False
    has_eot_residual: bool = False
    move_count: int = 0
    non_move_hp_event_count: int = 0
    has_switch_or_faint: bool = False
    has_field_or_side_change: bool = False
    has_first_item_triggered: bool = False
    has_ability_or_item_trigger: bool = False
    has_status_or_volatile_change: bool = False
    is_terminal_faint_turn: bool = False
    has_rng_action_gate: bool = False
    has_unobserved_active_action: bool = False
    tainted_slots: list[str] = field(default_factory=list)
    sticky_tainted_foes: list[int] = field(default_factory=list)


@dataclass
class HpClueObservation:
    obs_id: str
    turn: int
    event_index: int
    foe_index: int
    foe_form: str
    clue_kind: str  # leftovers_1_16 | grassy_1_16 | burn_1_16 | sand_1_16 | life_orb_1_10 | eighth_1_8 | disguise_1_8 | substitute_1_4 | curse_1_4 | sitrus_berry | pinch_berry | recover_1_2 | regenerator_1_3 | hospitality_1_4 | stealth_rock | spikes | salt_cure | toxic_k_16 | recoil_exact | drain_exact | shell_bell_exact | leech_seed_heal_exact
    before: HpReading
    after: HpReading
    implied_item: str | None = None
    consumed_item: bool = False
    num: int | None = None
    den: int | None = None
    exact_damage: int | None = None
    slots: tuple[str, ...] = ()
    was_sticky_tainted: bool = False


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
    toxic_counter: int = 0
    sticky_tainted: bool = False
    last_move_used: str | None = None
    last_move_failed: bool = False
    choice_lock_move: str | None = None
    acted_this_stay: bool = False
    move_pp_used: dict[str, int] = field(default_factory=dict)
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
    # Soft silent-evidence likelihood multipliers (never zeroing feasibility or writing excluded_*)
    soft_item_factors: dict[str, float] = field(default_factory=dict)
    soft_ability_factors: dict[str, float] = field(default_factory=dict)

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
        self.toxic_counter = 0
        self.sticky_tainted = False
        self.last_move_used = None
        self.last_move_failed = False
        self.choice_lock_move = None
        self.acted_this_stay = False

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
        if self.item_consumed or self.item_knocked_off:
            out["itemGone"] = True
        if self.volatiles.get("type_changed"):
            out["typeChanged"] = self.volatiles["type_changed"]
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
        if self.protect_streak > 0:
            actor["protectStreak"] = self.protect_streak
        if self.last_move_used:
            actor["lastMove"] = self.last_move_used
        if self.last_move_failed:
            actor["lastMoveFailed"] = True
        if self.choice_lock_move:
            actor["choiceLock"] = self.choice_lock_move
        if self.acted_this_stay:
            actor["activeMoveActions"] = 1
        if self.toxic_counter > 0 and self.status == "Badly Poisoned":
            actor["toxicCounter"] = self.toxic_counter
        if self.move_pp_used:
            actor["ppUsed"] = dict(self.move_pp_used)
        return actor

    def to_public_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
        if self.move_pp_used:
            out["movePpUsed"] = dict(self.move_pp_used)
        if self.sticky_tainted:
            out["stickyTainted"] = True
        return out


@dataclass
class TurnEvidenceBundle:
    turn: int
    deductions: list[DeductionNote] = field(default_factory=list)
    speed_observations: list[SpeedOrderObservation] = field(default_factory=list)
    damage_observations: list[DamageObservation] = field(default_factory=list)
    hp_clues: list[HpClueObservation] = field(default_factory=list)
    silent_evidences: list[SilentEvidenceObservation] = field(default_factory=list)
    reconciled_gaps: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    revealed_foe_items: list[dict[str, Any]] = field(default_factory=list)
    revealed_foe_abilities: list[dict[str, Any]] = field(default_factory=list)
    revealed_foe_moves: list[dict[str, Any]] = field(default_factory=list)
    revealed_foe_megas: list[dict[str, Any]] = field(default_factory=list)
    turn_action_summary: TurnActionSummary | None = None
    audit_findings: list[AuditFinding] = field(default_factory=list)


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
        mechanics: DexMechanics | None = None,
    ) -> None:
        if fmt not in ("single", "double"):
            raise ReplayInputError("format must be 'single' or 'double'", code="unknown_format", field_path="format")
        self.format: Literal["single", "double"] = fmt
        self.dex = dex or get_dex_runtime()
        self.ncp = ncp or get_ncp_pool()
        self.mechanics = mechanics or get_dex_mechanics()
        self.turn: int = 0
        self.ended: bool = False
        self.winner: str = "unknown"

        self.weather: str = ""
        self.wish_pending: dict[str, tuple[int, int]] = {}
        self.weather_turns: int = 0
        self.weather_total: int = 0
        self.weather_age: int = 0
        self.terrain: str = ""
        self.terrain_turns: int = 0
        self.terrain_total: int = 0
        self.terrain_age: int = 0
        self.trick_room: bool = False
        self.trick_room_turns: int = 0
        self.trick_room_age: int = 0
        self.gravity: bool = False
        self.gravity_turns: int = 0
        self.gravity_age: int = 0
        self.magic_room: bool = False
        self.magic_room_turns: int = 0
        self.magic_room_age: int = 0
        self.wonder_room: bool = False
        self.wonder_room_turns: int = 0
        self.wonder_room_age: int = 0

        self.side_conditions: dict[str, dict[str, Any]] = {
            "mine": {},
            "foe": {},
        }
        self.side_condition_timers: dict[str, dict[str, dict[str, int]]] = {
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
            bring_cap = 4 if self.format == "double" else 3
            brought_count = sum(1 for m in team if m.brought)
            eligible_pool = [m for m in team if m.brought] if brought_count >= bring_cap else list(team)
            active_slot_indices: list[int | None] = [self.active.get(s) for s in slots]
            used: set[int] = {idx for idx in active_slot_indices if idx is not None}
            fainted_pool = [m.index for m in eligible_pool if m.fainted and m.index not in used]
            bench_alive_pool = [m.index for m in eligible_pool if not m.fainted and m.index not in used]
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
            # Remaining bench members (strictly excluding un-brought preview mons once bring cap reached)
            for m in eligible_pool:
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
                        "itemGone": bool(m.item_consumed or m.item_knocked_off),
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
                    if m.protect_streak > 0:
                        spec["protectStreak"] = m.protect_streak
                    if m.last_move_used:
                        spec["lastMove"] = m.last_move_used
                    if m.last_move_failed:
                        spec["lastMoveFailed"] = True
                    if m.choice_lock_move and not m.item_changed_this_stay:
                        spec["choiceLock"] = m.choice_lock_move
                    if m.acted_this_stay:
                        spec["activeMoveActions"] = 1
                    if m.toxic_counter > 0 and m.status == "Badly Poisoned":
                        spec["toxicCounter"] = m.toxic_counter
                    if m.move_pp_used:
                        spec["ppUsed"] = dict(m.move_pp_used)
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
                "gravityTurns": max(1, self.gravity_turns) if self.gravity else 0,
                "magicRoom": self.magic_room,
                "magicRoomTurns": max(1, self.magic_room_turns) if self.magic_room else 0,
                "wonderRoom": self.wonder_room,
                "wonderRoomTurns": max(1, self.wonder_room_turns) if self.wonder_room else 0,
                "p1Side": self._showdown_side_flags("mine"),
                "p2Side": self._showdown_side_flags("foe"),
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

    def _showdown_side_flags(self, side: str) -> dict[str, Any]:
        conds = self.side_conditions[side]
        timers = self.side_condition_timers[side]
        flags: dict[str, Any] = {}
        for key in ("reflect", "light_screen", "aurora_veil", "tailwind", "safeguard", "mist"):
            if conds.get(key):
                t_rec = timers.get(key)
                flags[key] = max(1, int(t_rec["remaining"])) if t_rec else True
        for key in ("helping_hand", "stealth_rock", "sticky_web"):
            if conds.get(key):
                flags[key] = True
        for key in ("spikes", "toxic_spikes"):
            if conds.get(key):
                val = conds[key]
                flags[key] = int(val) if isinstance(val, int) and not isinstance(val, bool) else 1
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
            and self.mechanics.assault_vest_legal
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

        # Logical exclusion 2: using 2 distinct moves during one stay with unchanged item rules out legal Choice items.
        if move != "Struggle":
            if (
                member.moves_this_stay
                and move not in member.moves_this_stay
                and not member.item_consumed
                and not member.item_knocked_off
                and not member.item_changed_this_stay
                and not member.item_swapped
            ):
                newly = [c for c in sorted(self.mechanics.choice_items) if c not in member.excluded_items]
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

    def _priority_profile(
        self,
        member: MemberState,
        move_name: str,
        override: int | None,
    ) -> tuple[int, bool, dict[str, tuple[int, int]]]:
        """Return `(base_priority, is_certain, ability_prio_bracket_map)`.

        Each entry in `ability_prio_bracket_map` maps a legal ability name to `(priority, sub_order)`
        where `sub_order == -1` denotes moving last within the priority bracket (`Stall`, `Mycelium Might`).
        """
        if override is not None:
            return override, True, {}
        mv = self.dex.move(move_name)
        if mv is None:
            return 0, False, {}
        base_prio = mv.priority
        # Grassy Glide (+1 in Grassy Terrain)
        if move_name == "Grassy Glide" and self.terrain == "Grassy":
            base_prio += 1

        def _ab_prio(ab: str) -> tuple[int, int]:
            p = base_prio
            sub = 0
            if ab == "Prankster" and mv.category == "Status" and "Prankster" in self.mechanics.priority_modify_abilities:
                p += 1
            elif ab == "Gale Wings" and mv.type == "Flying" and member.hp_reading.is_full and "Gale Wings" in self.mechanics.priority_modify_abilities:
                p += 1
            elif ab == "Triage" and "Triage" in self.mechanics.priority_modify_abilities and move_name in self.mechanics.healing_moves:
                p += 3
            elif ab == "Stall" or (ab == "Mycelium Might" and mv.category == "Status"):
                sub = -1
            return p, sub

        known_ab = member.ability if member.side == "mine" else member.confirmed_ability
        if known_ab is not None:
            p, sub = _ab_prio(known_ab)
            return p, (sub == 0), ({known_ab: (p, sub)} if sub != 0 else {})

        form_fact = self.dex.pokemon(member.battle_form)
        legal_abilities = [a for a in (form_fact.abilities if form_fact else ()) if a not in member.excluded_abilities]
        if not legal_abilities:
            return base_prio, True, {}
        ab_map = {ab: _ab_prio(ab) for ab in legal_abilities}
        vals = set(ab_map.values())
        if len(vals) == 1:
            only_p, only_sub = next(iter(vals))
            return only_p, (only_sub == 0), (ab_map if only_sub != 0 else {})
        # Ability-dependent priority: preserve per-ability profile for conditional speed constraints!
        return base_prio, False, ab_map

    def _effective_priority(self, member: MemberState, move_name: str, override: int | None) -> tuple[int, bool]:
        prio, certain, _ = self._priority_profile(member, move_name, override)
        return prio, certain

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
        foe_ability_modes: dict[str, str] | None = None,
    ) -> None:
        # Only emit mine-vs-foe comparisons directly into speed_observations (same-side pairs are noted if useful).
        if first_rec["side"] == second_rec["side"]:
            return
        tr = bool(first_rec["trick_room"])
        # Under Trick Room, moving FIRST means SLOWER speed (effective speed <= opponent).
        faster, slower = (second_rec, first_rec) if tr else (first_rec, second_rec)
        slots = tuple(dict.fromkeys(
            s for s in (first_rec.get("slot"), second_rec.get("slot")) if isinstance(s, str) and s
        ))
        was_sticky = bool(first_rec.get("sticky_tainted") or second_rec.get("sticky_tainted"))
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
            foe_ability_modes=dict(foe_ability_modes or {}),
            slots=slots,
            was_sticky_tainted=was_sticky,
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
                **({"foeAbilityModes": dict(foe_ability_modes)} if foe_ability_modes else {}),
            },
        ))

    def _stealth_rock_denom(self, battle_form: str) -> int | None:
        fact = self.dex.pokemon(battle_form)
        if fact is None:
            return None
        eff = 1.0
        for tp in fact.types:
            if tp in _ROCK_WEAK_TYPES:
                eff *= 2.0
            elif tp in _ROCK_RESIST_TYPES:
                eff *= 0.5
        return {0.25: 32, 0.5: 16, 1.0: 8, 2.0: 4, 4.0: 2}.get(eff)

    def _classify_hp_clue(
        self,
        *,
        event_type: str,
        source_kind: str,
        source_name: str | None,
        target: MemberState | None = None,
    ) -> tuple[str | None, str | None, bool, int | None, int | None]:
        """Map a non-direct damage/heal event to `(clue_kind, implied_item, consumed_item, num, den)`."""
        name = (source_name or "").strip()
        if event_type == "heal":
            if source_kind == "item":
                if name in ("Leftovers", "Black Sludge"):
                    return ("leftovers_1_16", name, False, 1, 16)
                if name == "Sitrus Berry":
                    return ("sitrus_berry", "Sitrus Berry", True, 1, 4)
                if name in ("Figy Berry", "Wiki Berry", "Mago Berry", "Aguav Berry", "Iapapa Berry"):
                    return ("pinch_berry", name, True, 1, 3)
                if name == "Shell Bell":
                    return ("shell_bell_exact", "Shell Bell", False, 1, 8)
            if source_kind == "terrain" or name == "Grassy Terrain":
                return ("grassy_1_16", None, False, 1, 16)
            if source_kind == "ability" and name == "Regenerator":
                return ("regenerator_1_3", None, False, 1, 3)
            if source_kind == "ability" and name == "Hospitality":
                return ("hospitality_1_4", None, False, 1, 4)
            if source_kind == "ability" and name in ("Water Absorb", "Volt Absorb", "Earth Eater", "Dry Skin"):
                return ("quarter_heal_1_4", None, False, 1, 4)
            if source_kind == "ability" and name == "Poison Heal":
                return ("eighth_heal_1_8", None, False, 1, 8)
            if source_kind == "ability" and name in ("Rain Dish", "Ice Body"):
                return ("sixteenth_heal_1_16", None, False, 1, 16)
            if source_kind == "move":
                if name in ("Recover", "Roost", "Slack Off", "Soft-Boiled", "Milk Drink", "Heal Order", "Shore Up", "Purify"):
                    return ("recover_1_2", None, False, 1, 2)
                if name == "Floral Healing":
                    return ("weather_heal_2_3", None, False, 2, 3) if self.terrain == "Grassy" else ("recover_1_2", None, False, 1, 2)
                if name in ("Life Dew", "Jungle Healing", "Lunar Blessing"):
                    return ("quarter_heal_1_4", None, False, 1, 4)
                if name in ("Moonlight", "Morning Sun", "Synthesis"):
                    if not self.weather:
                        return ("recover_1_2", None, False, 1, 2)
                    if self.weather == "Sun":
                        return ("weather_heal_2_3", None, False, 2, 3)
                    return ("quarter_heal_1_4", None, False, 1, 4)
            if source_kind == "other" and name == "Aqua Ring":
                return ("sixteenth_heal_1_16", None, False, 1, 16)
        elif event_type == "damage":
            if source_kind == "item" and name == "Life Orb":
                return ("life_orb_1_10", "Life Orb", False, 1, 10)
            if source_kind == "item" and name == "Rocky Helmet":
                return ("rocky_helmet_1_6", None, False, 1, 6)
            if source_kind == "ability" and name in ("Rough Skin", "Iron Barbs", "Solar Power", "Dry Skin"):
                return ("eighth_1_8", None, False, 1, 8)
            if source_kind == "recoil" and name in ("Steel Beam", "Mind Blown", "Chloroblast"):
                return ("steel_beam_1_2", None, False, 1, 2)
            if source_kind == "ability" and name == "Disguise":
                return ("disguise_1_8", None, False, 1, 8)
            if source_kind == "status" and name in ("Burned", "Burn", "brn"):
                return ("burn_1_16", None, False, 1, 16)
            if source_kind == "status" and name in ("Badly Poisoned", "tox"):
                k = max(1, min(15, target.toxic_counter if target is not None and target.toxic_counter > 0 else 1))
                return ("toxic_k_16", None, False, k, 16)
            if source_kind == "status" and name in ("Poisoned", "Poison", "psn"):
                if target is not None and target.status == "Badly Poisoned":
                    k = max(1, min(15, target.toxic_counter if target.toxic_counter > 0 else 1))
                    return ("toxic_k_16", None, False, k, 16)
                return ("eighth_1_8", None, False, 1, 8)
            if source_kind == "weather" and name in ("Sand", "Sandstorm"):
                return ("sand_1_16", None, False, 1, 16)
            if source_kind == "substitute" or name == "Substitute":
                return ("substitute_1_4", None, False, 1, 4)
            if name == "Leech Seed":
                return ("eighth_1_8", None, False, 1, 8)
            if name == "Curse" and source_kind != "move":
                return ("curse_1_4", None, False, 1, 4)
            if name == "Salt Cure" and source_kind != "move":
                den = 8
                if target is not None:
                    tf = self.dex.pokemon(target.battle_form)
                    if tf and ("Water" in tf.types or "Steel" in tf.types):
                        den = 4
                return ("salt_cure", None, False, 1, den)
            if source_kind == "hazard" and name == "Stealth Rock" and target is not None:
                den = self._stealth_rock_denom(target.battle_form)
                if den is not None:
                    return ("stealth_rock", None, False, 1, den)
            if source_kind == "hazard" and name == "Spikes" and target is not None:
                layers = self.side_conditions[target.side].get("spikes")
                if isinstance(layers, int) and not isinstance(layers, bool) and layers in (1, 2, 3):
                    den = {1: 8, 2: 6, 3: 4}[layers]
                    return ("spikes", None, False, 1, den)
        return (None, None, False, None, None)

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

    def _validate_turn_input(
        self,
        events: Any,
        end_of_turn_hud: Any,
        valid_slots: set[str],
    ) -> None:
        if not isinstance(events, list):
            raise ReplayInputError("events must be a list", field_path="events")
        for idx, ev in enumerate(events):
            p = f"events[{idx}]"
            if not isinstance(ev, dict):
                raise ReplayInputError("event must be an object", field_path=p)
            etype = ev.get("type")
            if etype not in _VALID_EVENT_TYPES:
                raise ReplayInputError(f"invalid event type: {etype!r}", field_path=f"{p}.type")
            if "side" in ev and ev["side"] is not None and ev["side"] not in _VALID_SIDES:
                raise ReplayInputError(f"invalid side: {ev['side']!r}", field_path=f"{p}.side")
            for skey in ("slot", "targetSlot", "actorSlot", "sourceSlot", "otherSlot", "slotA", "slotB"):
                if skey in ev and ev[skey] is not None:
                    sv = ev[skey]
                    if not isinstance(sv, str) or sv not in valid_slots:
                        raise ReplayInputError(
                            f"invalid slot {sv!r} for format {self.format}",
                            field_path=f"{p}.{skey}",
                        )
            if "phase" in ev and ev["phase"] is not None and ev["phase"] not in _VALID_PHASES:
                raise ReplayInputError(f"invalid phase: {ev['phase']!r}", field_path=f"{p}.phase")
            if "residualGroup" in ev and ev["residualGroup"] is not None and ev["residualGroup"] not in _VALID_RESIDUAL_GROUPS:
                raise ReplayInputError(
                    f"invalid residualGroup: {ev['residualGroup']!r}",
                    field_path=f"{p}.residualGroup",
                )
            if etype == "switch":
                reason = ev.get("reason", "voluntary")
                if reason not in _VALID_SWITCH_REASONS:
                    raise ReplayInputError(f"invalid switch reason: {reason!r}", field_path=f"{p}.reason")
            elif etype == "item_trigger":
                act = ev.get("action", "reveal")
                if act not in _VALID_ITEM_ACTIONS:
                    raise ReplayInputError(f"invalid item_trigger action: {act!r}", field_path=f"{p}.action")
            elif etype == "move":
                tlist = ev.get("targetSlots")
                if tlist is not None:
                    if not isinstance(tlist, list):
                        raise ReplayInputError("targetSlots must be a list", field_path=f"{p}.targetSlots")
                    for j, ts in enumerate(tlist):
                        if not isinstance(ts, str) or ts not in valid_slots:
                            raise ReplayInputError(f"invalid targetSlot: {ts!r}", field_path=f"{p}.targetSlots[{j}]")
            elif etype == "damage":
                sk = ev.get("sourceKind", "unknown")
                if sk not in _VALID_DMG_SOURCES:
                    raise ReplayInputError(f"invalid damage sourceKind: {sk!r}", field_path=f"{p}.sourceKind")
            elif etype == "heal":
                sk = ev.get("sourceKind", "unknown")
                if sk not in _VALID_HEAL_SOURCES:
                    raise ReplayInputError(f"invalid heal sourceKind: {sk!r}", field_path=f"{p}.sourceKind")
            elif etype == "status":
                st = ev.get("status")
                if st not in _VALID_STATUSES:
                    raise ReplayInputError(f"invalid status: {st!r}", field_path=f"{p}.status")
                act = ev.get("action", "inflict")
                if act not in _VALID_STATUS_ACTIONS:
                    raise ReplayInputError(f"invalid status action: {act!r}", field_path=f"{p}.action")
            elif etype == "boost":
                act = ev.get("action", "change")
                if act not in _VALID_BOOST_ACTIONS:
                    raise ReplayInputError(f"invalid boost action: {act!r}", field_path=f"{p}.action")
                if ev.get("stat") is not None and ev["stat"] not in BOOST_KEYS:
                    raise ReplayInputError(f"invalid boost stat: {ev['stat']!r}", field_path=f"{p}.stat")
            elif etype == "weather":
                w = ev.get("weather")
                if w not in _VALID_WEATHERS:
                    raise ReplayInputError(f"invalid weather: {w!r}", field_path=f"{p}.weather")
                act = ev.get("action", "set")
                if act not in _VALID_SET_END:
                    raise ReplayInputError(f"invalid weather action: {act!r}", field_path=f"{p}.action")
            elif etype == "terrain":
                t = ev.get("terrain")
                if t not in _VALID_TERRAINS:
                    raise ReplayInputError(f"invalid terrain: {t!r}", field_path=f"{p}.terrain")
                act = ev.get("action", "set")
                if act not in _VALID_SET_END:
                    raise ReplayInputError(f"invalid terrain action: {act!r}", field_path=f"{p}.action")
            elif etype == "side_condition":
                cond = ev.get("condition")
                if cond not in _VALID_SIDE_CONDITIONS:
                    raise ReplayInputError(f"invalid side_condition: {cond!r}", field_path=f"{p}.condition")
                act = ev.get("action", "start")
                if act not in _VALID_START_END:
                    raise ReplayInputError(f"invalid side_condition action: {act!r}", field_path=f"{p}.action")
            elif etype == "field_condition":
                cond = ev.get("condition")
                if cond not in _VALID_FIELD_CONDITIONS:
                    raise ReplayInputError(f"invalid field_condition: {cond!r}", field_path=f"{p}.condition")
                act = ev.get("action", "start")
                if act not in _VALID_START_END:
                    raise ReplayInputError(f"invalid field_condition action: {act!r}", field_path=f"{p}.action")
            elif etype == "residual_trigger":
                grp = ev.get("group")
                if grp not in _VALID_RESIDUAL_GROUPS:
                    raise ReplayInputError(f"invalid residual_trigger group: {grp!r}", field_path=f"{p}.group")
            elif etype == "blocked_effect":
                eff = ev.get("effect")
                if eff not in _VALID_BLOCKED_EFFECTS:
                    raise ReplayInputError(f"invalid blocked_effect: {eff!r}", field_path=f"{p}.effect")
            elif etype == "volatile":
                act = ev.get("action", "start")
                if act not in _VALID_START_END:
                    raise ReplayInputError(f"invalid volatile action: {act!r}", field_path=f"{p}.action")
            elif etype == "reconciled_gap":
                if ev.get("statusAfter") is not None and ev["statusAfter"] not in _VALID_STATUSES:
                    raise ReplayInputError(f"invalid statusAfter: {ev['statusAfter']!r}", field_path=f"{p}.statusAfter")

        if end_of_turn_hud is not None:
            if not isinstance(end_of_turn_hud, dict):
                raise ReplayInputError("endOfTurnHud must be an object", field_path="endOfTurnHud")
            if end_of_turn_hud.get("weather") is not None and end_of_turn_hud["weather"] not in _VALID_WEATHERS:
                raise ReplayInputError(f"invalid HUD weather: {end_of_turn_hud['weather']!r}", field_path="endOfTurnHud.weather")
            if end_of_turn_hud.get("terrain") is not None and end_of_turn_hud["terrain"] not in _VALID_TERRAINS:
                raise ReplayInputError(f"invalid HUD terrain: {end_of_turn_hud['terrain']!r}", field_path="endOfTurnHud.terrain")
            for i, sh in enumerate(end_of_turn_hud.get("slots") or []):
                if not isinstance(sh, dict):
                    raise ReplayInputError("HUD slot must be an object", field_path=f"endOfTurnHud.slots[{i}]")
                sl = sh.get("slot")
                if sl not in valid_slots:
                    raise ReplayInputError(f"invalid HUD slot: {sl!r}", field_path=f"endOfTurnHud.slots[{i}].slot")
                if sh.get("status") is not None and sh["status"] not in _VALID_STATUSES:
                    raise ReplayInputError(f"invalid HUD status: {sh['status']!r}", field_path=f"endOfTurnHud.slots[{i}].status")
            for i, cond in enumerate(end_of_turn_hud.get("conditions") or []):
                if not isinstance(cond, dict):
                    raise ReplayInputError("HUD condition must be an object", field_path=f"endOfTurnHud.conditions[{i}]")
                ck = cond.get("kind")
                if ck not in _VALID_EOT_COND_KINDS:
                    raise ReplayInputError(f"invalid HUD condition kind: {ck!r}", field_path=f"endOfTurnHud.conditions[{i}].kind")
                if cond.get("side") is not None and cond["side"] not in _VALID_SIDES:
                    raise ReplayInputError(f"invalid HUD condition side: {cond['side']!r}", field_path=f"endOfTurnHud.conditions[{i}].side")
                for tk, lo, hi in (("remaining", 0, 8), ("total", 1, 8)):
                    tv = cond.get(tk)
                    if tv is not None and (isinstance(tv, bool) or not isinstance(tv, int) or not lo <= tv <= hi):
                        raise ReplayInputError(f"invalid HUD condition {tk}: {tv!r}", field_path=f"endOfTurnHud.conditions[{i}].{tk}")

    def _initial_condition_duration(
        self,
        kind: str,
        value: str,
        setter: MemberState | None = None,
    ) -> tuple[int, int]:
        """Return `(initial_turns, max_turns)` taking known extender item on `setter` into account."""
        spec = (self.mechanics.condition_durations.get(kind) or {}).get(value) or {}
        def_dur = int(spec.get("default", 5))
        max_dur = int(spec.get("max", def_dur))
        ext_item = spec.get("extenderItem")
        if ext_item and setter is not None and not (setter.item_consumed or setter.item_knocked_off):
            held = setter.item if setter.side == "mine" else setter.confirmed_item
            if held == ext_item:
                return max_dur, max_dur
        return def_dur, max_dur

    def _start_weather(self, weather: str, setter: MemberState | None, post_residual: bool, tracker: set[tuple[str, str, str | None]]) -> None:
        turns, _ = self._initial_condition_duration("weather", weather, setter)
        self.weather = weather
        self.weather_turns = turns
        self.weather_total = turns
        self.weather_age = 0
        if post_residual:
            tracker.add(("weather", weather, None))

    def _start_terrain(self, terrain: str, setter: MemberState | None, post_residual: bool, tracker: set[tuple[str, str, str | None]]) -> None:
        turns, _ = self._initial_condition_duration("terrain", terrain, setter)
        self.terrain = terrain
        self.terrain_turns = turns
        self.terrain_total = turns
        self.terrain_age = 0
        if post_residual:
            tracker.add(("terrain", terrain, None))

    def _start_field_condition(self, cond: str, post_residual: bool, tracker: set[tuple[str, str, str | None]]) -> None:
        turns, _ = self._initial_condition_duration("field_condition", cond, None)
        if cond == "trick_room":
            self.trick_room = True
            self.trick_room_turns = turns
            self.trick_room_age = 0
        elif cond == "gravity":
            self.gravity = True
            self.gravity_turns = turns
            self.gravity_age = 0
        elif cond == "magic_room":
            self.magic_room = True
            self.magic_room_turns = turns
            self.magic_room_age = 0
        elif cond == "wonder_room":
            self.wonder_room = True
            self.wonder_room_turns = turns
            self.wonder_room_age = 0
        if post_residual:
            tracker.add(("field_condition", cond, None))

    def _start_side_condition(
        self,
        side: str,
        cond: str,
        layers: Any,
        setter: MemberState | None,
        post_residual: bool,
        tracker: set[tuple[str, str, str | None]],
    ) -> None:
        self.side_conditions[side][cond] = layers
        if cond in _TIMED_SIDE_CONDITIONS:
            turns, _ = self._initial_condition_duration("side_condition", cond, setter)
            self.side_condition_timers[side][cond] = {"remaining": turns, "total": turns, "age": 0}
            if post_residual:
                tracker.add(("side_condition", cond, side))

    def _advance_and_calibrate_timers(
        self,
        *,
        turn: int,
        set_post_residual: set[tuple[str, str, str | None]],
        end_of_turn_hud: dict[str, Any] | None,
        bundle: TurnEvidenceBundle,
    ) -> None:
        """Advance active field/side timers at end of turn (>= 1), calibrate from top banners, and auto-expire."""
        # Step 1: Decrement conditions that were active during residual settlement (turn >= 1)
        if turn >= 1:
            if self.weather and ("weather", self.weather, None) not in set_post_residual:
                self.weather_turns -= 1
                self.weather_age += 1
            if self.terrain and ("terrain", self.terrain, None) not in set_post_residual:
                self.terrain_turns -= 1
                self.terrain_age += 1
            for cond, flag_attr, turns_attr, age_attr in (
                ("trick_room", "trick_room", "trick_room_turns", "trick_room_age"),
                ("gravity", "gravity", "gravity_turns", "gravity_age"),
                ("magic_room", "magic_room", "magic_room_turns", "magic_room_age"),
                ("wonder_room", "wonder_room", "wonder_room_turns", "wonder_room_age"),
            ):
                if getattr(self, flag_attr) and ("field_condition", cond, None) not in set_post_residual:
                    setattr(self, turns_attr, getattr(self, turns_attr) - 1)
                    setattr(self, age_attr, getattr(self, age_attr) + 1)
            for side in ("mine", "foe"):
                for cond, trec in list(self.side_condition_timers[side].items()):
                    if ("side_condition", cond, side) not in set_post_residual:
                        trec["remaining"] -= 1
                        trec["age"] += 1

        # Step 2: Calibrate from endOfTurnHud.conditions (authoritative top-banner `remaining/total`)
        hud_conds = (end_of_turn_hud or {}).get("conditions") or []
        hud_alive_weather: str | None = (end_of_turn_hud or {}).get("weather")
        hud_alive_terrain: str | None = (end_of_turn_hud or {}).get("terrain")
        hud_alive_tr: bool | None = (end_of_turn_hud or {}).get("trickRoom")

        for hc in hud_conds:
            ck = hc.get("kind")
            val = str(hc.get("value") or "")
            rem = hc.get("remaining")
            tot = hc.get("total")
            side = hc.get("side")

            if ck == "weather" and val in _VALID_WEATHERS and val:
                hud_alive_weather = val
                if rem is not None:
                    if self.weather == val and self.weather_turns != rem:
                        # If HUD revealed /8 extender (total == 8 vs default 5), shift expected remaining by +3 before flagging mismatch
                        ext_expected = self.weather_turns + (3 if (tot == 8 and self.weather_total == 5) else 0)
                        if ext_expected != rem:
                            bundle.audit_findings.append(AuditFinding(
                                code="condition_timer_mismatch",
                                note=f"weather {val} tracked remaining={self.weather_turns}, HUD shows {rem}/{tot}",
                            ))
                    elif self.weather != val:
                        bundle.audit_findings.append(AuditFinding(
                            code="condition_timer_mismatch",
                            note=f"HUD reports weather {val} ({rem}/{tot}) while tracked={self.weather!r}",
                        ))
                    if rem > 0:
                        self.weather = val
                        self.weather_turns = rem
                        if tot is not None:
                            self.weather_total = tot
                    else:
                        self.weather = ""
                        self.weather_turns = 0
                        self.weather_total = 0
                        self.weather_age = 0

            elif ck == "terrain" and val in _VALID_TERRAINS and val:
                hud_alive_terrain = val
                if rem is not None:
                    if self.terrain == val and self.terrain_turns != rem:
                        ext_expected = self.terrain_turns + (3 if (tot == 8 and self.terrain_total == 5) else 0)
                        if ext_expected != rem:
                            bundle.audit_findings.append(AuditFinding(
                                code="condition_timer_mismatch",
                                note=f"terrain {val} tracked remaining={self.terrain_turns}, HUD shows {rem}/{tot}",
                            ))
                    elif self.terrain != val:
                        bundle.audit_findings.append(AuditFinding(
                            code="condition_timer_mismatch",
                            note=f"HUD reports terrain {val} ({rem}/{tot}) while tracked={self.terrain!r}",
                        ))
                    if rem > 0:
                        self.terrain = val
                        self.terrain_turns = rem
                        if tot is not None:
                            self.terrain_total = tot
                    else:
                        self.terrain = ""
                        self.terrain_turns = 0
                        self.terrain_total = 0
                        self.terrain_age = 0

            elif ck == "field_condition" and val in _VALID_FIELD_CONDITIONS:
                if val == "trick_room":
                    hud_alive_tr = True
                flag_attr, turns_attr, age_attr = val, f"{val}_turns", f"{val}_age"
                if rem is not None:
                    cur_active = bool(getattr(self, flag_attr))
                    cur_rem = int(getattr(self, turns_attr))
                    if not cur_active or cur_rem != rem:
                        bundle.audit_findings.append(AuditFinding(
                            code="condition_timer_mismatch",
                            note=f"field {val} tracked active={cur_active} rem={cur_rem}, HUD shows {rem}/{tot}",
                        ))
                    if rem > 0:
                        setattr(self, flag_attr, True)
                        setattr(self, turns_attr, rem)
                    else:
                        setattr(self, flag_attr, False)
                        setattr(self, turns_attr, 0)
                        setattr(self, age_attr, 0)

            elif ck == "side_condition" and val in _TIMED_SIDE_CONDITIONS and side in _VALID_SIDES:
                if rem is not None:
                    trec = self.side_condition_timers[side].get(val)
                    if trec is not None and trec["remaining"] != rem:
                        ext_expected = trec["remaining"] + (3 if (tot == 8 and trec["total"] == 5) else 0)
                        if ext_expected != rem:
                            bundle.audit_findings.append(AuditFinding(
                                code="condition_timer_mismatch",
                                note=f"{side} {val} tracked remaining={trec['remaining']}, HUD shows {rem}/{tot}",
                            ))
                    if rem > 0:
                        self.side_conditions[side][val] = True
                        self.side_condition_timers[side][val] = {
                            "remaining": rem,
                            "total": tot if tot is not None else (trec["total"] if trec else rem),
                            "age": trec["age"] if trec else 0,
                        }
                    else:
                        self.side_conditions[side].pop(val, None)
                        self.side_condition_timers[side].pop(val, None)

        # Step 3: Check natural expiry & hard-cap auto-expiry (4 tailwind / 5 TR+rooms+gravity+safeguard+mist / 8 weather+terrain+screens)
        if self.weather:
            _, max_w = self.mechanics.condition_duration("weather", self.weather)
            if self.weather_age > max_w:
                bundle.audit_findings.append(AuditFinding(
                    code="audit_auto_expired",
                    note=f"weather {self.weather} exceeded hard max {max_w} turns; auto-expired",
                ))
                self.weather, self.weather_turns, self.weather_total, self.weather_age = "", 0, 0, 0
            elif self.weather_turns <= 0:
                if hud_alive_weather == self.weather and self.weather_age < max_w:
                    self.weather_total = max_w
                    self.weather_turns = max(1, max_w - self.weather_age)
                else:
                    if self.weather_age >= max_w:
                        bundle.audit_findings.append(AuditFinding(
                            code="audit_auto_expired",
                            note=f"weather {self.weather} reached max {max_w} turns without end event; auto-expired",
                        ))
                    self.weather, self.weather_turns, self.weather_total, self.weather_age = "", 0, 0, 0

        if self.terrain:
            _, max_t = self.mechanics.condition_duration("terrain", self.terrain)
            if self.terrain_age > max_t:
                bundle.audit_findings.append(AuditFinding(
                    code="audit_auto_expired",
                    note=f"terrain {self.terrain} exceeded hard max {max_t} turns; auto-expired",
                ))
                self.terrain, self.terrain_turns, self.terrain_total, self.terrain_age = "", 0, 0, 0
            elif self.terrain_turns <= 0:
                if hud_alive_terrain == self.terrain and self.terrain_age < max_t:
                    self.terrain_total = max_t
                    self.terrain_turns = max(1, max_t - self.terrain_age)
                else:
                    if self.terrain_age >= max_t:
                        bundle.audit_findings.append(AuditFinding(
                            code="audit_auto_expired",
                            note=f"terrain {self.terrain} reached max {max_t} turns without end event; auto-expired",
                        ))
                    self.terrain, self.terrain_turns, self.terrain_total, self.terrain_age = "", 0, 0, 0

        for cond, flag_attr, turns_attr, age_attr in (
            ("trick_room", "trick_room", "trick_room_turns", "trick_room_age"),
            ("gravity", "gravity", "gravity_turns", "gravity_age"),
            ("magic_room", "magic_room", "magic_room_turns", "magic_room_age"),
            ("wonder_room", "wonder_room", "wonder_room_turns", "wonder_room_age"),
        ):
            if getattr(self, flag_attr):
                _, max_f = self.mechanics.condition_duration("field_condition", cond)
                rem_f = int(getattr(self, turns_attr))
                age_f = int(getattr(self, age_attr))
                if rem_f <= 0 or age_f >= max_f:
                    bundle.audit_findings.append(AuditFinding(
                        code="audit_auto_expired",
                        note=f"field_condition {cond} reached hard max {max_f} turns without end event; auto-expired",
                    ))
                    setattr(self, flag_attr, False)
                    setattr(self, turns_attr, 0)
                    setattr(self, age_attr, 0)

        for side in ("mine", "foe"):
            for cond, trec in list(self.side_condition_timers[side].items()):
                def_s, max_s = self.mechanics.condition_duration("side_condition", cond)
                if trec["age"] > max_s or trec["remaining"] <= 0:
                    if trec["age"] >= max_s or def_s == max_s:
                        bundle.audit_findings.append(AuditFinding(
                            code="audit_auto_expired",
                            note=f"{side} side_condition {cond} reached max {max_s} turns without end event; auto-expired",
                        ))
                    self.side_conditions[side].pop(cond, None)
                    self.side_condition_timers[side].pop(cond, None)

    def apply_turn(
        self,
        *,
        turn: int,
        events: list[dict[str, Any]],
        end_of_turn_hud: dict[str, Any] | None = None,
    ) -> TurnEvidenceBundle:
        valid_slots = valid_slots_for(self.format)
        self._validate_turn_input(events, end_of_turn_hud, valid_slots)

        self.turn = turn
        # Single-turn side flags and turn-scoped volatiles reset at start of new turn.
        for side in ("mine", "foe"):
            for transient in ("helping_hand", "wide_guard", "quick_guard"):
                self.side_conditions[side].pop(transient, None)
        for m in (*self.mine_team, *self.foe_team):
            for transient_v in ("helping_hand", "helpingHand", "protect", "roost"):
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
        has_unknown_hp_event = False
        has_contact_move = False
        has_eot_residual = False
        move_count = 0
        non_move_hp_event_count = 0
        has_switch_or_faint = False
        has_field_or_side_change = False
        has_first_item_triggered = False
        has_ability_or_item_trigger = False
        has_status_or_volatile_change = False
        has_rng_action_gate = False
        fainted_sides_this_turn: set[str] = set()
        faint_replaced_sides_this_turn: set[str] = set()
        pre_turn_active_statuses: dict[str, str] = {}
        pre_turn_active_members: dict[str, int] = {}
        for sl_st, m_idx_st in self.active.items():
            if m_idx_st is not None:
                m_st = self._team(slot_side(sl_st))[m_idx_st]
                pre_turn_active_statuses[sl_st] = m_st.status
                if not m_st.fainted:
                    pre_turn_active_members[sl_st] = m_idx_st
        turn_exact_dmg_by_actor_move: dict[tuple[str, str], list[int]] = {}
        turn_strength_sap_atk: dict[str, int] = {}
        mine_recoil_ko_indices: set[int] = set()
        has_turn_boost_or_effect = False
        # Pre-scan exact mine Leech Seed damage values so foe Leech Seed heals can pair regardless of event ordering
        turn_leech_seed_mine_exact: list[int] = []
        for ev_ls in events:
            if (
                ev_ls.get("type") == "damage"
                and str(ev_ls.get("targetSlot") or "").startswith("mine_")
                and ev_ls.get("sourceName") == "Leech Seed"
                and isinstance(ev_ls.get("hpBefore"), dict)
                and isinstance(ev_ls.get("hpAfter"), dict)
                and ev_ls["hpBefore"].get("kind") == "exact"
                and ev_ls["hpAfter"].get("kind") == "exact"
            ):
                d_ls = max(0, int(ev_ls["hpBefore"]["current"]) - int(ev_ls["hpAfter"]["current"]))
                if d_ls > 0:
                    turn_leech_seed_mine_exact.append(d_ls)
        post_residual = False
        set_post_residual: set[tuple[str, str, str | None]] = set()

        bundle = TurnEvidenceBundle(turn=turn)
        # Ordered trackers within THIS turn for speed-order extraction:
        mega_order: list[dict[str, Any]] = []
        entry_ability_order: list[dict[str, Any]] = []
        voluntary_switch_order: list[dict[str, Any]] = []
        move_order: list[dict[str, Any]] = []
        residual_orders: dict[str, list[dict[str, Any]]] = {}
        move_order_epoch = 0
        after_you_pending = False

        # Track most recent move event per actor for pairing subsequent direct damage / recoil / drain / shell bell events.
        last_move_ev: dict[str, Any] | None = None
        last_move_idx: int | None = None
        last_move_field: dict[str, Any] | None = None
        last_move_actor_snapshot: dict[str, Any] | None = None
        last_move_exact_dmg_total: int = 0
        last_move_exact_dmg_list: list[int] = []
        last_move_exact_dmg_known: bool = True
        last_move_hit_targets: int = 0
        last_move_hit_count: int = 1
        last_move_damaged_slots: set[str] = set()
        last_move_pre_target_boosts: dict[str, dict[str, int]] = {}
        last_leech_seed_exact_dmg: int | None = None

        # P1.2 soft silent-evidence trackers (verified at end of turn with positive HP continuity guards):
        foe_entries_this_turn: list[tuple[int, str, int, str, str, bool]] = []
        foe_ability_triggered_this_turn: set[int] = set()
        mine_contact_hits_on_foe: list[tuple[int, str, str, int, int, int | None, bool, bool]] = []
        mine_took_contact_chip_from_foe: set[int] = set()
        mine_hp_events_after: dict[int, list[tuple[int, HpReading, HpReading, str, str | None]]] = {}
        foe_direct_hits_on_mine: list[tuple[int, str, int, str, HpReading, bool]] = []
        foe_life_orb_triggered: set[int] = set()
        foe_hp_events_after: dict[int, list[tuple[int, HpReading, HpReading]]] = {}
        foe_eot_hp_events: set[int] = set()
        foe_stat_drops_this_turn: list[tuple[int, str, int, bool]] = []
        foe_positive_boost_this_turn: set[int] = set()

        def _break_speed_epoch() -> None:
            nonlocal move_order_epoch
            if move_order:
                move_order_epoch += 1

        for idx, ev in enumerate(events):
            etype = ev.get("type")
            if ev.get("phase") == "end_of_turn" or etype == "residual_trigger":
                has_eot_residual = True
            if etype == "switch" and ev.get("reason") == "faint_replacement" and turn >= 1:
                post_residual = True

            if etype == "switch":
                has_switch_or_faint = True
                last_leech_seed_exact_dmg = None
                side = ev["side"]
                slot = ev["slot"]
                if slot not in valid_slots or slot_side(slot) != side:
                    raise ReplayInputError(f"invalid switch slot {slot!r} for {side}/{self.format}", field_path=f"events[{idx}].slot")
                reason = ev.get("reason", "voluntary")
                # Record outgoing speed before switching out for voluntary-switch order deduction.
                outgoing = self._active_member(slot)
                s_pos = 0 if slot.endswith("_a") else 1
                act_list = recorded_mine_actions if side == "mine" else recorded_foe_actions
                is_midturn_replacement = False
                if reason == "voluntary" and outgoing is not None and not outgoing.fainted:
                    if move_count == 0 and s_pos < len(act_list) and act_list[s_pos] is None:
                        act_list[s_pos] = {"kind": "switch", "species": ev["species"]}
                        voluntary_switch_order.append({
                            "side": outgoing.side,
                            "index": outgoing.index,
                            "slot": slot,
                            "form": outgoing.battle_form,
                            "state": outgoing.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                            "sticky_tainted": outgoing.sticky_tainted,
                        })
                    else:
                        # Mid-turn pivot / Eject Button switch after a move has already executed
                        is_midturn_replacement = True
                member = self._find_member(side, ev["species"])
                if member is None:
                    raise ReplayInputError(
                        f"species {ev['species']!r} not in {side} roster",
                        code="unknown_pokemon",
                        field_path=f"events[{idx}].species",
                    )
                if reason == "faint_replacement":
                    faint_replaced_sides_this_turn.add(side)
                    if side == "mine":
                        recorded_mine_replacements.append(member.base_species)
                    else:
                        recorded_foe_replacements.append(member.base_species)
                elif reason in ("pivot", "forced") or is_midturn_replacement:
                    if side == "mine":
                        recorded_mine_replacements.append(member.base_species)
                    else:
                        recorded_foe_replacements.append(member.base_species)
                    if reason == "forced":
                        # Random drag-in (Red Card / Dragon Tail / Whirlwind / Roar) cannot be matched by fixed Showdown seed
                        has_rng_action_gate = True
                pre_w, pre_t = self.weather, self.terrain
                self._enter_slot(member, slot, turn=turn)
                if side == "foe":
                    foe_entries_this_turn.append((idx, slot, member.index, pre_w, pre_t, member.sticky_tainted))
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
                _break_speed_epoch()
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
                    "slot": slot,
                    "form": member.battle_form,
                    "state": member.combat_state_dict(),
                    "field": self._field_snapshot(),
                    "trick_room": self.trick_room,
                    "event_index": idx,
                    "sticky_tainted": member.sticky_tainted,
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
                _break_speed_epoch()
                member = self._active_member(ev["slot"])
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: forme_change on empty slot {ev['slot']}")
                    continue
                new_form = self._resolve_required("pokemon", ev["toForm"], f"events[{idx}].toForm")
                member.battle_form = new_form
                if ev.get("reason") == "Disguise" or "Busted" in new_form:
                    member.disguise_broken = True

            elif etype == "ability_trigger":
                has_ability_or_item_trigger = True
                side = ev["side"]
                slot = ev["slot"]
                member = self._active_member(slot)
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: ability_trigger on empty slot {slot}")
                    continue
                ability = self._resolve_required("ability", ev["ability"], f"events[{idx}].ability")
                phase = ev.get("phase", "reactive")
                # Implicit Mega upgrade when a Mega-exclusive ability (e.g. Mega Floette's Fairy Aura) fires without a Mega caption
                if not member.mega_evolved:
                    cur_pf = self.dex.pokemon(member.battle_form)
                    if cur_pf is not None and ability not in cur_pf.abilities:
                        mega_matches = [
                            mf for mf in self.dex.mega_forms_of(member.base_species)
                            if ability in mf.abilities
                            and (side == "foe" or not mf.required_item or member.item == mf.required_item)
                        ]
                        if len(mega_matches) == 1:
                            mf_u = mega_matches[0]
                            member.battle_form = mf_u.canonical
                            member.mega_evolved = True
                            self.mega_used[side] = True
                            member.ability = ability
                            if side == "foe" and mf_u.required_item:
                                self._reveal_foe_item(
                                    member, mf_u.required_item, turn=turn, event_index=idx, bundle=bundle, action="reveal",
                                    reason=f"Mega-exclusive ability {ability} confirms {mf_u.canonical} ({mf_u.required_item}).",
                                )
                if side == "foe":
                    foe_ability_triggered_this_turn.add(member.index)
                    self._reveal_foe_ability(member, ability, turn=turn, event_index=idx, bundle=bundle)
                else:
                    cur_pf_m = self.dex.pokemon(member.battle_form)
                    if cur_pf_m is not None and ability in cur_pf_m.abilities:
                        member.ability = ability
                if ability in ("Flash Fire", "Unburden", "Electromorphosis", "Wind Power", "Protosynthesis", "Quark Drive"):
                    member.ability_on = True
                if ability in ("Unburden", "Quick Draw", "Speed Boost"):
                    _break_speed_epoch()

                # Capture speed-order record BEFORE applying weather/terrain side effects that might alter speed!
                snap_rec = {
                    "side": member.side,
                    "index": member.index,
                    "slot": slot,
                    "form": member.battle_form,
                    "state": member.combat_state_dict(),
                    "field": self._field_snapshot(),
                    "trick_room": self.trick_room,
                    "event_index": idx,
                    "ability": ability,
                    "sticky_tainted": member.sticky_tainted,
                }
                if phase == "entry" or (turn == 0 and ability in self.mechanics.entry_abilities):
                    entry_ability_order.append(snap_rec)
                elif phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append(snap_rec)

                # Apply deterministic field side-effects if the event itself announces weather/terrain ability.
                if ability in self.mechanics.weather_abilities:
                    _break_speed_epoch()
                    has_field_or_side_change = True
                    self._start_weather(self.mechanics.weather_abilities[ability], member, post_residual, set_post_residual)
                if ability in self.mechanics.terrain_abilities:
                    _break_speed_epoch()
                    has_field_or_side_change = True
                    self._start_terrain(self.mechanics.terrain_abilities[ability], member, post_residual, set_post_residual)

            elif etype == "item_trigger":
                has_ability_or_item_trigger = True
                side = ev["side"]
                slot = ev["slot"]
                member = self._active_member(slot)
                if member is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: item_trigger on empty slot {slot}")
                    continue
                item = self._resolve_required("item", ev["item"], f"events[{idx}].item")
                action = ev.get("action", "reveal")
                phase = ev.get("phase", "reactive")
                if action in ("consume", "knock_off", "swap", "steal", "fling"):
                    _break_speed_epoch()
                    member.choice_lock_move = None
                if item in ("Quick Claw", "Custap Berry"):
                    has_first_item_triggered = True
                    _break_speed_epoch()
                if phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append({
                            "side": member.side,
                            "index": member.index,
                            "slot": slot,
                            "form": member.battle_form,
                            "state": member.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                            "sticky_tainted": member.sticky_tainted,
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
                        other.choice_lock_move = None
                else:
                    self._reveal_foe_item(member, item, turn=turn, event_index=idx, bundle=bundle, action=action)
                    observed_triggers.add(f"item:{item}")
                    if member.side == "foe":
                        observed_triggers_by_foe.setdefault(member.index, set()).add(f"item:{item}")
                    if action == "consume" and member.confirmed_ability == "Unburden":
                        member.ability_on = True
                        member.volatiles["unburden"] = True

            elif etype == "volatile":
                has_status_or_volatile_change = True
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
                        if v_name == "unburden":
                            _break_speed_epoch()

            elif etype == "move":
                move_count += 1
                last_leech_seed_exact_dmg = None
                actor_slot = ev["actorSlot"]
                actor = self._active_member(actor_slot)
                if actor is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: move by empty slot {actor_slot}")
                    continue
                move_name = self._resolve_required("move", ev["move"], f"events[{idx}].move")
                self._record_foe_move(actor, move_name, turn=turn, event_index=idx, bundle=bundle)

                # Opponent & mine PP tracking (accounting for opposing Pressure on opponent-targeting moves)
                mv_info = self.mechanics.move_info(move_name)
                mv_target_kind = str(mv_info.get("target") or "")
                targets_opponent = mv_target_kind not in ("self", "allySide", "allyTeam", "adjacentAlly", "adjacentAllyOrSelf", "allies")
                opp_side: Literal["mine", "foe"] = "foe" if actor.side == "mine" else "mine"
                opp_pressure = False
                if targets_opponent:
                    for opp_slot in (DOUBLE_SLOTS[opp_side] if self.format == "double" else SINGLE_SLOTS[opp_side]):
                        opp_m = self._active_member(opp_slot)
                        if opp_m is not None and not opp_m.fainted:
                            opp_ab = opp_m.ability if opp_side == "mine" else opp_m.confirmed_ability
                            if opp_ab == "Pressure":
                                opp_pressure = True
                                break
                if move_name != "Struggle":
                    actor.move_pp_used[move_name] = actor.move_pp_used.get(move_name, 0) + (2 if opp_pressure else 1)

                # Mid-battle state fields for Showdown hydration (stall, choiceLock, lastMove, activeMoveActions)
                actor.last_move_used = move_name
                actor.last_move_failed = bool(ev.get("failed") or ev.get("missed"))
                actor.acted_this_stay = True
                if move_name in _STALL_MOVES and not ev.get("failed"):
                    actor.protect_streak += 1
                else:
                    actor.protect_streak = 0
                if move_name != "Struggle" and not ev.get("failed"):
                    if actor.choice_lock_move is None and len(set(actor.moves_this_stay)) <= 1 and not actor.item_changed_this_stay:
                        actor.choice_lock_move = move_name
                    elif actor.choice_lock_move != move_name:
                        actor.choice_lock_move = None

                # Record move action for Showdown full-turn replay verification.
                s_pos = 0 if actor_slot.endswith("_a") else 1
                act_list = recorded_mine_actions if actor.side == "mine" else recorded_foe_actions
                if s_pos < len(act_list) and act_list[s_pos] is None:
                    t_slots = ev.get("targetSlots") or []
                    act_list[s_pos] = {
                        "kind": "move",
                        "move": move_name,
                        **({"target": t_slots[0]} if len(t_slots) == 1 else {}),
                        **({"mega": True} if actor_slot in recorded_megas else {}),
                    }
                observed_move_order.append(f"{actor_slot}:{''.join(c for c in move_name.lower() if c.isalnum())}")
                if ev.get("crit"):
                    any_crit_this_turn = True
                    t_slots_c = ev.get("targetSlots") or []
                    if len(t_slots_c) == 1:
                        src_sl = actor_slot
                        tgt_sl = t_slots_c[0]
                        s_id = ("p1" if src_sl.startswith("mine_") else "p2") + src_sl[-1]
                        t_id = ("p1" if tgt_sl.startswith("mine_") else "p2") + tgt_sl[-1]
                        pair_key = f"{s_id}->{t_id}"
                        if pair_key not in crit_targets:
                            crit_targets.append(pair_key)
                if ev.get("failed") or ev.get("missed"):
                    any_miss_or_fail = True
                if ev.get("firstItemTriggered"):
                    has_first_item_triggered = True

                # After You / Quash forces the next move's order -> isolate both this move and the forced next move
                if after_you_pending:
                    _break_speed_epoch()
                    after_you_pending = False
                    skip_this_move_order = True
                else:
                    skip_this_move_order = False

                prio, prio_certain, ab_prio_map = self._priority_profile(actor, move_name, ev.get("priorityOverride"))
                if not ev.get("firstItemTriggered") and not skip_this_move_order:
                    if prio_certain or (actor.side == "foe" and ab_prio_map):
                        move_order.append({
                            "side": actor.side,
                            "index": actor.index,
                            "slot": actor_slot,
                            "form": actor.battle_form,
                            "state": actor.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "priority": prio,
                            "prio_certain": prio_certain,
                            "ab_prio_map": ab_prio_map,
                            "move": move_name,
                            "event_index": idx,
                            "epoch": move_order_epoch,
                            "sticky_tainted": actor.sticky_tainted,
                        })
                    else:
                        bundle.warnings.append(
                            f"turn {turn} event {idx}: skipped speed-order check for {actor.battle_form} {move_name} (unconfirmed priority-modifying ability)."
                        )

                if move_name in _ORDER_FORCE_MOVES and not ev.get("failed"):
                    _break_speed_epoch()
                    after_you_pending = True

                # Snapshot for direct damage / recoil / drain / shell bell pairing.
                mv_fact_m = self.dex.move(move_name)
                if pre_turn_active_statuses.get(actor_slot) in ("Asleep", "Frozen"):
                    has_rng_action_gate = True
                if (
                    (isinstance(mv_info.get("multihit"), list) or move_name in ("Triple Axel", "Triple Kick", "Population Bomb"))
                    and ev.get("hitCount") is None
                ):
                    has_rng_action_gate = True
                if move_name in ("Beak Blast", "Shell Trap", "Focus Punch"):
                    has_rng_action_gate = True
                # 2-turn charge moves firing without their instant-fire weather cannot be hydrated without turn-1 charge volatile
                if (
                    (move_name == "Electro Shot" and self.weather != "Rain")
                    or (move_name in ("Solar Beam", "Solar Blade") and self.weather != "Sun")
                    or move_name in ("Meteor Beam", "Sky Attack", "Phantom Force", "Skull Bash", "Dig", "Fly", "Bounce", "Dive")
                ):
                    has_rng_action_gate = True
                # Wish same-caster HP clue tracker (heals 50% of caster's maxHP on turn + 1)
                if move_name == "Wish" and actor.side == "foe" and not ev.get("failed"):
                    self.wish_pending[actor_slot] = (actor.index, turn)
                # Strength Sap exact heal = target's effective Atk stat before -1 Atk drop
                if move_name == "Strength Sap" and actor.side == "foe" and not ev.get("failed"):
                    ts_sap = ev.get("targetSlots") or []
                    sap_slot = ts_sap[0] if len(ts_sap) == 1 else ("mine_a" if self.format == "single" else None)
                    sap_tgt = self._active_member(sap_slot) if sap_slot else None
                    if sap_tgt is not None and sap_tgt.side == "mine":
                        m_fact = self.dex.pokemon(sap_tgt.battle_form)
                        m_nat = self.dex.nature(sap_tgt.nature or "Serious")
                        if m_fact is not None:
                            sp_atk = int((sap_tgt.spread or {}).get("atk", 0))
                            raw_atk = m_fact.stats["atk"] + sp_atk + 20
                            nat_m = float(m_nat.mult("atk")) if m_nat else 1.0
                            if nat_m > 1.0:
                                raw_atk = (raw_atk * 110) // 100
                            elif nat_m < 1.0:
                                raw_atk = (raw_atk * 90) // 100
                            atk_stg = int(sap_tgt.boosts.get("atk", 0))
                            if atk_stg > 0:
                                eff_atk = (raw_atk * (2 + atk_stg)) // 2
                            elif atk_stg < 0:
                                eff_atk = (raw_atk * 2) // (2 - atk_stg)
                            else:
                                eff_atk = raw_atk
                            if eff_atk > 0:
                                turn_strength_sap_atk[actor_slot] = eff_atk
                # Protean / Libero type-change tracking for opponent bulk evaluation
                if (
                    actor.side == "foe"
                    and actor.confirmed_ability in ("Protean", "Libero")
                    and mv_fact_m is not None
                    and mv_fact_m.type
                    and not ev.get("failed")
                ):
                    actor.volatiles["type_changed"] = mv_fact_m.type
                # Psych Up boost copy (if no explicit boost(action="set") event follows)
                if move_name == "Psych Up" and not ev.get("failed"):
                    has_explicit_boost = any(
                        ek.get("type") == "boost" and ek.get("targetSlot") == actor_slot
                        for ek in events[idx + 1:]
                    )
                    if not has_explicit_boost:
                        boosted_others = []
                        for sl_o, idx_o in self.active.items():
                            if sl_o == actor_slot or idx_o is None:
                                continue
                            m_o = self._team(slot_side(sl_o))[idx_o]
                            if not m_o.fainted and any(v != 0 for v in m_o.boosts.values()):
                                boosted_others.append(m_o)
                        if len(boosted_others) == 1:
                            actor.boosts = dict(boosted_others[0].boosts)
                        elif len(boosted_others) > 1:
                            actor.sticky_tainted = True

                last_move_ev = {**ev, "_canonical_move": move_name, "_actor_side": actor.side, "_actor_index": actor.index}
                last_move_idx = idx
                last_move_field = self._field_snapshot()
                last_move_actor_snapshot = actor.to_calc_actor() if actor.side == "mine" else {
                    "name": actor.battle_form, **actor.combat_state_dict(),
                }
                last_move_exact_dmg_total = 0
                last_move_exact_dmg_list = []
                last_move_exact_dmg_known = True
                last_move_hit_targets = 0
                last_move_hit_count = int(ev.get("hitCount") or 1)
                last_move_damaged_slots = set()
                last_move_pre_target_boosts = {}

                if move_name == "Helping Hand":
                    self.side_conditions[actor.side]["helping_hand"] = True
                    for t_slot in (ev.get("targetSlots") or []):
                        t_mon = self._active_member(t_slot)
                        if t_mon is not None:
                            t_mon.volatiles["helping_hand"] = True
                if move_name == "Substitute" and not ev.get("failed"):
                    has_status_or_volatile_change = True
                    actor.has_substitute = True
                    actor.volatiles["substitute"] = True
                if move_name == "Roost" and not ev.get("failed"):
                    actor.volatiles["roost"] = True
                if self.mechanics.move_has_flag(move_name, "contact"):
                    has_contact_move = True

            elif etype == "damage":
                target_slot = ev["targetSlot"]
                target = self._active_member(target_slot)
                if target is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: damage on empty slot {target_slot}")
                    continue
                before = parse_hp_reading(ev["hpBefore"]) if ev.get("hpBefore") is not None else target.hp_reading
                after = parse_hp_reading(ev["hpAfter"])
                source_kind = ev.get("sourceKind", "unknown")
                source_name = ev.get("sourceName")
                phase = ev.get("phase", "action")

                if target.side == "mine":
                    mine_hp_events_after.setdefault(target.index, []).append((idx, before, after, source_kind, source_name))
                else:
                    foe_hp_events_after.setdefault(target.index, []).append((idx, before, after))
                    if phase == "end_of_turn":
                        foe_eot_hp_events.add(target.index)

                if phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append({
                            "side": target.side,
                            "index": target.index,
                            "slot": target_slot,
                            "form": target.battle_form,
                            "state": target.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                            "sticky_tainted": target.sticky_tainted,
                        })

                # Update HP state AFTER capturing before-reading.
                foe_snapshot_before = {"name": target.battle_form, **target.combat_state_dict()} if target.side == "foe" else None
                mine_snapshot_before = target.to_calc_actor() if target.side == "mine" else None

                if source_kind == "move":
                    move_raw = ev.get("move") or (last_move_ev["_canonical_move"] if last_move_ev else None)
                    source_slot = ev.get("sourceSlot") or (last_move_ev["actorSlot"] if last_move_ev else None)
                    # Track exact damage totals for recoil/drain/shell bell HP clues
                    last_move_hit_targets += 1
                    last_move_damaged_slots.add(target_slot)
                    if ev.get("hitCount") is not None:
                        last_move_hit_count = int(ev["hitCount"])
                    if (
                        target.side == "mine"
                        and before.kind == "exact"
                        and after.kind == "exact"
                        and before.current is not None
                        and after.current is not None
                    ):
                        d_exact_hit = max(0, before.current - after.current)
                        last_move_exact_dmg_total += d_exact_hit
                        last_move_exact_dmg_list.append(d_exact_hit)
                    else:
                        last_move_exact_dmg_known = False

                    if move_raw and source_slot:
                        move_canon = self._resolve_required("move", move_raw, f"events[{idx}].move")
                        if (
                            target.side == "mine"
                            and before.kind == "exact"
                            and after.kind == "exact"
                            and before.current is not None
                            and after.current is not None
                        ):
                            d_ex_am = max(0, before.current - after.current)
                            if d_ex_am > 0:
                                turn_exact_dmg_by_actor_move.setdefault((source_slot, move_canon), []).append(d_ex_am)
                        attacker = self._active_member(source_slot)
                        if (
                            attacker is not None
                            and attacker.side == "mine"
                            and target.side == "foe"
                            and after.is_fainted
                            and isinstance(self.mechanics.move_info(move_canon).get("recoil"), list)
                        ):
                            mine_recoil_ko_indices.add(attacker.index)
                        if attacker is not None and attacker.side != target.side:
                            # Logical exclusion: direct Ground hit on foe without Gravity rules out legal Ground-immune abilities/items.
                            mv_fact = self.dex.move(move_canon)
                            if (
                                target.side == "foe"
                                and mv_fact is not None
                                and mv_fact.type == "Ground"
                                and not self.gravity
                                and (attacker.ability or "") not in self.mechanics.mold_breaker_abilities
                            ):
                                newly_ex_items = [
                                    it for it in sorted(self.mechanics.ground_immune_items)
                                    if it not in target.excluded_items
                                ]
                                target.excluded_items.update(newly_ex_items)
                                t_fact = self.dex.pokemon(target.battle_form)
                                t_legal_abs = set(t_fact.abilities) if t_fact else set()
                                newly_ex_abs = [
                                    ab for ab in sorted(self.mechanics.ground_immune_abilities)
                                    if (ab == "Levitate" or ab in t_legal_abs) and ab not in target.excluded_abilities
                                ]
                                if newly_ex_abs:
                                    target.excluded_abilities.update(newly_ex_abs)
                                    bundle.deductions.append(DeductionNote(
                                        turn=turn,
                                        event_index=idx,
                                        rule_id="ground_hit_not_levitate",
                                        target=target.battle_form,
                                        summary=f"{target.battle_form} took direct Ground damage ({move_canon}); excluded {', '.join(newly_ex_abs + newly_ex_items)}.",
                                        details={"foeIndex": target.index, "move": move_canon, "excludedAbilities": newly_ex_abs, "excludedItems": newly_ex_items},
                                    ))

                            if target.has_substitute:
                                bundle.warnings.append(f"turn {turn} event {idx}: skipped damage inference on {target.battle_form} behind Substitute.")
                            else:
                                # Track silent-evidence candidates on clean direct hits
                                if (
                                    attacker.side == "mine"
                                    and target.side == "foe"
                                    and self.mechanics.move_has_flag(move_canon, "contact")
                                    and (attacker.ability or "") not in ("Long Reach", "Magic Guard")
                                    and (attacker.item or "") not in ("Protective Pads", "Punching Glove")
                                ):
                                    mine_contact_hits_on_foe.append((
                                        idx, source_slot, target_slot, attacker.index, target.index,
                                        attacker.current_hp, after.is_fainted,
                                        bool(attacker.sticky_tainted or target.sticky_tainted),
                                    ))
                                elif (
                                    attacker.side == "foe"
                                    and target.side == "mine"
                                    and mv_fact is not None
                                    and mv_fact.category in ("Physical", "Special")
                                    and not mv_fact.is_ohko
                                ):
                                    foe_direct_hits_on_mine.append((
                                        idx, source_slot, attacker.index, move_canon,
                                        attacker.hp_reading,
                                        bool(attacker.sticky_tainted or target.sticky_tainted),
                                    ))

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
                                    tgt_sl = target_slot
                                    if src_sl and tgt_sl:
                                        s_id = ("p1" if src_sl.startswith("mine_") else "p2") + src_sl[-1]
                                        t_id = ("p1" if tgt_sl.startswith("mine_") else "p2") + tgt_sl[-1]
                                        pair_key = f"{s_id}->{t_id}"
                                        if pair_key not in crit_targets:
                                            crit_targets.append(pair_key)
                                hit_cnt = ev.get("hitCount") or (last_move_ev.get("hitCount") if last_move_ev else None)
                                field_snap = deepcopy(last_move_field or self._field_snapshot())
                                obs_slots = tuple(dict.fromkeys((source_slot, target_slot)))
                                was_sticky = bool(attacker.sticky_tainted or target.sticky_tainted)
                                # Pre-damage +1 SpA lookahead for Electro Shot / Meteor Beam when boost event follows damage
                                pre_dmg_spa_boost = False
                                if move_canon in ("Electro Shot", "Meteor Beam"):
                                    for ev_lk in events[idx + 1:]:
                                        if ev_lk.get("type") == "move":
                                            break
                                        if (
                                            ev_lk.get("type") == "boost"
                                            and ev_lk.get("targetSlot") == source_slot
                                            and int((ev_lk.get("stages") or {}).get("spa") or (ev_lk.get("delta") if ev_lk.get("stat") == "spa" else 0) or 0) > 0
                                        ):
                                            pre_dmg_spa_boost = True
                                            break
                                # Lookahead for resist-berry consumption right after a bulk hit (item was active during THIS hit!)
                                resist_berry_on_this_hit = False
                                if target.side == "foe":
                                    for ev_lk in events[idx + 1:]:
                                        if ev_lk.get("type") == "move":
                                            break
                                        if (
                                            ev_lk.get("type") == "item_trigger"
                                            and ev_lk.get("slot") == target_slot
                                            and ev_lk.get("action") == "consume"
                                            and str(ev_lk.get("item") or "").endswith("Berry")
                                        ):
                                            resist_berry_on_this_hit = True
                                            break
                                if attacker.side == "mine" and target.side == "foe":
                                    mine_snap = deepcopy(last_move_actor_snapshot or attacker.to_calc_actor())
                                    if pre_dmg_spa_boost:
                                        mb = dict(mine_snap.get("boosts") or {})
                                        mb["spa"] = min(6, int(mb.get("spa", 0)) + 1)
                                        mine_snap["boosts"] = mb
                                    foe_def_snap = deepcopy(foe_snapshot_before or {"name": target.battle_form})
                                    if target_slot in last_move_pre_target_boosts:
                                        foe_def_snap["boosts"] = dict(last_move_pre_target_boosts[target_slot])
                                    if resist_berry_on_this_hit:
                                        foe_def_snap.pop("itemGone", None)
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
                                        foe_snapshot=foe_def_snap,
                                        field=field_snap,
                                        crit=crit,
                                        single_target=bool(single_target),
                                        hit_count=int(hit_cnt) if hit_cnt is not None else None,
                                        mine_partner_snapshot=self._partner_calc_snapshot(attacker),
                                        foe_partner_snapshot=self._partner_calc_snapshot(target),
                                        slots=obs_slots,
                                        was_sticky_tainted=was_sticky,
                                    ))
                                elif attacker.side == "foe" and target.side == "mine":
                                    mine_targets_by_foe.setdefault(attacker.index, set()).add(target.index)
                                    foe_snap = deepcopy(last_move_actor_snapshot or {"name": attacker.battle_form, **attacker.combat_state_dict()})
                                    if pre_dmg_spa_boost:
                                        fb = dict(foe_snap.get("boosts") or {})
                                        fb["spa"] = min(6, int(fb.get("spa", 0)) + 1)
                                        foe_snap["boosts"] = fb
                                    mine_def_snap = deepcopy(mine_snapshot_before or target.to_calc_actor())
                                    if target_slot in last_move_pre_target_boosts:
                                        mine_def_snap["boosts"] = dict(last_move_pre_target_boosts[target_slot])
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
                                        mine_snapshot=mine_def_snap,
                                        foe_snapshot=foe_snap,
                                        field=field_snap,
                                        crit=crit,
                                        single_target=bool(single_target),
                                        hit_count=int(hit_cnt) if hit_cnt is not None else None,
                                        mine_partner_snapshot=self._partner_calc_snapshot(target),
                                        foe_partner_snapshot=self._partner_calc_snapshot(attacker),
                                        slots=obs_slots,
                                        was_sticky_tainted=was_sticky,
                                    ))
                                target.times_attacked += int(hit_cnt) if hit_cnt is not None else 1
                    else:
                        bundle.warnings.append(f"turn {turn} event {idx}: move damage missing move/source attribution; updated HP only.")
                elif source_kind == "unknown":
                    non_move_hp_event_count += 1
                    has_unknown_hp_event = True
                    bundle.warnings.append(f"turn {turn} event {idx}: damage with unknown source on {target.battle_form}; updated HP baseline only.")
                else:
                    non_move_hp_event_count += 1
                    # Increment toxic counter on Badly Poisoned damage ticks (for both mine and foe)
                    if source_kind == "status" and (
                        source_name in ("Badly Poisoned", "tox")
                        or (source_name in ("Poisoned", "Poison", "psn") and target.status == "Badly Poisoned")
                    ):
                        target.toxic_counter = min(15, target.toxic_counter + 1)

                    # Track mine exact Leech Seed loss for pairing with foe's immediate Leech Seed heal
                    if (
                        target.side == "mine"
                        and source_name == "Leech Seed"
                        and before.kind == "exact"
                        and after.kind == "exact"
                        and before.current is not None
                        and after.current is not None
                    ):
                        last_leech_seed_exact_dmg = max(0, before.current - after.current)

                    # Contact-damage item or ability on foe hitting mine: record trigger & reveal on foe!
                    if target.side == "mine" and (
                        (source_kind == "item" and source_name in self.mechanics.contact_damage_items)
                        or (source_kind == "ability" and source_name in self.mechanics.contact_damage_abilities)
                    ):
                        src_sl = ev.get("sourceSlot")
                        if not src_sl and last_move_ev and last_move_ev.get("_actor_side") == "mine":
                            tlist = last_move_ev.get("targetSlots") or []
                            foe_tlist = [ts for ts in tlist if slot_side(ts) == "foe"]
                            if len(foe_tlist) == 1:
                                src_sl = foe_tlist[0]
                        foe_holder = self._active_member(src_sl) if src_sl else None
                        if foe_holder is not None and foe_holder.side == "foe":
                            mine_took_contact_chip_from_foe.add(foe_holder.index)
                            if source_kind == "item" and source_name and self.dex.item(source_name) is not None:
                                observed_triggers.add(f"item:{source_name}")
                                observed_triggers_by_foe.setdefault(foe_holder.index, set()).add(f"item:{source_name}")
                                self._reveal_foe_item(
                                    foe_holder, source_name, turn=turn, event_index=idx, bundle=bundle,
                                    action="reveal",
                                    reason=f"Contact damage ({source_name}) confirmed item on {foe_holder.battle_form}.",
                                )
                            elif source_kind == "ability" and source_name:
                                self._reveal_foe_ability(
                                    foe_holder, source_name, turn=turn, event_index=idx, bundle=bundle,
                                    reason=f"Contact damage ({source_name}) confirmed ability on {foe_holder.battle_form}.",
                                )

                    # Non-direct HP clue extraction for foe
                    if target.side == "foe":
                        if source_kind == "item" and source_name == "Life Orb":
                            foe_life_orb_triggered.add(target.index)
                        if source_kind == "ability" and source_name == "Disguise":
                            target.disguise_broken = True
                        clue_kind, implied_item, consumed, num, den = self._classify_hp_clue(
                            event_type="damage", source_kind=source_kind, source_name=source_name, target=target,
                        )
                        exact_dmg_val: int | None = None
                        if clue_kind is None and source_kind == "recoil":
                            mv_raw_r = source_name or (last_move_ev["_canonical_move"] if last_move_ev else None)
                            mv_canon_r = self.dex.resolve_canonical("move", mv_raw_r, fuzzy=True) if mv_raw_r else None
                            rec_frac = self.mechanics.move_info(mv_canon_r).get("recoil") if mv_canon_r else None
                            if isinstance(rec_frac, list) and len(rec_frac) == 2:
                                if (
                                    last_move_exact_dmg_known
                                    and last_move_exact_dmg_total > 0
                                    and last_move_hit_targets == 1
                                ):
                                    clue_kind = "recoil_exact"
                                    num, den = int(rec_frac[0]), int(rec_frac[1])
                                    exact_dmg_val = last_move_exact_dmg_total
                                elif mv_canon_r and turn_exact_dmg_by_actor_move.get((target_slot, mv_canon_r)):
                                    d_am = turn_exact_dmg_by_actor_move[(target_slot, mv_canon_r)].pop(0)
                                    if d_am > 0:
                                        clue_kind = "recoil_exact"
                                        num, den = int(rec_frac[0]), int(rec_frac[1])
                                        exact_dmg_val = d_am

                        if implied_item and self.dex.item(implied_item) is not None:
                            observed_triggers.add(f"item:{implied_item}")
                            observed_triggers_by_foe.setdefault(target.index, set()).add(f"item:{implied_item}")
                            self._reveal_foe_item(
                                target, implied_item, turn=turn, event_index=idx, bundle=bundle,
                                action="consume" if consumed else "reveal",
                                reason=f"Non-direct damage source ({implied_item}) confirmed item on {target.battle_form}.",
                            )
                        if clue_kind == "sand_1_16":
                            # Taking Sandstorm chip excludes legal sand-immune items & abilities only.
                            for it in self.mechanics.sand_immune_items:
                                target.excluded_items.add(it)
                            for ab in self.mechanics.sand_immune_abilities:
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
                                num=num,
                                den=den,
                                exact_damage=exact_dmg_val,
                                slots=(target_slot,),
                                was_sticky_tainted=target.sticky_tainted,
                            ))

                # Commit updated HP reading.
                target.hp_reading = after
                if after.kind == "exact":
                    target.current_hp = after.current
                    target.max_hp = after.max_hp
                if after.is_fainted:
                    target.fainted = True

            elif etype == "heal":
                non_move_hp_event_count += 1
                target_slot = ev["targetSlot"]
                target = self._active_member(target_slot)
                if target is None:
                    bundle.warnings.append(f"turn {turn} event {idx}: heal on empty slot {target_slot}")
                    continue
                before = parse_hp_reading(ev["hpBefore"]) if ev.get("hpBefore") is not None else target.hp_reading
                after = parse_hp_reading(ev["hpAfter"])
                source_kind = ev.get("sourceKind", "unknown")
                source_name = ev.get("sourceName")
                phase = ev.get("phase", "action")

                if target.side == "mine":
                    mine_hp_events_after.setdefault(target.index, []).append((idx, before, after, source_kind, source_name))
                else:
                    foe_hp_events_after.setdefault(target.index, []).append((idx, before, after))
                    if phase == "end_of_turn":
                        foe_eot_hp_events.add(target.index)

                if phase == "end_of_turn":
                    grp = self._infer_residual_group(ev)
                    if grp and grp != "other":
                        residual_orders.setdefault(grp, []).append({
                            "side": target.side,
                            "index": target.index,
                            "slot": target_slot,
                            "form": target.battle_form,
                            "state": target.combat_state_dict(),
                            "field": self._field_snapshot(),
                            "trick_room": self.trick_room,
                            "event_index": idx,
                            "sticky_tainted": target.sticky_tainted,
                        })

                if source_kind == "unknown":
                    has_unknown_hp_event = True
                    bundle.warnings.append(f"turn {turn} event {idx}: heal with unknown source on {target.battle_form}; updated HP baseline only.")
                elif target.side == "foe":
                    clue_kind, implied_item, consumed, num, den = self._classify_hp_clue(
                        event_type="heal", source_kind=source_kind, source_name=source_name, target=target,
                    )
                    exact_dmg_val = None
                    if clue_kind == "shell_bell_exact":
                        if last_move_exact_dmg_known and last_move_exact_dmg_total > 0:
                            exact_dmg_val = last_move_exact_dmg_total
                        else:
                            clue_kind = None  # still reveal implied_item Shell Bell below
                    elif clue_kind is None and source_kind == "drain" and target.confirmed_item != "Big Root":
                        mv_raw_d = source_name or (last_move_ev["_canonical_move"] if last_move_ev else None)
                        mv_canon_d = self.dex.resolve_canonical("move", mv_raw_d, fuzzy=True) if mv_raw_d else None
                        dr_frac = self.mechanics.move_info(mv_canon_d).get("drain") if mv_canon_d else None
                        if isinstance(dr_frac, list) and len(dr_frac) == 2:
                            if last_move_hit_count == 1 and last_move_exact_dmg_known and last_move_exact_dmg_total > 0 and last_move_hit_targets == 1:
                                clue_kind = "drain_exact"
                                num, den = int(dr_frac[0]), int(dr_frac[1])
                                exact_dmg_val = last_move_exact_dmg_total
                            elif last_move_hit_count == 1 and last_move_exact_dmg_list:
                                d_item = last_move_exact_dmg_list.pop(0)
                                if d_item > 0:
                                    clue_kind = "drain_exact"
                                    num, den = int(dr_frac[0]), int(dr_frac[1])
                                    exact_dmg_val = d_item
                            elif mv_canon_d and turn_exact_dmg_by_actor_move.get((target_slot, mv_canon_d)):
                                d_item = turn_exact_dmg_by_actor_move[(target_slot, mv_canon_d)].pop(0)
                                if d_item > 0:
                                    clue_kind = "drain_exact"
                                    num, den = int(dr_frac[0]), int(dr_frac[1])
                                    exact_dmg_val = d_item
                    elif clue_kind is None and source_kind == "move" and source_name == "Wish":
                        wp = self.wish_pending.pop(target_slot, None)
                        if wp is not None and wp[0] == target.index and wp[1] == turn - 1:
                            clue_kind = "recover_1_2"
                    elif clue_kind is None and source_kind == "move" and source_name == "Strength Sap" and target.confirmed_item != "Big Root":
                        sap_val = turn_strength_sap_atk.pop(target_slot, None)
                        if sap_val is not None and sap_val > 0:
                            clue_kind = "exact_heal"
                            exact_dmg_val = sap_val
                    elif (
                        clue_kind is None
                        and source_name == "Leech Seed"
                        and target.confirmed_item != "Big Root"
                    ):
                        ls_ex = last_leech_seed_exact_dmg
                        if (ls_ex is None or ls_ex <= 0) and turn_leech_seed_mine_exact:
                            ls_ex = turn_leech_seed_mine_exact.pop(0)
                        if ls_ex is not None and ls_ex > 0:
                            clue_kind = "leech_seed_heal_exact"
                            exact_dmg_val = ls_ex
                            last_leech_seed_exact_dmg = None

                    if implied_item and self.dex.item(implied_item) is not None:
                        observed_triggers.add(f"item:{implied_item}")
                        observed_triggers_by_foe.setdefault(target.index, set()).add(f"item:{implied_item}")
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
                            num=num,
                            den=den,
                            exact_damage=exact_dmg_val,
                            slots=(target_slot,),
                            was_sticky_tainted=target.sticky_tainted,
                        ))
                target.hp_reading = after
                if after.kind == "exact":
                    target.current_hp = after.current
                    target.max_hp = after.max_hp

            elif etype == "status":
                has_status_or_volatile_change = True
                target = self._active_member(ev["targetSlot"])
                if target is None:
                    continue
                action = ev.get("action", "inflict")
                prev_status = target.status
                new_status = "Healthy" if action == "cure" else ev["status"]
                if prev_status == "Paralyzed" or new_status == "Paralyzed":
                    _break_speed_epoch()
                target.status = new_status
                if new_status != "Badly Poisoned" or prev_status != "Badly Poisoned":
                    target.toxic_counter = 0
                if new_status == "Asleep":
                    target.volatiles.pop("yawn", None)
                if action == "cure" and prev_status in ("Asleep", "Frozen"):
                    has_rng_action_gate = True
                elif action == "inflict" and new_status != "Healthy":
                    st_sk = ev.get("sourceKind")
                    st_sn = str(ev.get("sourceName") or "")
                    if st_sk == "move" and st_sn:
                        mv_st = self.dex.move(self.dex.resolve_canonical("move", st_sn) or st_sn)
                        if mv_st is not None and mv_st.category in ("Physical", "Special"):
                            # Damaging move secondary status chance (e.g. Scald/Matcha Gotcha/Sludge Bomb/Thunderbolt/Ice Beam)
                            has_rng_action_gate = True
                    elif st_sk == "ability" and st_sn in self.mechanics.contact_status_abilities:
                        # 30% contact status RNG (Flame Body, Static, Poison Point, Effect Spore)
                        has_rng_action_gate = True
                if (
                    target.side == "foe"
                    and action == "inflict"
                    and ev.get("sourceKind") == "move"
                    and ev.get("sourceName")
                ):
                    mv = self.dex.move(self.dex.resolve_canonical("move", ev["sourceName"]) or ev["sourceName"])
                    if mv and mv.is_powder:
                        for it in self.mechanics.powder_block_items:
                            target.excluded_items.add(it)
                        for ab in self.mechanics.powder_block_abilities:
                            target.excluded_abilities.add(ab)

            elif etype == "boost":
                has_turn_boost_or_effect = True
                target_slot = ev["targetSlot"]
                target = self._active_member(target_slot)
                if target is None:
                    continue
                # Capture pre-boost target stages when a Physical/Special move's secondary drop
                # (e.g. Lumina Crash -2 SpD) arrives before its delayed damage pop-out event!
                if (
                    last_move_ev is not None
                    and target_slot != last_move_ev.get("actorSlot")
                    and target_slot not in last_move_damaged_slots
                    and target_slot not in last_move_pre_target_boosts
                ):
                    lm_mv = self.dex.move(str(last_move_ev.get("_canonical_move") or ""))
                    if lm_mv is not None and lm_mv.category in ("Physical", "Special"):
                        last_move_pre_target_boosts[target_slot] = {
                            k: v for k, v in target.boosts.items()
                            if k in ("atk", "def", "spa", "spd", "spe") and v != 0
                        }
                action = ev.get("action", "change")
                prev_spe = int(target.boosts.get("spe", 0))
                had_negative_delta = False
                had_positive_delta = False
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
                            if v < 0:
                                had_negative_delta = True
                            elif v > 0:
                                had_positive_delta = True
                            target.boosts[k] = max(-6, min(6, target.boosts.get(k, 0) + v))
                if int(target.boosts.get("spe", 0)) != prev_spe:
                    _break_speed_epoch()
                if target.side == "foe":
                    if had_positive_delta:
                        foe_positive_boost_this_turn.add(target.index)
                    elif had_negative_delta:
                        # Check whether stat drop originated from opposing side (mine move or mine Intimidate)
                        src_kind_b = ev.get("sourceKind")
                        src_name_b = str(ev.get("sourceName") or "")
                        from_opponent = (
                            (last_move_ev is not None and last_move_ev.get("_actor_side") == "mine")
                            or (src_kind_b == "ability" and src_name_b == "Intimidate")
                        )
                        if from_opponent:
                            foe_stat_drops_this_turn.append((idx, target_slot, target.index, target.sticky_tainted))

            elif etype == "weather":
                _break_speed_epoch()
                has_field_or_side_change = True
                if ev.get("action") == "end" or not ev.get("weather"):
                    self.weather = ""
                    self.weather_turns = 0
                    self.weather_total = 0
                    self.weather_age = 0
                else:
                    setter = self._active_member(ev["sourceSlot"]) if ev.get("sourceSlot") else None
                    self._start_weather(ev["weather"], setter, post_residual, set_post_residual)

            elif etype == "terrain":
                _break_speed_epoch()
                has_field_or_side_change = True
                if ev.get("action") == "end" or not ev.get("terrain"):
                    self.terrain = ""
                    self.terrain_turns = 0
                    self.terrain_total = 0
                    self.terrain_age = 0
                else:
                    setter = self._active_member(ev["sourceSlot"]) if ev.get("sourceSlot") else None
                    self._start_terrain(ev["terrain"], setter, post_residual, set_post_residual)

            elif etype == "side_condition":
                has_field_or_side_change = True
                side = ev["side"]
                cond = ev["condition"]
                if cond == "tailwind":
                    _break_speed_epoch()
                if ev.get("action") == "end":
                    self.side_conditions[side].pop(cond, None)
                    self.side_condition_timers[side].pop(cond, None)
                else:
                    setter = None
                    if last_move_ev and last_move_ev.get("_actor_side") == side:
                        setter = self._active_member(last_move_ev["actorSlot"])
                    if cond in ("spikes", "toxic_spikes") and ev.get("layers") is None:
                        prev_l = self.side_conditions[side].get(cond)
                        max_l = 3 if cond == "spikes" else 2
                        layers_val: Any = min(max_l, (prev_l if isinstance(prev_l, int) and not isinstance(prev_l, bool) else 0) + 1)
                    else:
                        layers_val = ev.get("layers", True)
                    self._start_side_condition(
                        side, cond, layers_val, setter, post_residual, set_post_residual,
                    )

            elif etype == "field_condition":
                has_field_or_side_change = True
                cond = ev["condition"]
                if cond == "trick_room":
                    _break_speed_epoch()
                active_flag = ev.get("action", "start") != "end"
                if active_flag:
                    self._start_field_condition(cond, post_residual, set_post_residual)
                else:
                    if cond == "trick_room":
                        self.trick_room, self.trick_room_turns, self.trick_room_age = False, 0, 0
                    elif cond == "gravity":
                        self.gravity, self.gravity_turns, self.gravity_age = False, 0, 0
                    elif cond == "magic_room":
                        self.magic_room, self.magic_room_turns, self.magic_room_age = False, 0, 0
                    elif cond == "wonder_room":
                        self.wonder_room, self.wonder_room_turns, self.wonder_room_age = False, 0, 0

            elif etype == "slot_swap":
                has_rng_action_gate = True
                side = ev["side"]
                sa, sb = ev["slotA"], ev["slotB"]
                if slot_side(sa) != side or slot_side(sb) != side:
                    raise ReplayInputError(f"slot_swap slots {sa}/{sb} must belong to {side}", field_path=f"events[{idx}]")
                ia, ib = self.active.get(sa), self.active.get(sb)
                self.active[sa], self.active[sb] = ib, ia
                if ia is not None:
                    self._team(side)[ia].active_slot = sb
                if ib is not None:
                    self._team(side)[ib].active_slot = sa

            elif etype == "reconciled_gap":
                rg_slot = ev["slot"]
                rg_side = slot_side(rg_slot)
                if ev.get("speciesAfter"):
                    cand_rg = self._find_member(rg_side, str(ev["speciesAfter"]))
                    if cand_rg is not None and not cand_rg.fainted and (cand_rg.active_slot is None or cand_rg.active_slot == rg_slot):
                        self._enter_slot(cand_rg, rg_slot, turn=turn)
                target = self._active_member(rg_slot)
                if target is not None:
                    if ev.get("hpAfter") is not None:
                        after_r = parse_hp_reading(ev["hpAfter"])
                        target.hp_reading = after_r
                        if after_r.kind == "exact":
                            target.current_hp = after_r.current
                            target.max_hp = after_r.max_hp
                        if after_r.is_fainted:
                            target.fainted = True
                    if ev.get("statusAfter") is not None:
                        target.status = ev["statusAfter"]
                        if target.status != "Badly Poisoned":
                            target.toxic_counter = 0

            elif etype == "faint":
                has_switch_or_faint = True
                slot = ev["slot"]
                fainted_sides_this_turn.add(slot_side(slot))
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
                        "slot": slot,
                        "form": member.battle_form,
                        "state": member.combat_state_dict(),
                        "field": self._field_snapshot(),
                        "trick_room": self.trick_room,
                        "event_index": idx,
                        "sticky_tainted": member.sticky_tainted,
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
                    # Implicit hint when no banner was explicitly attributed (strictly gated by active dex legality!).
                    form_fact = self.dex.pokemon(target.battle_form)
                    legal_abs = set(form_fact.abilities) if form_fact else set()
                    if eff in ("intimidate_blocked", "stat_drop_blocked"):
                        anti_drop = legal_abs & self.mechanics.stat_drop_block_abilities
                        if not anti_drop:
                            legal_items = sorted(self.mechanics.stat_drop_block_items)
                            if len(legal_items) == 1:
                                self._reveal_foe_item(
                                    target, legal_items[0], turn=turn, event_index=idx, bundle=bundle,
                                    reason=f"{target.battle_form} blocked {eff} with no legal stat-drop-immune ability -> {legal_items[0]}.",
                                )
                        elif len(anti_drop) == 1 and not self.mechanics.stat_drop_block_items:
                            only_ab = next(iter(anti_drop))
                            self._reveal_foe_ability(
                                target, only_ab, turn=turn, event_index=idx, bundle=bundle,
                                reason=f"{target.battle_form} blocked {eff} -> {only_ab}.",
                            )
                    elif eff == "powder_blocked":
                        if form_fact and "Grass" not in form_fact.types and not (legal_abs & self.mechanics.powder_block_abilities):
                            legal_p_items = sorted(self.mechanics.powder_block_items)
                            if len(legal_p_items) == 1:
                                self._reveal_foe_item(
                                    target, legal_p_items[0], turn=turn, event_index=idx, bundle=bundle,
                                    reason=f"Non-Grass {target.battle_form} blocked powder move -> {legal_p_items[0]}.",
                                )
                    elif eff == "priority_blocked":
                        p_abs = [a for a in sorted(self.mechanics.priority_block_abilities) if a in legal_abs]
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

        # 4. Same-epoch move action order (with ability-conditional priority branches!)
        for i in range(len(move_order)):
            for j in range(i + 1, len(move_order)):
                a, b = move_order[i], move_order[j]
                if a["side"] == b["side"] or a["epoch"] != b["epoch"]:
                    continue
                mine_rec, foe_rec = (a, b) if a["side"] == "mine" else (b, a)
                foe_first = a["side"] == "foe"
                mine_p = int(mine_rec["priority"])
                mine_sub = 0
                if mine_rec.get("ab_prio_map"):
                    mine_sub = next(iter(mine_rec["ab_prio_map"].values()))[1]
                foe_ab_map: dict[str, tuple[int, int]] = foe_rec.get("ab_prio_map") or {}
                if foe_rec.get("prio_certain") and not foe_ab_map:
                    if int(foe_rec["priority"]) == mine_p and mine_sub == 0:
                        self._emit_speed_pair(
                            turn=turn, event_index=b["event_index"],
                            rule_id="move_action_order",
                            first_rec=a, second_rec=b,
                            bundle=bundle,
                        )
                elif foe_ab_map:
                    modes: dict[str, str] = {}
                    for ab_name, (fp, fsub) in foe_ab_map.items():
                        if foe_first:
                            if (fp, fsub) > (mine_p, mine_sub):
                                modes[ab_name] = "free"
                            elif (fp, fsub) == (mine_p, mine_sub):
                                modes[ab_name] = "constraint"
                            else:
                                modes[ab_name] = "impossible"
                        else:
                            if (fp, fsub) < (mine_p, mine_sub):
                                modes[ab_name] = "free"
                            elif (fp, fsub) == (mine_p, mine_sub):
                                modes[ab_name] = "constraint"
                            else:
                                modes[ab_name] = "impossible"
                    if any(m != "free" for m in modes.values()):
                        self._emit_speed_pair(
                            turn=turn, event_index=b["event_index"],
                            rule_id="move_action_order",
                            first_rec=a, second_rec=b,
                            bundle=bundle,
                            foe_ability_modes=modes,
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

        # ---- P1.2 Collect calibrated soft silent-evidence observations (NEVER writes excluded_*) ----
        self._collect_silent_evidences(
            turn=turn,
            bundle=bundle,
            end_of_turn_hud=end_of_turn_hud,
            foe_entries_this_turn=foe_entries_this_turn,
            foe_ability_triggered_this_turn=foe_ability_triggered_this_turn,
            mine_contact_hits_on_foe=mine_contact_hits_on_foe,
            mine_took_contact_chip_from_foe=mine_took_contact_chip_from_foe,
            mine_hp_events_after=mine_hp_events_after,
            foe_direct_hits_on_mine=foe_direct_hits_on_mine,
            foe_life_orb_triggered=foe_life_orb_triggered,
            foe_hp_events_after=foe_hp_events_after,
            foe_eot_hp_events=foe_eot_hp_events,
            foe_stat_drops_this_turn=foe_stat_drops_this_turn,
            foe_positive_boost_this_turn=foe_positive_boost_this_turn,
        )

        # ---- Advance timed field/side conditions & calibrate from end-of-turn top banners ----
        self._advance_and_calibrate_timers(
            turn=turn,
            set_post_residual=set_post_residual,
            end_of_turn_hud=end_of_turn_hud,
            bundle=bundle,
        )

        # ---- Optional end-of-turn HUD consistency verification & reconciled_gap realignment ----
        if end_of_turn_hud:
            self._verify_end_of_turn_hud(end_of_turn_hud, bundle)

        has_hud_mismatch = any("HUD mismatch" in w for w in bundle.warnings)
        has_empty_slot_action = any(("on empty slot" in w or "by empty slot" in w) for w in bundle.warnings)

        # Increment active turn counters and record turn action summary for Showdown full-turn replay verification.
        for slot, m_idx in self.active.items():
            if m_idx is not None:
                self._team(slot_side(slot))[m_idx].active_turns += 1

        if pre_turn_state is not None:
            # Propagate Mega flags onto pass actions for slots that Mega-evolved before fainting
            for m_sl in recorded_megas:
                m_side = slot_side(m_sl)
                m_pos = 0 if m_sl.endswith("_a") else 1
                m_acts = recorded_mine_actions if m_side == "mine" else recorded_foe_actions
                if m_pos < len(m_acts):
                    if m_acts[m_pos] is None:
                        m_acts[m_pos] = {"kind": "pass", "mega": True}
                    else:
                        m_acts[m_pos]["mega"] = True
            p1_map = pre_turn_state.get("p1IndexMap") or []
            p2_map = pre_turn_state.get("p2IndexMap") or []
            mine_hp_checks = []
            for sd_idx, orig_idx in enumerate(p1_map):
                m = self.mine_team[orig_idx]
                if m.current_hp is not None and m.brought and orig_idx not in mine_recoil_ko_indices:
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
            has_unobserved_active_action = False
            if has_turn_boost_or_effect or has_field_or_side_change or has_status_or_volatile_change:
                for sl_p, pre_m_idx in pre_turn_active_members.items():
                    if self.active.get(sl_p) != pre_m_idx:
                        continue
                    s_p = 0 if sl_p.endswith("_a") else 1
                    acts_p = recorded_mine_actions if sl_p.startswith("mine_") else recorded_foe_actions
                    if s_p < len(acts_p) and acts_p[s_p] is None:
                        if pre_turn_active_statuses.get(sl_p) not in ("Asleep", "Frozen", "Paralyzed"):
                            has_unobserved_active_action = True
                            break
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
                has_unknown_hp_event=has_unknown_hp_event,
                has_hud_mismatch=has_hud_mismatch,
                has_empty_slot_action=has_empty_slot_action,
                has_end_of_turn_hud=(end_of_turn_hud is not None),
                has_contact_move=has_contact_move,
                has_eot_residual=has_eot_residual,
                move_count=move_count,
                non_move_hp_event_count=non_move_hp_event_count,
                has_switch_or_faint=has_switch_or_faint,
                has_field_or_side_change=has_field_or_side_change,
                has_first_item_triggered=has_first_item_triggered,
                has_ability_or_item_trigger=has_ability_or_item_trigger,
                has_status_or_volatile_change=has_status_or_volatile_change,
                is_terminal_faint_turn=any(
                    all(
                        self.active.get(sl) is None
                        for sl in (DOUBLE_SLOTS[sd] if self.format == "double" else SINGLE_SLOTS[sd])
                    )
                    for sd in (fainted_sides_this_turn - faint_replaced_sides_this_turn)
                ),
                has_rng_action_gate=has_rng_action_gate,
                has_unobserved_active_action=has_unobserved_active_action,
            )

        return bundle

    def _collect_silent_evidences(
        self,
        *,
        turn: int,
        bundle: TurnEvidenceBundle,
        end_of_turn_hud: dict[str, Any] | None,
        foe_entries_this_turn: list[tuple[int, str, int, str, str, bool]],
        foe_ability_triggered_this_turn: set[int],
        mine_contact_hits_on_foe: list[tuple[int, str, str, int, int, int | None, bool, bool]],
        mine_took_contact_chip_from_foe: set[int],
        mine_hp_events_after: dict[int, list[tuple[int, HpReading, HpReading, str, str | None]]],
        foe_direct_hits_on_mine: list[tuple[int, str, int, str, HpReading, bool]],
        foe_life_orb_triggered: set[int],
        foe_hp_events_after: dict[int, list[tuple[int, HpReading, HpReading]]],
        foe_eot_hp_events: set[int],
        foe_stat_drops_this_turn: list[tuple[int, str, int, bool]],
        foe_positive_boost_this_turn: set[int],
    ) -> None:
        """Emit calibrated soft likelihood factors (`epsilon >= 0.02`) for silent channels.

        NEVER writes to `excluded_items` or `excluded_abilities`. Session applies surviving
        records after `GlobalStateAuditor` filters tainted/sticky slots.
        """
        hud_by_slot: dict[str, dict[str, Any]] = {}
        if isinstance(end_of_turn_hud, dict):
            for sh in end_of_turn_hud.get("slots") or []:
                if isinstance(sh, dict) and sh.get("slot"):
                    hud_by_slot[str(sh["slot"])] = sh

        # 1. Unconditional entry abilities on clean switch-in
        seen_entry_foes: set[int] = set()
        for ev_idx, slot, foe_idx, pre_w, pre_t, was_sticky in foe_entries_this_turn:
            if foe_idx in seen_entry_foes or foe_idx in foe_ability_triggered_this_turn:
                continue
            seen_entry_foes.add(foe_idx)
            foe = self.foe_team[foe_idx]
            if foe.confirmed_ability is not None or foe.fainted:
                continue
            fact = self.dex.pokemon(foe.battle_form)
            if not fact or len(fact.abilities) <= 1:
                continue
            for ab in fact.abilities:
                if ab not in _UNCONDITIONAL_ENTRY_ABILITIES or ab not in self.mechanics.entry_abilities:
                    continue
                if ab in self.mechanics.weather_abilities and pre_w == self.mechanics.weather_abilities[ab]:
                    continue
                if ab in self.mechanics.terrain_abilities and pre_t == self.mechanics.terrain_abilities[ab]:
                    continue
                eps = 0.06 if ab == "Intimidate" else 0.12
                bundle.silent_evidences.append(SilentEvidenceObservation(
                    obs_id=self._next_obs_id("sil", turn),
                    turn=turn,
                    event_index=ev_idx,
                    foe_index=foe_idx,
                    channel="entry_ability",
                    kind="ability",
                    candidates=(ab,),
                    factor=eps,
                    slots=(slot,),
                    was_sticky_tainted=was_sticky,
                    reason=f"{foe.battle_form} entered without announcing {ab}",
                ))

        # 2. Direct contact hit by mine without Rocky Helmet / Rough Skin (requires positive mine HP continuity)
        for ev_idx, mine_slot, foe_slot, mine_idx, foe_idx, mine_hp_at_hit, target_fainted, was_sticky in mine_contact_hits_on_foe:
            if foe_idx in mine_took_contact_chip_from_foe:
                continue
            foe = self.foe_team[foe_idx]
            mine_mon = self.mine_team[mine_idx]
            if mine_hp_at_hit is None or mine_hp_at_hit <= 0:
                continue
            # Positive HP continuity check: mine HP stayed equal either at the next mine HP event's hpBefore or in endOfTurnHud
            later_mine_evs = [e for e in mine_hp_events_after.get(mine_idx, ()) if e[0] > ev_idx]
            positive_cont = False
            if later_mine_evs:
                nxt_before = later_mine_evs[0][1]
                if nxt_before.kind == "exact" and nxt_before.current == mine_hp_at_hit:
                    positive_cont = True
            else:
                sh_m = hud_by_slot.get(mine_slot)
                if sh_m and sh_m.get("hp") is not None:
                    hud_m_hp = parse_hp_reading(sh_m["hp"])
                    if hud_m_hp.kind == "exact" and hud_m_hp.current == mine_hp_at_hit:
                        positive_cont = True
            if not positive_cont:
                continue

            if (
                not self.magic_room
                and foe.confirmed_item is None
                and not foe.item_consumed
                and not foe.item_knocked_off
                and not foe.item_swapped
                and self.mechanics.contact_damage_items
            ):
                rh_cands = tuple(sorted(self.mechanics.contact_damage_items))
                bundle.silent_evidences.append(SilentEvidenceObservation(
                    obs_id=self._next_obs_id("sil", turn),
                    turn=turn,
                    event_index=ev_idx,
                    foe_index=foe_idx,
                    channel="contact_no_helmet",
                    kind="item",
                    candidates=rh_cands,
                    factor=0.10,
                    slots=(mine_slot, foe_slot),
                    was_sticky_tainted=was_sticky,
                    reason=f"Contact move into {foe.battle_form} left {mine_mon.battle_form} HP unchanged",
                ))
            if foe.confirmed_ability is None:
                fact = self.dex.pokemon(foe.battle_form)
                legal_abs = set(fact.abilities) if fact else set()
                # Aftermath only triggers when defender faints; Rough Skin / Iron Barbs trigger on any contact hit
                c_abs = sorted(
                    ab for ab in (legal_abs & self.mechanics.contact_damage_abilities)
                    if ab != "Aftermath" or target_fainted
                )
                if c_abs and len(legal_abs) > len(c_abs):
                    bundle.silent_evidences.append(SilentEvidenceObservation(
                        obs_id=self._next_obs_id("sil", turn),
                        turn=turn,
                        event_index=ev_idx,
                        foe_index=foe_idx,
                        channel="contact_no_helmet",
                        kind="ability",
                        candidates=tuple(c_abs),
                        factor=0.10,
                        slots=(mine_slot, foe_slot),
                        was_sticky_tainted=was_sticky,
                        reason=f"Contact move into {foe.battle_form} triggered no contact-damage ability",
                    ))

        # 3. Direct damaging attack by foe without Life Orb recoil (requires positive foe HP continuity)
        if not self.magic_room and self.dex.item("Life Orb") is not None:
            for ev_idx, foe_slot, foe_idx, move_canon, foe_hp_at_hit, was_sticky in foe_direct_hits_on_mine:
                if foe_idx in foe_life_orb_triggered:
                    continue
                foe = self.foe_team[foe_idx]
                if (
                    foe.confirmed_item is not None
                    or foe.item_consumed
                    or foe.item_knocked_off
                    or foe.item_swapped
                    or foe.fainted
                    or foe_hp_at_hit.percent is None
                ):
                    continue
                fact = self.dex.pokemon(foe.battle_form)
                legal_abs = set(fact.abilities) if fact else set()
                if "Magic Guard" in legal_abs and "Magic Guard" not in foe.excluded_abilities:
                    continue
                mv_info = self.mechanics.move_info(move_canon)
                if (
                    "Sheer Force" in legal_abs
                    and "Sheer Force" not in foe.excluded_abilities
                    and (mv_info.get("secondaries") or mv_info.get("statuses"))
                ):
                    continue
                # Positive HP continuity check on foe after attacking
                later_f_evs = [e for e in foe_hp_events_after.get(foe_idx, ()) if e[0] > ev_idx]
                positive_cont = False
                if later_f_evs:
                    nxt_b = later_f_evs[0][1]
                    if (
                        nxt_b.percent is not None
                        and abs(nxt_b.percent - foe_hp_at_hit.percent) <= max(nxt_b.tolerance, foe_hp_at_hit.tolerance)
                    ):
                        positive_cont = True
                else:
                    sh_f = hud_by_slot.get(foe_slot)
                    if sh_f and sh_f.get("hp") is not None and not sh_f.get("fainted"):
                        hud_f_hp = parse_hp_reading(sh_f["hp"])
                        if (
                            hud_f_hp.percent is not None
                            and abs(hud_f_hp.percent - foe_hp_at_hit.percent) <= max(hud_f_hp.tolerance, foe_hp_at_hit.tolerance)
                        ):
                            positive_cont = True
                if positive_cont:
                    bundle.silent_evidences.append(SilentEvidenceObservation(
                        obs_id=self._next_obs_id("sil", turn),
                        turn=turn,
                        event_index=ev_idx,
                        foe_index=foe_idx,
                        channel="direct_hit_no_life_orb",
                        kind="item",
                        candidates=("Life Orb",),
                        factor=0.10,
                        slots=(foe_slot,),
                        was_sticky_tainted=was_sticky,
                        reason=f"{foe.battle_form} landed {move_canon} with continuous unchanged HP (no Life Orb chip)",
                    ))

        # 4. Damaged foe at end of turn with positive unchanged HUD HP and no cancelling residual -> soft no Leftovers
        if not self.magic_room and self.dex.item("Leftovers") is not None and hud_by_slot:
            for slot, sh in hud_by_slot.items():
                if slot_side(slot) != "foe" or sh.get("fainted") or sh.get("hp") is None:
                    continue
                foe = self._active_member(slot)
                if (
                    foe is None
                    or foe.fainted
                    or foe.confirmed_item is not None
                    or foe.item_consumed
                    or foe.item_knocked_off
                    or foe.item_swapped
                    or foe.index in foe_eot_hp_events
                ):
                    continue
                cur_r = foe.hp_reading
                hud_hp = parse_hp_reading(sh["hp"])
                if (
                    cur_r.percent is None
                    or hud_hp.percent is None
                    or cur_r.percent >= 100
                    or cur_r.percent <= 0
                ):
                    continue
                if abs(hud_hp.percent - cur_r.percent) > max(hud_hp.tolerance, cur_r.tolerance):
                    continue
                # Guard against cancelling EoT residuals (+1/16 vs -1/16)
                if (
                    self.weather == "Sand"
                    or self.terrain == "Grassy"
                    or foe.status in ("Burned", "Poisoned", "Badly Poisoned")
                    or foe.volatiles.get("leech_seed")
                    or foe.volatiles.get("leechseed")
                    or foe.volatiles.get("salt_cure")
                    or foe.volatiles.get("saltcure")
                    or foe.volatiles.get("curse")
                ):
                    continue
                bundle.silent_evidences.append(SilentEvidenceObservation(
                    obs_id=self._next_obs_id("sil", turn),
                    turn=turn,
                    event_index=None,
                    foe_index=foe.index,
                    channel="eot_no_leftovers",
                    kind="item",
                    candidates=("Leftovers",),
                    factor=0.12,
                    slots=(slot,),
                    was_sticky_tainted=foe.sticky_tainted,
                    reason=f"Damaged {foe.battle_form} ({cur_r.percent}%) ended turn unchanged on HUD without Leftovers",
                ))

        # 5. Opposing stat drop on foe without Defiant / Competitive / Contrary trigger
        seen_drop_foes: set[int] = set()
        for ev_idx, slot, foe_idx, was_sticky in foe_stat_drops_this_turn:
            if foe_idx in seen_drop_foes or foe_idx in foe_positive_boost_this_turn:
                continue
            seen_drop_foes.add(foe_idx)
            foe = self.foe_team[foe_idx]
            if foe.confirmed_ability is not None or foe.fainted:
                continue
            fact = self.dex.pokemon(foe.battle_form)
            legal_abs = set(fact.abilities) if fact else set()
            reactive = sorted(legal_abs & _STAT_DROP_REACTIVE_ABILITIES)
            if reactive and len(legal_abs) > len(reactive):
                bundle.silent_evidences.append(SilentEvidenceObservation(
                    obs_id=self._next_obs_id("sil", turn),
                    turn=turn,
                    event_index=ev_idx,
                    foe_index=foe_idx,
                    channel="stat_drop_no_defiant",
                    kind="ability",
                    candidates=tuple(reactive),
                    factor=0.08,
                    slots=(slot,),
                    was_sticky_tainted=was_sticky,
                    reason=f"{foe.battle_form} suffered stat drop without triggering {'/'.join(reactive)}",
                ))

    def _verify_end_of_turn_hud(self, hud: dict[str, Any], bundle: TurnEvidenceBundle) -> None:
        if hud.get("weather") is not None and hud["weather"] != self.weather:
            bundle.warnings.append(f"HUD mismatch: weather expected {self.weather!r}, HUD shows {hud['weather']!r}.")
            self.weather = str(hud["weather"])
            if not self.weather:
                self.weather_turns = self.weather_total = self.weather_age = 0
        if hud.get("terrain") is not None and hud["terrain"] != self.terrain:
            bundle.warnings.append(f"HUD mismatch: terrain expected {self.terrain!r}, HUD shows {hud['terrain']!r}.")
            self.terrain = str(hud["terrain"])
            if not self.terrain:
                self.terrain_turns = self.terrain_total = self.terrain_age = 0
        if hud.get("trickRoom") is not None and bool(hud["trickRoom"]) != self.trick_room:
            bundle.warnings.append(f"HUD mismatch: trickRoom expected {self.trick_room}, HUD shows {hud['trickRoom']}.")
            self.trick_room = bool(hud["trickRoom"])
            if not self.trick_room:
                self.trick_room_turns = self.trick_room_age = 0

        for sh in hud.get("slots") or []:
            slot = sh["slot"]
            side = slot_side(slot)
            member = self._active_member(slot)

            # Species / empty-slot reconciliation (§6.2 Family 3 reconciled_gap)
            if member is None:
                if not sh.get("fainted"):
                    bundle.warnings.append(f"HUD mismatch: slot {slot} is empty in state but occupied in HUD.")
                    if sh.get("species"):
                        cand_m = self._find_member(side, str(sh["species"]))
                        if cand_m is not None and not cand_m.fainted and cand_m.active_slot is None:
                            self._enter_slot(cand_m, slot, turn=self.turn)
                            member = cand_m
                            bundle.reconciled_gaps.append({
                                "type": "reconciled_gap",
                                "slot": slot,
                                "speciesAfter": cand_m.battle_form,
                                "reason": "hud_empty_slot_realigned",
                            })
                if member is None:
                    continue
            elif sh.get("species"):
                hud_sp = self.dex.resolve_canonical("pokemon", str(sh["species"]), fuzzy=True) or str(sh["species"])
                hud_base = self.dex.base_species_of(hud_sp)
                if hud_sp != member.battle_form and hud_base != member.base_species:
                    bundle.warnings.append(
                        f"HUD mismatch on {slot}: expected {member.battle_form}, HUD shows {hud_sp}."
                    )
                    cand_m = self._find_member(side, hud_sp)
                    if cand_m is not None and not cand_m.fainted and (cand_m.active_slot is None or cand_m.active_slot == slot):
                        self._enter_slot(cand_m, slot, turn=self.turn)
                        member = cand_m
                        bundle.reconciled_gaps.append({
                            "type": "reconciled_gap",
                            "slot": slot,
                            "speciesAfter": cand_m.battle_form,
                            "reason": "hud_species_realigned",
                        })

            if sh.get("hp") is not None:
                hud_hp = parse_hp_reading(sh["hp"])
                if member.side == "mine" and hud_hp.kind == "exact" and member.current_hp is not None:
                    if hud_hp.current != member.current_hp:
                        prev_r = member.hp_reading
                        bundle.warnings.append(
                            f"HUD mismatch on {slot} ({member.battle_form}): expected HP {member.current_hp}/{member.max_hp}, HUD shows {hud_hp.current}/{hud_hp.max_hp}."
                        )
                        member.hp_reading = hud_hp
                        member.current_hp = hud_hp.current
                        member.max_hp = hud_hp.max_hp
                        if hud_hp.is_fainted:
                            member.fainted = True
                        bundle.reconciled_gaps.append({
                            "type": "reconciled_gap",
                            "slot": slot,
                            "hpBefore": prev_r.to_dict(),
                            "hpAfter": hud_hp.to_dict(),
                            "reason": "hud_mine_hp_realigned",
                        })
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
                        member.hp_reading = hud_hp
                        if hud_hp.is_fainted:
                            member.fainted = True
                        bundle.reconciled_gaps.append({
                            "type": "reconciled_gap",
                            "slot": slot,
                            "hpBefore": cur_r.to_dict(),
                            "hpAfter": hud_hp.to_dict(),
                            "reason": "hud_foe_hp_realigned",
                        })
                    # Enrich color if HUD provides color and current reading lacked it.
                    elif hud_hp.color and cur_r.color is None and (hud_hp.percent is None or hud_hp.percent == cur_r.percent):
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
                member.status = str(sh["status"])
                if member.status != "Badly Poisoned":
                    member.toxic_counter = 0
                bundle.reconciled_gaps.append({
                    "type": "reconciled_gap",
                    "slot": slot,
                    "statusAfter": member.status,
                    "reason": "hud_status_realigned",
                })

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
