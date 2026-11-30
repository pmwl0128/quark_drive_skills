"""Timeline fusion & turn assembler: raw OCR captions + HUD slot trajectories -> `quark_drive_replay_snapshot.v1`.

Design principles:
  - HUD slots (`mine_a`/`mine_b`, `foe_a`/`foe_b`) are the ground-truth authority for slot
    assignment and exact/percent HP readings (solving doubles send-out caption ordering ambiguity).
  - Turn boundaries are anchored on `command_phase` entries so every turn matches the real
    Pokémon Champions turn cycle (`Turn 0` leads & entry triggers -> `Turn 1..N` actions -> end).
  - Multi-frame OCR jitter is collapsed via caption deduplication, roster-scoped entity locking,
    and known deterministic move side-effects (e.g. Close Combat always drops both Def & SpD by 1
    even if a 2 fps frame missed the first stat word).
  - Emits strictly schema-valid `quark_drive_replay_snapshot.v1` events consumable directly by
    `/api/replay/v1/sessions/import`, `/turn`, or `ReplaySession`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..replay.mechanics import DexMechanics, get_dex_mechanics
from .dex_lookup import VideoDex
from .grammar_zh import ParsedCaption, parse_caption_zh, parse_popup_zh, parse_top_field_banner
from .types import FormatId, HudSlotReading, HudSnapshot, PreviewInfo

# Deterministic move self-stat drops/boosts that guard against partial OCR reads on 2-stat captions
_SELF_STAT_FALLBACK: dict[str, dict[str, int]] = {
    "Close Combat": {"def": -1, "spd": -1},
    "Dragon Ascent": {"def": -1, "spd": -1},
    "Armor Cannon": {"def": -1, "spd": -1},
    "Headlong Rush": {"def": -1, "spd": -1},
    "Make It Rain": {"spa": -1},
    "Draco Meteor": {"spa": -2},
    "Leaf Storm": {"spa": -2},
    "Overheat": {"spa": -2},
    "Superpower": {"atk": -1, "def": -1},
    "Swords Dance": {"atk": 2},
    "Nasty Plot": {"spa": 2},
    "Dragon Dance": {"atk": 1, "spe": 1},
    "Calm Mind": {"spa": 1, "spd": 1},
    "Bulk Up": {"atk": 1, "def": 1},
}

_ROTOM_SIGNATURE_MOVES: dict[str, str] = {
    "Overheat": "Rotom-Heat",
    "Hydro Pump": "Rotom-Wash",
    "Leaf Storm": "Rotom-Mow",
    "Blizzard": "Rotom-Frost",
    "Air Slash": "Rotom-Fan",
}

# Spread moves that legitimately hit allies as well as opponents in Doubles
_ALLY_HIT_SPREAD_MOVES: set[str] = {
    "Earthquake", "Surf", "Discharge", "Lava Plume", "Sludge Wave",
    "Bulldoze", "Magnitude", "Petal Blizzard", "Explosion", "Self-Destruct",
    "Misty Explosion", "Parabolic Charge", "Sparkling Aria", "Boomburst", "Brutal Swing",
}

# In-battle non-Mega form transformations recognizable from HUD menu sprites
_BATTLE_TRANSFORMATION_FORMS: frozenset[str] = frozenset({
    "Aegislash-Blade",
    "Aegislash-Shield",
    "Morpeko-Hangry",
    "Palafin-Hero",
})

# Top-banner max_turns == 8 deterministic extending items
_EXTENDED_DURATION_ITEM: dict[tuple[str, str], str] = {
    ("side_condition", "aurora_veil"): "Light Clay",
    ("side_condition", "reflect"): "Light Clay",
    ("side_condition", "light_screen"): "Light Clay",
    ("weather", "Sun"): "Heat Rock",
    ("weather", "Rain"): "Damp Rock",
    ("weather", "Sand"): "Smooth Rock",
    ("weather", "Snow"): "Icy Rock",
    ("terrain", "Electric"): "Terrain Extender",
    ("terrain", "Grassy"): "Terrain Extender",
    ("terrain", "Psychic"): "Terrain Extender",
    ("terrain", "Misty"): "Terrain Extender",
}

_WEATHER_SETTING_MOVES: dict[str, str] = {
    "Sunny Day": "Sun",
    "Rain Dance": "Rain",
    "Sandstorm": "Sand",
    "Snowscape": "Snow",
    "Chilly Reception": "Snow",
}

_TERRAIN_SETTING_MOVES: dict[str, str] = {
    "Electric Terrain": "Electric",
    "Grassy Terrain": "Grassy",
    "Psychic Terrain": "Psychic",
    "Misty Terrain": "Misty",
}

# Status moves targeting opponents or opponent's side that trigger Pressure (+1 extra PP)
_PRESSURE_OPPONENT_STATUS_MOVES: frozenset[str] = frozenset({
    "Will-O-Wisp", "Thunder Wave", "Toxic", "Glare", "Spore", "Sleep Powder",
    "Hypnosis", "Yawn", "Dark Void", "Sing", "Stun Spore", "Poison Powder",
    "Taunt", "Encore", "Disable", "Torment", "Parting Shot", "Charm",
    "Fake Tears", "Scary Face", "Feather Dance", "Eerie Impulse", "Baby-Doll Eyes",
    "Leech Seed", "Trick", "Switcheroo", "Roar", "Whirlwind",
    "Stealth Rock", "Spikes", "Toxic Spikes", "Sticky Web", "Swagger", "Flatter",
    "Confuse Ray", "Supersonic", "Sweet Kiss", "Metal Sound", "Tickle",
    "Growl", "Leer", "Tail Whip", "String Shot", "Sand Attack", "Smokescreen",
    "Soak", "Worry Seed", "Simple Beam", "Entrainment", "Skill Swap", "Pain Split",
    "Heal Block", "Embargo", "Foresight", "Odor Sleuth", "Miracle Eye", "Gastro Acid",
    "Memento", "Strength Sap", "Heart Swap", "Guard Split", "Power Split",
    "Captivate", "Venom Drench", "Tearful Look", "Noble Roar", "Play Nice",
    "Confide", "Kinesis", "Flash", "Attract", "Nightmare", "Spite", "Grudge",
})


@dataclass
class RawTimelineRecord:
    timestamp: float
    kind: Literal["caption", "popup", "hud_stable", "hud_popup", "cmd_enter", "top_banner"]
    text: str = ""
    side_hint: Literal["mine", "foe"] | None = None
    slot_reading: HudSlotReading | None = None
    hud: HudSnapshot | None = None
    icon_species: str | None = None
    icon_item: str | None = None


@dataclass
class _SlotTracker:
    slot: str
    side: Literal["mine", "foe"]
    species: str | None = None
    battle_form: str | None = None
    mega_evolved: bool = False
    hp: dict[str, Any] | None = None
    status: str = "Healthy"
    fainted: bool = False


class TurnAssembler:
    """Stateful assembler converting raw video timeline records into `quark_drive_replay_snapshot.v1`."""

    def __init__(
        self,
        *,
        fmt: FormatId,
        mine_team: list[dict[str, Any]],
        preview: PreviewInfo,
        dex: VideoDex,
    ) -> None:
        self.fmt = fmt
        self.dex = dex
        self.mechanics: DexMechanics = get_dex_mechanics()
        self.preview = preview
        self.mine_team = mine_team
        self.mine_roster: list[str] = [
            dex.resolve_pokemon(str(m.get("species", ""))) or str(m.get("species", ""))
            for m in mine_team
        ]
        self.mine_by_species: dict[str, dict[str, Any]] = {
            sp: m for sp, m in zip(self.mine_roster, mine_team)
        }
        self.mine_max_hp: dict[str, int] = {}
        for sp, m in self.mine_by_species.items():
            hp_sp = int((m.get("spread") or {}).get("hp", 0))
            mhp = dex.max_hp_of(sp, hp_sp)
            if mhp:
                self.mine_max_hp[sp] = mhp

        self.foe_roster: list[str] = list(dict.fromkeys(preview.foe_preview))
        self.foe_strict: bool = (
            preview.foe_preview_source == "deterministic" and len(self.foe_roster) == 6
        )
        self.observed_foe_species: list[str] = []
        self.foe_nicknames: dict[str, str] = {}
        self.inferred_lead_foe: dict[str, str] = {}
        self.active_terrain: str | None = None
        self.terrain_turns_left: int = 0
        self.active_weather: str | None = None
        self.weather_turns_left: int = 0
        self.active_gravity: bool = False
        self.weather_suppressed_slot: str | None = None
        self.active_side_hazards: dict[str, set[str]] = {"mine": set(), "foe": set()}
        self.active_side_screens: dict[str, set[str]] = {"mine": set(), "foe": set()}
        self.active_side_misc: dict[str, set[str]] = {"mine": set(), "foe": set()}
        self.slot_volatiles: dict[str, set[str]] = {}
        self.slot_toxic_stage: dict[str, int] = {}
        self.slot_known_ability: dict[str, str] = {}
        self.slot_known_item: dict[str, str] = {}
        self.member_known_ability: dict[tuple[str, str], str] = {}
        self.member_known_item: dict[tuple[str, str], str] = {}
        self.member_item_gone: set[tuple[str, str]] = set()
        self.pending_yawn_slots: dict[str, int] = {}
        for sp, m in self.mine_by_species.items():
            ab_m = self.dex.resolve_ability(str(m.get("ability") or ""))
            if ab_m:
                self.member_known_ability[("mine", sp)] = ab_m
            it_m = self.dex.resolve_item(str(m.get("item") or ""))
            if it_m:
                self.member_known_item[("mine", sp)] = it_m
        self.ignore_names: set[str] = set()
        if preview.mine_trainer_name and len(preview.mine_trainer_name.strip()) >= 2:
            self.ignore_names.add(preview.mine_trainer_name.strip())
        self.nicknames: dict[str, str] = dict(preview.mine_nicknames)
        for sp in self.mine_roster:
            self.nicknames.setdefault(dex.base_zh_label(sp), sp)

        self.mine_slots: list[str] = ["mine_a"] if fmt == "single" else ["mine_a", "mine_b"]
        self.foe_slots: list[str] = ["foe_a"] if fmt == "single" else ["foe_a", "foe_b"]
        self.slots: dict[str, _SlotTracker] = {
            s: _SlotTracker(slot=s, side="mine" if s.startswith("mine_") else "foe")
            for s in (*self.mine_slots, *self.foe_slots)
        }
        # Persisted per-species HP & mega state across switches
        self.mine_member_hp: dict[str, dict[str, Any]] = {
            sp: {"kind": "exact", "current": self.mine_max_hp[sp], "max": self.mine_max_hp[sp]}
            for sp in self.mine_roster
            if sp in self.mine_max_hp
        }
        self.foe_member_hp: dict[str, dict[str, Any]] = {}
        self.member_mega_form: dict[tuple[str, str], str] = {}
        self.member_battle_form: dict[tuple[str, str], str] = {}
        self.member_status: dict[tuple[str, str], str] = {}
        self.mega_used_by_side: dict[str, bool] = {"mine": False, "foe": False}
        # Condition setter provenance for /8 extended-duration item inference
        self._weather_setter: tuple[Literal["mine", "foe"], str] | None = None
        self._terrain_setter: tuple[Literal["mine", "foe"], str] | None = None
        self._screen_setters: dict[str, dict[Literal["mine", "foe"], str]] = {
            "aurora_veil": {},
            "reflect": {},
            "light_screen": {},
        }
        self._revealed_ext_items: set[tuple[str, str, str]] = set()
        self._pending_ext_items: dict[tuple[str, str], str] = {}
        # HUD Pokéball alive counter & mine 4-move submenu PP state across turns
        self._prev_balls_alive: dict[str, int | None] = {"mine": None, "foe": None}
        self._mine_last_pp: dict[str, list[tuple[int, int] | None]] = {}
        self._mine_pp_unaligned: set[str] = set()
        self._mine_pp_dirty: set[str] = set()
        self._revealed_pressure_foes: set[str] = set()

        self.turns: list[dict[str, Any]] = []
        self.turn_timestamps: list[dict[str, Any]] = []
        self.unparsed_messages: list[dict[str, Any]] = []
        self.warnings: list[str] = list(preview.warnings)
        self.winner: Literal["mine", "foe", "tie", "unknown"] = "unknown"

    def _ensure_foe_in_roster(self, species: str, *, observed: bool = True) -> str:
        if not species:
            return ""
        p = self.dex.pokemon.get(species)
        base = p.base_species if p else species
        # Avoid appending generic base form (e.g. `Rotom`, `Ninetales`, `Samurott`) when a specific
        # appliance/regional form (`Rotom-Heat`, `Ninetales-Alola`, `Samurott-Hisui`) is already in `foe_roster`.
        if base not in self.foe_roster:
            for existing in self.foe_roster:
                if existing.startswith(f"{base}-"):
                    base = existing
                    break
        if self.foe_strict and base not in self.foe_roster:
            # Deterministic 6-species preview is authoritative: never let noisy OCR inject a 7th species
            # unless refining generic `Rotom` -> `Rotom-*` appliance form.
            if base.startswith("Rotom-") and "Rotom" in self.foe_roster:
                self._upgrade_foe_species("Rotom", base)
                return base
            return ""
        if observed and base not in self.observed_foe_species:
            self.observed_foe_species.append(base)
        if base not in self.foe_roster:
            self.foe_roster.append(base)
        return base

    def _reconcile_foe_preview(self) -> list[str]:
        """Reconcile VLM/preview candidates with actually observed opponent species (cap at 6).

        Every opponent species directly seen on the battle HUD or captions is guaranteed to appear
        in the final `foePreview`. If VLM misidentified an unseen slot (e.g. Furfrou vs Lopunny),
        prefer replacing an unobserved VLM slot sharing the same type(s) before trimming the tail.
        """
        roster = list(dict.fromkeys(self.foe_roster))
        if len(roster) <= 6:
            return roster
        obs_set = set(self.observed_foe_species)
        # Keep the initial preview slots up to 6, replacing unobserved entries for any extra observed species
        base_six = roster[:6]
        extras = [sp for sp in self.observed_foe_species if sp not in base_six]
        for extra in extras:
            ep = self.dex.pokemon.get(extra)
            ep_types = set(ep.types) if ep else set()
            # Pick best unobserved slot to replace (preferring shared type overlap, e.g., Normal -> Normal)
            replace_idx: int | None = None
            best_score = -1
            for idx, cand in enumerate(base_six):
                if cand in obs_set:
                    continue
                cp = self.dex.pokemon.get(cand)
                cp_types = set(cp.types) if cp else set()
                overlap = len(ep_types & cp_types)
                exact_types = 2 if (ep_types and ep_types == cp_types) else 0
                score = exact_types * 10 + overlap * 3
                if score > best_score:
                    best_score = score
                    replace_idx = idx
            if replace_idx is not None:
                base_six[replace_idx] = extra
        return base_six[:6]

    def _slot_of(self, side: Literal["mine", "foe"], species: str | None) -> str | None:
        if not species:
            return None
        cand_slots = self.mine_slots if side == "mine" else self.foe_slots
        p = self.dex.pokemon.get(species)
        base = p.base_species if p else species
        for s in cand_slots:
            tr = self.slots[s]
            if tr.species == species or tr.species == base or tr.battle_form == species:
                return s
        return None

    def _resolve_hud_species(self, sr: HudSlotReading) -> str | None:
        if sr.canonical_species:
            sp = sr.canonical_species
            if sr.side == "foe":
                sp = self._ensure_foe_in_roster(sp) or sp
            return sp
        if not sr.raw_name:
            # For mine side, exact maxHP uniquely identifies most team members even if OCR missed the name!
            if sr.side == "mine" and sr.hp_max is not None:
                hits = [sp for sp, mhp in self.mine_max_hp.items() if mhp == sr.hp_max]
                if len(hits) == 1:
                    return hits[0]
            return None
        if sr.side == "mine":
            sp = self.dex.resolve_pokemon(sr.raw_name, roster=self.mine_roster, nicknames=self.nicknames, min_fuzzy=0.60)
            if sp:
                return sp
            if sr.hp_max is not None:
                hits = [k for k, mhp in self.mine_max_hp.items() if mhp == sr.hp_max]
                if len(hits) == 1:
                    return hits[0]
            return None
        sp = self.dex.resolve_pokemon(
            sr.raw_name,
            roster=self.foe_roster or None,
            nicknames=self.foe_nicknames or None,
            min_fuzzy=0.62,
            strict_roster=self.foe_strict,
        )
        if sp:
            sp = self._ensure_foe_in_roster(sp) or None
        return sp

    def _upgrade_foe_species(self, old_sp: str, new_sp: str) -> None:
        """Refine a generic opponent species (e.g. base `Rotom` -> `Rotom-Heat`) across rosters & nicknames."""
        if not old_sp or not new_sp or old_sp == new_sp:
            return
        self.foe_roster = [new_sp if x == old_sp else x for x in self.foe_roster]
        if new_sp not in self.foe_roster:
            self.foe_roster.append(new_sp)
        self.observed_foe_species = [new_sp if x == old_sp else x for x in self.observed_foe_species]
        if new_sp not in self.observed_foe_species:
            self.observed_foe_species.append(new_sp)
        for k, v in list(self.foe_nicknames.items()):
            if v == old_sp:
                self.foe_nicknames[k] = new_sp
        self.foe_nicknames.setdefault(self.dex.base_zh_label(old_sp), new_sp)
        self.foe_nicknames[old_sp] = new_sp

    def _prepass_deduce_foes(
        self,
        slices: list[dict[str, Any]],
        t0_end_hud: HudSnapshot | None,
    ) -> None:
        """Deduce opponent custom nicknames, Rotom appliance forms, and Katakana leads before Pass 4."""
        # Step A: Bind opponent nicknames from Mega Stones / Mega transformations, and upgrade Rotom forms
        for sl in slices:
            for rec in sl["records"]:
                if rec.kind != "caption":
                    continue
                p = parse_caption_zh(
                    rec.text,
                    dex=self.dex,
                    mine_roster=self.mine_roster,
                    foe_roster=self.foe_roster,
                    nicknames=self.nicknames,
                    foe_nicknames=self.foe_nicknames,
                    ignore_names=self.ignore_names,
                    foe_strict=self.foe_strict,
                )
                if p is None or p.side != "foe":
                    continue
                if p.kind in ("mega_react", "mega") and p.mega_form:
                    mf = self.dex.pokemon.get(p.mega_form)
                    if mf:
                        base = mf.base_species
                        # Guard: when deterministic preview already locked the 6 opponent species, never
                        # let a misread prefix on our own Mega reaction inject a mine species into foe_roster!
                        if self.preview.foe_preview_source == "deterministic" and base not in self.foe_roster and not any(
                            x.startswith(f"{base}-") for x in self.foe_roster
                        ):
                            continue
                        self._ensure_foe_in_roster(base)
                        raw_a = str(p.extra.get("rawActor") or "").strip()
                        if raw_a:
                            self.foe_nicknames[raw_a] = base
                elif p.kind == "move" and p.move in _ROTOM_SIGNATURE_MOVES:
                    if p.actor == "Rotom" or (p.extra.get("rawActor") in ("洛托姆", "Rotom")):
                        self._upgrade_foe_species("Rotom", _ROTOM_SIGNATURE_MOVES[p.move])

        # Step B: Collect moves per unresolved non-empty foe nickname & per anonymous Katakana lead slot
        moves_by_raw: dict[str, set[str]] = {}
        anon_lead_slots: list[str] = []
        named_foe_species: set[str] = set()
        if t0_end_hud is not None:
            for s in self.foe_slots:
                sr = t0_end_hud.slots.get(s)
                if sr and sr.present:
                    sp = self._resolve_hud_species(sr)
                    if sp:
                        named_foe_species.add(sp)
                    else:
                        anon_lead_slots.append(s)

        # Also harvest all explicitly named foe species appearing in later HUDs or captions
        for sl in slices:
            for h in (sl.get("start_hud"), sl.get("end_hud")):
                if h is None:
                    continue
                for s in self.foe_slots:
                    sr = h.slots.get(s)
                    if sr and sr.present:
                        sp = self._resolve_hud_species(sr)
                        if sp:
                            named_foe_species.add(sp)

        slot_still_anon: dict[str, bool] = {s: True for s in anon_lead_slots}
        slot_direct_moves: dict[str, set[str]] = {s: set() for s in anon_lead_slots}
        shared_anon_moves: set[str] = set()

        for sl in slices:
            # Check whether start_hud already shows a named replacement in any anonymous slot
            sh = sl.get("start_hud")
            if sh is not None:
                for s in anon_lead_slots:
                    sr = sh.slots.get(s)
                    if sr and sr.present and self._resolve_hud_species(sr):
                        slot_still_anon[s] = False
            active_anons = [s for s in anon_lead_slots if slot_still_anon.get(s)]
            for rec in sl["records"]:
                if rec.kind != "caption":
                    continue
                p = parse_caption_zh(
                    rec.text,
                    dex=self.dex,
                    mine_roster=self.mine_roster,
                    foe_roster=self.foe_roster,
                    nicknames=self.nicknames,
                    foe_nicknames=self.foe_nicknames,
                    ignore_names=self.ignore_names,
                    foe_strict=self.foe_strict,
                )
                if p is None or p.side != "foe":
                    continue
                if p.kind == "faint" and p.actor is None and len(active_anons) >= 2:
                    eh = sl.get("end_hud")
                    if eh is not None:
                        replaced_here = [
                            s for s in active_anons
                            if eh.slots.get(s) and eh.slots[s].present and self._resolve_hud_species(eh.slots[s])
                        ]
                        if len(replaced_here) == 1:
                            slot_still_anon[replaced_here[0]] = False
                            active_anons = [s for s in anon_lead_slots if slot_still_anon.get(s)]
                elif p.kind == "send_out" and p.actors:
                    for sp in p.actors:
                        named_foe_species.add(sp)
                        # If a named replacement just entered mid-turn, check end_hud to mark that slot replaced
                        eh = sl.get("end_hud")
                        if eh is not None:
                            for s in anon_lead_slots:
                                esr = eh.slots.get(s)
                                if esr and esr.present and self._resolve_hud_species(esr) == sp:
                                    slot_still_anon[s] = False
                    active_anons = [s for s in anon_lead_slots if slot_still_anon.get(s)]
                elif p.kind == "move" and p.actor is None and p.move:
                    raw_a = str(p.extra.get("rawActor") or "").strip()
                    if len(raw_a) >= 3:
                        moves_by_raw.setdefault(raw_a, set()).add(p.move)
                    if len(active_anons) == 1:
                        slot_direct_moves[active_anons[0]].add(p.move)
                    elif len(active_anons) >= 2:
                        shared_anon_moves.add(p.move)

        # Resolve any non-empty unresolved nicknames from their moves
        bound_species: set[str] = set(named_foe_species) | set(self.foe_nicknames.values())
        for raw_a, mvs in moves_by_raw.items():
            cands = self.dex.infer_species_from_moves(
                mvs, roster=self.foe_roster, exclude=bound_species, strict_roster=self.foe_strict
            )
            if cands:
                sp = cands[0]
                self.foe_nicknames[raw_a] = sp
                bound_species.add(sp)
                self._ensure_foe_in_roster(sp)

        # Resolve anonymous Katakana lead slots (slots with directly attributed moves first, then shared moves)
        for s in sorted(anon_lead_slots, key=lambda k: -len(slot_direct_moves.get(k, ()))):
            mvs = slot_direct_moves.get(s) or set()
            if not mvs:
                continue
            cands = self.dex.infer_species_from_moves(
                mvs, roster=self.foe_roster, exclude=bound_species, strict_roster=self.foe_strict
            )
            if cands:
                sp = cands[0]
                self.inferred_lead_foe[s] = sp
                bound_species.add(sp)
                self._ensure_foe_in_roster(sp)

        # Attribute remaining shared Turn 1 moves not explained by already-inferred lead slot(s)
        remaining_slots = [s for s in anon_lead_slots if s not in self.inferred_lead_foe]
        if len(remaining_slots) == 1 and shared_anon_moves:
            explained = set()
            for sp in self.inferred_lead_foe.values():
                for mv in shared_anon_moves:
                    if self.dex.can_learn(sp, mv):
                        explained.add(mv)
            leftover = shared_anon_moves - explained
            use_mvs = leftover or shared_anon_moves
            cands = self.dex.infer_species_from_moves(
                use_mvs, roster=self.foe_roster, exclude=bound_species, strict_roster=self.foe_strict
            )
            if cands:
                sp = cands[0]
                self.inferred_lead_foe[remaining_slots[0]] = sp
                bound_species.add(sp)
                self._ensure_foe_in_roster(sp)

    def _pick_free_slot(self, side: Literal["mine", "foe"], preferred_hint: str | None = None) -> str:
        cand_slots = self.mine_slots if side == "mine" else self.foe_slots
        if preferred_hint and preferred_hint in cand_slots:
            return preferred_hint
        for s in cand_slots:
            if self.slots[s].species is None or self.slots[s].fainted:
                return s
        return cand_slots[0]

    def _update_slot_occupancy(self, slot: str, species: str, hp: dict[str, Any] | None = None) -> None:
        tr = self.slots[slot]
        if tr.species and tr.species != species:
            self.slot_volatiles.pop(slot, None)
            self.slot_toxic_stage.pop(slot, None)
            self.pending_yawn_slots.pop(slot, None)
            if self.weather_suppressed_slot == slot:
                self.weather_suppressed_slot = None
        tr.species = species
        mega_f = self.member_mega_form.get((tr.side, species))
        if mega_f:
            tr.battle_form = mega_f
            tr.mega_evolved = True
        else:
            tr.battle_form = self.member_battle_form.get((tr.side, species), species)
            tr.mega_evolved = False
        tr.status = self.member_status.get((tr.side, species), "Healthy")
        tr.fainted = False
        if tr.status == "Badly Poisoned":
            self.slot_toxic_stage[slot] = 1
        else:
            self.slot_toxic_stage.pop(slot, None)
        known_ab = self.member_known_ability.get((tr.side, species))
        if not known_ab:
            pf = self.dex.pokemon.get(tr.battle_form or species)
            if pf and len(pf.abilities) == 1:
                known_ab = pf.abilities[0]
        if known_ab:
            self.slot_known_ability[slot] = known_ab
        else:
            self.slot_known_ability.pop(slot, None)
        known_it = None if (tr.side, species) in self.member_item_gone else self.member_known_item.get((tr.side, species))
        if known_it:
            self.slot_known_item[slot] = known_it
        else:
            self.slot_known_item.pop(slot, None)
        if hp is not None:
            tr.hp = hp
        elif tr.side == "mine" and species in self.mine_member_hp:
            tr.hp = dict(self.mine_member_hp[species])
        elif tr.side == "foe":
            tr.hp = dict(self.foe_member_hp.get(species, {"kind": "percent", "percent": 100, "color": "green"}))

    def _record_known_item(
        self,
        side: Literal["mine", "foe"],
        slot: str | None,
        item: str,
        *,
        consumed: bool = False,
    ) -> None:
        tr = self.slots.get(slot) if slot else None
        sp = tr.species if tr else None
        if sp:
            self.member_known_item[(side, sp)] = item
            if consumed:
                self.member_item_gone.add((side, sp))
                if slot:
                    self.slot_known_item.pop(slot, None)
            elif slot:
                self.slot_known_item[slot] = item
        elif slot:
            if consumed:
                self.slot_known_item.pop(slot, None)
            else:
                self.slot_known_item[slot] = item

    def _swap_same_side_slot_trackers(self, sa: str, sb: str) -> None:
        """Atomically swap all per-slot trackers between two same-side doubles slots."""
        self.slots[sa], self.slots[sb] = self.slots[sb], self.slots[sa]
        self.slots[sa].slot, self.slots[sb].slot = sa, sb
        for mapping in (
            self.slot_volatiles,
            self.slot_toxic_stage,
            self.slot_known_ability,
            self.slot_known_item,
            self.pending_yawn_slots,
        ):
            has_a, has_b = sa in mapping, sb in mapping
            va = mapping.pop(sa, None)
            vb = mapping.pop(sb, None)
            if has_b:
                mapping[sa] = vb  # type: ignore[assignment]
            if has_a:
                mapping[sb] = va  # type: ignore[assignment]
        if self.weather_suppressed_slot == sa:
            self.weather_suppressed_slot = sb
        elif self.weather_suppressed_slot == sb:
            self.weather_suppressed_slot = sa

    def _infer_known_heal(
        self,
        slot: str,
        before: dict[str, Any],
        after: dict[str, Any],
        *,
        events: list[dict[str, Any]],
        emitted_items_turn: set[tuple[str, str]],
        switched_in_this_turn: set[str],
        current_move_actor_slot: str | None = None,
        current_move_name: str | None = None,
    ) -> tuple[str, str, str] | None:
        """Bind a positive HP delta to a confirmed item/ability/terrain (never guesses unrevealed foe items)."""
        tr = self.slots.get(slot)
        if tr is None or not tr.species:
            return None
        sp = tr.species
        side: Literal["mine", "foe"] = tr.side  # type: ignore[assignment]
        known_ab = self.slot_known_ability.get(slot) or self.member_known_ability.get((side, sp)) or ""
        known_it = (
            None
            if (side, sp) in self.member_item_gone
            else (self.slot_known_item.get(slot) or self.member_known_item.get((side, sp)))
        )

        # 1. Regenerator (+1/3) on switch-in
        if slot in switched_in_this_turn:
            already_rg = any(
                e.get("type") == "heal" and e.get("targetSlot") == slot and e.get("sourceName") == "Regenerator"
                for e in events
            )
            if not already_rg:
                pf_rg = self.dex.pokemon.get(tr.battle_form or sp)
                can_rg = (
                    known_ab == "Regenerator"
                    if side == "mine"
                    else (
                        bool(pf_rg and "Regenerator" in pf_rg.abilities)
                        and (not known_ab or known_ab == "Regenerator")
                    )
                )
                if can_rg and self._hp_step_matches(slot, before, after, 1, 3, +1):
                    return ("ability", "Regenerator", "entry")

        # 2. Known Sitrus Berry (+1/4 when <= 50% HP) -> also emits consume item_trigger!
        if known_it == "Sitrus Berry":
            below_half = False
            if before.get("kind") == "exact":
                b_cur = int(before["current"])
                mhp = int(before["max"])
                below_half = 0 < b_cur <= mhp // 2
            elif before.get("kind") == "percent":
                bp = before.get("percent")
                below_half = bp is not None and 0 < int(bp) <= 50
            if below_half and self._hp_step_matches(slot, before, after, 1, 4, +1):
                self._record_known_item(side, slot, "Sitrus Berry", consumed=True)
                if (slot, "Sitrus Berry") not in emitted_items_turn:
                    emitted_items_turn.add((slot, "Sitrus Berry"))
                    events.append({
                        "type": "item_trigger",
                        "side": side,
                        "slot": slot,
                        "item": "Sitrus Berry",
                        "action": "consume",
                    })
                return ("item", "Sitrus Berry", "action")

        # 3. Known pinch berries (+1/3 when <= 25% HP, or <= 50% with Gluttony)
        if known_it in ("Figy Berry", "Wiki Berry", "Mago Berry", "Aguav Berry", "Iapapa Berry"):
            thresh_den = 2 if known_ab == "Gluttony" else 4
            below_thr = False
            if before.get("kind") == "exact":
                b_cur = int(before["current"])
                mhp = int(before["max"])
                below_thr = 0 < b_cur <= mhp // thresh_den
            elif before.get("kind") == "percent":
                bp = before.get("percent")
                below_thr = bp is not None and 0 < int(bp) <= (100 // thresh_den)
            if below_thr and self._hp_step_matches(slot, before, after, 1, 3, +1):
                self._record_known_item(side, slot, known_it, consumed=True)
                if (slot, known_it) not in emitted_items_turn:
                    emitted_items_turn.add((slot, known_it))
                    events.append({
                        "type": "item_trigger",
                        "side": side,
                        "slot": slot,
                        "item": known_it,
                        "action": "consume",
                    })
                return ("item", known_it, "action")

        # 4. Known Shell Bell right after actor dealt direct move damage
        if known_it == "Shell Bell":
            dealt_dmg = any(
                e.get("type") == "damage"
                and e.get("sourceKind") == "move"
                and e.get("sourceSlot") == slot
                for e in events
            )
            already_sb = any(
                e.get("type") == "heal" and e.get("targetSlot") == slot and e.get("sourceName") == "Shell Bell"
                for e in events
            )
            if dealt_dmg and not already_sb and (current_move_actor_slot in (None, slot)):
                if (slot, "Shell Bell") not in emitted_items_turn:
                    emitted_items_turn.add((slot, "Shell Bell"))
                    events.append({
                        "type": "item_trigger",
                        "side": side,
                        "slot": slot,
                        "item": "Shell Bell",
                        "action": "reveal",
                    })
                return ("item", "Shell Bell", "action")

        # 5. Grassy Terrain (+1/16, grounded) precedes Leftovers in Showdown end-of-turn residual order
        already_grassy = any(
            e.get("type") == "heal" and e.get("targetSlot") == slot and e.get("sourceName") == "Grassy Terrain"
            for e in events
        )
        if (
            self.active_terrain == "Grassy"
            and self._is_grounded(slot)
            and not already_grassy
            and self._hp_step_matches(slot, before, after, 1, 16, +1)
        ):
            return ("terrain", "Grassy Terrain", "end_of_turn")

        # 6. Confirmed Leftovers (+1/16, end of turn) — mine ground-truth OR previously revealed foe Leftovers only
        if known_it == "Leftovers":
            already_lo = any(
                e.get("type") == "heal" and e.get("targetSlot") == slot and e.get("sourceName") == "Leftovers"
                for e in events
            )
            is_self_heal_mv = bool(
                slot == current_move_actor_slot
                and current_move_name
                and (self.mechanics.is_recovery_move(current_move_name) or self.mechanics.is_drain_move(current_move_name))
            )
            if not already_lo and not is_self_heal_mv and self._hp_step_matches(slot, before, after, 1, 16, +1):
                if (slot, "Leftovers") not in emitted_items_turn:
                    emitted_items_turn.add((slot, "Leftovers"))
                    events.append({
                        "type": "item_trigger",
                        "side": side,
                        "slot": slot,
                        "item": "Leftovers",
                        "action": "reveal",
                    })
                return ("item", "Leftovers", "end_of_turn")

        return None

    def _is_weather_suppressed(self) -> bool:
        if self.weather_suppressed_slot:
            tr = self.slots.get(self.weather_suppressed_slot)
            if tr and tr.species and not tr.fainted:
                return True
            self.weather_suppressed_slot = None
        for sl, tr in self.slots.items():
            if tr.species and not tr.fainted:
                ab = self.slot_known_ability.get(sl) or ""
                if ab in self.mechanics.weather_suppress_abilities:
                    return True
        return False

    def _is_grounded(self, slot: str) -> bool:
        if self.active_gravity:
            return True
        tr = self.slots.get(slot)
        if tr is None or not tr.species:
            return False
        vols = self.slot_volatiles.get(slot) or set()
        if "smack_down" in vols or "ingrain" in vols:
            return True
        if "magnet_rise" in vols or "telekinesis" in vols:
            return False
        pf = self.dex.pokemon.get(tr.battle_form or tr.species)
        types = set(pf.types) if pf else set()
        if "Flying" in types and "roost" not in vols:
            return False
        ab = self.slot_known_ability.get(slot) or ""
        if ab == "Levitate":
            return False
        # Single-ability Levitate check even before popup
        if not ab and pf and len(pf.abilities) == 1 and pf.abilities[0] == "Levitate":
            return False
        it = self.slot_known_item.get(slot) or ""
        if it in self.mechanics.ground_immune_items:
            return False
        return True

    def _hp_step_matches(
        self,
        slot: str,
        before: dict[str, Any],
        after: dict[str, Any],
        num: int,
        den: int,
        sign: int,
    ) -> bool:
        """Check whether `before -> after` matches a Champions integer HP fraction `num/den`."""
        if sign == 0 or num <= 0 or den <= 0:
            return False
        if before.get("kind") == "exact" and after.get("kind") == "exact":
            b = int(before["current"])
            a = int(after["current"])
            mhp = int(before["max"])
            if mhp <= 0:
                return False
            step = max(1, (mhp * num) // den)
            expected = min(mhp, b + step) if sign > 0 else max(0, b - step)
            return abs(a - expected) <= 1
        if before.get("kind") == "percent" and after.get("kind") == "percent":
            bp = before.get("percent")
            ap = after.get("percent")
            if bp is None or ap is None:
                return False
            tb = int(before.get("tolerance", 0) or 0)
            ta = int(after.get("tolerance", 0) or 0)
            tr = self.slots.get(slot)
            sp = (tr.battle_form or tr.species) if tr else None
            if not sp:
                return False

            def _shown_pct(h: int, mhp_v: int) -> int:
                return 0 if h <= 0 else max(1, (h * 100) // mhp_v)

            for hp_sp in range(33):
                mhp = self.dex.max_hp_of(sp, hp_sp)
                if not mhp:
                    continue
                step = max(1, (mhp * num) // den)
                h_lo = max(0, (mhp * max(0, bp - tb)) // 100 - 1)
                h_hi = min(mhp, (mhp * min(100, bp + tb + 1)) // 100 + 1)
                for h in range(h_lo, h_hi + 1):
                    if abs(_shown_pct(h, mhp) - bp) > tb:
                        continue
                    h2 = min(mhp, h + step) if sign > 0 else max(0, h - step)
                    if abs(_shown_pct(h2, mhp) - ap) <= ta:
                        return True
        return False

    def _explain_eot_damage(
        self,
        slot: str,
        before: dict[str, Any],
        after: dict[str, Any],
        pending_residual_damage: dict[str, tuple[str, str]] | None = None,
    ) -> tuple[str, str] | None:
        """Attribute a negative end-of-turn HP delta using active residual conditions + step check."""
        if pending_residual_damage and slot in pending_residual_damage:
            return pending_residual_damage.pop(slot)
        tr = self.slots.get(slot)
        if tr is None or not tr.species:
            return None
        pf = self.dex.pokemon.get(tr.battle_form or tr.species)
        types = set(pf.types) if pf else set()
        ab = self.slot_known_ability.get(slot) or ""
        vols = self.slot_volatiles.get(slot) or set()

        # Collect active damage candidates whose HP step matches `before -> after`.
        # If multiple residual ticks could both be active simultaneously, only bind when unique!
        cands: list[tuple[str, str]] = []
        if (
            self.active_weather == "Sand"
            and not self._is_weather_suppressed()
            and not (types & {"Rock", "Ground", "Steel"})
            and ab not in self.mechanics.sand_immune_abilities
        ):
            if self._hp_step_matches(slot, before, after, 1, 16, -1):
                cands.append(("weather", "Sand"))
        if tr.status == "Burned" and ab != "Magic Guard":
            if self._hp_step_matches(slot, before, after, 1, 16, -1):
                cands.append(("status", "Burned"))
        elif tr.status == "Poisoned" and ab not in ("Magic Guard", "Poison Heal"):
            if self._hp_step_matches(slot, before, after, 1, 8, -1):
                cands.append(("status", "Poisoned"))
        elif tr.status == "Badly Poisoned" and ab not in ("Magic Guard", "Poison Heal"):
            stg = max(1, min(15, self.slot_toxic_stage.get(slot, 1)))
            if self._hp_step_matches(slot, before, after, stg, 16, -1) or self._hp_step_matches(slot, before, after, min(15, stg + 1), 16, -1):
                cands.append(("status", "Badly Poisoned"))
                self.slot_toxic_stage[slot] = min(15, stg + 1)
        if "leech_seed" in vols and ab != "Magic Guard":
            if self._hp_step_matches(slot, before, after, 1, 8, -1):
                cands.append(("other", "Leech Seed"))
        if "salt_cure" in vols and ab != "Magic Guard":
            den_sc = 4 if (types & {"Water", "Steel"}) else 8
            if self._hp_step_matches(slot, before, after, 1, den_sc, -1):
                cands.append(("other", "Salt Cure"))
        if "curse" in vols and ab != "Magic Guard":
            if self._hp_step_matches(slot, before, after, 1, 4, -1):
                cands.append(("other", "Curse"))

        if len(cands) == 1:
            return cands[0]
        return None

    def _resolve_status_source(
        self,
        *,
        target_slot: str,
        status: str,
        current_move_name: str | None,
        current_move_actor_slot: str | None,
        switched_in_this_turn: set[str],
        emitted_abilities_turn: set[tuple[str, str]],
        turn_num: int,
    ) -> tuple[str, str] | None:
        """Mechanically gate status source attribution via `dex_mechanics.json` (§5.2 #2)."""
        if not status or status == "Healthy":
            return None
        # 1. Active move can legitimately inflict this status
        if current_move_name and self.mechanics.move_can_inflict_status(current_move_name, status):
            return ("move", current_move_name)
        # 2. Cross-turn Yawn sleep queue
        if status == "Asleep":
            yawn_turn = self.pending_yawn_slots.get(target_slot)
            if yawn_turn is not None and turn_num >= yawn_turn + 1:
                self.pending_yawn_slots.pop(target_slot, None)
                return ("move", "Yawn")
        # 3. Contact-status ability triggered on defender when attacker hits with a contact move
        if current_move_name and current_move_actor_slot == target_slot and self.mechanics.move_has_flag(current_move_name, "contact"):
            opp_slots = self.foe_slots if target_slot.startswith("mine_") else self.mine_slots
            for osl in opp_slots:
                for ab, sts in self.mechanics.contact_status_abilities.items():
                    if status in sts and ((osl, ab) in emitted_abilities_turn or self.slot_known_ability.get(osl) == ab):
                        return ("ability", ab)
        # 4. Attacker status ability (Poison Touch / Synchronize)
        if current_move_actor_slot and current_move_actor_slot != target_slot:
            for ab, sts in self.mechanics.attacker_status_abilities.items():
                if status in sts and ((current_move_actor_slot, ab) in emitted_abilities_turn or self.slot_known_ability.get(current_move_actor_slot) == ab):
                    return ("ability", ab)
        # 5. Toxic Spikes on switch-in
        target_side = "mine" if target_slot.startswith("mine_") else "foe"
        if status in ("Poisoned", "Badly Poisoned") and target_slot in switched_in_this_turn and "toxic_spikes" in self.active_side_hazards[target_side]:
            return ("hazard", "Toxic Spikes")
        return None

    def _match_ability_in_pool(self, raw_text: str, pool: set[str]) -> str | None:
        """Match noisy popup line-2 text against the closed legal abilities of a sprite-locked species."""
        from difflib import SequenceMatcher
        from .dex_lookup import _norm

        q = _norm(raw_text)
        if not q or not pool:
            return None
        q_cjk = {ch for ch in q if "\u4e00" <= ch <= "\u9fff"}
        scored: list[tuple[float, str]] = []
        for ab in sorted(pool):
            zh = self.dex.abilities.get(ab, ab)
            best_r = 0.0
            for label in (zh, ab):
                nl = _norm(label)
                if not nl:
                    continue
                if q == nl:
                    return ab
                if abs(len(nl) - len(q)) > 2:
                    continue
                if q_cjk and len(q) <= 3 and not (q_cjk & set(nl)):
                    continue
                r = SequenceMatcher(None, q, nl).ratio()
                if r > best_r:
                    best_r = r
            if best_r >= 0.50:
                scored.append((best_r, ab))
        if not scored:
            return None
        scored.sort(key=lambda x: -x[0])
        if len(scored) == 1 or (scored[0][0] - scored[1][0]) >= 0.12:
            return scored[0][1]
        return None

    def _record_status(self, slot: str, status: str) -> None:
        tr = self.slots[slot]
        tr.status = status
        if tr.species:
            self.member_status[(tr.side, tr.species)] = status

    def _record_hp(self, slot: str, hp: dict[str, Any]) -> None:
        tr = self.slots[slot]
        tr.hp = dict(hp)
        if tr.species:
            if tr.side == "mine":
                self.mine_member_hp[tr.species] = dict(hp)
            else:
                self.foe_member_hp[tr.species] = dict(hp)

    def _hp_changed(self, before: dict[str, Any] | None, after: dict[str, Any] | None) -> bool:
        if before is None or after is None:
            return False
        if before.get("kind") == "exact" and after.get("kind") == "exact":
            return before.get("current") != after.get("current")
        if before.get("kind") == "percent" and after.get("kind") == "percent":
            return before.get("percent") != after.get("percent")
        return False

    def _hp_delta_sign(self, before: dict[str, Any], after: dict[str, Any]) -> int:
        if before.get("kind") == "exact" and after.get("kind") == "exact":
            b, a = int(before["current"]), int(after["current"])
            return -1 if a < b else (1 if a > b else 0)
        if before.get("kind") == "percent" and after.get("kind") == "percent":
            bp, ap = before.get("percent"), after.get("percent")
            if bp is None or ap is None:
                return 0
            return -1 if ap < bp else (1 if ap > bp else 0)
        return 0

    def assemble(self, records: list[RawTimelineRecord]) -> dict[str, Any]:
        """Assemble raw chronological records into a complete `quark_drive_replay_snapshot.v1`."""
        # Pass 1: Harvest any opponent species observed directly on HUD cards to fortify `foe_roster`
        for rec in records:
            if rec.hud is not None:
                for sr in rec.hud.slots.values():
                    if sr.present and sr.side == "foe":
                        self._resolve_hud_species(sr)
            if rec.slot_reading is not None and rec.slot_reading.present and rec.slot_reading.side == "foe":
                self._resolve_hud_species(rec.slot_reading)

        # Pass 2: Segment raw records into turn slices anchored by `cmd_enter`.
        # Repeated command-phase entries without meaningful action records (e.g. toggling menus
        # during decision time) are collapsed into the same slice instead of creating ghost turns.
        slices: list[dict[str, Any]] = [{"raw_idx": 0, "start_hud": None, "end_hud": None, "records": [], "t0": 0.0, "t1": 0.0}]
        for rec in records:
            if rec.kind == "cmd_enter":
                has_action = any(r.kind in ("caption", "popup", "hud_popup") for r in slices[-1]["records"])
                if has_action or len(slices) == 1:
                    slices[-1]["end_hud"] = rec.hud
                    slices[-1]["t1"] = rec.timestamp
                    slices.append({
                        "raw_idx": len(slices),
                        "start_hud": rec.hud,
                        "end_hud": None,
                        "records": [],
                        "t0": rec.timestamp,
                        "t1": rec.timestamp,
                    })
                else:
                    # Consecutive command-phase entry with zero intervening actions -> refresh start_hud
                    if rec.hud is not None:
                        slices[-1]["start_hud"] = rec.hud
                        if len(slices) >= 2:
                            slices[-2]["end_hud"] = rec.hud
            else:
                slices[-1]["records"].append(rec)
                slices[-1]["t1"] = rec.timestamp

        # Drop trailing empty slice after battle end if no action records occurred
        while len(slices) > 1 and not any(r.kind in ("caption", "popup", "hud_popup") for r in slices[-1]["records"]):
            slices.pop()

        # Pass 2.5: Pre-pass deduction of custom foe nicknames, Rotom forms, and Katakana leads
        t0_end_hud: HudSnapshot | None = slices[0].get("end_hud")
        if t0_end_hud is None or sum(1 for s in self.foe_slots if t0_end_hud.slots.get(s) and t0_end_hud.slots[s].present) < len(self.foe_slots):
            for cand_sl in slices:
                ch = cand_sl.get("end_hud") or cand_sl.get("start_hud")
                if ch is not None and all(ch.slots.get(s) and ch.slots[s].present for s in (*self.mine_slots, *self.foe_slots)):
                    t0_end_hud = ch
                    break
        self._prepass_deduce_foes(slices, t0_end_hud)

        # Pass 3: Determine initial leads authoritatively from the first complete command-phase HUD
        # (left foe card = foe_a, right foe card = foe_b), falling back to deduced leads & captions.
        lead_mine: list[str] = []
        lead_foe: list[str] = []
        if t0_end_hud is not None:
            for s in self.mine_slots:
                sr = t0_end_hud.slots.get(s)
                if sr and sr.present:
                    sp = self._resolve_hud_species(sr)
                    if sp:
                        lead_mine.append(sp)
            for s in self.foe_slots:
                sr = t0_end_hud.slots.get(s)
                if sr and sr.present:
                    sp = self._resolve_hud_species(sr) or self.inferred_lead_foe.get(s)
                    if sp:
                        lead_foe.append(sp)

        # Process each turn slice in order, assigning contiguous turn numbers ONLY to slices with real events
        next_turn_num = 0
        for sl_pos, sl in enumerate(slices):
            is_t0 = sl_pos == 0
            turn_num = 0 if is_t0 else next_turn_num
            events = self._assemble_single_turn(
                turn_num=turn_num,
                recs=sl["records"],
                start_hud=sl["start_hud"],
                end_hud=sl["end_hud"],
                lead_mine_hint=lead_mine if is_t0 else None,
                lead_foe_hint=lead_foe if is_t0 else None,
            )
            eot_hud = self._build_eot_hud(sl["end_hud"])
            if not is_t0 and not events:
                # Ghost slice (only noise captions between menu toggles): refresh previous turn's EoT HUD
                if self.turns:
                    if eot_hud is not None:
                        prev_hud = self.turns[-1].get("endOfTurnHud")
                        if prev_hud is None or len(eot_hud.get("slots") or []) >= len(prev_hud.get("slots") or []):
                            # Merge weather/terrain if newly visible on banner
                            merged_hud = dict(eot_hud)
                            if prev_hud:
                                for k in ("weather", "terrain", "trickRoom", "conditions"):
                                    if k not in merged_hud and k in prev_hud:
                                        merged_hud[k] = prev_hud[k]
                            self.turns[-1]["endOfTurnHud"] = merged_hud
                    self.turn_timestamps[-1]["tEnd"] = round(sl["t1"], 2)
                continue
            if events or (is_t0 and eot_hud is not None):
                entry: dict[str, Any] = {"turn": turn_num, "events": events}
                if eot_hud is not None:
                    entry["endOfTurnHud"] = eot_hud
                self.turns.append(entry)
                self.turn_timestamps.append({
                    "turn": turn_num,
                    "tStart": round(sl["t0"], 2),
                    "tEnd": round(sl["t1"], 2),
                    "eventCount": len(events),
                })
                next_turn_num = turn_num + 1

        # Reconcile VLM/preview candidates with actually observed opponent species
        self.foe_roster = self._reconcile_foe_preview()
        if not self.foe_roster:
            self.warnings.append("no opponent species detected in preview or HUD")

        start_req: dict[str, Any] = {
            "format": self.fmt,
            "mineTeam": self.mine_team,
            "foePreview": self.foe_roster[:6],
        }
        return {
            "schema": "quark_drive_replay_snapshot.v1",
            "start": start_req,
            "turns": self.turns,
        }

    def _assemble_single_turn(
        self,
        *,
        turn_num: int,
        recs: list[RawTimelineRecord],
        start_hud: HudSnapshot | None,
        end_hud: HudSnapshot | None,
        lead_mine_hint: list[str] | None = None,
        lead_foe_hint: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []

        # On Turn 0, emit authoritative lead switches first so entry abilities attach cleanly to slots!
        if turn_num == 0:
            if lead_mine_hint:
                for s, sp in zip(self.mine_slots, lead_mine_hint):
                    self._update_slot_occupancy(s, sp)
                    events.append({
                        "type": "switch",
                        "side": "mine",
                        "slot": s,
                        "species": sp,
                        "reason": "lead",
                        **({"hp": dict(self.slots[s].hp)} if self.slots[s].hp else {}),
                    })
            if lead_foe_hint:
                for s, sp in zip(self.foe_slots, lead_foe_hint):
                    self._update_slot_occupancy(s, sp)
                    events.append({
                        "type": "switch",
                        "side": "foe",
                        "slot": s,
                        "species": sp,
                        "reason": "lead",
                        "hp": {"kind": "percent", "percent": 100, "color": "green"},
                    })

        # Snapshot turn-start occupancy so end-of-turn HUD Mega/faint/PP reconciliation stays strictly anchored
        turn_start_species: dict[str, str | None] = {
            s: self.slots[s].species for s in (*self.mine_slots, *self.foe_slots)
        }
        voluntary_or_forced_switch_slots: set[str] = set()
        switched_in_this_turn: set[str] = set()

        # Track active move context inside this turn to attribute subsequent damage/crit/boost/protect
        current_move_ev: dict[str, Any] | None = None
        current_move_actor_slot: str | None = None
        current_move_actor_side: Literal["mine", "foe"] | None = None
        current_move_name: str | None = None
        current_move_ts: float = -999.0
        pending_crit_targets: set[str] = set()
        pending_crit_any: bool = False
        pending_recall_slot: dict[str, str | None] = {"mine": None, "foe": None}
        pending_faint_slots: dict[str, list[str]] = {"mine": [], "foe": []}
        last_sent_slot: dict[str, str | None] = {"mine": None, "foe": None}
        seen_mega_react_slots: set[str] = set()
        seen_boost_after_move: bool = False
        emitted_abilities_turn: set[tuple[str, str]] = set()
        emitted_items_turn: set[tuple[str, str]] = set()
        moved_foe_slots_turn: set[str] = set()
        pending_hazard_slots: dict[str, str] = {}
        pending_recoil_slots: dict[str, str] = {}
        pending_residual_damage_slots: dict[str, tuple[str, str]] = {}
        pending_residual_heal_slots: dict[str, str] = {}
        pending_leftovers_slots: set[str] = set()
        pending_recovery_move_slots: dict[str, str] = {}
        pending_drain_slots: dict[str, str] = {}
        pending_berry_heal_slots: dict[str, str] = {}
        pending_first_item_slot: str | None = None
        substituted_or_disguised_moves: set[tuple[int, str]] = set()
        # Clear turn-scoped Roost volatile at start of each turn
        for sl_r in (*self.mine_slots, *self.foe_slots):
            if sl_r in self.slot_volatiles:
                self.slot_volatiles[sl_r].discard("roost")
        # Partial caption buffers (handle typewriter cutoffs & 3-line scrolling captions)
        pending_partial_move: tuple[float, Literal["mine", "foe"], str | None, str] | None = None
        pending_partial_boost: tuple[float, Literal["mine", "foe"], list[str]] | None = None
        # Track pop-out HP readings captured within this turn for attributing damage/heal
        hp_events_emitted_for_move: set[str] = set()

        def _resolve_slot_flex(
            side: Literal["mine", "foe"],
            species: str | None,
            raw_name: str = "",
            *,
            move: str | None = None,
            kind: str | None = None,
            item: str | None = None,
        ) -> str | None:
            if species:
                sl = self._slot_of(side, species)
                if sl:
                    return sl
            if side == "foe" and raw_name:
                sp_nk = self.dex.resolve_pokemon(
                    raw_name, roster=self.foe_roster or None, nicknames=self.foe_nicknames or None, min_fuzzy=0.62, strict_roster=self.foe_strict
                )
                if sp_nk:
                    sl = self._slot_of("foe", sp_nk)
                    if sl:
                        return sl
            if side != "foe":
                return None
            if self.fmt == "single":
                return "foe_a" if (self.slots["foe_a"].species and not self.slots["foe_a"].fainted) else "foe_a"
            alive = [s for s in self.foe_slots if self.slots[s].species and not self.slots[s].fainted]
            if len(alive) == 1:
                return alive[0]
            if kind == "move" and move and alive:
                learners = [s for s in alive if self.dex.can_learn(self.slots[s].species or "", move)]
                if len(learners) == 1:
                    return learners[0]
                unmoved = [s for s in learners if s not in moved_foe_slots_turn]
                if len(unmoved) == 1:
                    return unmoved[0]
                if learners:
                    return learners[0]
            if kind == "item_trigger" and item == "Focus Sash" and alive:
                sash_cands = [
                    s for s in alive
                    if self.slots[s].hp and self.slots[s].hp.get("percent") == 1
                ]
                if len(sash_cands) == 1:
                    return sash_cands[0]
                # Fallback: check which foe slot dropped to 1% in end_hud
                if end_hud is not None:
                    eh_sash = [
                        s for s in alive
                        if end_hud.slots.get(s) and end_hud.slots[s].present and end_hud.slots[s].hp_percent == 1
                    ]
                    if len(eh_sash) == 1:
                        return eh_sash[0]
            if kind == "faint" and alive:
                zero_cands = [
                    s for s in alive
                    if self.slots[s].hp and self.slots[s].hp.get("percent") == 0
                ]
                if len(zero_cands) == 1:
                    return zero_cands[0]
                # Prefer slot that just took damage or changed species by end_hud
                if end_hud is not None:
                    replaced = [
                        s for s in alive
                        if (
                            not end_hud.slots.get(s)
                            or not end_hud.slots[s].present
                            or (
                                self._resolve_hud_species(end_hud.slots[s]) is not None
                                and self._resolve_hud_species(end_hud.slots[s]) != self.slots[s].species
                            )
                        )
                    ]
                    if len(replaced) == 1:
                        return replaced[0]
                # Or slot that has lowest current HP (e.g. 1% Focus Sash target hit by Air Slash!)
                low_cands = sorted(
                    alive,
                    key=lambda s: int((self.slots[s].hp or {}).get("percent") if (self.slots[s].hp or {}).get("percent") is not None else 100),
                )
                if low_cands:
                    return low_cands[0]
            return alive[0] if alive else None

        def flush_move_self_effects() -> None:
            nonlocal seen_boost_after_move
            if (
                current_move_ev is not None
                and current_move_name
                and current_move_actor_slot
                and current_move_actor_side
                and not current_move_ev.get("failed")
                and not current_move_ev.get("missed")
                and not current_move_ev.get("protected")
                and not current_move_ev.get("immune")
            ):
                clears = self.mechanics.move_info(current_move_name).get("clears") or []
                if clears:
                    try:
                        mv_idx = events.index(current_move_ev)
                    except ValueError:
                        mv_idx = len(events)
                    post_evs = events[mv_idx + 1:]
                    actor_side = current_move_actor_side
                    opp_side: Literal["mine", "foe"] = "foe" if actor_side == "mine" else "mine"
                    if "terrain" in clears and self.active_terrain is not None:
                        already_te = any(
                            e.get("type") == "terrain" and e.get("action") == "end"
                            for e in post_evs
                        )
                        if not already_te:
                            events.append({
                                "type": "terrain",
                                "terrain": self.active_terrain,
                                "action": "end",
                            })
                        self.active_terrain = None
                        self.terrain_turns_left = 0
                        self._terrain_setter = None
                    if "screens" in clears:
                        t_slots = current_move_ev.get("targetSlots") or []
                        tgt_side: Literal["mine", "foe"] = (
                            actor_side
                            if (t_slots and all(str(ts).startswith(f"{actor_side}_") for ts in t_slots))
                            else opp_side
                        )
                        for sc_name in sorted(list(self.active_side_screens[tgt_side])):
                            already_sc = any(
                                e.get("type") == "side_condition"
                                and e.get("side") == tgt_side
                                and e.get("condition") == sc_name
                                and e.get("action") == "end"
                                for e in post_evs
                            )
                            if not already_sc:
                                events.append({
                                    "type": "side_condition",
                                    "side": tgt_side,
                                    "condition": sc_name,
                                    "action": "end",
                                })
                            self.active_side_screens[tgt_side].discard(sc_name)
                            if sc_name in self._screen_setters:
                                self._screen_setters[sc_name].pop(tgt_side, None)
                    if "hazards_all" in clears:
                        for sd_h in ("mine", "foe"):
                            for hz_name in sorted(list(self.active_side_hazards[sd_h])):
                                already_hz = any(
                                    e.get("type") == "side_condition"
                                    and e.get("side") == sd_h
                                    and e.get("condition") == hz_name
                                    and e.get("action") == "end"
                                    for e in post_evs
                                )
                                if not already_hz:
                                    events.append({
                                        "type": "side_condition",
                                        "side": sd_h,
                                        "condition": hz_name,
                                        "action": "end",
                                    })
                                self.active_side_hazards[sd_h].discard(hz_name)
                    if "hazards_self" in clears:
                        for hz_name in sorted(list(self.active_side_hazards[actor_side])):
                            already_hz = any(
                                e.get("type") == "side_condition"
                                and e.get("side") == actor_side
                                and e.get("condition") == hz_name
                                and e.get("action") == "end"
                                for e in post_evs
                            )
                            if not already_hz:
                                events.append({
                                    "type": "side_condition",
                                    "side": actor_side,
                                    "condition": hz_name,
                                    "action": "end",
                                })
                            self.active_side_hazards[actor_side].discard(hz_name)
                    if "leech_seed" in clears and "leech_seed" in (self.slot_volatiles.get(current_move_actor_slot) or set()):
                        already_ls = any(
                            e.get("type") == "volatile"
                            and e.get("targetSlot") == current_move_actor_slot
                            and e.get("volatile") == "leech_seed"
                            and e.get("action") == "end"
                            for e in post_evs
                        )
                        if not already_ls:
                            events.append({
                                "type": "volatile",
                                "targetSlot": current_move_actor_slot,
                                "volatile": "leech_seed",
                                "action": "end",
                            })
                        self.slot_volatiles[current_move_actor_slot].discard("leech_seed")
                    if "swap_sides" in clears:
                        old_mine = (
                            set(self.active_side_hazards["mine"])
                            | set(self.active_side_screens["mine"])
                            | set(self.active_side_misc["mine"])
                        )
                        old_foe = (
                            set(self.active_side_hazards["foe"])
                            | set(self.active_side_screens["foe"])
                            | set(self.active_side_misc["foe"])
                        )
                        if old_mine != old_foe:
                            self.active_side_hazards["mine"], self.active_side_hazards["foe"] = (
                                self.active_side_hazards["foe"],
                                self.active_side_hazards["mine"],
                            )
                            self.active_side_screens["mine"], self.active_side_screens["foe"] = (
                                self.active_side_screens["foe"],
                                self.active_side_screens["mine"],
                            )
                            self.active_side_misc["mine"], self.active_side_misc["foe"] = (
                                self.active_side_misc["foe"],
                                self.active_side_misc["mine"],
                            )
                            for sc_k, smap in self._screen_setters.items():
                                sm_m = smap.pop("mine", None)
                                sm_f = smap.pop("foe", None)
                                if sm_f is not None:
                                    smap["mine"] = sm_f
                                if sm_m is not None:
                                    smap["foe"] = sm_m
                            already_sc_post = any(e.get("type") == "side_condition" for e in post_evs)
                            if not already_sc_post:
                                for c_rem in sorted(old_mine - old_foe):
                                    events.append({"type": "side_condition", "side": "mine", "condition": c_rem, "action": "end"})
                                    events.append({"type": "side_condition", "side": "foe", "condition": c_rem, "action": "start"})
                                for c_add in sorted(old_foe - old_mine):
                                    events.append({"type": "side_condition", "side": "foe", "condition": c_add, "action": "end"})
                                    events.append({"type": "side_condition", "side": "mine", "condition": c_add, "action": "start"})
            seen_boost_after_move = False

        def _insert_move_damage_before_self_effects(ev: dict[str, Any]) -> None:
            """Place delayed pop-out move damage BEFORE actor self-boosts / Life Orb (Showdown order)."""
            if current_move_ev is None or current_move_actor_slot is None:
                events.append(ev)
                return
            try:
                mv_idx = events.index(current_move_ev)
            except ValueError:
                events.append(ev)
                return
            insert_pos = len(events)
            for k in range(mv_idx + 1, len(events)):
                ek = events[k]
                if ek.get("type") == "boost" and ek.get("targetSlot") == current_move_actor_slot:
                    insert_pos = k
                    break
                if ek.get("type") == "item_trigger" and ek.get("slot") == current_move_actor_slot and ek.get("item") == "Life Orb":
                    insert_pos = k
                    break
            events.insert(insert_pos, ev)

        def emit_damage_for_slot(
            slot: str,
            new_hp: dict[str, Any],
            *,
            source_kind: str = "move",
            source_name: str | None = None,
            phase: str = "action",
        ) -> None:
            tr = self.slots[slot]
            before = dict(tr.hp) if tr.hp is not None else None
            if before is None or not self._hp_changed(before, new_hp):
                if tr.hp is None:
                    self._record_hp(slot, new_hp)
                return
            sign = self._hp_delta_sign(before, new_hp)
            if sign < 0:
                # Collapse mid-animation HP drain frames for the exact same single-hit move
                # (e.g. 167 -> 49 -> 0 across 2 adjacent frames with no intervening event).
                if (
                    source_kind == "move"
                    and current_move_actor_slot
                    and current_move_name
                    and events
                    and events[-1].get("type") == "damage"
                    and events[-1].get("sourceKind") == "move"
                    and events[-1].get("targetSlot") == slot
                    and events[-1].get("sourceSlot") == current_move_actor_slot
                    and events[-1].get("move") == current_move_name
                    and events[-1].get("hpAfter") == before
                    and not (self.dex.moves.get(current_move_name) and self.dex.moves[current_move_name].is_multihit)
                ):
                    events[-1]["hpAfter"] = dict(new_hp)
                    self._record_hp(slot, new_hp)
                    return
                ev: dict[str, Any] = {
                    "type": "damage",
                    "targetSlot": slot,
                    "hpBefore": before,
                    "hpAfter": dict(new_hp),
                    "sourceKind": source_kind,
                    "phase": phase,
                }
                if source_kind == "move" and current_move_actor_slot and current_move_name:
                    ev["sourceSlot"] = current_move_actor_slot
                    ev["move"] = current_move_name
                    is_crit = (slot in pending_crit_targets) or (pending_crit_any and self.fmt == "single")
                    if is_crit:
                        ev["crit"] = True
                    # Track target slots on the parent move event
                    if current_move_ev is not None:
                        tlist = current_move_ev.setdefault("targetSlots", [])
                        if slot not in tlist:
                            tlist.append(slot)
                    hp_events_emitted_for_move.add(slot)
                    _insert_move_damage_before_self_effects(ev)
                else:
                    if source_name:
                        ev["sourceName"] = source_name
                    events.append(ev)
                self._record_hp(slot, new_hp)
            elif sign > 0:
                # Cancel paired transient pop-out OCR glitch (unknown drop immediately followed by unknown heal back to exact hpBefore)
                if (
                    source_kind == "unknown"
                    and events
                    and events[-1].get("type") == "damage"
                    and events[-1].get("sourceKind") == "unknown"
                    and events[-1].get("targetSlot") == slot
                    and events[-1].get("hpBefore") == new_hp
                ):
                    events.pop()
                    self._record_hp(slot, new_hp)
                    return
                ev = {
                    "type": "heal",
                    "targetSlot": slot,
                    "hpBefore": before,
                    "hpAfter": dict(new_hp),
                    "sourceKind": source_kind,
                    "phase": phase,
                }
                if source_name:
                    ev["sourceName"] = source_name
                events.append(ev)
                self._record_hp(slot, new_hp)

        # Lookahead helper: map newly sent-out species to exact slot using `end_hud` when doubles!
        end_slot_by_species: dict[tuple[str, str], str] = {}
        if end_hud is not None:
            for s, sr in end_hud.slots.items():
                if sr.present:
                    sp = self._resolve_hud_species(sr)
                    if sp:
                        end_slot_by_species[(sr.side, sp)] = s

        # Deduplicate adjacent identical parsed captions
        last_caption_sig: tuple[Any, ...] | None = None

        def _emit_ability_popup(p_side: Literal["mine", "foe"], psl: str, pop_species: str | None, emit_ab: str) -> None:
            pf_pop = self.dex.pokemon.get(pop_species) if pop_species else None
            legal_abs: set[str] = set()
            if pf_pop:
                legal_abs.update(pf_pop.abilities)
                for mf_pop in self.dex.mega_by_base.get(pf_pop.base_species, ()):
                    legal_abs.update(mf_pop.abilities)
            emit_note: str | None = None
            if legal_abs and emit_ab not in legal_abs:
                if "Trace" in legal_abs:
                    emit_note = f"copied {emit_ab}"
                    emit_ab = "Trace"
                else:
                    return
            # Disambiguate multi-Mega forms via revealed Mega ability (e.g. Mega Charizard X -> Mega Charizard Y on Drought!)
            tr_pop = self.slots[psl]
            if tr_pop.mega_evolved and pf_pop:
                cur_mf = self.dex.pokemon.get(tr_pop.battle_form or "")
                if cur_mf and emit_ab not in cur_mf.abilities:
                    sib_megas = [
                        mf_s for mf_s in self.dex.mega_by_base.get(pf_pop.base_species, ())
                        if emit_ab in mf_s.abilities
                    ]
                    if len(sib_megas) == 1:
                        true_mf = sib_megas[0]
                        tr_pop.battle_form = true_mf.canonical
                        self.member_mega_form[(p_side, tr_pop.species or "")] = true_mf.canonical
                        for ev_prev in reversed(events):
                            if ev_prev.get("type") == "mega" and ev_prev.get("slot") == psl:
                                ev_prev["megaForm"] = true_mf.canonical
                                if true_mf.required_item:
                                    ev_prev["stone"] = true_mf.required_item
                                break
            # Track active terrain/weather & setter provenance from entry Surge/weather popups (via dex_mechanics)
            setter_sp = tr_pop.species or pop_species or ""
            self.slot_known_ability[psl] = emit_ab
            if setter_sp:
                self.member_known_ability[(p_side, setter_sp)] = emit_ab
            if emit_ab in self.mechanics.terrain_abilities:
                self.active_terrain = self.mechanics.terrain_abilities[emit_ab]
                self.terrain_turns_left = 5
                if setter_sp:
                    self._terrain_setter = (p_side, setter_sp)
            if emit_ab in self.mechanics.weather_abilities:
                self.active_weather = self.mechanics.weather_abilities[emit_ab]
                self.weather_turns_left = 5
                if setter_sp:
                    self._weather_setter = (p_side, setter_sp)
            if emit_ab in self.mechanics.weather_suppress_abilities:
                self.weather_suppressed_slot = psl
            if emit_ab in self.mechanics.contact_damage_abilities:
                c_tgt = current_move_actor_slot if (current_move_actor_slot and current_move_actor_slot != psl) else None
                patched_cab = False
                for ev_cab in reversed(events[-4:]):
                    if ev_cab.get("type") == "damage" and ev_cab.get("targetSlot") != psl and ev_cab.get("sourceKind") == "unknown":
                        ev_cab["sourceKind"] = "ability"
                        ev_cab["sourceName"] = emit_ab
                        ev_cab["sourceSlot"] = psl
                        patched_cab = True
                        break
                if not patched_cab and c_tgt:
                    pending_residual_damage_slots[c_tgt] = ("ability", emit_ab)
            if emit_ab in self.mechanics.heal_abilities:
                pending_residual_heal_slots[psl] = f"ability:{emit_ab}"
                for ev_ha in reversed(events[-4:]):
                    if ev_ha.get("type") == "heal" and ev_ha.get("targetSlot") == psl and ev_ha.get("sourceKind") == "unknown":
                        ev_ha["sourceKind"] = "ability"
                        ev_ha["sourceName"] = emit_ab
                        pending_residual_heal_slots.pop(psl, None)
                        break
            key_ab = (psl, emit_ab)
            if key_ab not in emitted_abilities_turn:
                emitted_abilities_turn.add(key_ab)
                is_entry = (turn_num == 0) or (last_sent_slot.get(p_side) == psl and current_move_ev is None)
                ev_ab: dict[str, Any] = {
                    "type": "ability_trigger",
                    "side": p_side,
                    "slot": psl,
                    "ability": emit_ab,
                    "phase": "entry" if is_entry else "reactive",
                }
                if emit_note:
                    ev_ab["note"] = emit_note
                events.append(ev_ab)

        def _emit_item_popup(p_side: Literal["mine", "foe"], psl: str, it_name: str) -> None:
            tr_p = self.slots[psl]
            is_consume = (it_name in self.mechanics.consumable_items) or it_name.endswith("Berry") or it_name in (
                "Focus Sash", "Booster Energy", "Mirror Herb", "White Herb", "Mental Herb",
                "Weakness Policy", "Grassy Seed", "Electric Seed", "Psychic Seed", "Misty Seed",
                "Eject Button", "Red Card",
            )
            if tr_p.species:
                self.member_known_item[(p_side, tr_p.species)] = it_name
                if is_consume:
                    self.member_item_gone.add((p_side, tr_p.species))
                    self.slot_known_item.pop(psl, None)
                else:
                    self.slot_known_item[psl] = it_name
            key_it = (psl, it_name)
            if key_it not in emitted_items_turn:
                emitted_items_turn.add(key_it)
                events.append({
                    "type": "item_trigger",
                    "side": p_side,
                    "slot": psl,
                    "item": it_name,
                    "action": "consume" if is_consume else "reveal",
                })
                # Deterministic exact heal for mine Sitrus Berry if brief pop-out animation didn't settle
                if it_name == "Sitrus Berry" and p_side == "mine" and tr_p.hp and tr_p.hp.get("kind") == "exact":
                    cur_hp = int(tr_p.hp["current"])
                    max_hp = int(tr_p.hp["max"])
                    if 0 < cur_hp <= max_hp // 2:
                        heal_amt = max(1, max_hp // 4)
                        after_hp = {"kind": "exact", "current": min(max_hp, cur_hp + heal_amt), "max": max_hp}
                        emit_damage_for_slot(psl, after_hp, source_kind="item", source_name="Sitrus Berry", phase="action")
            # Bind adjacent heal/damage events for Leftovers, healing berries, and Rocky Helmet (§5.2 #3)
            if it_name == "Leftovers":
                patched_lo = False
                for ev_lo in reversed(events[-4:]):
                    if ev_lo.get("type") == "heal" and ev_lo.get("targetSlot") == psl and ev_lo.get("sourceKind") == "unknown":
                        ev_lo["sourceKind"] = "item"
                        ev_lo["sourceName"] = "Leftovers"
                        ev_lo["phase"] = "end_of_turn"
                        patched_lo = True
                        break
                if not patched_lo:
                    pending_leftovers_slots.add(psl)
            elif it_name in ("Sitrus Berry", "Figy Berry", "Wiki Berry", "Mago Berry", "Aguav Berry", "Iapapa Berry"):
                patched_br = False
                for ev_br in reversed(events[-4:]):
                    if ev_br.get("type") == "heal" and ev_br.get("targetSlot") == psl and ev_br.get("sourceKind") == "unknown":
                        ev_br["sourceKind"] = "item"
                        ev_br["sourceName"] = it_name
                        ev_br["phase"] = "action"
                        patched_br = True
                        break
                if not patched_br:
                    pending_berry_heal_slots[psl] = it_name
            elif it_name in self.mechanics.contact_damage_items:
                c_tgt = current_move_actor_slot if (current_move_actor_slot and current_move_actor_slot != psl) else None
                patched_rh = False
                for ev_rh in reversed(events[-4:]):
                    if ev_rh.get("type") == "damage" and ev_rh.get("targetSlot") != psl and ev_rh.get("sourceKind") == "unknown":
                        ev_rh["sourceKind"] = "item"
                        ev_rh["sourceName"] = it_name
                        ev_rh["sourceSlot"] = psl
                        patched_rh = True
                        break
                if not patched_rh and c_tgt:
                    pending_residual_damage_slots[c_tgt] = ("item", it_name)

        for idx_r, rec in enumerate(recs):
            if rec.kind == "popup" and rec.side_hint is not None:
                parsed_pop = parse_popup_zh(
                    rec.text,
                    side_hint=rec.side_hint,
                    dex=self.dex,
                    mine_roster=self.mine_roster,
                    foe_roster=self.foe_roster,
                    nicknames=self.nicknames,
                    foe_nicknames=self.foe_nicknames,
                    foe_strict=self.foe_strict,
                )
                p_side: Literal["mine", "foe"] = (
                    parsed_pop.side if (parsed_pop is not None and parsed_pop.side is not None) else rec.side_hint
                )
                # Case A: Official Bag Sprite deterministically identified a held item (language-independent)!
                if rec.icon_item:
                    it_name = rec.icon_item
                    actor_cand = rec.icon_species or (parsed_pop.actor if parsed_pop else None)
                    raw_l1 = ""
                    if not actor_cand:
                        if parsed_pop and parsed_pop.extra.get("rawActor"):
                            raw_l1 = str(parsed_pop.extra.get("rawActor"))
                        else:
                            l1_lines = [ln.strip() for ln in (rec.text or "").splitlines() if ln.strip()]
                            if l1_lines:
                                raw_l1 = l1_lines[0].rstrip("的!！。.,， ")
                    if actor_cand and p_side == "foe":
                        actor_cand = self._ensure_foe_in_roster(actor_cand) or actor_cand
                    psl = _resolve_slot_flex(p_side, actor_cand, raw_l1, kind="item_trigger", item=it_name)
                    if psl is None and p_side == "mine":
                        mine_holders = [
                            s for s in self.mine_slots
                            if self.slots[s].species
                            and not self.slots[s].fainted
                            and self.dex.resolve_item(
                                str((self.mine_by_species.get(self.slots[s].species) or {}).get("item") or "")
                            ) == it_name
                        ]
                        if len(mine_holders) == 1:
                            psl = mine_holders[0]
                    if psl is None:
                        alive_p = [
                            s for s in (self.mine_slots if p_side == "mine" else self.foe_slots)
                            if self.slots[s].species and not self.slots[s].fainted
                        ]
                        if len(alive_p) == 1:
                            psl = alive_p[0]
                    if psl:
                        _emit_item_popup(p_side, psl, it_name)
                    continue

                # Case B: Official Menu Sprite locked the ability popup owner (`rec.icon_species`)!
                if rec.icon_species:
                    icon_sp = rec.icon_species
                    if p_side == "foe":
                        icon_sp = self._ensure_foe_in_roster(icon_sp) or icon_sp
                    psl = self._slot_of(p_side, icon_sp) or _resolve_slot_flex(p_side, icon_sp, "")
                    if not psl:
                        continue
                    pf_pop = self.dex.pokemon.get(icon_sp)
                    legal_abs: set[str] = set()
                    if pf_pop:
                        legal_abs.update(pf_pop.abilities)
                        for mf_pop in self.dex.mega_by_base.get(pf_pop.base_species, ()):
                            legal_abs.update(mf_pop.abilities)
                    emit_ab: str | None = (
                        parsed_pop.ability if (parsed_pop and parsed_pop.kind == "ability_popup") else None
                    )
                    if not emit_ab or (legal_abs and emit_ab not in legal_abs):
                        pop_lines = [ln.strip() for ln in (rec.text or "").splitlines() if ln.strip()]
                        l2_raw = pop_lines[1].rstrip("!！。.,， ") if len(pop_lines) >= 2 else ""
                        if l2_raw:
                            cand_pool = set(legal_abs)
                            if "Trace" in legal_abs:
                                opp_slots = self.foe_slots if p_side == "mine" else self.mine_slots
                                for osl in opp_slots:
                                    osp = self.slots[osl].battle_form or self.slots[osl].species
                                    opf = self.dex.pokemon.get(osp) if osp else None
                                    if opf:
                                        cand_pool.update(opf.abilities)
                            matched_ab = self._match_ability_in_pool(l2_raw, cand_pool)
                            if matched_ab:
                                emit_ab = matched_ab
                    if emit_ab:
                        _emit_ability_popup(p_side, psl, icon_sp, emit_ab)
                    continue

                # Case C: Legacy text-only popup fallback
                if parsed_pop is None:
                    continue
                if parsed_pop.actor and p_side == "foe":
                    self._ensure_foe_in_roster(parsed_pop.actor)
                psl = _resolve_slot_flex(p_side, parsed_pop.actor, str(parsed_pop.extra.get("rawActor") or ""))
                if not psl:
                    continue
                pop_species = parsed_pop.actor or self.slots[psl].species
                if parsed_pop.kind == "ability_popup" and parsed_pop.ability:
                    _emit_ability_popup(p_side, psl, pop_species, parsed_pop.ability)
                elif parsed_pop.kind == "item_popup" and parsed_pop.item:
                    _emit_item_popup(p_side, psl, parsed_pop.item)
                continue

            if rec.kind == "hud_popup" and rec.slot_reading is not None:
                if self.winner != "unknown":
                    continue
                sr = rec.slot_reading
                if not sr.present:
                    continue
                hp_d = sr.to_hp_dict()
                if hp_d is None:
                    continue
                tr = self.slots.get(sr.slot)
                if tr is None:
                    continue
                sp = self._resolve_hud_species(sr)
                if sp and tr.species is None:
                    self._update_slot_occupancy(sr.slot, sp, hp_d)
                    continue
                if sp and tr.species and sp != tr.species:
                    continue
                if tr.hp is not None and self._hp_changed(tr.hp, hp_d):
                    sign = self._hp_delta_sign(tr.hp, hp_d)
                    win_recs = recs[max(0, idx_r - 3):min(len(recs), idx_r + 5)]
                    nearby_lo = any(
                        r2.kind == "caption" and abs(r2.timestamp - rec.timestamp) <= 3.0
                        and "生命" in r2.text and "削减" in r2.text
                        for r2 in win_recs
                    )
                    nearby_recoil = any(
                        r2.kind == "caption" and abs(r2.timestamp - rec.timestamp) <= 3.5
                        and "反作用力" in r2.text
                        for r2 in win_recs
                    )
                    nearby_hazard = any(
                        r2.kind == "caption" and abs(r2.timestamp - rec.timestamp) <= 3.5
                        and "尖锐的岩石扎进了" in r2.text
                        for r2 in win_recs
                    )
                    nearby_heal = any(
                        r2.kind == "caption" and abs(r2.timestamp - rec.timestamp) <= 3.5
                        and ("体力回复了" in r2.text or "吃剩的东西" in r2.text)
                        for r2 in win_recs
                    )
                    cur_mv_f = self.dex.moves.get(current_move_name) if current_move_name else None
                    can_attr_move = (
                        current_move_actor_slot is not None
                        and current_move_name is not None
                        and cur_mv_f is not None
                        and cur_mv_f.category in ("Physical", "Special")
                        and sr.slot != current_move_actor_slot
                        and (
                            sr.side != current_move_actor_side
                            or current_move_name in _ALLY_HIT_SPREAD_MOVES
                        )
                    )
                    is_exact_lo_delta = True
                    if sr.side == "mine" and tr.hp.get("kind") == "exact" and hp_d.get("kind") == "exact":
                        mhp_i = int(tr.hp["max"])
                        dlt = int(tr.hp["current"]) - int(hp_d["current"])
                        expected_lo = max(1, mhp_i // 10)
                        if abs(dlt - expected_lo) > 1 and int(hp_d["current"]) > 0:
                            is_exact_lo_delta = False
                    if sign < 0 and nearby_hazard:
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="hazard", source_name="Stealth Rock", phase="action")
                    elif sign < 0 and nearby_lo and is_exact_lo_delta and sr.slot == current_move_actor_slot:
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="item", source_name="Life Orb", phase="action")
                    elif sign < 0 and nearby_recoil and sr.slot == current_move_actor_slot:
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="recoil", source_name=current_move_name, phase="action")
                    elif (
                        sign < 0
                        and sr.slot == current_move_actor_slot
                        and current_move_name in ("Steel Beam", "Mind Blown", "Chloroblast")
                        and self._hp_step_matches(sr.slot, tr.hp, hp_d, 1, 2, -1)
                    ):
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="recoil", source_name=current_move_name, phase="action")
                    elif (
                        sign < 0
                        and sr.slot == current_move_actor_slot
                        and current_move_name == "Substitute"
                        and self._hp_step_matches(sr.slot, tr.hp, hp_d, 1, 4, -1)
                    ):
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="substitute", source_name="Substitute", phase="action")
                    elif (
                        sign < 0
                        and sr.side == "mine"
                        and sr.slot == current_move_actor_slot
                        and cur_mv_f is not None
                        and cur_mv_f.category in ("Physical", "Special")
                        and is_exact_lo_delta
                        and tr.species
                        and ("mine", tr.species) not in self.member_item_gone
                        and (self.slot_known_item.get(sr.slot) or self.member_known_item.get(("mine", tr.species))) == "Life Orb"
                        and self.slot_known_ability.get(sr.slot) not in ("Magic Guard", "Sheer Force")
                        and not any(
                            e.get("type") == "damage" and e.get("targetSlot") == sr.slot and e.get("sourceName") == "Life Orb"
                            for e in events[-4:]
                        )
                    ):
                        if (sr.slot, "Life Orb") not in emitted_items_turn:
                            emitted_items_turn.add((sr.slot, "Life Orb"))
                            events.append({
                                "type": "item_trigger",
                                "side": "mine",
                                "slot": sr.slot,
                                "item": "Life Orb",
                                "action": "reveal",
                            })
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="item", source_name="Life Orb", phase="action")
                    elif sign < 0 and sr.slot in pending_residual_damage_slots:
                        rd_sk, rd_sn = pending_residual_damage_slots.pop(sr.slot)
                        rd_ph = "action" if rd_sk in ("ability", "item") else "end_of_turn"
                        emit_damage_for_slot(sr.slot, hp_d, source_kind=rd_sk, source_name=rd_sn, phase=rd_ph)
                    elif (
                        sign < 0
                        and sr.slot == current_move_actor_slot
                        and current_move_name
                        and self.mechanics.move_has_flag(current_move_name, "contact")
                    ):
                        # Known opposing Rocky Helmet (1/6) or Rough Skin (1/8) contact chip on attacker
                        matched_ct: tuple[str, str] | None = None
                        opp_ct_slots = self.foe_slots if sr.side == "mine" else self.mine_slots
                        for osl_ct in opp_ct_slots:
                            if not self.slots[osl_ct].species or self.slots[osl_ct].fainted:
                                continue
                            if self.slot_known_item.get(osl_ct) in self.mechanics.contact_damage_items and self._hp_step_matches(sr.slot, tr.hp, hp_d, 1, 6, -1):
                                matched_ct = ("item", str(self.slot_known_item[osl_ct]))
                                break
                            if self.slot_known_ability.get(osl_ct) in self.mechanics.contact_damage_abilities and self._hp_step_matches(sr.slot, tr.hp, hp_d, 1, 8, -1):
                                matched_ct = ("ability", str(self.slot_known_ability[osl_ct]))
                                break
                        if matched_ct is not None:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind=matched_ct[0], source_name=matched_ct[1], phase="action")
                        else:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind="unknown", phase="action")
                    elif sign < 0 and can_attr_move:
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="move", phase="action")
                    elif sign < 0:
                        eot_exp = self._explain_eot_damage(sr.slot, tr.hp, hp_d, None)
                        if eot_exp is not None:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind=eot_exp[0], source_name=eot_exp[1], phase="end_of_turn")
                        else:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind="unknown", phase="action")
                    elif sign > 0 and sr.slot in pending_berry_heal_slots:
                        b_name = pending_berry_heal_slots.pop(sr.slot)
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="item", source_name=b_name, phase="action")
                    elif sign > 0 and sr.slot in pending_recovery_move_slots:
                        r_mv = pending_recovery_move_slots.pop(sr.slot)
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="move", source_name=r_mv, phase="action")
                    elif sign > 0 and sr.slot in pending_drain_slots:
                        d_mv = pending_drain_slots.pop(sr.slot)
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="drain", source_name=d_mv, phase="action")
                    elif sign > 0 and sr.slot in pending_leftovers_slots:
                        pending_leftovers_slots.discard(sr.slot)
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="item", source_name="Leftovers", phase="end_of_turn")
                    elif sign > 0 and sr.slot in pending_residual_heal_slots:
                        h_spec = pending_residual_heal_slots.pop(sr.slot)
                        h_sk, h_sn = h_spec.split(":", 1) if ":" in h_spec else ("other", h_spec)
                        emit_damage_for_slot(sr.slot, hp_d, source_kind=h_sk, source_name=h_sn, phase="end_of_turn")
                    elif sign > 0 and any(
                        r2.kind == "caption" and abs(r2.timestamp - rec.timestamp) <= 3.5 and "吃剩的东西" in r2.text
                        for r2 in win_recs
                    ):
                        self._record_known_item(sr.side, sr.slot, "Leftovers")
                        if (sr.slot, "Leftovers") not in emitted_items_turn:
                            emitted_items_turn.add((sr.slot, "Leftovers"))
                            events.append({
                                "type": "item_trigger",
                                "side": sr.side,
                                "slot": sr.slot,
                                "item": "Leftovers",
                                "action": "reveal",
                            })
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="item", source_name="Leftovers", phase="end_of_turn")
                    elif sign > 0:
                        kh = self._infer_known_heal(
                            sr.slot,
                            tr.hp,
                            hp_d,
                            events=events,
                            emitted_items_turn=emitted_items_turn,
                            switched_in_this_turn=switched_in_this_turn,
                            current_move_actor_slot=current_move_actor_slot,
                            current_move_name=current_move_name,
                        )
                        if kh is not None:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind=kh[0], source_name=kh[1], phase=kh[2])
                        else:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind="unknown", phase="action")
                continue

            if rec.kind != "caption":
                continue

            parsed = parse_caption_zh(
                rec.text,
                dex=self.dex,
                mine_roster=self.mine_roster,
                foe_roster=self.foe_roster,
                nicknames=self.nicknames,
                foe_nicknames=self.foe_nicknames,
                ignore_names=self.ignore_names,
                foe_strict=self.foe_strict,
            )
            # If previous caption was a truncated "<actor>使出了" and this raw text is just the 2nd-line move name
            if parsed is None and pending_partial_move is not None:
                pm_t, pm_side, pm_actor, pm_raw = pending_partial_move
                if rec.timestamp - pm_t <= 2.5:
                    mv_only = self.dex.resolve_move(rec.text.strip().rstrip("!！。.,， "))
                    if mv_only:
                        parsed = ParsedCaption(
                            kind="move",
                            raw=f"{pm_actor or pm_raw}:{rec.text}",
                            side=pm_side,
                            actor=pm_actor,
                            move=mv_only,
                            extra={"rawActor": pm_raw},
                        )
                        pending_partial_move = None
                else:
                    pending_partial_move = None

            if parsed is None:
                if rec.text.strip():
                    from .grammar_zh import is_noise_caption
                    if not is_noise_caption(rec.text, ignore_names=self.ignore_names):
                        self.unparsed_messages.append({"t": round(rec.timestamp, 2), "turn": turn_num, "text": rec.text})
                continue

            if parsed.kind in ("mega_react_fragment", "mark_sendout_fragment", "already_in_battle"):
                continue

            if parsed.kind == "partial_move" and parsed.side and (parsed.actor or parsed.side == "foe"):
                pending_partial_move = (rec.timestamp, parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                continue

            if parsed.kind == "partial_boost_subject" and parsed.targets and parsed.target_side:
                # Preserve a wider multi-target header (e.g. ["Maushold", "Gardevoir"]) when the
                # 3-line caption scrolls down to only its 2nd line (["Gardevoir"]) before the verb appears.
                keep_existing = False
                if pending_partial_boost is not None:
                    pb_t, pb_side, pb_targets = pending_partial_boost
                    if (
                        rec.timestamp - pb_t <= 3.5
                        and pb_side == parsed.target_side
                        and len(pb_targets) > len(parsed.targets)
                        and all(t in pb_targets for t in parsed.targets)
                    ):
                        keep_existing = True
                if not keep_existing:
                    pending_partial_boost = (rec.timestamp, parsed.target_side, list(parsed.targets))
                continue

            # Clear stale partial_move once a full move arrives
            if parsed.kind == "move":
                pending_partial_move = None

            sig = (parsed.kind, parsed.side, parsed.actor, parsed.move, parsed.target, tuple(sorted(parsed.boosts.items())), parsed.item, parsed.weather, parsed.terrain, parsed.side_condition, parsed.field_condition)
            if sig == last_caption_sig and parsed.kind != "move":
                continue
            last_caption_sig = sig

            if parsed.kind == "battle_result" and parsed.winner:
                self.winner = parsed.winner
                continue

            if parsed.kind == "forfeit":
                continue

            if parsed.kind == "send_out" and parsed.side:
                if turn_num == 0 and ((parsed.side == "mine" and lead_mine_hint) or (parsed.side == "foe" and lead_foe_hint)):
                    # Already emitted with exact HUD slot alignment on Turn 0
                    continue
                actors_to_send = list(parsed.actors)
                raw_send_actors = list(parsed.extra.get("rawActors") or [])
                if parsed.side == "foe" and not actors_to_send:
                    for raw_a in raw_send_actors:
                        sp_nk = self.dex.resolve_pokemon(
                            raw_a, roster=self.foe_roster or None, nicknames=self.foe_nicknames or None, min_fuzzy=0.62, strict_roster=self.foe_strict
                        )
                        if sp_nk and sp_nk not in actors_to_send:
                            actors_to_send.append(sp_nk)
                # Lookahead deduction for Katakana/marked mid-battle foe switch-ins (e.g. `派出了帕底亚冠军早2！`)
                if parsed.side == "foe" and not actors_to_send:
                    recalled_sl = pending_recall_slot.get("foe")
                    excl_sp: set[str] = set()
                    for s_k in self.foe_slots:
                        if self.slots[s_k].species:
                            excl_sp.add(self.slots[s_k].species)
                    la_abs: set[str] = set()
                    la_mvs: set[str] = set()
                    for r_la in recs[idx_r + 1:]:
                        if r_la.kind == "caption":
                            p_la = parse_caption_zh(
                                r_la.text,
                                dex=self.dex,
                                mine_roster=self.mine_roster,
                                foe_roster=self.foe_roster,
                                nicknames=self.nicknames,
                                foe_nicknames=self.foe_nicknames,
                                ignore_names=self.ignore_names,
                                foe_strict=self.foe_strict,
                            )
                            if p_la is None:
                                continue
                            if p_la.side == "foe" and p_la.kind in ("recall", "send_out", "pivot_withdraw"):
                                break
                            if p_la.side == "foe" and p_la.kind == "ability_caption" and p_la.ability:
                                la_abs.add(p_la.ability)
                            elif p_la.side == "foe" and p_la.kind == "move" and p_la.move and p_la.actor is None:
                                la_mvs.add(p_la.move)
                        elif r_la.kind == "popup" and r_la.side_hint == "foe":
                            if r_la.icon_species and r_la.icon_species not in excl_sp:
                                actors_to_send.append(r_la.icon_species)
                                for raw_a in raw_send_actors:
                                    if len(raw_a) >= 2:
                                        self.foe_nicknames[raw_a] = r_la.icon_species
                                break
                            pp_la = parse_popup_zh(
                                r_la.text,
                                side_hint="foe",
                                dex=self.dex,
                                mine_roster=self.mine_roster,
                                foe_roster=self.foe_roster,
                                nicknames=self.nicknames,
                                foe_nicknames=self.foe_nicknames,
                                foe_strict=self.foe_strict,
                            )
                            if pp_la and pp_la.kind == "ability_popup" and pp_la.ability:
                                la_abs.add(pp_la.ability)
                    if not actors_to_send:
                        cands_la: list[str] = []
                        for sp_c in self.foe_roster:
                            if sp_c in excl_sp:
                                continue
                            pf_c = self.dex.pokemon.get(sp_c)
                            if not pf_c:
                                continue
                            ab_pool = set(pf_c.abilities)
                            for mf_c in self.dex.mega_by_base.get(pf_c.base_species, ()):
                                ab_pool.update(mf_c.abilities)
                            if la_abs and not la_abs.issubset(ab_pool):
                                continue
                            if la_mvs and not all(self.dex.can_learn(sp_c, m) for m in la_mvs):
                                continue
                            if la_abs or la_mvs:
                                cands_la.append(sp_c)
                        if len(cands_la) == 1:
                            inferred_sp = cands_la[0]
                            actors_to_send.append(inferred_sp)
                            for raw_a in raw_send_actors:
                                if len(raw_a) >= 2:
                                    self.foe_nicknames[raw_a] = inferred_sp
                        elif end_hud is not None:
                            cand_sl = recalled_sl or (pending_faint_slots["foe"][0] if pending_faint_slots["foe"] else None)
                            if cand_sl:
                                esr = end_hud.slots.get(cand_sl)
                                if esr and esr.present:
                                    esp = self._resolve_hud_species(esr)
                                    if esp and esp not in excl_sp:
                                        actors_to_send.append(esp)
                            if not actors_to_send:
                                # Fallback: any newly appearing species on end_hud not currently on field
                                for fs_e in self.foe_slots:
                                    esr = end_hud.slots.get(fs_e)
                                    if esr and esr.present:
                                        esp = self._resolve_hud_species(esr)
                                        if esp and esp not in excl_sp and esp not in actors_to_send:
                                            actors_to_send.append(esp)
                                            break
                for sp in actors_to_send:
                    if parsed.side == "foe":
                        sp = self._ensure_foe_in_roster(sp)
                        if not sp:
                            continue
                    existing_slot = self._slot_of(parsed.side, sp)
                    if existing_slot is not None and not self.slots[existing_slot].fainted:
                        continue
                    reason = "lead" if turn_num == 0 else "voluntary"
                    target_slot: str | None = None
                    if pending_recall_slot[parsed.side]:
                        target_slot = pending_recall_slot[parsed.side]
                        pending_recall_slot[parsed.side] = None
                        reason = "voluntary"
                        voluntary_or_forced_switch_slots.add(target_slot)
                    elif pending_faint_slots[parsed.side]:
                        target_slot = pending_faint_slots[parsed.side].pop(0)
                        reason = "faint_replacement"
                    else:
                        target_slot = end_slot_by_species.get((parsed.side, sp)) or self._pick_free_slot(parsed.side)
                    self._update_slot_occupancy(target_slot, sp)
                    last_sent_slot[parsed.side] = target_slot
                    switched_in_this_turn.add(target_slot)
                    events.append({
                        "type": "switch",
                        "side": parsed.side,
                        "slot": target_slot,
                        "species": sp,
                        "reason": reason,
                        **({"hp": dict(self.slots[target_slot].hp)} if self.slots[target_slot].hp else {}),
                    })
                    pend_ext = self._pending_ext_items.pop((parsed.side, sp), None)
                    if pend_ext and (target_slot, pend_ext) not in emitted_items_turn:
                        emitted_items_turn.add((target_slot, pend_ext))
                        events.append({
                            "type": "item_trigger",
                            "side": parsed.side,
                            "slot": target_slot,
                            "item": pend_ext,
                            "action": "reveal",
                            "phase": "reactive",
                        })
                continue

            if parsed.kind in ("recall", "pivot_withdraw") and parsed.side:
                raw_rc = str(parsed.extra.get("rawActor") or "")
                if parsed.side == "foe" and not parsed.actor and not raw_rc and self.fmt == "double":
                    continue
                sl = _resolve_slot_flex(parsed.side, parsed.actor, raw_rc)
                if sl:
                    pending_recall_slot[parsed.side] = sl
                    voluntary_or_forced_switch_slots.add(sl)
                continue

            if parsed.kind == "drag_in" and parsed.side and parsed.actor:
                sp_dr = parsed.actor
                if parsed.side == "foe":
                    sp_dr = self._ensure_foe_in_roster(sp_dr)
                    if not sp_dr:
                        continue
                existing_slot = self._slot_of(parsed.side, sp_dr)
                if existing_slot is None or self.slots[existing_slot].fainted:
                    target_slot = (
                        end_slot_by_species.get((parsed.side, sp_dr))
                        or (self.mine_slots[0] if parsed.side == "mine" else self.foe_slots[0])
                    )
                    self._update_slot_occupancy(target_slot, sp_dr)
                    last_sent_slot[parsed.side] = target_slot
                    voluntary_or_forced_switch_slots.add(target_slot)
                    switched_in_this_turn.add(target_slot)
                    events.append({
                        "type": "switch",
                        "side": parsed.side,
                        "slot": target_slot,
                        "species": sp_dr,
                        "reason": "forced",
                        **({"hp": dict(self.slots[target_slot].hp)} if self.slots[target_slot].hp else {}),
                    })
                    pend_ext = self._pending_ext_items.pop((parsed.side, sp_dr), None)
                    if pend_ext and (target_slot, pend_ext) not in emitted_items_turn:
                        emitted_items_turn.add((target_slot, pend_ext))
                        events.append({
                            "type": "item_trigger",
                            "side": parsed.side,
                            "slot": target_slot,
                            "item": pend_ext,
                            "action": "reveal",
                            "phase": "reactive",
                        })
                continue

            if parsed.kind == "rest_sleep" and parsed.target_side:
                sl_rs = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if sl_rs:
                    events.append({"type": "status", "targetSlot": sl_rs, "status": "Asleep", "action": "inflict"})
                    self._record_status(sl_rs, "Asleep")
                    tr_rs = self.slots[sl_rs]
                    if parsed.target_side == "mine" and tr_rs.hp and tr_rs.hp.get("kind") == "exact":
                        mhp_rs = int(tr_rs.hp["max"])
                        emit_damage_for_slot(sl_rs, {"kind": "exact", "current": mhp_rs, "max": mhp_rs}, source_kind="move", source_name="Rest", phase="action")
                    elif parsed.target_side == "foe":
                        emit_damage_for_slot(sl_rs, {"kind": "percent", "percent": 100, "color": "green"}, source_kind="move", source_name="Rest", phase="action")
                continue

            if parsed.kind in ("mega_react", "mega") and parsed.side:
                mega_side = parsed.side
                mf_chk = self.dex.pokemon.get(parsed.mega_form) if parsed.mega_form else None
                mf_base = mf_chk.base_species if mf_chk else None
                sl = _resolve_slot_flex(mega_side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                # Invariant: a Mega form MUST match the base species of the slot it transforms!
                # If a leading OCR glitch misread a mine Mega reaction as `foe` (e.g. Baxcalibur Mega on foe Typhlosion),
                # check if `mf_base` is actually active on the opposite side and re-route cleanly.
                if mf_base:
                    if sl is None or (self.slots[sl].species and self.slots[sl].species != mf_base):
                        sl_same = self._slot_of(mega_side, mf_base)
                        if sl_same is not None:
                            sl = sl_same
                        else:
                            opp_side: Literal["mine", "foe"] = "mine" if mega_side == "foe" else "foe"
                            sl_opp = self._slot_of(opp_side, mf_base)
                            if sl_opp is not None:
                                mega_side = opp_side
                                sl = sl_opp
                            else:
                                sl = None
                if sl is None:
                    continue
                tr = self.slots[sl]
                if tr.mega_evolved:
                    continue
                if parsed.kind == "mega_react":
                    seen_mega_react_slots.add(sl)
                    if parsed.mega_form:
                        self.member_mega_form[(mega_side, tr.species or "")] = parsed.mega_form
                        self.mega_used_by_side[mega_side] = True
                        tr.battle_form = parsed.mega_form
                        tr.mega_evolved = True
                        ev_m: dict[str, Any] = {
                            "type": "mega",
                            "side": mega_side,
                            "slot": sl,
                            "species": tr.species,
                            "megaForm": parsed.mega_form,
                        }
                        if parsed.stone:
                            ev_m["stone"] = parsed.stone
                        events.append(ev_m)
                else:
                    # Emit on `mega` caption only if `mega_react` didn't already emit it
                    if sl not in seen_mega_react_slots and parsed.mega_form:
                        self.member_mega_form[(mega_side, tr.species or "")] = parsed.mega_form
                        self.mega_used_by_side[mega_side] = True
                        tr.battle_form = parsed.mega_form
                        tr.mega_evolved = True
                        ev_m = {
                            "type": "mega",
                            "side": mega_side,
                            "slot": sl,
                            "species": tr.species,
                            "megaForm": parsed.mega_form,
                        }
                        if parsed.stone:
                            ev_m["stone"] = parsed.stone
                        events.append(ev_m)
                continue

            if parsed.kind == "ability_caption" and parsed.side and parsed.ability:
                sl = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                # If a Katakana-nicknamed foe switched in silently and triggered an ability illegal for the
                # previously active species (e.g. Corviknight Pressure after Garchomp), emit the missing switch!
                if sl and parsed.side == "foe":
                    cur_sp = self.slots[sl].battle_form or self.slots[sl].species
                    pf_cur = self.dex.pokemon.get(cur_sp) if cur_sp else None
                    cur_abs = set(pf_cur.abilities) if pf_cur else set()
                    if pf_cur:
                        for mf_cur in self.dex.mega_by_base.get(pf_cur.base_species, ()):
                            cur_abs.update(mf_cur.abilities)
                    if cur_abs and parsed.ability not in cur_abs:
                        alt_cands = [
                            sp_c for sp_c in self.foe_roster
                            if sp_c != cur_sp
                            and self.dex.pokemon.get(sp_c)
                            and parsed.ability in self.dex.pokemon[sp_c].abilities
                        ]
                        if len(alt_cands) == 1:
                            new_sp = alt_cands[0]
                            self._ensure_foe_in_roster(new_sp)
                            self._update_slot_occupancy(sl, new_sp)
                            last_sent_slot["foe"] = sl
                            pending_recall_slot["foe"] = None
                            events.append({
                                "type": "switch",
                                "side": "foe",
                                "slot": sl,
                                "species": new_sp,
                                "reason": "voluntary",
                                **({"hp": dict(self.slots[sl].hp)} if self.slots[sl].hp else {}),
                            })
                if sl and (sl, parsed.ability) not in emitted_abilities_turn:
                    emitted_abilities_turn.add((sl, parsed.ability))
                    is_entry = (turn_num == 0) or (last_sent_slot.get(parsed.side) == sl and current_move_ev is None)
                    events.append({
                        "type": "ability_trigger",
                        "side": parsed.side,
                        "slot": sl,
                        "ability": parsed.ability,
                        "phase": "entry" if is_entry else "reactive",
                    })
                    ab_sp = self.slots[sl].species
                    self.slot_known_ability[sl] = parsed.ability
                    if ab_sp:
                        self.member_known_ability[(parsed.side, ab_sp)] = parsed.ability
                        if parsed.ability in self.mechanics.weather_abilities:
                            self.active_weather = self.mechanics.weather_abilities[parsed.ability]
                            self.weather_turns_left = 5
                            self._weather_setter = (parsed.side, ab_sp)
                        if parsed.ability in self.mechanics.terrain_abilities:
                            self.active_terrain = self.mechanics.terrain_abilities[parsed.ability]
                            self.terrain_turns_left = 5
                            self._terrain_setter = (parsed.side, ab_sp)
                continue

            if parsed.kind == "weather_suppress":
                # Cloud Nine entry banner ("天气的影响消失了！") — strictly dex-legal weather suppressors
                for side_k in ("foe", "mine"):
                    cand_s = last_sent_slot.get(side_k)
                    check_slots = [cand_s] if cand_s else (self.foe_slots if side_k == "foe" else self.mine_slots)
                    for s_w in check_slots:
                        if not s_w:
                            continue
                        sp_w = self.slots[s_w].battle_form or self.slots[s_w].species
                        pf_w = self.dex.pokemon.get(sp_w) if sp_w else None
                        if pf_w:
                            for ab_w in sorted(self.mechanics.weather_suppress_abilities):
                                if ab_w in pf_w.abilities:
                                    self.weather_suppressed_slot = s_w
                                    self.slot_known_ability[s_w] = ab_w
                                    if self.slots[s_w].species:
                                        self.member_known_ability[(side_k, self.slots[s_w].species)] = ab_w
                                    if (s_w, ab_w) not in emitted_abilities_turn:
                                        emitted_abilities_turn.add((s_w, ab_w))
                                        events.append({
                                            "type": "ability_trigger",
                                            "side": side_k,
                                            "slot": s_w,
                                            "ability": ab_w,
                                            "phase": "entry" if (turn_num == 0 or last_sent_slot.get(side_k) == s_w) else "reactive",
                                        })
                                    break
                continue

            if parsed.kind == "ability_trace" and parsed.side:
                # Identify the active Trace-capable Pokemon on `parsed.side`
                tracer_slot: str | None = None
                for s in (self.mine_slots if parsed.side == "mine" else self.foe_slots):
                    sp = self.slots[s].species
                    pf = self.dex.pokemon.get(sp) if sp else None
                    if pf and "Trace" in pf.abilities:
                        tracer_slot = s
                        break
                if tracer_slot and (tracer_slot, "Trace") not in emitted_abilities_turn:
                    emitted_abilities_turn.add((tracer_slot, "Trace"))
                    events.append({
                        "type": "ability_trigger",
                        "side": parsed.side,
                        "slot": tracer_slot,
                        "ability": "Trace",
                        "phase": "entry" if turn_num == 0 else "reactive",
                        **(
                            {"note": f"copied {parsed.extra.get('copiedAbility')}"}
                            if parsed.extra.get("copiedAbility")
                            else {}
                        ),
                    })
                continue

            if parsed.kind == "weather" and parsed.weather:
                # If weather starts right after a switch-in (entry ability like Drought/Snow Warning/Sand Stream), emit ability_trigger first!
                if parsed.action == "set":
                    self.active_weather = parsed.weather
                    self.weather_turns_left = 5
                    is_weather_move = (
                        current_move_name in _WEATHER_SETTING_MOVES
                        and _WEATHER_SETTING_MOVES[current_move_name] == parsed.weather
                    )
                    matching_abs = [
                        a for a, w in self.mechanics.weather_abilities.items() if w == parsed.weather
                    ]
                    # Prefer entry weather abilities (e.g. Sand Stream over hit-reactive Sand Spit)
                    matching_abs.sort(key=lambda a: (0 if a in self.mechanics.entry_abilities else 1, a))
                    setter_slot = None
                    setter_side: Literal["mine", "foe"] | None = None
                    matched_ab: str | None = None
                    if matching_abs and not is_weather_move:
                        for side_k in ("mine", "foe"):
                            cand_s = last_sent_slot.get(side_k)
                            check_slots = [cand_s] if cand_s else (self.mine_slots if side_k == "mine" else self.foe_slots)
                            for s in check_slots:
                                if not s:
                                    continue
                                sp = self.slots[s].battle_form or self.slots[s].species
                                pf = self.dex.pokemon.get(sp) if sp else None
                                if not pf:
                                    continue
                                for cand_ab in matching_abs:
                                    if cand_ab in pf.abilities:
                                        setter_slot = s
                                        setter_side = side_k  # type: ignore[assignment]
                                        matched_ab = cand_ab
                                        break
                                if setter_slot:
                                    break
                            if setter_slot:
                                break
                    if setter_slot and setter_side and matched_ab:
                        self.slot_known_ability[setter_slot] = matched_ab
                        if self.slots[setter_slot].species:
                            self.member_known_ability[(setter_side, self.slots[setter_slot].species)] = matched_ab
                            self._weather_setter = (setter_side, self.slots[setter_slot].species)
                        if (setter_slot, matched_ab) not in emitted_abilities_turn:
                            emitted_abilities_turn.add((setter_slot, matched_ab))
                            events.append({
                                "type": "ability_trigger",
                                "side": setter_side,
                                "slot": setter_slot,
                                "ability": matched_ab,
                                "phase": "entry" if (turn_num == 0 or last_sent_slot.get(setter_side) == setter_slot) else "reactive",
                            })
                    else:
                        if (
                            is_weather_move
                            and current_move_actor_slot
                            and current_move_actor_side
                            and self.slots[current_move_actor_slot].species
                        ):
                            self._weather_setter = (current_move_actor_side, self.slots[current_move_actor_slot].species)
                        else:
                            self._weather_setter = None
                        events.append({"type": "weather", "weather": parsed.weather, "action": "set"})
                else:
                    if self.active_weather == parsed.weather:
                        self.active_weather = None
                        self.weather_turns_left = 0
                        self._weather_setter = None
                    events.append({"type": "weather", "weather": parsed.weather, "action": "end"})
                continue

            if parsed.kind == "terrain" and parsed.terrain:
                if parsed.action == "set":
                    self.active_terrain = parsed.terrain
                    self.terrain_turns_left = 5
                    is_terrain_move = (
                        current_move_name in _TERRAIN_SETTING_MOVES
                        and _TERRAIN_SETTING_MOVES[current_move_name] == parsed.terrain
                    )
                    matching_tabs = [
                        a for a, t_val in self.mechanics.terrain_abilities.items() if t_val == parsed.terrain
                    ]
                    matching_tabs.sort(key=lambda a: (0 if a in self.mechanics.entry_abilities else 1, a))
                    already_surge_this_turn = any(
                        ab_em in matching_tabs for (_s_em, ab_em) in emitted_abilities_turn
                    )
                    if already_surge_this_turn and not is_terrain_move:
                        # Surge ability_trigger already started this terrain in state.py (§5.2 #7)
                        continue
                    setter_slot = None
                    setter_side: Literal["mine", "foe"] | None = None
                    matched_tab: str | None = None
                    if matching_tabs and not is_terrain_move:
                        for side_k in ("mine", "foe"):
                            cand_s = last_sent_slot.get(side_k)
                            check_slots = [cand_s] if cand_s else (self.mine_slots if side_k == "mine" else self.foe_slots)
                            for s in check_slots:
                                if not s:
                                    continue
                                sp = self.slots[s].battle_form or self.slots[s].species
                                pf = self.dex.pokemon.get(sp) if sp else None
                                if not pf:
                                    continue
                                for cand_ab in matching_tabs:
                                    if cand_ab in pf.abilities:
                                        setter_slot = s
                                        setter_side = side_k  # type: ignore[assignment]
                                        matched_tab = cand_ab
                                        break
                                if setter_slot:
                                    break
                            if setter_slot:
                                break
                    if setter_slot and setter_side and matched_tab:
                        self.slot_known_ability[setter_slot] = matched_tab
                        if self.slots[setter_slot].species:
                            self.member_known_ability[(setter_side, self.slots[setter_slot].species)] = matched_tab
                            self._terrain_setter = (setter_side, self.slots[setter_slot].species)
                        if (setter_slot, matched_tab) not in emitted_abilities_turn:
                            emitted_abilities_turn.add((setter_slot, matched_tab))
                            events.append({
                                "type": "ability_trigger",
                                "side": setter_side,
                                "slot": setter_slot,
                                "ability": matched_tab,
                                "phase": "entry" if (turn_num == 0 or last_sent_slot.get(setter_side) == setter_slot) else "reactive",
                            })
                    else:
                        if (
                            is_terrain_move
                            and current_move_actor_slot
                            and current_move_actor_side
                            and self.slots[current_move_actor_slot].species
                        ):
                            self._terrain_setter = (current_move_actor_side, self.slots[current_move_actor_slot].species)
                        else:
                            self._terrain_setter = None
                        ev_ter: dict[str, Any] = {"type": "terrain", "terrain": parsed.terrain, "action": "set"}
                        if is_terrain_move and current_move_actor_slot:
                            ev_ter["sourceSlot"] = current_move_actor_slot
                        events.append(ev_ter)
                else:
                    if self.active_terrain == parsed.terrain:
                        self.active_terrain = None
                        self.terrain_turns_left = 0
                        self._terrain_setter = None
                    events.append({"type": "terrain", "terrain": parsed.terrain, "action": "end"})
                continue

            if parsed.kind == "side_condition" and parsed.side and parsed.side_condition:
                sc_act = parsed.action or "start"
                if parsed.side_condition in ("stealth_rock", "spikes", "toxic_spikes", "sticky_web"):
                    if sc_act == "start":
                        self.active_side_hazards[parsed.side].add(parsed.side_condition)
                    else:
                        self.active_side_hazards[parsed.side].discard(parsed.side_condition)
                if parsed.side_condition in ("reflect", "light_screen", "aurora_veil"):
                    if sc_act == "start":
                        self.active_side_screens[parsed.side].add(parsed.side_condition)
                    else:
                        self.active_side_screens[parsed.side].discard(parsed.side_condition)
                if parsed.side_condition in ("tailwind", "safeguard", "mist"):
                    if sc_act == "start":
                        self.active_side_misc[parsed.side].add(parsed.side_condition)
                    else:
                        self.active_side_misc[parsed.side].discard(parsed.side_condition)
                if parsed.side_condition in self._screen_setters:
                    if sc_act == "start":
                        if (
                            current_move_actor_slot
                            and current_move_actor_side == parsed.side
                            and self.slots[current_move_actor_slot].species
                        ):
                            self._screen_setters[parsed.side_condition][parsed.side] = self.slots[current_move_actor_slot].species
                        else:
                            self._screen_setters[parsed.side_condition][parsed.side] = ""
                    else:
                        self._screen_setters[parsed.side_condition].pop(parsed.side, None)
                events.append({
                    "type": "side_condition",
                    "side": parsed.side,
                    "condition": parsed.side_condition,
                    "action": sc_act,
                })
                continue

            if parsed.kind == "field_condition" and parsed.field_condition:
                fc_act = parsed.action or "start"
                if parsed.field_condition == "gravity":
                    self.active_gravity = fc_act != "end"
                events.append({
                    "type": "field_condition",
                    "condition": parsed.field_condition,
                    "action": fc_act,
                })
                continue

            if parsed.kind == "tidy_up":
                for sd_tu in ("mine", "foe"):
                    for hz_tu in list(self.active_side_hazards[sd_tu]):
                        self.active_side_hazards[sd_tu].discard(hz_tu)
                        events.append({"type": "side_condition", "side": sd_tu, "condition": hz_tu, "action": "end"})
                continue

            if parsed.kind == "slot_swap" and parsed.side and self.fmt == "double":
                sa, sb = ("mine_a", "mine_b") if parsed.side == "mine" else ("foe_a", "foe_b")
                self._swap_same_side_slot_trackers(sa, sb)
                events.append({
                    "type": "slot_swap",
                    "side": parsed.side,
                    "slotA": sa,
                    "slotB": sb,
                    **({"move": current_move_name} if current_move_name else {}),
                })
                continue

            if parsed.kind == "belly_drum" and parsed.side:
                sl_bd = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                if sl_bd:
                    for ev_bd in reversed(events[-4:]):
                        if ev_bd.get("type") == "damage" and ev_bd.get("targetSlot") == sl_bd and ev_bd.get("sourceKind") == "unknown":
                            ev_bd["sourceKind"] = "other"
                            ev_bd["sourceName"] = "Belly Drum"
                            break
                    events.append({"type": "boost", "targetSlot": sl_bd, "stat": "atk", "delta": 6, "action": "set"})
                continue

            if parsed.kind in ("perish_song_start", "destiny_bond_ko", "confusion_tick", "confusion_self_hit", "endured", "illusion_broke", "ohko", "ability_protect", "skill_swap", "fling_hit", "hazard_trigger"):
                continue

            if parsed.kind == "move" and parsed.side and (parsed.actor or parsed.side == "foe"):
                flush_move_self_effects()
                sl = _resolve_slot_flex(
                    parsed.side,
                    parsed.actor,
                    str(parsed.extra.get("rawActor") or ""),
                    move=parsed.move,
                    kind="move",
                )
                if sl is None:
                    self.warnings.append(f"turn {turn_num}: move by off-field {parsed.side}:{parsed.actor or parsed.extra.get('rawActor')}")
                    continue
                mv = parsed.move
                if mv is None and parsed.extra.get("rawMove"):
                    mv = self.dex.resolve_move(str(parsed.extra["rawMove"]), actor=self.slots[sl].species)
                if mv is None:
                    self.warnings.append(
                        f"turn {turn_num}: unresolved move caption {parsed.raw!r} for {parsed.actor or parsed.extra.get('rawActor')}"
                    )
                    current_move_ev = None
                    current_move_actor_slot = sl
                    current_move_actor_side = parsed.side
                    current_move_name = None
                    continue
                # Deduplicate repeated OCR reads of the exact same move banner within the same action window
                if (
                    current_move_ev is not None
                    and current_move_actor_slot == sl
                    and current_move_name == mv
                    and (rec.timestamp - current_move_ts) <= 8.0
                ):
                    continue
                mv_fact = self.dex.moves.get(mv)
                move_ev: dict[str, Any] = {
                    "type": "move",
                    "actorSlot": sl,
                    "move": mv,
                    "targetSlots": [],
                }
                if self.fmt == "double" and mv_fact and mv_fact.is_spread:
                    opp_slots = self.foe_slots if parsed.side == "mine" else self.mine_slots
                    opp_alive = [os for os in opp_slots if self.slots[os].species and not self.slots[os].fainted]
                    move_ev["isSpread"] = len(opp_alive) >= 2
                if pending_first_item_slot == sl:
                    move_ev["firstItemTriggered"] = True
                    pending_first_item_slot = None
                events.append(move_ev)
                if parsed.side == "foe":
                    moved_foe_slots_turn.add(sl)
                if mv == "Roost":
                    self.slot_volatiles.setdefault(sl, set()).add("roost")
                if self.mechanics.is_recovery_move(mv):
                    pending_recovery_move_slots[sl] = mv
                    if mv in ("Life Dew", "Jungle Healing", "Lunar Blessing", "Floral Healing", "Heal Pulse"):
                        ally_slots = self.mine_slots if parsed.side == "mine" else self.foe_slots
                        for asl in ally_slots:
                            if asl != sl and self.slots[asl].species and not self.slots[asl].fainted:
                                pending_recovery_move_slots[asl] = mv
                if self.mechanics.is_drain_move(mv):
                    pending_drain_slots[sl] = mv
                if mv == "Aurora Veil" and self.slots[sl].species:
                    self._screen_setters["aurora_veil"][parsed.side] = self.slots[sl].species
                elif mv == "Reflect" and self.slots[sl].species:
                    self._screen_setters["reflect"][parsed.side] = self.slots[sl].species
                elif mv == "Light Screen" and self.slots[sl].species:
                    self._screen_setters["light_screen"][parsed.side] = self.slots[sl].species
                current_move_ev = move_ev
                current_move_actor_slot = sl
                current_move_actor_side = parsed.side
                current_move_name = mv
                current_move_ts = rec.timestamp
                pending_crit_targets.clear()
                pending_crit_any = False
                hp_events_emitted_for_move.clear()
                seen_boost_after_move = False
                continue

            if parsed.kind in ("flinch", "status_block", "move_blocked"):
                # Flinched/sleeping/paralyzed/blocked actor skips its action cleanly; clear previous move attribution.
                flush_move_self_effects()
                current_move_ev = None
                current_move_actor_slot = None
                current_move_actor_side = None
                current_move_name = None
                continue

            if parsed.kind == "frisk" and parsed.side:
                sl_f = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                if sl_f and (sl_f, "Frisk") not in emitted_abilities_turn:
                    emitted_abilities_turn.add((sl_f, "Frisk"))
                    events.append({
                        "type": "ability_trigger",
                        "side": parsed.side,
                        "slot": sl_f,
                        "ability": "Frisk",
                        "phase": "entry" if (turn_num == 0 or last_sent_slot.get(parsed.side) == sl_f) else "reactive",
                    })
                if parsed.target_side and parsed.item:
                    tsl_f = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                    if tsl_f:
                        self._record_known_item(parsed.target_side, tsl_f, parsed.item)
                    if tsl_f and (tsl_f, parsed.item) not in emitted_items_turn:
                        emitted_items_turn.add((tsl_f, parsed.item))
                        events.append({
                            "type": "item_trigger",
                            "side": parsed.target_side,
                            "slot": tsl_f,
                            "item": parsed.item,
                            "action": "reveal",
                        })
                continue

            if parsed.kind == "residual_damage" and parsed.target_side:
                tsl_rd = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                src_rd = str(parsed.extra.get("source") or "residual")
                if tsl_rd:
                    if src_rd == "Sand":
                        sk_rd = "weather"
                    elif src_rd in ("Burned", "Poisoned", "Badly Poisoned"):
                        sk_rd = "status"
                    else:
                        sk_rd = "other"
                    patched_rd = False
                    for ev_rd in reversed(events[-4:]):
                        if ev_rd.get("type") == "damage" and ev_rd.get("targetSlot") == tsl_rd and ev_rd.get("sourceKind") == "unknown":
                            ev_rd["sourceKind"] = sk_rd
                            ev_rd["sourceName"] = src_rd
                            ev_rd["phase"] = "end_of_turn"
                            patched_rd = True
                            break
                    if not patched_rd:
                        pending_residual_damage_slots[tsl_rd] = (sk_rd, src_rd)
                    if src_rd == "Leech Seed":
                        self.slot_volatiles.setdefault(tsl_rd, set()).add("leech_seed")
                        opp_ls = [
                            s_o for s_o in (self.foe_slots if parsed.target_side == "mine" else self.mine_slots)
                            if self.slots[s_o].species and not self.slots[s_o].fainted
                        ]
                        if len(opp_ls) == 1:
                            opp_sl = opp_ls[0]
                            patched_lsh = False
                            for ev_lh in reversed(events[-4:]):
                                if ev_lh.get("type") == "heal" and ev_lh.get("targetSlot") == opp_sl and ev_lh.get("sourceKind") == "unknown":
                                    ev_lh["sourceKind"] = "other"
                                    ev_lh["sourceName"] = "Leech Seed"
                                    ev_lh["phase"] = "end_of_turn"
                                    patched_lsh = True
                                    break
                            if not patched_lsh:
                                pending_residual_heal_slots[opp_sl] = "other:Leech Seed"
                continue

            if parsed.kind == "helping_hand":
                continue

            if parsed.kind == "drain_heal":
                if current_move_actor_slot and current_move_name:
                    patched_dr = False
                    for ev_dr in reversed(events[-4:]):
                        if ev_dr.get("type") == "heal" and ev_dr.get("targetSlot") == current_move_actor_slot and ev_dr.get("sourceKind") == "unknown":
                            ev_dr["sourceKind"] = "drain"
                            ev_dr["sourceName"] = current_move_name
                            ev_dr["phase"] = "action"
                            patched_dr = True
                            break
                    if not patched_dr:
                        pending_drain_slots[current_move_actor_slot] = current_move_name
                continue

            if parsed.kind == "disguise_bust" and parsed.target_side:
                tsl_d = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if tsl_d:
                    if current_move_ev is not None:
                        substituted_or_disguised_moves.add((id(current_move_ev), tsl_d))
                    if (tsl_d, "Disguise") not in emitted_abilities_turn:
                        emitted_abilities_turn.add((tsl_d, "Disguise"))
                        events.append({
                            "type": "ability_trigger",
                            "side": parsed.target_side,
                            "slot": tsl_d,
                            "ability": "Disguise",
                            "phase": "reactive",
                        })
                    # Reclassify Mimikyu's 1/8 Disguise bust HP drop so damage inference never treats it as move damage!
                    for ev_d in reversed(events[-5:]):
                        if ev_d.get("type") == "damage" and ev_d.get("targetSlot") == tsl_d and ev_d.get("sourceKind") in ("move", "unknown"):
                            ev_d["sourceKind"] = "ability"
                            ev_d["sourceName"] = "Disguise"
                            ev_d.pop("move", None)
                            ev_d.pop("sourceSlot", None)
                            break
                continue

            if parsed.kind == "magic_bounce" and parsed.side:
                for s_mb in (self.mine_slots if parsed.side == "mine" else self.foe_slots):
                    sp_mb = self.slots[s_mb].battle_form or self.slots[s_mb].species
                    pf_mb = self.dex.pokemon.get(sp_mb) if sp_mb else None
                    if pf_mb and "Magic Bounce" in pf_mb.abilities and (s_mb, "Magic Bounce") not in emitted_abilities_turn:
                        emitted_abilities_turn.add((s_mb, "Magic Bounce"))
                        events.append({
                            "type": "ability_trigger",
                            "side": parsed.side,
                            "slot": s_mb,
                            "ability": "Magic Bounce",
                            "phase": "reactive",
                        })
                        break
                continue

            if parsed.kind == "unnerve_banner" and parsed.side:
                for s_un in (self.mine_slots if parsed.side == "mine" else self.foe_slots):
                    sp_un = self.slots[s_un].battle_form or self.slots[s_un].species
                    pf_un = self.dex.pokemon.get(sp_un) if sp_un else None
                    if pf_un and "Unnerve" in pf_un.abilities and (s_un, "Unnerve") not in emitted_abilities_turn:
                        emitted_abilities_turn.add((s_un, "Unnerve"))
                        events.append({
                            "type": "ability_trigger",
                            "side": parsed.side,
                            "slot": s_un,
                            "ability": "Unnerve",
                            "phase": "entry" if turn_num == 0 else "reactive",
                        })
                        break
                continue

            if parsed.kind == "contact_damage" and parsed.target_side:
                tsl_c = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if tsl_c:
                    # Resolve contact recoil to legal protocol enum: ability / item / other (NEVER illegal "contact"!)
                    c_sk, c_sn = "other", "Contact"
                    opp_slots_c = self.foe_slots if parsed.target_side == "mine" else self.mine_slots
                    for ev_prev in reversed(events[-6:]):
                        if ev_prev.get("type") == "ability_trigger" and ev_prev.get("slot") in opp_slots_c and ev_prev.get("ability") in self.mechanics.contact_damage_abilities:
                            c_sk, c_sn = "ability", str(ev_prev["ability"])
                            break
                        if ev_prev.get("type") == "item_trigger" and ev_prev.get("slot") in opp_slots_c and ev_prev.get("item") in self.mechanics.contact_damage_items:
                            c_sk, c_sn = "item", str(ev_prev["item"])
                            break
                    if c_sk == "other":
                        for osl_c in opp_slots_c:
                            ab_c = self.slot_known_ability.get(osl_c)
                            it_c = self.slot_known_item.get(osl_c)
                            if ab_c in self.mechanics.contact_damage_abilities:
                                c_sk, c_sn = "ability", ab_c
                                break
                            if it_c in self.mechanics.contact_damage_items:
                                c_sk, c_sn = "item", it_c
                                break
                    patched_c = False
                    for ev_c in reversed(events[-4:]):
                        if ev_c.get("type") == "damage" and ev_c.get("targetSlot") == tsl_c and ev_c.get("sourceKind") == "unknown":
                            ev_c["sourceKind"] = c_sk
                            ev_c["sourceName"] = c_sn
                            patched_c = True
                            break
                    if not patched_c:
                        pending_residual_damage_slots[tsl_c] = (c_sk, c_sn)
                continue

            if parsed.kind == "hospitality_heal" and parsed.side:
                host_sl = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                if host_sl and (host_sl, "Hospitality") not in emitted_abilities_turn:
                    emitted_abilities_turn.add((host_sl, "Hospitality"))
                    events.append({
                        "type": "ability_trigger",
                        "side": parsed.side,
                        "slot": host_sl,
                        "ability": "Hospitality",
                        "phase": "entry" if (turn_num == 0 or last_sent_slot.get(parsed.side) == host_sl) else "reactive",
                    })
                ally_sl = _resolve_slot_flex(parsed.side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if ally_sl:
                    pending_residual_heal_slots[ally_sl] = "ability:Hospitality"
                    for ev_h in reversed(events[-4:]):
                        if ev_h.get("type") == "heal" and ev_h.get("targetSlot") == ally_sl and ev_h.get("sourceKind") == "unknown":
                            ev_h["sourceKind"] = "ability"
                            ev_h["sourceName"] = "Hospitality"
                            pending_residual_heal_slots.pop(ally_sl, None)
                            break
                continue

            if parsed.kind == "substitute_hit":
                # Damage absorbed by Substitute — do not attribute subsequent HP ticks to this move
                if current_move_ev is not None and parsed.target_side:
                    tsl_sh = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                    if tsl_sh:
                        substituted_or_disguised_moves.add((id(current_move_ev), tsl_sh))
                current_move_ev = None
                current_move_actor_slot = None
                current_move_actor_side = None
                current_move_name = None
                continue

            if parsed.kind in ("volatile", "move_sealed", "type_change", "stat_drop_blocked", "charge_move", "multihit_count"):
                # Informative battle state captions (Substitute, Yawn, Leech Seed, Salt Cure, Curse, Perish Song, Taunt, Encore, etc.)
                if parsed.kind == "volatile" and parsed.target_side:
                    v_key = str(parsed.extra.get("volatile") or "")
                    tsl_sb = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                    if tsl_sb and v_key:
                        sb_act = parsed.action or "start"
                        if sb_act == "end":
                            self.slot_volatiles.get(tsl_sb, set()).discard(v_key)
                            if v_key == "yawn":
                                self.pending_yawn_slots.pop(tsl_sb, None)
                        else:
                            self.slot_volatiles.setdefault(tsl_sb, set()).add(v_key)
                            if v_key == "yawn":
                                self.pending_yawn_slots[tsl_sb] = turn_num
                        if v_key in ("substitute", "leech_seed", "salt_cure", "curse", "perish_song", "taunt", "encore"):
                            ev_v: dict[str, Any] = {
                                "type": "volatile",
                                "targetSlot": tsl_sb,
                                "volatile": v_key,
                                "action": sb_act,
                            }
                            if "value" in parsed.extra:
                                ev_v["value"] = parsed.extra["value"]
                            events.append(ev_v)
                        if v_key == "substitute" and sb_act == "start":
                            # Back-patch preceding 1/4 max HP self-damage to `sourceKind="substitute"`
                            for ev_sb in reversed(events[-4:]):
                                if ev_sb.get("type") == "damage" and ev_sb.get("targetSlot") == tsl_sb and ev_sb.get("sourceKind") == "unknown":
                                    ev_sb["sourceKind"] = "substitute"
                                    ev_sb["sourceName"] = "Substitute"
                                    break
                if parsed.kind == "type_change" and parsed.side:
                    sl_tc = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                    if sl_tc:
                        sp_tc = self.slots[sl_tc].species
                        pf_tc = self.dex.pokemon.get(sp_tc) if sp_tc else None
                        if pf_tc:
                            for ab_tc in ("Libero", "Protean"):
                                if ab_tc in pf_tc.abilities and (sl_tc, ab_tc) not in emitted_abilities_turn:
                                    emitted_abilities_turn.add((sl_tc, ab_tc))
                                    events.append({
                                        "type": "ability_trigger",
                                        "side": parsed.side,
                                        "slot": sl_tc,
                                        "ability": ab_tc,
                                        "phase": "reactive",
                                    })
                                    break
                continue

            if parsed.kind == "knock_off" and parsed.target_side and parsed.item:
                tsl = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if tsl:
                    self._record_known_item(parsed.target_side, tsl, parsed.item, consumed=True)
                    key_ko = (tsl, f"knock_off:{parsed.item}")
                    if key_ko not in emitted_items_turn:
                        emitted_items_turn.add(key_ko)
                        events.append({
                            "type": "item_trigger",
                            "side": parsed.target_side,
                            "slot": tsl,
                            "item": parsed.item,
                            "action": "knock_off",
                        })
                continue

            if parsed.kind == "hazard_damage" and parsed.target_side:
                tsl = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                haz = str(parsed.extra.get("hazard") or "Stealth Rock")
                if tsl:
                    pending_hazard_slots[tsl] = haz
                    # Back-patch any immediately preceding unknown damage on this slot
                    for ev in reversed(events[-4:]):
                        if ev.get("type") == "damage" and ev.get("targetSlot") == tsl and ev.get("sourceKind") == "unknown":
                            ev["sourceKind"] = "hazard"
                            ev["sourceName"] = haz
                            pending_hazard_slots.pop(tsl, None)
                            break
                continue

            if parsed.kind == "recoil_damage":
                sl = (
                    _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                    if parsed.side
                    else current_move_actor_slot
                )
                if sl:
                    mv_src = current_move_name or "Recoil"
                    pending_recoil_slots[sl] = mv_src
                    for ev in reversed(events[-4:]):
                        if ev.get("type") == "damage" and ev.get("targetSlot") == sl and ev.get("sourceKind") == "unknown":
                            ev["sourceKind"] = "recoil"
                            ev["sourceName"] = mv_src
                            pending_recoil_slots.pop(sl, None)
                            break
                continue

            if parsed.kind == "residual_heal" and parsed.side:
                sl = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                if sl:
                    src_kind: str | None = None
                    src_name: str | None = None
                    src_phase: str = "end_of_turn"
                    if parsed.extra.get("sourceKind") and parsed.extra.get("sourceName"):
                        src_kind = str(parsed.extra["sourceKind"])
                        src_name = str(parsed.extra["sourceName"])
                    elif parsed.item:
                        src_kind, src_name = "item", parsed.item
                        self._record_known_item(parsed.side, sl, parsed.item)
                        if (sl, parsed.item) not in emitted_items_turn:
                            emitted_items_turn.add((sl, parsed.item))
                            events.append({
                                "type": "item_trigger",
                                "side": parsed.side,
                                "slot": sl,
                                "item": parsed.item,
                                "action": "reveal",
                            })
                    elif sl in pending_leftovers_slots:
                        pending_leftovers_slots.discard(sl)
                        src_kind, src_name = "item", "Leftovers"
                    elif sl in pending_recovery_move_slots:
                        src_kind, src_name, src_phase = "move", pending_recovery_move_slots.pop(sl), "action"
                    elif sl in pending_drain_slots:
                        src_kind, src_name, src_phase = "drain", pending_drain_slots.pop(sl), "action"
                    elif sl in pending_berry_heal_slots:
                        src_kind, src_name, src_phase = "item", pending_berry_heal_slots.pop(sl), "action"
                    elif sl in pending_residual_heal_slots:
                        spec_rh = pending_residual_heal_slots[sl]
                        src_kind, src_name = spec_rh.split(":", 1) if ":" in spec_rh else ("other", spec_rh)
                    elif self.active_terrain == "Grassy" and self._is_grounded(sl):
                        src_kind, src_name = "terrain", "Grassy Terrain"
                    # Otherwise keep unknown — NEVER default generic "X的体力回复了" to Leftovers (§5.2 #3)!
                    if src_kind and src_name:
                        pending_residual_heal_slots[sl] = f"{src_kind}:{src_name}"
                        for ev in reversed(events[-4:]):
                            if ev.get("type") == "heal" and ev.get("targetSlot") == sl and ev.get("sourceKind") == "unknown":
                                ev["sourceKind"] = src_kind
                                ev["sourceName"] = src_name
                                ev["phase"] = src_phase
                                pending_residual_heal_slots.pop(sl, None)
                                break
                continue

            if parsed.kind == "crit":
                if parsed.target and parsed.target_side:
                    tsl = self._slot_of(parsed.target_side, parsed.target)
                    if tsl:
                        pending_crit_targets.add(tsl)
                        # Back-patch already emitted damage event for this move & target if pop-out HP fired before caption
                        for ev in reversed(events):
                            if ev is current_move_ev:
                                break
                            if ev.get("type") == "damage" and ev.get("targetSlot") == tsl:
                                ev["crit"] = True
                                break
                else:
                    pending_crit_any = True
                    if current_move_ev is not None and self.fmt == "single":
                        current_move_ev["crit"] = True
                        for ev in reversed(events):
                            if ev is current_move_ev:
                                break
                            if ev.get("type") == "damage":
                                ev["crit"] = True
                continue

            if parsed.kind == "failed":
                if current_move_ev is not None:
                    current_move_ev["failed"] = True
                continue

            if parsed.kind == "missed":
                if current_move_ev is not None:
                    current_move_ev["missed"] = True
                continue

            if parsed.kind == "protected":
                if current_move_ev is not None:
                    current_move_ev["protected"] = True
                continue

            if parsed.kind == "immune":
                if current_move_ev is not None:
                    current_move_ev["immune"] = True
                continue

            if parsed.kind == "effectiveness":
                # Record target hints for move attribution even before HP pop-out settles
                if current_move_ev is not None and parsed.targets and parsed.target_side:
                    for tgt in parsed.targets:
                        tsl = self._slot_of(parsed.target_side, tgt)
                        if tsl and tsl not in current_move_ev["targetSlots"]:
                            current_move_ev["targetSlots"].append(tsl)
                continue

            if parsed.kind == "item_trigger" and parsed.side and parsed.item:
                sl = _resolve_slot_flex(
                    parsed.side,
                    parsed.actor,
                    str(parsed.extra.get("rawActor") or ""),
                    kind="item_trigger",
                    item=parsed.item,
                )
                if sl:
                    it_act = parsed.action or "reveal"
                    is_it_gone = (
                        it_act in ("consume", "knock_off")
                        or parsed.item in self.mechanics.consumable_items
                        or parsed.item.endswith("Berry")
                    )
                    self._record_known_item(parsed.side, sl, parsed.item, consumed=is_it_gone)
                    if parsed.item == "Focus Sash" and parsed.side == "foe":
                        emit_damage_for_slot(
                            sl,
                            {"kind": "percent", "percent": 1, "color": "red"},
                            source_kind="move" if (current_move_name and current_move_actor_side != "foe") else "unknown",
                        )
                    key_it = (sl, parsed.item)
                    if key_it not in emitted_items_turn:
                        emitted_items_turn.add(key_it)
                        events.append({
                            "type": "item_trigger",
                            "side": parsed.side,
                            "slot": sl,
                            "item": parsed.item,
                            "action": parsed.action or "reveal",
                        })
                    if parsed.extra.get("withdraw"):
                        pending_recall_slot[parsed.side] = sl
                        voluntary_or_forced_switch_slots.add(sl)
                    if parsed.extra.get("firstItem"):
                        pending_first_item_slot = sl
                    if parsed.item in ("Sitrus Berry", "Figy Berry", "Wiki Berry", "Mago Berry", "Aguav Berry", "Iapapa Berry"):
                        patched_bi = False
                        for ev_bi in reversed(events[-4:]):
                            if ev_bi.get("type") == "heal" and ev_bi.get("targetSlot") == sl and ev_bi.get("sourceKind") == "unknown":
                                ev_bi["sourceKind"] = "item"
                                ev_bi["sourceName"] = parsed.item
                                ev_bi["phase"] = "action"
                                patched_bi = True
                                break
                        if not patched_bi:
                            pending_berry_heal_slots[sl] = parsed.item
                    if parsed.status:
                        events.append({
                            "type": "status",
                            "targetSlot": sl,
                            "status": parsed.status,
                            "action": "cure",
                        })
                        self._record_status(sl, "Healthy")
                continue

            if parsed.kind == "life_orb_recoil" and parsed.side:
                sl = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                if sl:
                    self._record_known_item(parsed.side, sl, "Life Orb")
                    if (sl, "Life Orb") not in emitted_items_turn:
                        emitted_items_turn.add((sl, "Life Orb"))
                        events.append({
                            "type": "item_trigger",
                            "side": parsed.side,
                            "slot": sl,
                            "item": "Life Orb",
                            "action": "reveal",
                        })
                    # If mine side and exact recoil wasn't caught by a pop-out card, compute exact floor(maxHP / 10)
                    tr = self.slots[sl]
                    if parsed.side == "mine" and tr.hp and tr.hp.get("kind") == "exact":
                        cur_hp = int(tr.hp["current"])
                        max_hp = int(tr.hp["max"])
                        recoil = max(1, max_hp // 10)
                        already = any(
                            ev.get("type") == "damage" and ev.get("targetSlot") == sl and ev.get("sourceName") == "Life Orb"
                            for ev in events[-4:]
                        )
                        if not already and cur_hp > 0:
                            after_hp = {"kind": "exact", "current": max(0, cur_hp - recoil), "max": max_hp}
                            emit_damage_for_slot(sl, after_hp, source_kind="item", source_name="Life Orb", phase="action")
                continue

            if parsed.kind == "partial_boost_body" and parsed.boosts:
                pb_slots: list[str] = []
                if pending_partial_boost is not None:
                    pb_t, pb_side, pb_targets = pending_partial_boost
                    if rec.timestamp - pb_t <= 3.5:
                        for tgt in pb_targets:
                            tsl = self._slot_of(pb_side, tgt)
                            if tsl and tsl not in pb_slots:
                                pb_slots.append(tsl)
                        if not pb_slots and pb_side == "foe":
                            fl = _resolve_slot_flex("foe", None, "")
                            if fl:
                                pb_slots.append(fl)
                    pending_partial_boost = None
                elif current_move_actor_slot and current_move_name:
                    mv_info = self.mechanics.move_info(current_move_name)
                    if mv_info.get("selfBoosts") or mv_info.get("target") == "self":
                        pb_slots.append(current_move_actor_slot)
                for tsl in pb_slots:
                    events.append({
                        "type": "boost",
                        "targetSlot": tsl,
                        "stages": dict(parsed.boosts),
                        "action": "change",
                    })
                continue

            if parsed.kind == "boost" and parsed.target_side and parsed.boosts and (parsed.targets or parsed.extra.get("rawTargets")):
                boost_targets = list(parsed.targets)
                raw_boost_targets = list(parsed.extra.get("rawTargets") or [])
                if pending_partial_boost is not None:
                    pb_t, pb_side, pb_targets = pending_partial_boost
                    if (
                        rec.timestamp - pb_t <= 3.5
                        and pb_side == parsed.target_side
                        and len(pb_targets) > len(boost_targets)
                        and all(t in pb_targets for t in boost_targets)
                    ):
                        boost_targets = pb_targets
                    pending_partial_boost = None

                # Detect Intimidate entry trigger when opponent's Attack drops right after a switch-in / Turn 0!
                if (
                    parsed.boosts == {"atk": -1}
                    and (current_move_ev is None or turn_num == 0 or (last_sent_slot.get("mine" if parsed.target_side == "foe" else "foe") is not None and len(events) > 0 and events[-1].get("type") == "switch"))
                ):
                    intimidator_side: Literal["mine", "foe"] = "mine" if parsed.target_side == "foe" else "foe"
                    int_slot = None
                    for s in (self.mine_slots if intimidator_side == "mine" else self.foe_slots):
                        sp = self.slots[s].battle_form or self.slots[s].species
                        pf = self.dex.pokemon.get(sp) if sp else None
                        if pf and "Intimidate" in pf.abilities:
                            int_slot = s
                            break
                    if int_slot and (int_slot, "Intimidate") not in emitted_abilities_turn:
                        emitted_abilities_turn.add((int_slot, "Intimidate"))
                        events.append({
                            "type": "ability_trigger",
                            "side": intimidator_side,
                            "slot": int_slot,
                            "ability": "Intimidate",
                            "phase": "entry" if turn_num == 0 else "reactive",
                        })

                resolved_boost_slots: list[str] = []
                for tgt in boost_targets:
                    tsl = self._slot_of(parsed.target_side, tgt)
                    if tsl and tsl not in resolved_boost_slots:
                        resolved_boost_slots.append(tsl)
                for raw_t in raw_boost_targets:
                    tsl = _resolve_slot_flex(parsed.target_side, None, raw_t)
                    if tsl and tsl not in resolved_boost_slots:
                        resolved_boost_slots.append(tsl)
                for tsl in resolved_boost_slots:
                    stages = dict(parsed.boosts)
                    if tsl == current_move_actor_slot and current_move_name in _SELF_STAT_FALLBACK:
                        fb = _SELF_STAT_FALLBACK[current_move_name]
                        if set(stages.keys()).issubset(set(fb.keys())):
                            stages = dict(fb)
                        seen_boost_after_move = True
                    events.append({
                        "type": "boost",
                        "targetSlot": tsl,
                        "stages": stages,
                        "action": "change",
                    })
                continue

            if parsed.kind == "status" and parsed.target_side and parsed.status:
                tsl = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if tsl:
                    act_st = parsed.action or "inflict"
                    ev_st: dict[str, Any] = {
                        "type": "status",
                        "targetSlot": tsl,
                        "status": parsed.status,
                        "action": act_st,
                    }
                    if act_st == "inflict":
                        st_src = self._resolve_status_source(
                            target_slot=tsl,
                            status=parsed.status,
                            current_move_name=current_move_name,
                            current_move_actor_slot=current_move_actor_slot,
                            switched_in_this_turn=switched_in_this_turn,
                            emitted_abilities_turn=emitted_abilities_turn,
                            turn_num=turn_num,
                        )
                        if st_src is not None:
                            ev_st["sourceKind"] = st_src[0]
                            ev_st["sourceName"] = st_src[1]
                    events.append(ev_st)
                    self._record_status(tsl, "Healthy" if act_st == "cure" else parsed.status)
                    if act_st == "inflict" and parsed.status == "Badly Poisoned":
                        self.slot_toxic_stage[tsl] = 1
                    elif act_st == "cure":
                        self.slot_toxic_stage.pop(tsl, None)
                continue

            if parsed.kind == "faint" and parsed.side:
                sl = _resolve_slot_flex(
                    parsed.side,
                    parsed.actor,
                    str(parsed.extra.get("rawActor") or ""),
                    kind="faint",
                )
                if sl:
                    tr = self.slots[sl]
                    zero_hp = (
                        {"kind": "exact", "current": 0, "max": tr.hp["max"]}
                        if (parsed.side == "mine" and tr.hp and tr.hp.get("max"))
                        else {"kind": "percent", "percent": 0}
                    )
                    if tr.hp is not None and not (
                        (tr.hp.get("kind") == "exact" and tr.hp.get("current") == 0)
                        or (tr.hp.get("kind") == "percent" and tr.hp.get("percent") == 0)
                    ):
                        cur_mv_lf = self.dex.moves.get(current_move_name) if current_move_name else None
                        can_attr_lethal = (
                            current_move_name is not None
                            and cur_mv_lf is not None
                            and cur_mv_lf.category in ("Physical", "Special")
                            and current_move_actor_slot != sl
                            and (
                                current_move_actor_side != parsed.side
                                or current_move_name in _ALLY_HIT_SPREAD_MOVES
                            )
                        )
                        is_self_recoil_ko = (
                            current_move_name is not None
                            and current_move_actor_slot == sl
                            and bool(
                                self.mechanics.move_info(current_move_name).get("recoil")
                                or self.mechanics.move_info(current_move_name).get("hasCrashDamage")
                                or current_move_name in ("Steel Beam", "Mind Blown", "Chloroblast")
                            )
                        )
                        if can_attr_lethal:
                            emit_damage_for_slot(sl, zero_hp, source_kind="move")
                        elif is_self_recoil_ko:
                            emit_damage_for_slot(sl, zero_hp, source_kind="recoil", source_name=current_move_name)
                        else:
                            emit_damage_for_slot(sl, zero_hp, source_kind="unknown")
                    events.append({"type": "faint", "side": parsed.side, "slot": sl})
                    self._record_status(sl, "Healthy")
                    self.slot_volatiles.pop(sl, None)
                    self.slot_toxic_stage.pop(sl, None)
                    self.pending_yawn_slots.pop(sl, None)
                    if self.weather_suppressed_slot == sl:
                        self.weather_suppressed_slot = None
                    tr.fainted = True
                    tr.species = None
                    tr.battle_form = None
                    pending_faint_slots[parsed.side].append(sl)
                continue

        flush_move_self_effects()

        # End-of-turn HUD reconciliation:
        if end_hud is not None:
            if turn_num == 0:
                self._reconcile_top_banners(events, end_hud, emitted_items_turn)
                if end_hud.mine_balls_alive is not None:
                    self._prev_balls_alive["mine"] = end_hud.mine_balls_alive
                if end_hud.foe_balls_alive is not None:
                    self._prev_balls_alive["foe"] = end_hud.foe_balls_alive
                self._reconcile_mine_pp(
                    events,
                    end_hud,
                    turn_num=0,
                    turn_start_species=turn_start_species,
                    switched_in_this_turn=switched_in_this_turn,
                    emitted_abilities_turn=emitted_abilities_turn,
                    allow_emit=False,
                )
            elif not events:
                # Ghost slice (menu/battle_overlay toggle with ZERO parsed battle events):
                # NEVER fabricate events that would turn a ghost slice into a phantom extra turn;
                # only refresh PP & Pokéball baselines quietly before the slice collapses.
                if end_hud.mine_balls_alive is not None and (
                    self._prev_balls_alive["mine"] is None or end_hud.mine_balls_alive <= self._prev_balls_alive["mine"]
                ):
                    self._prev_balls_alive["mine"] = end_hud.mine_balls_alive
                if end_hud.foe_balls_alive is not None and (
                    self._prev_balls_alive["foe"] is None or end_hud.foe_balls_alive <= self._prev_balls_alive["foe"]
                ):
                    self._prev_balls_alive["foe"] = end_hud.foe_balls_alive
                self._reconcile_mine_pp(
                    events,
                    end_hud,
                    turn_num=turn_num,
                    turn_start_species=turn_start_species,
                    switched_in_this_turn=switched_in_this_turn,
                    emitted_abilities_turn=emitted_abilities_turn,
                    allow_emit=False,
                )
            else:
                self._reconcile_turn_end_hud(
                    events,
                    end_hud,
                    current_move_ev,
                    turn_num=turn_num,
                    turn_start_species=turn_start_species,
                    switched_in_this_turn=switched_in_this_turn,
                    voluntary_or_forced_switch_slots=voluntary_or_forced_switch_slots,
                    emitted_items_turn=emitted_items_turn,
                    emitted_abilities_turn=emitted_abilities_turn,
                    pending_hazard_slots=pending_hazard_slots,
                    pending_recoil_slots=pending_recoil_slots,
                    pending_residual_damage_slots=pending_residual_damage_slots,
                    pending_residual_heal_slots=pending_residual_heal_slots,
                    pending_leftovers_slots=pending_leftovers_slots,
                    pending_recovery_move_slots=pending_recovery_move_slots,
                    pending_drain_slots=pending_drain_slots,
                    pending_berry_heal_slots=pending_berry_heal_slots,
                    substituted_or_disguised_moves=substituted_or_disguised_moves,
                )

        return events

    def _reconcile_top_banners(
        self,
        events: list[dict[str, Any]],
        end_hud: HudSnapshot,
        emitted_items_turn: set[tuple[str, str]],
    ) -> None:
        """Process all rotated command-phase top banners, sync countdowns, and reveal `/8` extending items."""
        entries: list[tuple[str, tuple[int, int] | None]] = list(end_hud.top_banners or [])
        if end_hud.top_banner and end_hud.top_banner not in {b[0] for b in entries}:
            entries.insert(0, (end_hud.top_banner, end_hud.top_banner_turns))
        for b_txt, b_turns in entries:
            top = parse_top_field_banner(b_txt)
            if not top:
                continue
            rem_turns = b_turns[0] if b_turns is not None else top.get("remaining")
            max_turns = b_turns[1] if b_turns is not None else top.get("total")
            if top["kind"] == "terrain":
                if rem_turns == 0:
                    self.active_terrain = None
                    self.terrain_turns_left = 0
                else:
                    self.active_terrain = top["value"]
                    if rem_turns is not None:
                        self.terrain_turns_left = int(rem_turns)
            elif top["kind"] == "weather":
                if rem_turns == 0:
                    self.active_weather = None
                    self.weather_turns_left = 0
                else:
                    self.active_weather = top["value"]
                    if rem_turns is not None:
                        self.weather_turns_left = int(rem_turns)
            if max_turns != 8:
                continue
            ext_item = _EXTENDED_DURATION_ITEM.get((top["kind"], top["value"]))
            if not ext_item:
                continue
            setter: tuple[Literal["mine", "foe"], str] | None = None
            if top["kind"] == "weather":
                setter = self._weather_setter
            elif top["kind"] == "terrain":
                setter = self._terrain_setter
            elif top["kind"] == "side_condition" and top["value"] in self._screen_setters:
                sc_map = self._screen_setters[top["value"]]
                if len(sc_map) == 1:
                    s_side, s_sp = next(iter(sc_map.items()))
                    if s_sp:
                        setter = (s_side, s_sp)
            if setter is None:
                continue
            s_side, s_sp = setter
            rev_key = (s_side, s_sp, ext_item)
            if rev_key in self._revealed_ext_items:
                continue
            # Never attribute Light Clay / Weather Rock / Terrain Extender to a Mega-evolved holder
            if (s_side, s_sp) in self.member_mega_form:
                continue
            if s_side == "mine":
                mine_it = self.dex.resolve_item(str((self.mine_by_species.get(s_sp) or {}).get("item") or ""))
                if mine_it != ext_item:
                    continue
            self._revealed_ext_items.add(rev_key)
            s_slot = self._slot_of(s_side, s_sp)
            if s_slot and not self.slots[s_slot].fainted:
                if (s_slot, ext_item) not in emitted_items_turn:
                    emitted_items_turn.add((s_slot, ext_item))
                    events.append({
                        "type": "item_trigger",
                        "side": s_side,
                        "slot": s_slot,
                        "item": ext_item,
                        "action": "reveal",
                        "phase": "reactive",
                    })
            else:
                self._pending_ext_items[(s_side, s_sp)] = ext_item

    def _reconcile_hud_forms(
        self,
        events: list[dict[str, Any]],
        end_hud: HudSnapshot,
        switched_in_this_turn: set[str],
    ) -> None:
        """Reconcile missed Mega evolutions, multi-Mega forms, and battle-form changes from HUD sprites."""
        for slot, sr in end_hud.slots.items():
            if not sr.present or not sr.sprite_form:
                continue
            tr = self.slots[slot]
            if tr.species is None or tr.fainted:
                continue
            sp = self._resolve_hud_species(sr)
            if sp and sp != tr.species:
                continue
            base_tr = self.dex.pokemon[tr.species].base_species if tr.species in self.dex.pokemon else tr.species
            pf_sf = self.dex.pokemon.get(sr.sprite_form)
            if pf_sf is not None and pf_sf.is_mega and pf_sf.base_species == base_tr:
                if tr.side == "mine":
                    mine_it = self.dex.resolve_item(str((self.mine_by_species.get(tr.species) or {}).get("item") or ""))
                    if pf_sf.required_item and mine_it != pf_sf.required_item:
                        continue
                if not tr.mega_evolved:
                    if sr.sprite_score < 0.54 or self.mega_used_by_side[tr.side] or slot in switched_in_this_turn:
                        continue
                    tr.mega_evolved = True
                    tr.battle_form = pf_sf.canonical
                    self.member_mega_form[(tr.side, tr.species)] = pf_sf.canonical
                    self.mega_used_by_side[tr.side] = True
                    ev_m: dict[str, Any] = {
                        "type": "mega",
                        "side": tr.side,
                        "slot": slot,
                        "species": tr.species,
                        "megaForm": pf_sf.canonical,
                    }
                    if pf_sf.required_item:
                        ev_m["stone"] = pf_sf.required_item
                    # Insert Mega before this slot's first move (official turn order)
                    insert_idx = len(events)
                    for k, ev_k in enumerate(events):
                        if ev_k.get("type") == "move" and ev_k.get("actorSlot") == slot:
                            insert_idx = k
                            break
                    events.insert(insert_idx, ev_m)
                elif tr.battle_form != pf_sf.canonical and sr.sprite_score >= 0.56:
                    # Disambiguate multi-Mega form (e.g. Charizard X vs Y, Raichu X vs Y) via HUD sprite
                    tr.battle_form = pf_sf.canonical
                    self.member_mega_form[(tr.side, tr.species)] = pf_sf.canonical
                    for ev_prev in reversed(events):
                        if ev_prev.get("type") == "mega" and ev_prev.get("slot") == slot:
                            ev_prev["megaForm"] = pf_sf.canonical
                            if pf_sf.required_item:
                                ev_prev["stone"] = pf_sf.required_item
                            break
            elif (
                sr.sprite_score >= 0.58
                and pf_sf is not None
                and pf_sf.base_species == base_tr
                and tr.battle_form != sr.sprite_form
                and (
                    sr.sprite_form in _BATTLE_TRANSFORMATION_FORMS
                    or tr.battle_form in _BATTLE_TRANSFORMATION_FORMS
                )
            ):
                tr.battle_form = sr.sprite_form
                self.member_battle_form[(tr.side, tr.species)] = sr.sprite_form
                events.append({
                    "type": "forme_change",
                    "side": tr.side,
                    "slot": slot,
                    "toForm": sr.sprite_form,
                })

    def _reconcile_pokeball_faints(
        self,
        events: list[dict[str, Any]],
        end_hud: HudSnapshot,
        turn_start_species: dict[str, str | None],
        voluntary_or_forced_switch_slots: set[str],
    ) -> None:
        """Recover missed faint captions when the HUD alive-Pokéball counter drops beyond emitted faints."""
        for side, cur_alive in (("mine", end_hud.mine_balls_alive), ("foe", end_hud.foe_balls_alive)):
            prev_alive = self._prev_balls_alive.get(side)
            if cur_alive is None:
                continue
            if prev_alive is not None and cur_alive < prev_alive:
                faints_emitted = sum(1 for ev in events if ev.get("type") == "faint" and ev.get("side") == side)
                missing = (prev_alive - cur_alive) - faints_emitted
                if missing > 0:
                    fainted_slots_already = {
                        ev.get("slot") for ev in events if ev.get("type") == "faint" and ev.get("side") == side
                    }
                    side_slots = self.mine_slots if side == "mine" else self.foe_slots
                    cands: list[tuple[str, str, int | None, str | None]] = []
                    for sl in side_slots:
                        if sl in fainted_slots_already or turn_start_species.get(sl) is None:
                            continue
                        tr = self.slots[sl]
                        sr = end_hud.slots.get(sl)
                        # Case 1: replacement switch event exists without recall/pivot/drag_in
                        sw_idx = next(
                            (
                                i for i, ev in enumerate(events)
                                if ev.get("type") == "switch"
                                and ev.get("slot") == sl
                                and ev.get("reason") != "faint_replacement"
                            ),
                            None,
                        )
                        if sw_idx is not None and sl not in voluntary_or_forced_switch_slots:
                            cands.append((sl, "before_switch", sw_idx, None))
                            continue
                        # Case 2: HP already 0 or slot card disappeared from end_hud
                        is_zero = bool(
                            tr.hp
                            and (
                                (tr.hp.get("kind") == "exact" and tr.hp.get("current") == 0)
                                or (tr.hp.get("kind") == "percent" and tr.hp.get("percent") == 0)
                            )
                        )
                        if is_zero or sr is None or not sr.present:
                            cands.append((sl, "end_empty", None, None))
                            continue
                        # Case 3: end_hud shows a completely different species with no switch/recall event
                        hud_sp = self._resolve_hud_species(sr)
                        if hud_sp and hud_sp != turn_start_species.get(sl) and sl not in voluntary_or_forced_switch_slots:
                            cands.append((sl, "missed_both", None, hud_sp))
                    if len(cands) == missing:
                        # Process in reverse index order when inserting before switches
                        for sl, mode, sw_idx, new_sp in sorted(cands, key=lambda x: -(x[2] if x[2] is not None else -1)):
                            tr = self.slots[sl]
                            if mode == "before_switch" and sw_idx is not None:
                                events[sw_idx]["reason"] = "faint_replacement"
                                events.insert(sw_idx, {"type": "faint", "side": side, "slot": sl})
                            elif mode == "end_empty":
                                if tr.hp is not None and not (
                                    (tr.hp.get("kind") == "exact" and tr.hp.get("current") == 0)
                                    or (tr.hp.get("kind") == "percent" and tr.hp.get("percent") == 0)
                                ):
                                    zero_hp = (
                                        {"kind": "exact", "current": 0, "max": tr.hp["max"]}
                                        if (side == "mine" and tr.hp.get("max"))
                                        else {"kind": "percent", "percent": 0}
                                    )
                                    events.append({
                                        "type": "damage",
                                        "targetSlot": sl,
                                        "hpBefore": dict(tr.hp),
                                        "hpAfter": zero_hp,
                                        "sourceKind": "unknown",
                                        "phase": "action",
                                    })
                                    self._record_hp(sl, zero_hp)
                                events.append({"type": "faint", "side": side, "slot": sl})
                                self._record_status(sl, "Healthy")
                                tr.fainted = True
                                tr.species = None
                                tr.battle_form = None
                            elif mode == "missed_both" and new_sp:
                                events.append({"type": "faint", "side": side, "slot": sl})
                                self._record_status(sl, "Healthy")
                                self._update_slot_occupancy(sl, new_sp)
                                events.append({
                                    "type": "switch",
                                    "side": side,
                                    "slot": sl,
                                    "species": new_sp,
                                    "reason": "faint_replacement",
                                    **({"hp": dict(self.slots[sl].hp)} if self.slots[sl].hp else {}),
                                })
            if prev_alive is None or cur_alive <= prev_alive:
                self._prev_balls_alive[side] = cur_alive

    def _reconcile_mine_pp(
        self,
        events: list[dict[str, Any]],
        end_hud: HudSnapshot,
        *,
        turn_num: int,
        turn_start_species: dict[str, str | None],
        switched_in_this_turn: set[str],
        emitted_abilities_turn: set[tuple[str, str]],
        allow_emit: bool = True,
    ) -> None:
        """Track mine 4-move submenu PP to recover missed mine moves & detect opponent Pressure."""
        pp_map: dict[str, list[tuple[int, int] | None]] = dict(end_hud.move_pp_by_slot or {})
        if not pp_map and end_hud.move_pp_slot and end_hud.move_pp:
            pp_map[end_hud.move_pp_slot] = list(end_hud.move_pp)

        observed_mine_species: set[str] = set()
        for slot, pp_list in pp_map.items():
            if not slot.startswith("mine_") or not pp_list:
                continue
            sr = end_hud.slots.get(slot)
            sp = (self._resolve_hud_species(sr) if (sr and sr.present) else None) or self.slots[slot].species
            if not sp or sp not in self.mine_by_species:
                continue
            observed_mine_species.add(sp)
            reg_moves = [
                self.dex.resolve_move(str(m)) or str(m)
                for m in (self.mine_by_species[sp].get("moves") or [])
            ]
            expected_max = [
                self.dex.moves[mv].pp if (mv in self.dex.moves and self.dex.moves[mv].pp is not None) else None
                for mv in reg_moves
            ]
            valid_entries = [
                (i, pair) for i, pair in enumerate(pp_list[:4])
                if pair is not None and 0 <= pair[0] <= pair[1] and pair[1] >= 1
            ]
            if not valid_entries:
                continue
            aligned = (
                len(reg_moves) >= len(pp_list[:4])
                and len(valid_entries) >= 2
                and all(
                    expected_max[i] is None or pair[1] == expected_max[i]
                    for i, pair in valid_entries
                    if i < len(expected_max)
                )
            )
            prev_pp = self._mine_last_pp.get(sp)
            is_dirty = sp in self._mine_pp_dirty

            if (
                allow_emit
                and turn_num >= 1
                and not is_dirty
                and prev_pp is not None
                and turn_start_species.get(slot) == sp
                and slot not in switched_in_this_turn
            ):
                emitted_slot_moves = [
                    ev["move"] for ev in events if ev.get("type") == "move" and ev.get("actorSlot") == slot
                ]
                deltas: list[tuple[int, int, int]] = []
                for i, pair in valid_entries:
                    if i < len(prev_pp) and prev_pp[i] is not None and prev_pp[i][1] == pair[1]:
                        d_pp = prev_pp[i][0] - pair[0]
                        if d_pp > 0:
                            deltas.append((i, d_pp, pair[1]))

                # Detect move-order mismatch between `mine_team` JSON and in-game 4-move menu
                if len(emitted_slot_moves) == 1 and aligned and emitted_slot_moves[0] in reg_moves and deltas:
                    nom_idx = reg_moves.index(emitted_slot_moves[0])
                    if all(i != nom_idx for i, _, _ in deltas):
                        self._mine_pp_unaligned.add(sp)

                # 1. Recover missed mine move when no move by `slot` was captured this turn
                if (
                    not emitted_slot_moves
                    and aligned
                    and sp not in self._mine_pp_unaligned
                    and len(deltas) == 1
                    and deltas[0][1] in (1, 2)
                    and deltas[0][0] < len(reg_moves)
                ):
                    mv_idx = deltas[0][0]
                    rec_mv = reg_moves[mv_idx]
                    mv_fact = self.dex.moves.get(rec_mv)
                    rec_prio = mv_fact.priority if mv_fact else 0
                    # Guard: never append an unanchored move if an opponent used a move of equal base priority,
                    # otherwise ReplaySession's speed-order inference would falsely assume our mon moved last!
                    has_same_prio_foe = any(
                        ev.get("type") == "move"
                        and str(ev.get("actorSlot", "")).startswith("foe_")
                        and (self.dex.moves[ev["move"]].priority if ev["move"] in self.dex.moves else 0) == rec_prio
                        for ev in events
                    )
                    if not has_same_prio_foe:
                        mv_ev: dict[str, Any] = {
                            "type": "move",
                            "actorSlot": slot,
                            "move": rec_mv,
                            "targetSlots": [],
                        }
                        if self.fmt == "double" and mv_fact and mv_fact.is_spread:
                            foe_alive = [
                                fs for fs in self.foe_slots
                                if self.slots[fs].species and not self.slots[fs].fainted
                            ]
                            mv_ev["isSpread"] = len(foe_alive) >= 2
                        events.append(mv_ev)
                        emitted_slot_moves.append(rec_mv)

                # 2. Detect opponent Pressure from a clean 2-PP drop on a single opponent-targeting move
                if len(emitted_slot_moves) <= 1:
                    for mv_idx, d_pp, mx_pp in deltas:
                        if d_pp != 2:
                            continue
                        used_mv: str | None = None
                        if len(emitted_slot_moves) == 1:
                            cand_mv = emitted_slot_moves[0]
                            cf = self.dex.moves.get(cand_mv)
                            if cf is not None and (cf.pp is None or cf.pp == mx_pp):
                                used_mv = cand_mv
                        elif aligned and sp not in self._mine_pp_unaligned and mv_idx < len(reg_moves):
                            used_mv = reg_moves[mv_idx]
                        if not used_mv:
                            continue
                        mv_f = self.dex.moves.get(used_mv)
                        if mv_f is None:
                            continue
                        can_trigger_pressure = (
                            mv_f.category in ("Physical", "Special")
                            or used_mv in _PRESSURE_OPPONENT_STATUS_MOVES
                        )
                        if not can_trigger_pressure:
                            continue
                        pressure_foe_slots: list[str] = []
                        for fsl in self.foe_slots:
                            ftr = self.slots[fsl]
                            if ftr.fainted or not ftr.species:
                                continue
                            fpf = self.dex.pokemon.get(ftr.battle_form or ftr.species)
                            if fpf and "Pressure" in fpf.abilities:
                                pressure_foe_slots.append(fsl)
                        if len(pressure_foe_slots) == 1:
                            fsl = pressure_foe_slots[0]
                            fsp = self.slots[fsl].species or ""
                            if (fsl, "Pressure") not in emitted_abilities_turn and fsp not in self._revealed_pressure_foes:
                                emitted_abilities_turn.add((fsl, "Pressure"))
                                if fsp:
                                    self._revealed_pressure_foes.add(fsp)
                                events.append({
                                    "type": "ability_trigger",
                                    "side": "foe",
                                    "slot": fsl,
                                    "ability": "Pressure",
                                    "phase": "reactive",
                                })

            # Merge verified non-None entries into persisted per-species PP table
            saved = list(prev_pp) if prev_pp is not None else [None, None, None, None]
            while len(saved) < 4:
                saved.append(None)
            for i, pair in valid_entries:
                if i < 4:
                    saved[i] = pair
            self._mine_last_pp[sp] = saved
            self._mine_pp_dirty.discard(sp)

        # Any active mine species whose 4-move menu was NOT opened at the end of a real turn has stale
        # persisted PP; mark dirty so a later turn or ghost slice re-syncs without emitting a phantom move.
        if allow_emit and turn_num >= 1:
            for sl in self.mine_slots:
                for cand_sp in (turn_start_species.get(sl), self.slots[sl].species):
                    if cand_sp and cand_sp not in observed_mine_species and cand_sp in self._mine_last_pp:
                        self._mine_pp_dirty.add(cand_sp)

    def _reconcile_turn_end_hud(
        self,
        events: list[dict[str, Any]],
        end_hud: HudSnapshot,
        last_move_ev: dict[str, Any] | None,
        *,
        turn_num: int = 1,
        turn_start_species: dict[str, str | None] | None = None,
        switched_in_this_turn: set[str] | None = None,
        voluntary_or_forced_switch_slots: set[str] | None = None,
        emitted_items_turn: set[tuple[str, str]] | None = None,
        emitted_abilities_turn: set[tuple[str, str]] | None = None,
        pending_hazard_slots: dict[str, str] | None = None,
        pending_recoil_slots: dict[str, str] | None = None,
        pending_residual_damage_slots: dict[str, tuple[str, str]] | None = None,
        pending_residual_heal_slots: dict[str, str] | None = None,
        pending_leftovers_slots: set[str] | None = None,
        pending_recovery_move_slots: dict[str, str] | None = None,
        pending_drain_slots: dict[str, str] | None = None,
        pending_berry_heal_slots: dict[str, str] | None = None,
        substituted_or_disguised_moves: set[tuple[int, str]] | None = None,
    ) -> None:
        items_seen = emitted_items_turn if emitted_items_turn is not None else set()
        abs_seen = emitted_abilities_turn if emitted_abilities_turn is not None else set()
        ts_map = turn_start_species or {}
        sw_set = switched_in_this_turn or set()
        vol_set = voluntary_or_forced_switch_slots or set()
        sub_disg = substituted_or_disguised_moves or set()

        # Snapshot pre-expiry active weather/terrain for end-of-turn residual attribution THIS turn
        # (Sandstorm/Grassy Terrain STILL tick on their final turn before expiring at turn end!).
        if turn_num >= 1:
            if self.active_weather and self.weather_turns_left > 0:
                self.weather_turns_left -= 1
            if self.active_terrain and self.terrain_turns_left > 0:
                self.terrain_turns_left -= 1

        # Process all rotated top field banners (syncs active_terrain/weather & remaining turns, reveals `/8` items)
        self._reconcile_top_banners(events, end_hud, items_seen)

        # Detect missed doubles same-side slot swaps (e.g. Ally Switch / card order swap) BEFORE HP reconciliation (§5.2 #8)
        if self.fmt == "double":
            for sd_sw, (sa, sb) in (("mine", ("mine_a", "mine_b")), ("foe", ("foe_a", "foe_b"))):
                tr_a, tr_b = self.slots[sa], self.slots[sb]
                sr_a, sr_b = end_hud.slots.get(sa), end_hud.slots.get(sb)
                if (
                    tr_a.species
                    and tr_b.species
                    and not tr_a.fainted
                    and not tr_b.fainted
                    and tr_a.species != tr_b.species
                    and sr_a is not None
                    and sr_a.present
                    and sr_b is not None
                    and sr_b.present
                ):
                    sp_a = self._resolve_hud_species(sr_a)
                    sp_b = self._resolve_hud_species(sr_b)
                    if sp_a and sp_b and sp_a == tr_b.species and sp_b == tr_a.species:
                        self._swap_same_side_slot_trackers(sa, sb)
                        if sa in ts_map or sb in ts_map:
                            ts_map[sa], ts_map[sb] = ts_map.get(sb), ts_map.get(sa)
                        for s_set in (sw_set, vol_set):
                            ha, hb = sa in s_set, sb in s_set
                            s_set.discard(sa)
                            s_set.discard(sb)
                            if hb:
                                s_set.add(sa)
                            if ha:
                                s_set.add(sb)
                        if pending_leftovers_slots is not None:
                            ha, hb = sa in pending_leftovers_slots, sb in pending_leftovers_slots
                            pending_leftovers_slots.discard(sa)
                            pending_leftovers_slots.discard(sb)
                            if hb:
                                pending_leftovers_slots.add(sa)
                            if ha:
                                pending_leftovers_slots.add(sb)
                        for pmap in (
                            pending_hazard_slots,
                            pending_recoil_slots,
                            pending_residual_damage_slots,
                            pending_residual_heal_slots,
                            pending_recovery_move_slots,
                            pending_drain_slots,
                            pending_berry_heal_slots,
                        ):
                            if pmap is not None:
                                ha, hb = sa in pmap, sb in pmap
                                va = pmap.pop(sa, None)
                                vb = pmap.pop(sb, None)
                                if hb:
                                    pmap[sa] = vb  # type: ignore[index]
                                if ha:
                                    pmap[sb] = va  # type: ignore[index]
                        ally_sw_idx = next(
                            (
                                i for i, ev in enumerate(events)
                                if ev.get("type") == "move"
                                and ev.get("move") == "Ally Switch"
                                and ev.get("actorSlot") in (sa, sb)
                            ),
                            None,
                        )
                        swap_ev: dict[str, Any] = {
                            "type": "slot_swap",
                            "side": sd_sw,
                            "slotA": sa,
                            "slotB": sb,
                        }
                        if ally_sw_idx is not None:
                            swap_ev["move"] = "Ally Switch"
                            events.insert(ally_sw_idx + 1, swap_ev)
                        else:
                            events.append(swap_ev)

        # Count distinct opposing damaging moves this turn per target side for safe attribution
        moves_by_side: dict[str, list[dict[str, Any]]] = {"mine": [], "foe": []}
        for ev in events:
            if ev.get("type") == "move" and not ev.get("failed") and not ev.get("missed") and not ev.get("protected") and not ev.get("immune"):
                mv = self.dex.moves.get(ev["move"])
                if mv and mv.category in ("Physical", "Special"):
                    side = "mine" if ev["actorSlot"].startswith("mine_") else "foe"
                    moves_by_side[side].append(ev)

        for slot, sr in end_hud.slots.items():
            if not sr.present:
                continue
            hp_after = sr.to_hp_dict()
            if hp_after is None:
                continue
            tr = self.slots[slot]
            sp = self._resolve_hud_species(sr)
            if sp and tr.species and sp != tr.species:
                continue
            if tr.hp is None or not self._hp_changed(tr.hp, hp_after):
                continue
            sign = self._hp_delta_sign(tr.hp, hp_after)

            # 1. Explicit pending hazard / recoil / residual damage captions win over generic move attribution
            if sign < 0 and pending_hazard_slots and slot in pending_hazard_slots:
                events.append({
                    "type": "damage",
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": "hazard",
                    "sourceName": pending_hazard_slots[slot],
                    "phase": "action",
                })
                self._record_hp(slot, hp_after)
                continue
            if sign < 0 and pending_recoil_slots and slot in pending_recoil_slots:
                events.append({
                    "type": "damage",
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": "recoil",
                    "sourceName": pending_recoil_slots[slot],
                    "phase": "action",
                })
                self._record_hp(slot, hp_after)
                continue

            # 2. Positive HP delta (heal) binding (§5.2 #3 & #4)
            if sign > 0:
                h_sk: str | None = None
                h_sn: str | None = None
                h_phase: str = "end_of_turn"
                if pending_berry_heal_slots and slot in pending_berry_heal_slots:
                    h_sk, h_sn, h_phase = "item", pending_berry_heal_slots.pop(slot), "action"
                elif pending_recovery_move_slots and slot in pending_recovery_move_slots:
                    h_sk, h_sn, h_phase = "move", pending_recovery_move_slots.pop(slot), "action"
                elif pending_drain_slots and slot in pending_drain_slots:
                    h_sk, h_sn, h_phase = "drain", pending_drain_slots.pop(slot), "action"
                elif pending_leftovers_slots and slot in pending_leftovers_slots:
                    pending_leftovers_slots.discard(slot)
                    h_sk, h_sn, h_phase = "item", "Leftovers", "end_of_turn"
                elif pending_residual_heal_slots and slot in pending_residual_heal_slots:
                    spec = pending_residual_heal_slots.pop(slot)
                    h_sk, h_sn = spec.split(":", 1) if ":" in spec else ("other", spec)
                    h_phase = "action" if h_sk in ("move", "drain") else "end_of_turn"
                if h_sk is None:
                    kh_eot = self._infer_known_heal(
                        slot,
                        tr.hp,
                        hp_after,
                        events=events,
                        emitted_items_turn=items_seen,
                        switched_in_this_turn=sw_set,
                    )
                    if kh_eot is not None:
                        h_sk, h_sn, h_phase = kh_eot
                if h_sk is not None and h_sn is not None:
                    events.append({
                        "type": "heal",
                        "targetSlot": slot,
                        "hpBefore": dict(tr.hp),
                        "hpAfter": dict(hp_after),
                        "sourceKind": h_sk,
                        "sourceName": h_sn,
                        "phase": h_phase,
                    })
                else:
                    events.append({
                        "type": "heal",
                        "targetSlot": slot,
                        "hpBefore": dict(tr.hp),
                        "hpAfter": dict(hp_after),
                        "sourceKind": "unknown",
                        "phase": "end_of_turn",
                    })
                self._record_hp(slot, hp_after)
                continue

            # 3. Negative HP delta: explain via active end-of-turn residual conditions FIRST (§5.2 #1)
            eot_exp = self._explain_eot_damage(slot, tr.hp, hp_after, pending_residual_damage_slots)
            if eot_exp is not None:
                events.append({
                    "type": "damage",
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": eot_exp[0],
                    "sourceName": eot_exp[1],
                    "phase": "end_of_turn",
                })
                self._record_hp(slot, hp_after)
                continue

            # 4. Single opposing move fallback — ONLY if that move has NOT already bound damage to `slot`
            #    and did NOT hit Substitute/Disguise (§5.2 #2 — prevents duplicate move-damage back-insertion!).
            opp_side = "foe" if tr.side == "mine" else "mine"
            cand_moves = moves_by_side[opp_side]
            safe_mv: dict[str, Any] | None = None
            if sign < 0 and len(cand_moves) == 1:
                mv_ev = cand_moves[0]
                mv_idx = events.index(mv_ev)
                switched_after = any(
                    ek.get("type") == "switch" and ek.get("slot") == slot
                    for ek in events[mv_idx + 1:]
                )
                already_damaged_by_mv = any(
                    ek.get("type") == "damage"
                    and ek.get("sourceKind") == "move"
                    and ek.get("targetSlot") == slot
                    and ek.get("sourceSlot") == mv_ev["actorSlot"]
                    and ek.get("move") == mv_ev["move"]
                    for ek in events[mv_idx + 1:]
                )
                if not switched_after and not already_damaged_by_mv and (id(mv_ev), slot) not in sub_disg:
                    safe_mv = mv_ev
            if safe_mv is not None:
                dmg_ev: dict[str, Any] = {
                    "type": "damage",
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": "move",
                    "sourceSlot": safe_mv["actorSlot"],
                    "move": safe_mv["move"],
                    "phase": "action",
                }
                pos = events.index(safe_mv) + 1
                events.insert(pos, dmg_ev)
                if slot not in safe_mv.setdefault("targetSlots", []):
                    safe_mv["targetSlots"].append(slot)
                self._record_hp(slot, hp_after)
            else:
                events.append({
                    "type": "damage",
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": "unknown",
                    "phase": "end_of_turn",
                })
                self._record_hp(slot, hp_after)

        # Clear naturally expired active weather/terrain AFTER this turn's residual attribution finishes
        if turn_num >= 1:
            if self.active_weather and self.weather_turns_left <= 0:
                self.active_weather = None
                self._weather_setter = None
            if self.active_terrain and self.terrain_turns_left <= 0:
                self.active_terrain = None
                self._terrain_setter = None

        # HUD sprite Mega / multi-Mega / battle-form reconciliation
        self._reconcile_hud_forms(events, end_hud, sw_set)

        # HUD Pokéball alive-count faint reconciliation
        self._reconcile_pokeball_faints(events, end_hud, ts_map, vol_set)

        # Deterministic HUD status-badge reconciliation (recovers missed inflict/cure captions; source gated by dex_mechanics!)
        for slot, sr in end_hud.slots.items():
            if not sr.present or sr.status is None:
                continue
            tr = self.slots[slot]
            if tr.species is None or tr.fainted:
                continue
            sp = self._resolve_hud_species(sr)
            if sp and sp != tr.species:
                continue
            hud_st = sr.status
            if hud_st == "Healthy":
                if tr.status != "Healthy":
                    events.append({
                        "type": "status",
                        "targetSlot": slot,
                        "status": tr.status,
                        "action": "cure",
                    })
                    self._record_status(slot, "Healthy")
                    self.slot_toxic_stage.pop(slot, None)
            else:
                # Never downgrade a confirmed Badly Poisoned back to Poisoned on a noisy frame;
                # Badly Poisoned badge cleanly upgrades Healthy or Poisoned -> Badly Poisoned.
                effective_st = "Badly Poisoned" if (hud_st == "Poisoned" and tr.status == "Badly Poisoned") else hud_st
                if tr.status != effective_st:
                    ev_st: dict[str, Any] = {
                        "type": "status",
                        "targetSlot": slot,
                        "status": effective_st,
                        "action": "inflict",
                    }
                    # Only attribute to an opposing move that can MECHANICALLY inflict `effective_st` (§5.2 #2)!
                    opp_moves = [
                        ev for ev in events
                        if ev.get("type") == "move"
                        and not ev.get("failed") and not ev.get("missed")
                        and not ev.get("protected") and not ev.get("immune")
                        and ("foe" if ev["actorSlot"].startswith("foe_") else "mine") != tr.side
                        and self.mechanics.move_can_inflict_status(ev.get("move"), effective_st)
                    ]
                    if len(opp_moves) == 1:
                        smv = opp_moves[0]
                        ev_st["sourceKind"] = "move"
                        ev_st["sourceName"] = smv["move"]
                        if slot not in smv.setdefault("targetSlots", []):
                            smv["targetSlots"].append(slot)
                    elif effective_st == "Asleep" and self.pending_yawn_slots.get(slot) is not None and turn_num >= self.pending_yawn_slots[slot] + 1:
                        self.pending_yawn_slots.pop(slot, None)
                        ev_st["sourceKind"] = "move"
                        ev_st["sourceName"] = "Yawn"
                    elif effective_st in ("Poisoned", "Badly Poisoned") and slot in sw_set and "toxic_spikes" in self.active_side_hazards[tr.side]:
                        ev_st["sourceKind"] = "hazard"
                        ev_st["sourceName"] = "Toxic Spikes"
                    events.append(ev_st)
                    self._record_status(slot, effective_st)
                    if effective_st == "Badly Poisoned":
                        self.slot_toxic_stage[slot] = 1

        # Mine 4-move submenu PP delta reconciliation (missed move recovery & Pressure detection)
        self._reconcile_mine_pp(
            events,
            end_hud,
            turn_num=turn_num,
            turn_start_species=ts_map,
            switched_in_this_turn=sw_set,
            emitted_abilities_turn=abs_seen,
        )

    def _build_eot_hud(self, end_hud: HudSnapshot | None) -> dict[str, Any] | None:
        if end_hud is None:
            return None
        slots_out: list[dict[str, Any]] = []
        for s in (*self.mine_slots, *self.foe_slots):
            sr = end_hud.slots.get(s)
            if sr is None or not sr.present:
                continue
            hp_d = sr.to_hp_dict()
            sp = self._resolve_hud_species(sr) or self.slots[s].species
            if hp_d is None and sp is None:
                continue
            item: dict[str, Any] = {"slot": s}
            if sp:
                item["species"] = sp
            if hp_d is not None:
                item["hp"] = hp_d
            if sr.status is not None:
                tr_s = self.slots[s]
                item["status"] = (
                    "Badly Poisoned"
                    if (sr.status == "Poisoned" and tr_s.status == "Badly Poisoned")
                    else sr.status
                )
            slots_out.append(item)
        out: dict[str, Any] = {"slots": slots_out}
        banner_entries: list[tuple[str, tuple[int, int] | None]] = list(end_hud.top_banners or [])
        if end_hud.top_banner and end_hud.top_banner not in {b[0] for b in banner_entries}:
            banner_entries.insert(0, (end_hud.top_banner, end_hud.top_banner_turns))
        conditions_out: list[dict[str, Any]] = []
        seen_cond_keys: set[tuple[str, str, str | None]] = set()
        for b_txt, b_turns in banner_entries:
            if not b_txt:
                continue
            top = parse_top_field_banner(b_txt)
            if not top:
                continue
            if top["kind"] == "weather" and "weather" not in out:
                out["weather"] = top["value"]
            elif top["kind"] == "terrain" and "terrain" not in out:
                out["terrain"] = top["value"]
            elif top["kind"] == "field_condition" and top["value"] == "trick_room":
                out["trickRoom"] = True
            rem = b_turns[0] if b_turns is not None else top.get("remaining")
            tot = b_turns[1] if b_turns is not None else top.get("total")
            cond_side: str | None = None
            if top["kind"] == "side_condition":
                if "对手" in b_txt:
                    cond_side = "foe"
                elif "我方" in b_txt:
                    cond_side = "mine"
                elif top["value"] in self._screen_setters and len(self._screen_setters[top["value"]]) == 1:
                    cond_side = next(iter(self._screen_setters[top["value"]].keys()))
            ckey = (str(top["kind"]), str(top["value"]), cond_side)
            if ckey not in seen_cond_keys:
                seen_cond_keys.add(ckey)
                c_entry: dict[str, Any] = {"kind": top["kind"], "value": top["value"]}
                if cond_side is not None:
                    c_entry["side"] = cond_side
                if rem is not None and 0 <= int(rem) <= 8:
                    c_entry["remaining"] = int(rem)
                if tot is not None and 1 <= int(tot) <= 8:
                    c_entry["total"] = int(tot)
                conditions_out.append(c_entry)
        if conditions_out:
            out["conditions"] = conditions_out
        return out if slots_out else None
